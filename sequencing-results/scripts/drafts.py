"""Export local reply previews from entries confirmed in the workbook."""

from collections import defaultdict
from contextlib import closing
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from openpyxl import load_workbook

from intake import SENDER, connect, order_folder


def confirmed_rows(sheet, batch):
    rows = iter(sheet.values)
    headers = next(rows, ())
    required = {"样品编号", "处理状态", "结果批次"}
    if not required.issubset(headers):
        raise ValueError(f"「{sheet.title}」工作表缺少必要表头")
    for values in rows:
        row = {key: str(value).strip() if value is not None else "" for key, value in zip(headers, values)}
        if row["样品编号"] and row["处理状态"] == "待回复" and row["结果批次"] == batch:
            yield row


def save_draft(path, mail_id, subject, lines):
    mail = EmailMessage(policy=SMTP)
    mail["To"] = SENDER
    mail["Subject"] = f"Re: {subject}"
    if re.fullmatch(r"<[^<>\s]+>", mail_id):
        mail["In-Reply-To"] = mail_id
        mail["References"] = mail_id
    mail.set_content("\n".join(lines))
    content = mail.as_bytes()
    if path.is_file() and path.read_bytes() == content:
        return
    path.parent.mkdir(exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def build_drafts(root, order, batch):
    with closing(connect(root)) as state:
        details = state.execute("SELECT * FROM orders WHERE id=?", (order,)).fetchone()
        delivery = state.execute("SELECT id, subject FROM deliveries WHERE order_id=? AND archive=?", (order, batch)).fetchone()
    if not details or not delivery:
        raise ValueError("找不到指定订单的结果批次")
    folder = order_folder(root, details)
    workbook = load_workbook(folder / "结果.xlsx", read_only=True, data_only=True, keep_links=False)
    groups = defaultdict(set)
    waiting = set()
    try:
        for row in confirmed_rows(workbook["加测"], batch):
            sample, primer = row["样品编号"], row.get("引物序列", "")
            if primer:
                groups[primer].add(sample)
            else:
                waiting.add(sample)
        returns = sorted({row["样品编号"] for row in confirmed_rows(workbook["返样"], batch)})
    finally:
        workbook.close()

    request_lines = {
        "加测": [f"对样品{'、'.join(sorted(samples))}，用引物{primer}，加测一个反应。"
                 for primer, samples in groups.items()],
        "返样": [f"返样，请返回样品{'、'.join(returns)}的菌液和质粒。"] if returns else [],
    }
    files = []
    for category, lines in request_lines.items():
        if lines:
            path = folder / "回复草稿" / f"{Path(batch).stem}_{category}.eml"
            save_draft(path, delivery["id"], delivery["subject"], lines)
            files.append(str(path))
    return {"order": order, "batch": batch, "drafts": files, "waiting_for_primers": sorted(waiting)}
