"""Collect raw files marked as reliable in a reviewed order workbook."""

from collections import defaultdict
from pathlib import Path, PurePosixPath
import re
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from zipfile import ZipFile

from openpyxl import load_workbook


def collect_reviewed(archive_path, batch):
    order_directory = archive_path.parent.parent
    return copy_reviewed_names(archive_path, reviewed_names(order_directory / "结果.xlsx", batch))


def copy_reviewed_names(archive_path, requested):
    order_directory = archive_path.parent.parent
    destination = order_directory / "比对上" / archive_path.stem
    copied, missing = [], []
    with ZipFile(archive_path) as archive:
        members = defaultdict(list)
        for member in archive.infolist():
            leaf = PurePosixPath(member.filename.replace("\\", "/")).name
            if not member.is_dir() and re.fullmatch(r'[^/:*?"<>|]+\.(?:ab1|seq)', leaf, flags=re.IGNORECASE):
                members[leaf].append(member)
        for name in sorted(requested):
            matches = members.get(name, [])
            if len(matches) != 1:
                missing.append(name)
                continue
            target = destination / name
            if target.exists():
                continue
            destination.mkdir(parents=True, exist_ok=True)
            temporary = None
            try:
                with archive.open(matches[0]) as source, NamedTemporaryFile(dir=destination, delete=False) as output:
                    temporary = Path(output.name)
                    copyfileobj(source, output)
                temporary.replace(target)
                copied.append(name)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    return {"copied": copied, "unavailable": missing}


def reviewed_names(path, batch):
    book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    result = set()
    try:
        rows = iter(book["比对"].values)
        columns = next(rows, ())
        for values in rows:
            row = dict(zip(columns, values))
            source_batches = {token.strip() for token in str(row.get("结果批次") or "").split(",")}
            if row.get("可信比对") == "是" and batch in source_batches:
                result.update(part.strip() for part in re.split(r"[,，；;\n]", str(row.get("峰图文件") or "")) if part.strip())
    finally:
        book.close()
    return result
