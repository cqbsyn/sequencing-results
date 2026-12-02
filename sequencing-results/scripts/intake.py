"""Archive sequencing result mail and keep a local, portable order index."""

import argparse
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import parseaddr
from hashlib import file_digest, sha256
from html import escape
from html.parser import HTMLParser
import json
from pathlib import Path, PurePosixPath
import re
from shutil import copyfileobj
import sqlite3
import sys
from tempfile import NamedTemporaryFile
import zipfile

from workbook import find_mapping, load_mapping, resolve_reference, update_report


SENDER = "shenzhen-seq@tsingke.com.cn"
ORDER = re.compile(r"TSS[0-9]{8}-[0-9]{4}-[0-9]{5}(?![0-9])", re.IGNORECASE)
RESULT_PREFIX = re.compile(r"^(?:re|fw|fwd)\s*[:：]", re.IGNORECASE)
BEIJING = timezone(timedelta(hours=8))


class ReportHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.text = []
        self.rows = []
        self.links = []
        self.row = None
        self.cell = None
        self.link = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        if tag in {"td", "th"} and self.row is not None:
            self.cell = []
        if tag == "a":
            self.link = (dict(attrs).get("href", ""), [])

    def handle_endtag(self, tag):
        if tag in {"td", "th"} and self.cell is not None and self.row is not None:
            self.row.append("".join(self.cell).strip())
            self.cell = None
        if tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None
        if tag == "a" and self.link is not None:
            url, text = self.link
            self.links.append(("".join(text).strip(), url))
            self.link = None

    def handle_data(self, data):
        self.text.append(data)
        if self.cell is not None:
            self.cell.append(data)
        if self.link is not None:
            self.link[1].append(data)


@dataclass(frozen=True)
class ResultMail:
    key: str
    order: str
    submission_date: str
    subject: str
    round: int | None
    samples: tuple[str, ...]
    download_url: str


def parse_result(raw, key=None):
    message = BytesParser(policy=policy.default).parsebytes(raw)
    sender = parseaddr(str(message.get("From", "")))[1].lower()
    subject = str(message.get("Subject", "")).strip()
    subject_order = ORDER.search(subject)
    if (sender != SENDER or "测序结果" not in subject or RESULT_PREFIX.search(subject)
            or not subject_order or subject_order.start() != 0):
        return None
    part = message.get_body(preferencelist=("html", "plain"))
    if part is None:
        raise ValueError("正式结果邮件缺少正文")
    parsed = ReportHTML()
    parsed.feed(part.get_content())
    body = " ".join(parsed.text)
    order = subject_order.group().upper()
    body_id = re.search(r"订单编号\s*[:：]\s*(" + ORDER.pattern + ")", body, re.IGNORECASE)
    delivery_date = re.search(r"送样日期\s*[:：]\s*(\d{4}-\d{2}-\d{2})", body)
    if not body_id or body_id[1].upper() != order or not delivery_date:
        raise ValueError("邮件主题与正文订单号不一致，或缺少送样日期")
    links = {url for title, url in parsed.links if "本次结果" in title and ".zip" in title.lower() and url}
    if len(links) != 1:
        raise ValueError("未找到唯一的『本次结果』ZIP 链接")
    round_number = re.search(r"第\s*([0-9]+)\s*次", subject)
    result_rows = []
    sample_index = None
    for row in parsed.rows:
        if "样品名称" in row:
            sample_index = row.index("样品名称")
        elif sample_index is not None and len(row) > sample_index and row[sample_index]:
            result_rows.append(row[sample_index])
    message_id = str(message.get("Message-ID", "")).strip() or key or sha256(raw).hexdigest()
    return ResultMail(message_id, order, date.fromisoformat(delivery_date[1]).isoformat(), subject,
                      int(round_number[1]) if round_number else None, tuple(dict.fromkeys(result_rows)),
                      next(iter(links)))


def archive_samples(path, reported):
    with zipfile.ZipFile(path) as archive:
        stems = {PurePosixPath(item.filename).stem for item in archive.infolist()
                 if not item.is_dir() and PurePosixPath(item.filename).suffix.lower() in {".ab1", ".seq"}}
        if not stems:
            raise ValueError("ZIP 中没有 .ab1 或 .seq 文件")
        bad = archive.testzip()
        if bad:
            raise ValueError("ZIP 含损坏的文件")
    found = {sample for sample in reported
             if sample in stems or any(stem.startswith(sample + "_") for stem in stems)}
    if reported and not found:
        raise ValueError("ZIP 文件名与邮件样品明细无匹配，需确认附件")
    return sorted(found)


