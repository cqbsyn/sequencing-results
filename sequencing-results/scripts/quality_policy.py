"""Release v1.0 rules for Sanger quality and target coverage."""

from dataclasses import dataclass
from itertools import groupby
from pathlib import PurePath
import re


QUALITY = 20
HEAD_RUN = 10
TAIL_RUN = 40
TAIL_WINDOW = 220
TAIL_MIN_LENGTH = 2
TAIL_LOW_Q = 10
LOW_FLOOR = 12
BRIDGE_LIMIT = 3
GAP_NOTICE_AFTER = 3
GAP_MAX = 5
MATCHED_LENGTH_REFERENCE = 600
START_LIMITS = {"1": 59, "2": 200}
BASES = frozenset("ACGT")
COMPLEMENT = str.maketrans("ACGT", "TGCA")


def runs_by_quality(scores, left=0, right=None):
    cursor = left
    for good, values in groupby(scores[left:right], key=lambda score: score >= QUALITY):
        end = cursor + sum(1 for _ in values)
        yield good, cursor, end
        cursor = end


def trusted_window(scores, override=(None, None)):
    """Get zero-based boundaries and Q20 positions; manual coordinates are one-based."""
    head, tail = override
    if any(value is not None and not 1 <= value <= len(scores) for value in override):
        raise ValueError("人工复核坐标超出对应读段")
    runs = list(runs_by_quality(scores))
    left = head - 1 if head is not None else next(
        (a for good, a, b in runs if good and b - a >= HEAD_RUN), None)
    right = tail if tail is not None else next(
        (b for good, a, b in reversed(runs) if good and b - a >= TAIL_RUN), None)
    if left is None or right is None:
        return 0, 0, set()
    if left >= right:
        if head is not None and tail is not None:
            raise ValueError("人工复核起点不能超过终点")
        return 0, 0, set()
    if tail is None:
        right = next((a for good, a, b in runs_by_quality(scores, left, right)
                      if not good and right - a <= TAIL_WINDOW and b - a >= TAIL_MIN_LENGTH
                      and min(scores[a:b]) <= TAIL_LOW_Q), right)
    return left, right, {i for i in range(left, right) if scores[i] >= QUALITY}


def start_limit(label, filename):
    for value in (label, PurePath(filename).stem):
        match = re.search(r"(?:^|[^a-z0-9])(?:tin|nin)[ _-]*([12])$", value, re.IGNORECASE)
        if match:
            return START_LIMITS[match[1]]
    return None


def short_segment(scores, left, right):
    return right - left <= BRIDGE_LIMIT and min(scores[left:right]) >= LOW_FLOOR


def locate_segment(aligned, left, right, step):
    direct = [aligned.get(i) for i in range(left, right)]
    if all(pos is not None for pos in direct):
        return direct if all(b - a == step for a, b in zip(direct, direct[1:])) else None
    before = max((i for i in aligned if i < left), default=None)
    after = min((i for i in aligned if i >= right), default=None)
    if before is None or after is None or aligned[after] - aligned[before] != step * (after - before):
        return None
    inferred = [aligned[before] + step * (i - before) for i in range(left, right)]
    return inferred if all(a is None or a == b for a, b in zip(direct, inferred)) else None


@dataclass
class QualityEvidence:
    accepted: set
    gaps: dict
    unresolved: list
    dropped: set

    @property
    def needs_review(self):
        return bool(self.unresolved) or len(self.gaps) > GAP_MAX

    @property
    def needs_notice(self):
        return not self.needs_review and len(self.gaps) > GAP_NOTICE_AFTER


def assess_segments(read, scores, dips, reference, target, aligned, aligned_blocks, reverse):
    """Verify raw bases at each low-quality position before admitting or recording it."""
    evidence = QualityEvidence(set(), {}, [], set())
    size = len(reference)
    step = -1 if reverse else 1
    for left, right in dips:
        assigned = locate_segment(aligned, left, right, step)
        nearby = {aligned_blocks[i] % size for i in range(left, right) if i in aligned_blocks}
        if assigned is None:
            evidence.dropped.update(nearby)
            if nearby & target:
                evidence.unresolved.append(f"{left + 1}–{right} 无法明确定位")
            continue
        positions = [pos % size for pos in assigned]
        if not target.intersection(positions):
            continue
        observed = read[left:right].translate(COMPLEMENT) if reverse else read[left:right]
        matches = all(base == reference[pos] for base, pos in zip(observed, positions) if pos in target)
        if not matches:
            evidence.dropped.update(positions)
            evidence.unresolved.append(f"{left + 1}–{right} 与参考不一致")
            continue
        if short_segment(scores, left, right):
            evidence.accepted.update(pos for pos in positions if pos in target)
        else:
            evidence.dropped.update(positions)
            for i, pos in enumerate(positions, left + 1):
                if pos in target:
                    evidence.gaps.setdefault(pos, i)
    return evidence
