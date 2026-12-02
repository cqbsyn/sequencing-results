"""Review existing AB1 reads against their annotated references."""

from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass, field
from functools import cache
from io import BytesIO
from itertools import groupby
import json
from pathlib import Path, PurePosixPath
import re
from zipfile import ZipFile

from openpyxl import load_workbook

from trace_quality import quality_scores
from workbook import load_mapping, resolve_reference, write_comparison


from quality_policy import (
    BASES, MATCHED_LENGTH_REFERENCE, QUALITY, assess_segments, runs_by_quality,
    short_segment, start_limit, trusted_window,
)

MIN_MATCHES = 30
MIN_IDENTITY = 0.90
EDGE = 50


def call_position(observations, expected):
    interior = {base for base, edge in observations if not edge}
    if len(interior) > 1:
        return "待复核"
    if interior:
        return "一致" if expected in interior else "内部差异"
    edges = {base for base, _ in observations}
    return "一致" if edges == {expected} else "边缘差异" if edges else "未覆盖"


def spanning_deletions(coordinates, trusted_matches):
    reference, query = coordinates
    return {(left, right) for left, right, before, after in zip(reference, reference[1:], query, query[1:])
            if before == after and right - left > 1 and left - 1 in trusted_matches and right in trusted_matches}


def consecutive_ranges(positions):
    for _, group in groupby(enumerate(sorted(positions)), key=lambda entry: entry[1] - entry[0]):
        items = [pos for _, pos in group]
        yield items[0], items[-1] + 1


def review_bounds(path):
    if not path:
        return {}
    book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    try:
        if "人工复核" not in book.sheetnames:
            raise ValueError("复核表缺少「人工复核」工作表")
        output = {}
        for row in book["人工复核"].iter_rows(min_row=7, max_col=9, values_only=True):
            if row[7] in {"同意", "区间需调整"} and row[0]:
                def number(value):
                    match = re.fullmatch(r"(?:可以用\s*)?([1-9][0-9]*)", str(value).strip())
                    return int(match[1]) if match else None
                output[str(row[0]).strip()] = (number(row[5]), number(row[6]))
        return output
    finally:
        book.close()


@cache
def reference_details(path, label, region):
    from Bio import SeqIO

    record = SeqIO.read(path, "snapgene")
    marked = set()
    gene_start = None
    if label:
        features = [item for item in record.features if item.type != "primer_bind" and
                    label in item.qualifiers.get("label", []) + item.qualifiers.get("name", [])]
        if len(features) != 1:
            raise ValueError("无法唯一确定参考标记")
        marked = set(features[0].location)
        gene_start = next(iter(features[0].location), None)
    if region:
        match = re.fullmatch(r"\s*([1-9][0-9]*)\s*[-–—]\s*([1-9][0-9]*)\s*", region)
        if not match or not 1 <= int(match[1]) <= int(match[2]) <= len(record):
            raise ValueError("测序区域需用原参考的起止坐标表示")
        target = set(range(int(match[1]) - 1, int(match[2])))
    else:
        target = marked
    if not target:
        raise ValueError("参考区段为空")
    backbone = set(range(len(record))) - (target | marked)
    return (str(record.seq).upper(), target, backbone, record.annotations.get("topology") == "circular",
            gene_start if gene_start is not None else min(target))


def reference_sequence(path, label, region):
    return reference_details(path, label, region)[:4]


@dataclass
class ReadComparison:
    state: str
    window: str = ""
    observations: dict = field(default_factory=dict)
    backbone: int = 0
    deletions: set = field(default_factory=set)
    quality: object = None