def replace_copy(source, destination):
    temp = None
    try:
        with NamedTemporaryFile(dir=destination.parent, suffix=".tmp", delete=False) as output:
            temp = Path(output.name)
            with source.open("rb") as incoming:
                copyfileobj(incoming, output)
        temp.replace(destination)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def preserve_archive(source, destination):
    if destination.is_file():
        with source.open("rb") as first, destination.open("rb") as second:
            if file_digest(first, "sha256").digest() != file_digest(second, "sha256").digest():
                raise ValueError(f"同名归档内容不同，请核对文件：{destination.name}")
        return
    replace_copy(source, destination)


def connect(root):
    root.mkdir(parents=True, exist_ok=True)
    state = sqlite3.connect(root / ".sequencing-results.sqlite3", timeout=30)
    state.row_factory = sqlite3.Row
    state.execute("PRAGMA foreign_keys = ON")
    state.executescript("""
        CREATE TABLE IF NOT EXISTS orders (
            id TEXT PRIMARY KEY, date TEXT NOT NULL, mapping TEXT
        );
        CREATE TABLE IF NOT EXISTS deliveries (
            id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
            archive TEXT NOT NULL, round INTEGER, samples TEXT NOT NULL,
            subject TEXT NOT NULL,
            UNIQUE(order_id, archive)
        );
        CREATE TABLE IF NOT EXISTS delivery_fingerprints (
            id TEXT PRIMARY KEY REFERENCES deliveries(id), digest TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS delivery_aliases (
            id TEXT PRIMARY KEY, canonical_id TEXT NOT NULL REFERENCES deliveries(id)
        );
    """)
    return state


def order_folder(root, details):
    return root / "测序文件" / f"{details['date']}_{details['id']}"


def delivery_name(state, message):
    digest = sha256(message.key.encode()).hexdigest()[:12]
    if message.round is None:
        return f"本次结果-{digest}.zip"
    name = f"第{message.round}次结果.zip"
    exists = state.execute("SELECT 1 FROM deliveries WHERE order_id=? AND archive=?", (message.order, name)).fetchone()
    return f"第{message.round}次结果-{digest}.zip" if exists else name


def find_delivery_by_mail(state, key):
    return state.execute("""
        SELECT order_id FROM deliveries WHERE id=?
        UNION ALL
        SELECT deliveries.order_id FROM delivery_aliases
        JOIN deliveries ON deliveries.id=delivery_aliases.canonical_id
        WHERE delivery_aliases.id=?
    """, (key, key)).fetchone()


def matching_archive(state, archive_folder, message, digest):
    matches = state.execute("""
        SELECT deliveries.id, archive, digest FROM deliveries
        LEFT JOIN delivery_fingerprints ON deliveries.id=delivery_fingerprints.id
        WHERE order_id=? AND (round IS NULL OR ? IS NULL OR round=?)
    """, (message.order, message.round, message.round)).fetchall()
    for candidate in matches:
        stored = candidate["digest"]
        if stored is None and (path := archive_folder / candidate["archive"]).is_file():
            with path.open("rb") as source:
                stored = file_digest(source, "sha256").hexdigest()
            state.execute("INSERT INTO delivery_fingerprints VALUES (?,?)", (candidate["id"], stored))
        if stored == digest:
            return candidate["id"]
    return None


def refresh(state, root, order_id, mapping_path=None):
    details = state.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if details is None:
        raise ValueError(f"没有已归档订单 {order_id}")
    folder = order_folder(root, details)
    report = folder / "结果.xlsx"
    by_sample = defaultdict(list)
    for delivery in state.execute("SELECT archive, samples FROM deliveries WHERE order_id=? ORDER BY rowid", (order_id,)):
        for sample in json.loads(delivery["samples"]):
            by_sample[sample].append(delivery["archive"])
    selected = Path(mapping_path).resolve() if mapping_path else details["mapping"]
    warning = ""
    if selected is None:
        selected, mapping, warning = find_mapping(folder / "送样表", by_sample)
    elif not Path(selected).is_file():
        warning = "送样表暂不可用"
        mapping = {}
    else:
        mapping = load_mapping(selected)
    if selected and str(selected) != details["mapping"]:
        state.execute("UPDATE orders SET mapping=? WHERE id=?", (str(selected), order_id))
    rows = []
    for sample, batches in by_sample.items():
        reference, status = resolve_reference(mapping, sample, folder, root / "常用参考")
        if status == "参考映射齐全":
            snapshot = folder / "参考文件" / reference.filename
            if not snapshot.exists():
                snapshot.parent.mkdir(exist_ok=True)
                replace_copy(root / "常用参考" / reference.filename, snapshot)
        rows.append((sample, batches, reference, status))
    update_report(report, rows)
    return {
        "status": "archived", "order": order_id, "report": str(report), "sample_count": len(rows),
        "mapping_workbook": str(selected) if selected else None,
        "missing_mapping": [row[0] for row in rows if row[3] in {"缺少参考映射", "缺少参考区段"}],
        "mapping_conflicts": [row[0] for row in rows if row[3] == "参考映射冲突"],
        "reference_unavailable": [row[0] for row in rows if row[3] in {
            "找不到参考文件", "参考文件名无效", "参考标注无法读取", "参考标记找不到或不唯一"}],
        "warning": warning or ("缺少可用样品明细" if not rows else ""),
    }


