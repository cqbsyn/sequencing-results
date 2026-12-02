"""Read Gmail results and fetch only the vendor's current delivery ZIP."""

import base64
from contextlib import closing
from datetime import date, datetime, time, timedelta
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile

from intake import BEIJING, SENDER, archive_result, connect, parse_result, retry_all, retry_order
from openpyxl.utils.exceptions import InvalidFileException
from workbook import choices_for, load_mapping


READ_ONLY = ["https://www.googleapis.com/auth/gmail.readonly"]
VENDOR_HOSTS = {"sctrack.sendcloud.net", "tsingke.com.cn", "tsingke.net"}


def gmail_service(credentials_path, token_path, authorize):
    try:
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request as AuthRequest
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from googleapiclient.discovery import build
    except ImportError as error:
        raise ValueError("Gmail 联调所需依赖未安装，请安装 requirements.txt") from error

    credentials = Credentials.from_authorized_user_file(token_path, READ_ONLY) if token_path.exists() else None
    if credentials and credentials.expired and credentials.refresh_token:
        try:
            credentials.refresh(AuthRequest())
        except RefreshError:
            credentials = None
    if not credentials or not credentials.valid:
        if not authorize:
            raise ValueError("Gmail 尚未授权或授权失效，请通过 --authorize 交互授权")
        flow = InstalledAppFlow.from_client_secrets_file(credentials_path, READ_ONLY)
        credentials = flow.run_local_server(port=0)
    token_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=token_path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(credentials.to_json())
        temporary.replace(token_path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return build("gmail", "v1", credentials=credentials, cache_discovery=False)


def validate_download(url, allowed_hosts):
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    vendor = host in VENDOR_HOSTS or host.endswith((".tsingke.com.cn", ".tsingke.net"))
    if (parts.scheme != "https" or parts.username is not None or parts.port not in (None, 443)
            or not (vendor or host in allowed_hosts)):
        raise ValueError("ZIP 下载地址不是已确认的 HTTPS 厂商地址")


class VendorRedirect(HTTPRedirectHandler):
    def __init__(self, allowed_hosts):
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_download(newurl, self.allowed_hosts)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_zip(url, allowed_hosts, output):
    validate_download(url, allowed_hosts)
    opener = build_opener(VendorRedirect(allowed_hosts))
    try:
        with opener.open(Request(url, headers={"Accept": "application/zip,application/octet-stream"}), timeout=60) as response:
            copyfileobj(response, output)
    except HTTPError as error:
        raise ValueError(f"结果 ZIP 下载失败，HTTP {error.code}") from error
    except URLError as error:
        raise ValueError("结果 ZIP 下载失败，请核对网络和链接有效期") from error


def search_messages(service, query):
    messages = service.users().messages()
    token = None
    while True:
        page = messages.list(userId="me", q=query, pageToken=token).execute()
        for entry in page.get("messages", []):
            payload = messages.get(userId="me", id=entry["id"], format="raw").execute()
            raw = payload["raw"]
            yield entry["id"], base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        token = page.get("nextPageToken")
        if not token:
            break


def epoch(day):
    return int(datetime.combine(day, time.min, tzinfo=BEIJING).timestamp())


def new_messages(service, since):
    return search_messages(service, f"from:{SENDER} subject:测序结果 after:{epoch(since)}")


def sent_workbooks(service, submission_date):
    day = date.fromisoformat(submission_date)
    before = epoch(day + timedelta(days=1))
    after = epoch(day - timedelta(days=2))
    query = f"in:sent to:{SENDER} has:attachment filename:xlsx after:{after} before:{before}"
    for _, raw in search_messages(service, query):
        message = BytesParser(policy=policy.default).parsebytes(raw)
        for part in message.iter_attachments():
            if (part.get_filename() or "").lower().endswith(".xlsx"):
                data = part.get_payload(decode=True)
                if data:
                    yield data


def match_sent_mapping(root, status, attachments):
    samples = status["missing_mapping"]
    if not samples:
        return status
    matches = {}
    for blob in attachments:
        try:
            mapping = load_mapping(BytesIO(blob))
        except (OSError, ValueError, zipfile.BadZipFile, InvalidFileException):
            continue
        if all(len(choices_for(mapping, sample)) == 1 for sample in samples):
            matches[sha256(blob).hexdigest()] = blob
    if len(matches) > 1:
        return {**status, "warning": "有多份已发送送样表匹配，请手动指定"}
    if not matches:
        return status
    checksum, blob = next(iter(matches.items()))
    folder = Path(status["report"]).parent / "送样表"
    folder.mkdir(exist_ok=True)
    path = folder / f"送样表-{checksum[:16]}.xlsx"
    if not path.exists():
        with path.open("xb") as output:
            output.write(blob)
    return {**retry_order(root, status["order"], path), "new_messages": status["new_messages"]}


def scan(root, credentials, token, since, authorize, download_hosts):
    service = gmail_service(credentials, token, authorize)
    from googleapiclient.errors import HttpError
    hosts = {host.lower().rstrip(".") for host in download_hosts}
    return scan_service(root, service, since, hosts, (HttpError,))


def scan_service(root, service, since, allowed_hosts, gmail_errors=()):
    with closing(connect(root)) as state:
        archived = {row["id"] for row in state.execute("SELECT id FROM deliveries UNION SELECT id FROM delivery_aliases")}
    output, errors, queue = [], [], []
    try:
        for message_id, raw in new_messages(service, since):
            try:
                result = parse_result(raw, key=message_id)
            except ValueError as error:
                errors.append({"message": message_id, "error": str(error)})
                continue
            if result and result.key not in archived:
                queue.append((message_id, result))
    except gmail_errors as error:
        errors.append({"error": f"Gmail 读取失败，HTTP {error.resp.status}"})
    for message_id, result in sorted(queue, key=lambda item: (item[1].submission_date, item[1].order, item[1].round or 0)):
        temporary = None
        try:
            with NamedTemporaryFile(dir=root, suffix=".zip", delete=False) as file:
                temporary = Path(file.name)
                fetch_zip(result.download_url, allowed_hosts, file)
            status = archive_result(root, result, temporary)
            output.append(status)
            if status["mapping_workbook"] is None and not status["warning"] and status["missing_mapping"]:
                output[-1] = match_sent_mapping(root, status, sent_workbooks(service, result.submission_date))
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            errors.append({"message": message_id, "order": result.order, "error": str(error)})
        except gmail_errors as error:
            errors.append({"message": message_id, "order": result.order,
                           "error": f"已发送邮件查询失败，HTTP {error.resp.status}"})
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    retried = retry_all(root)
    return {"new_results": output, "orders": retried["orders"], "errors": errors + retried["errors"]}