class ExistingReadAligner:
    def __init__(self):
        try:
            from Bio import Align, SeqIO
            from Bio.Seq import reverse_complement
        except ImportError as error:
            raise ValueError("比对需要 Biopython，请安装 requirements.txt") from error
        self.read = SeqIO.read
        self.reverse = reverse_complement
        self.aligner = Align.PairwiseAligner(mode="local", match_score=2, mismatch_score=-3,
                                             open_gap_score=-7, extend_gap_score=-1, wildcard="N")

    def compare(self, payload, reference, target, backbone, circular, override=(None, None), limit=None):
        scores = quality_scores(BytesIO(payload), len(payload))
        if not scores:
            return ReadComparison("质量不足，待复核")
        left, right, mask = trusted_window(scores, override)
        window = f"{left+1}–{right} ({len(mask)} 个 Q20 位点)" if mask else ""
        if right and limit is not None and left + 1 > limit:
            return ReadComparison("试跑起点超限，待复核", f"{window}，起点上限 {limit}")
        if len(mask) < MIN_MATCHES:
            return ReadComparison("质量不足，待复核", window)
        read = str(self.read(BytesIO(payload), "abi").seq).upper()
        if len(read) != len(scores):
            return ReadComparison("质量数据与读段长度不一致", window)
        dips = [(a, b) for good, a, b in runs_by_quality(scores, left, right) if not good]
        candidate = mask | {i for a, b in dips if short_segment(scores, a, b) for i in range(a, b)}
        query = "".join(read[i] if i in candidate and read[i] in BASES else "N" for i in range(left, right))
        if sum(base in BASES for base in query) < MIN_MATCHES:
            return ReadComparison("质量不足，待复核", window)
        extended = reference + reference[:len(query) - 1] if circular else reference
        other = str(self.reverse(query))
        strengths = [self.aligner.score(extended, candidate) for candidate in (query, other)]
        if strengths[0] == strengths[1]:
            if strengths[0] >= 2 * MIN_MATCHES:
                return ReadComparison("比对位置待复核", window)
            return self._alternative_check(reference, target, backbone, (query, other), window)
        flipped = strengths[1] > strengths[0]
        chosen = other if flipped else query
        possibilities = iter(self.aligner.align(extended, chosen))
        best = next(possibilities, None)
        if best is None:
            return self._alternative_check(reference, target, backbone, (query, other), window)
        pairs = self._positions(best, chosen)
        matches = {pos for pos, i in pairs.items() if extended[pos] == chosen[i]}
        if len(matches) < MIN_MATCHES or len(matches) / len(pairs) < MIN_IDENTITY:
            return self._alternative_check(reference, target, backbone, (query, other), window)
        alternative = next(possibilities, None)
        if alternative is not None:
            placement = {(p % len(reference), i) for p, i in pairs.items()}
            alternate = {(p % len(reference), i) for p, i in self._positions(alternative, chosen).items()}
            if placement != alternate:
                return ReadComparison("比对位置待复核", window)
        def read_position(i):
            return right - 1 - i if flipped else left + i

        aligned = {read_position(i): p for p, i in pairs.items()}
        blocks = {read_position(i): p for (a, b), (c, d) in zip(*best.aligned)
                  for p, i in zip(range(a, b), range(c, d))}
        quality = assess_segments(read, scores, dips, reference, target, aligned, blocks, flipped)
        observations = {p % len(reference): (chosen[i], min(i, len(chosen) - 1 - i) <= EDGE)
                        for p, i in pairs.items()
                        if p % len(reference) in target and p % len(reference) not in quality.dropped
                        and (read_position(i) in mask or p % len(reference) in quality.accepted)}
        trusted_matches = {p for p in matches if read_position(pairs[p]) in mask
                           or p % len(reference) in quality.accepted}
        backbone_matches = len({p % len(reference) for p in trusted_matches if p % len(reference) in backbone})
        possible = spanning_deletions(best.coordinates, trusted_matches)
        deletions = {frozenset(p % len(reference) for p in range(a, b)) for a, b in possible}
        deletions = {event for event in deletions if event <= target}
        state = "目标有可信比对" if observations else "仅匹配骨架" if backbone_matches else "比对位置待复核"
        return ReadComparison(state, window, observations, backbone_matches, deletions, quality)

    def _segment_matches(self, reference, positions, reads):
        best_count = 0
        for left, right in consecutive_ranges(positions):
            if right - left < MIN_MATCHES:
                continue
            part = reference[left:right]
            for read in reads:
                best = next(iter(self.aligner.align(part, read)), None)
                if best is None:
                    continue
                pairs = self._positions(best, read)
                count = sum(part[p] == read[i] for p, i in pairs.items())
                if count >= MIN_MATCHES and count / len(pairs) >= MIN_IDENTITY:
                    best_count = max(best_count, count)
        return best_count

    def _alternative_check(self, reference, target, backbone, reads, window):
        if self._segment_matches(reference, target, reads):
            return ReadComparison("比对位置待复核", window)
        matches = self._segment_matches(reference, backbone, reads)
        if matches:
            return ReadComparison("仅匹配骨架", window, backbone=matches)
        return ReadComparison("疑似文件放错", window)

    @staticmethod
    def _positions(alignment, query):
        return {p: i for (a, b), (c, d) in zip(*alignment.aligned)
                for p, i in zip(range(a, b), range(c, d)) if query[i] in BASES}