def archive_result(root, message, source, mapping=None):
    with closing(connect(root)) as state, state:
        state.execute("BEGIN IMMEDIATE")
        previous = find_delivery_by_mail(state, message.key)
        if previous is not None:
            if previous["order_id"] != message.order:
                raise ValueError("邮件 ID 已用于另一订单")
            return {**refresh(state, root, message.order, mapping), "new_messages": 0}
        state.execute("INSERT OR IGNORE INTO orders(id,date) VALUES (?,?)", (message.order, message.submission_date))
        details = state.execute("SELECT * FROM orders WHERE id=?", (message.order,)).fetchone()
        destination = order_folder(root, details) / "原始文件"
        with source.open("rb") as incoming:
            digest = file_digest(incoming, "sha256").hexdigest()
        existing = matching_archive(state, destination, message, digest)
        if existing:
            state.execute("INSERT INTO delivery_aliases VALUES (?,?)", (message.key, existing))
            return {**refresh(state, root, message.order, mapping), "new_messages": 0}
        samples = archive_samples(source, message.samples)
        destination.mkdir(parents=True, exist_ok=True)
        filename = delivery_name(state, message)
        preserve_archive(source, destination / filename)
        state.execute("INSERT INTO deliveries VALUES (?,?,?,?,?,?)",
                      (message.key, message.order, filename, message.round, json.dumps(samples, ensure_ascii=False), message.subject))
        state.execute("INSERT INTO delivery_fingerprints VALUES (?,?)", (message.key, digest))
    return {**retry_order(root, message.order, mapping), "new_messages": 1}


def retry_order(root, order_id, mapping):
    if not ORDER.fullmatch(order_id):
        raise ValueError("无效订单号")
    with closing(connect(root)) as state, state:
        state.execute("BEGIN IMMEDIATE")
        return {**refresh(state, root, order_id, mapping), "new_messages": 0}


def retry_all(root):
    with closing(connect(root)) as state:
        orders = [record["id"] for record in state.execute("SELECT id FROM orders ORDER BY date,id")]
    results, failures = [], []
    for order in orders:
        try:
            results.append(retry_order(root, order, None))
        except (OSError, ValueError, sqlite3.Error, zipfile.BadZipFile) as error:
            failures.append({"order": order, "error": str(error)})
    return {"orders": results, "errors": failures}


def batch_path(root, order_id, batch):
    with closing(connect(root)) as state:
        details = state.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        found = state.execute("SELECT 1 FROM deliveries WHERE order_id=? AND archive=?", (order_id, batch)).fetchone()
    if not details or not found:
        raise ValueError("找不到指定订单的结果批次")
    return order_folder(root, details) / "原始文件" / batch


