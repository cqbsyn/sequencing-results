"""Inspect existing SnapGene feature labels without reading the sequence packet."""

from collections import Counter
from functools import cache
from struct import Struct
from xml.etree import ElementTree


PACKET = Struct(">BI")


@cache
def feature_labels(path):
    labels = Counter()
    with path.open("rb") as stream:
        file_end = path.stat().st_size
        header = stream.read(PACKET.size)
        if len(header) != PACKET.size or PACKET.unpack(header) != (9, 14):
            raise ValueError("不是有效的 SnapGene 文件")
        if stream.read(14)[:8] != b"SnapGene":
            raise ValueError("不是有效的 SnapGene 文件")
        while stream.tell() < file_end:
            header = stream.read(PACKET.size)
            if len(header) != PACKET.size:
                raise ValueError("SnapGene 文件末尾不完整")
            kind, length = PACKET.unpack(header)
            if stream.tell() + length > file_end:
                raise ValueError("SnapGene 数据段不完整")
            if kind != 10:
                stream.seek(length, 1)
                continue
            root = ElementTree.fromstring(stream.read(length))
            for feature in root.iter("Feature"):
                names = {feature.get("name", "").strip()}
                for qualifier in feature.findall("Q[@name='label']/V"):
                    names.add(qualifier.get("text", "").strip())
                labels.update(names - {""})
    return labels