def summarize_sample(reference, target, reads):
    positions = defaultdict(list)
    for read in reads:
        for pos, evidence in read.observations.items():
            positions[pos].append(evidence)
    states = Counter(call_position(seen, reference[pos]) for pos, seen in positions.items())
    deletions = set().union(*(item.deletions for item in reads))
    unresolved = [event for event in deletions if not any(p in positions for p in event)]
    conflicts = [event for event in deletions if any(p in positions for p in event)]
    if any(read.state == "试跑起点超限，待复核" for read in reads):
        result = "试跑起点超限，待复核"
    elif any(read.quality and read.quality.needs_review for read in reads):
        result = "低质量区待复核"
    elif states["待复核"] or conflicts:
        result = "待复核"
    elif unresolved:
        result = "疑似片段缺失"
    elif states["内部差异"]:
        result = "内部有差异"
    elif states["边缘差异"]:
        result = "边缘差异待复核"
    elif positions:
        result = "全长一致" if len(positions) == len(target) else "未测通"
    elif any(item.backbone for item in reads):
        result = "仅匹配骨架"
    elif any(item.state == "比对位置待复核" for item in reads):
        result = "待复核"
    elif any(item.state == "疑似文件放错" for item in reads):
        result = "疑似文件放错"
    else:
        result = "质量不足，待复核" if reads else "无峰图"
    return result, len(positions), len(target), sum(states[k] for k in ("内部差异", "边缘差异", "待复核")), len(deletions)


def target_evidence(reference, gene_start, reads):
    positions = defaultdict(list)
    notices = []
    details = []
    abnormal = False
    for leaf, read in reads:
        for pos, evidence in read.observations.items():
            positions[pos].append(evidence)
        if read.quality is None:
            abnormal = abnormal or "待复核" in read.state
            continue
        q = read.quality
        abnormal = abnormal or bool(q.accepted or q.gaps or q.unresolved)
        if q.gaps:
            loci = "、".join(str(i) for i in sorted(q.gaps.values()))
            note = f"{leaf}：{len(q.gaps)} 个低质未覆盖位点（原始读段 {loci}）"
            details.append(note)
            if q.needs_notice:
                notices.append(note)
        if q.unresolved:
            details.append(f"{leaf}：" + "；".join(q.unresolved))
    matched = {pos for pos, calls in positions.items() if call_position(calls, reference[pos]) == "一致"}
    return gene_start in matched, len(matched), notices, details, abnormal