def import_qq(root, record_path, archive, mapping, download_hosts):
    data = json.loads(record_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or any(not isinstance(data.get(key), str) or not data[key] for key in ("sender", "subject", "message_id")):
        raise ValueError("QQ 邮箱记录须包含 sender、subject 和 message_id")
    message = EmailMessage()
    message["From"] = data["sender"]
    message["Subject"] = data["subject"]
    internet_id = data.get("internet_message_id")
    if isinstance(internet_id, str) and re.fullmatch(r"<[^<>\s]+>", internet_id):
        message["Message-ID"] = internet_id
    body = data.get("body_html")
    if not isinstance(body, str) or not body:
        required = ("body_text", "download_url")
        samples = data.get("samples", [])
        if (any(not isinstance(data.get(key), str) or not data[key] for key in required)
                or not isinstance(samples, list) or not all(isinstance(item, str) for item in samples)):
            raise ValueError("QQ 邮箱记录须包含 HTML 正文，或正文文本、本次 ZIP 链接及样品名称")
        rows = "".join(f"<tr><td>{escape(item)}</td></tr>" for item in samples)
        body = f'<p>{escape(data["body_text"])}</p><table><tr><th>样品名称</th></tr>{rows}</table>'
        body += f'<a href="{escape(data["download_url"])}">本次结果.zip</a>'
    message.set_content(body, subtype="html")
    result = parse_result(message.as_bytes(), key=f"qq:{data['message_id']}")
    if result is None:
        return {"status": "ignored"}
    if archive:
        return archive_result(root, result, archive, mapping)
    with closing(connect(root)) as state:
        previous = find_delivery_by_mail(state, result.key)
    if previous:
        return retry_order(root, previous["order_id"], mapping)
    from gmail_inbox import fetch_zip
    temporary = None
    try:
        with NamedTemporaryFile(dir=root, suffix=".zip", delete=False) as file:
            temporary = Path(file.name)
            fetch_zip(result.download_url, {host.lower().rstrip(".") for host in download_hosts}, file)
        return archive_result(root, result, temporary, mapping)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="测序数据根目录")
    commands = parser.add_subparsers(dest="command", required=True)
    replay = commands.add_parser("replay", help="用历史 EML 和 ZIP 执行本地回放")
    replay.add_argument("email", type=Path)
    replay.add_argument("archive", type=Path)
    replay.add_argument("--mapping", type=Path)
    retry = commands.add_parser("retry", help="刷新已归档订单的参考映射和工作簿")
    retry.add_argument("order")
    retry.add_argument("--mapping", type=Path)
    commands.add_parser("retry-all", help="刷新本地已归档订单的参考映射")
    draft = commands.add_parser("draft", help="把工作簿里待回复的项目生成单独的本地回复草稿")
    draft.add_argument("order")
    draft.add_argument("batch", help="结果批次 ZIP 文件名")
    quality = commands.add_parser("quality", help="汇总某一归档批次 AB1 的质量元数据")
    quality.add_argument("order")
    quality.add_argument("batch", help="结果批次 ZIP 文件名")
    collect = commands.add_parser("collect", help="复制订单表已确认可信的原始测序文件")
    collect.add_argument("order")
    collect.add_argument("batch", help="结果批次 ZIP 文件名")
    compare = commands.add_parser("compare", help="根据峰图质量、目标标记及骨架比对已归档订单")
    compare.add_argument("order")
    compare.add_argument("--review", type=Path, help="可选的同一订单人工复核工作簿")
    qq = commands.add_parser("import-qq", help="接收 WorkBuddy QQ 邮箱连接器读取的正式结果")
    qq.add_argument("record", type=Path)
    qq.add_argument("--archive", type=Path)
    qq.add_argument("--mapping", type=Path)
    qq.add_argument("--download-host", action="append", default=[])
    gmail = commands.add_parser("scan-gmail", help="用已授权账户读取并归档新结果邮件")
    gmail.add_argument("--credentials", type=Path, required=True)
    gmail.add_argument("--token", type=Path, required=True)
    gmail.add_argument("--after", type=date.fromisoformat, required=True)
    gmail.add_argument("--authorize", action="store_true", help="首次授权或重新授权时启用交互登录")
    gmail.add_argument("--download-host", action="append", default=[])
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == "replay":
            result = parse_result(args.email.read_bytes())
            output = archive_result(root, result, args.archive, args.mapping) if result else {"status": "ignored"}
        elif args.command == "retry":
            output = retry_order(root, args.order.upper(), args.mapping)
        elif args.command == "retry-all":
            output = retry_all(root)
        elif args.command == "draft":
            from drafts import build_drafts
            output = build_drafts(root, args.order.upper(), args.batch)
        elif args.command == "quality":
            from trace_quality import summarize_archive
            output = summarize_archive(batch_path(root, args.order.upper(), args.batch))
        elif args.command == "collect":
            from review_files import collect_reviewed
            output = collect_reviewed(batch_path(root, args.order.upper(), args.batch), args.batch)
        elif args.command == "compare":
            from comparison import compare_order
            output = compare_order(root, args.order.upper(), args.review)
        elif args.command == "import-qq":
            output = import_qq(root, args.record, args.archive, args.mapping, args.download_host)
        else:
            from gmail_inbox import scan
            output = scan(root, args.credentials, args.token, args.after, args.authorize, args.download_host)
    except (OSError, ValueError, zipfile.BadZipFile, sqlite3.Error) as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(output, ensure_ascii=True))
    return 1 if output.get("errors") else 0


if __name__ == "__main__":
    raise SystemExit(main())
