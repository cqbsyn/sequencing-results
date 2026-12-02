"""Inspect quality metadata from ABIF traces without reading base identities."""

from statistics import median
from struct import Struct
from zipfile import ZipFile


DIRECTORY = Struct(">4sIHHIIII")


def quality_scores(trace, file_size):
    header = trace.read(6 + DIRECTORY.size)
    if len(header) != 6 + DIRECTORY.size or header[:4] != b"ABIF":
        return b""
    _, _, _, _, count, _, offset, _ = DIRECTORY.unpack_from(header, 6)
    directory_size = count * DIRECTORY.size
    if offset < len(header) or offset + directory_size > file_size:
        return b""
    trace.seek(offset)
    entries = trace.read(directory_size)
    if len(entries) != directory_size:
        return b""
    for i, (name, number, _, elem_size, count, size, data_offset, _) in enumerate(DIRECTORY.iter_unpack(entries)):
        if name != b"PCON" or number != 2:
            continue
        if elem_size != 1 or size != count:
            return b""
        if size <= 4:
            start = i * DIRECTORY.size + 20
            return entries[start:start + size]
        if data_offset + size > file_size:
            return b""
        trace.seek(data_offset)
        return trace.read(size)
    return b""


def summarize_archive(path):
    counts, unavailable = [], []
    with ZipFile(path) as archive:
        for member in archive.infolist():
            if member.is_dir() or not member.filename.lower().endswith(".ab1"):
                continue
            with archive.open(member) as trace:
                scores = quality_scores(trace, member.file_size)
            if scores:
                counts.append(sum(score >= 20 for score in scores))
            else:
                unavailable.append(member.filename)
    return {
        "traces": len(counts) + len(unavailable), "readable_quality": len(counts),
        "q20_min": min(counts) if counts else None,
        "q20_median": median(counts) if counts else None,
        "q20_max": max(counts) if counts else None,
        "quality_unavailable": unavailable,
    }