def trace_locations(folder, deliveries):
    grouped = defaultdict(list)
    for delivery in deliveries:
        path = folder / "原始文件" / delivery["archive"]
        samples = set(json.loads(delivery["samples"]))
        with ZipFile(path) as archive:
            for member in archive.infolist():
                leaf = PurePosixPath(member.filename.replace("\\", "/")).name
                if member.is_dir() or not leaf.lower().endswith(".ab1"):
                    continue
                stem = PurePosixPath(leaf).stem
                candidates = [name for name in samples if stem == name or stem.startswith(name + "_")]
                if candidates:
                    grouped[max(candidates, key=len)].append((path, member, leaf))
    return grouped


def compare_order(root, order_id, review_file=None):
    from intake import connect, order_folder
    from review_files import copy_reviewed_names

    with closing(connect(root)) as state, state:
        state.execute("BEGIN IMMEDIATE")
        order = state.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if not order:
            raise ValueError("找不到指定订单")
        folder = order_folder(root, order)
        deliveries = state.execute("SELECT * FROM deliveries WHERE order_id=? ORDER BY rowid", (order_id,)).fetchall()
        grouped = trace_locations(folder, deliveries)
        mapping = load_mapping(order["mapping"]) if order["mapping"] and Path(order["mapping"]).is_file() else {}
        approved = review_bounds(review_file)
        engine = ExistingReadAligner()
        reports, copied, invalid = {}, defaultdict(set), []
        samples = sorted({sample for delivery in deliveries for sample in json.loads(delivery["samples"])})
        for sample in samples:
            reference, status = resolve_reference(mapping, sample, folder, root / "常用参考")
            if status != "参考映射齐全":
                reports[sample] = {"自动比对状态": status}
                continue
            try:
                filename = folder / "参考文件" / reference.filename
                if not filename.is_file():
                    filename = root / "常用参考" / reference.filename
                bases, target, backbone, circular, gene_start = reference_details(filename, reference.label, reference.region)
                limit = start_limit(reference.label, reference.filename)
            except (OSError, ValueError) as error:
                reports[sample] = {"自动比对状态": "参考区段待复核", "比对说明": str(error)}
                continue
            records = grouped[sample]
            overrides = approved.get(sample, (None, None)) if len(records) == 1 else (None, None)
            reads, windows = [], []
            for path, member, leaf in records:
                try:
                    with ZipFile(path) as archive:
                        check = engine.compare(archive.read(member), bases, target, backbone, circular, overrides, limit)
                except (OSError, ValueError, IndexError):
                    invalid.append(leaf)
                    check = ReadComparison("质量不足，待复核")
                reads.append((leaf, check))
                if check.window:
                    windows.append(f"{leaf}: {check.window}")
                if check.observations:
                    copied[path].add(leaf)
            read_checks = [check for _, check in reads]
            call, covered, length, differences, deletions = summarize_sample(bases, target, read_checks)
            gene_ok, matched, notices, gaps, abnormal = target_evidence(bases, gene_start, reads)
            validation = "未通过起点条件" if not gene_ok else ""
            if not validation and call == "未测通":
                validation = "次优" if abnormal else "优先"
            reports[sample] = {"自动比对状态": call, "已覆盖位点": covered, "目标长度": length,
                               "差异位点数": differences, "疑似缺失数": deletions,
                               "骨架有可信匹配": "是" if any(x.backbone for x in read_checks) else "否",
                               "基因起点匹配": "是" if gene_ok else "否",
                               "一致匹配位点": matched,
                               "匹配达到参考长度": "是" if matched >= MATCHED_LENGTH_REFERENCE else "否",
                               "质量提示": "\n".join(notices), "加测质量分级": validation,
                               "比对说明": "\n".join(windows + gaps)}
        report_path = folder / "结果.xlsx"
        write_comparison(report_path, reports)
        copied_count = sum(len(copy_reviewed_names(path, names)["copied"]) for path, names in copied.items())
    return {"order": order_id, "report": str(report_path), "samples": len(reports), "copied": copied_count,
            "statuses": dict(Counter(row["自动比对状态"] for row in reports.values())), "invalid_traces": invalid,
            "ambiguous_manual_bounds": sorted(name for name in approved if len(grouped[name]) != 1)}
