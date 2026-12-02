from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sequencing-results" / "scripts"))

from comparison import ReadComparison, call_position, spanning_deletions, summarize_sample, trusted_window


class ComparisonTests(unittest.TestCase):
    def test_internal_low_quality_does_not_remove_other_high_quality_runs(self):
        scores = bytes([8] * 3 + [32] * 15 + [11] * 3 + [33] * 45 + [10] * 2)
        left, right, positions = trusted_window(scores)
        self.assertEqual((left, right), (3, 66))
        self.assertEqual(len(positions), 60)
        self.assertNotIn(18, positions)
        self.assertIn(21, positions)

    def test_manual_window_masks_its_internal_low_quality(self):
        scores = bytes([10, 24, 5, 30, 31, 12])
        self.assertEqual(trusted_window(scores, (2, 5)), (1, 5, {1, 3, 4}))

    def test_interior_match_resolves_edge_difference_but_not_interior_conflict(self):
        self.assertEqual(call_position([("C", True), ("A", False)], "A"), "一致")
        self.assertEqual(call_position([("C", False), ("A", False)], "A"), "待复核")

    def test_deletion_requires_both_trusted_flanks(self):
        coordinates = ([12, 22, 28, 38], [3, 13, 13, 23])
        trusted = set(range(12, 22)) | set(range(28, 38))
        self.assertEqual(spanning_deletions(coordinates, trusted), {(22, 28)})
        self.assertEqual(spanning_deletions(coordinates, trusted - {28}), set())

    def test_backbone_match_and_unusable_trace_are_distinct_from_unmatched_sample(self):
        target = set(range(4))
        for read, expected in (
            (ReadComparison("仅匹配骨架", backbone=50), "仅匹配骨架"),
            (ReadComparison("质量不足，待复核"), "质量不足，待复核"),
            (ReadComparison("疑似文件放错"), "疑似文件放错"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(summarize_sample("AAAA", target, [read])[0], expected)

    def test_outside_read_span_is_uncovered_not_a_deletion(self):
        read = ReadComparison("目标有可信比对", observations={0: ("A", False), 1: ("A", False)})
        self.assertEqual(summarize_sample("AAAA", set(range(4)), [read]), ("未测通", 2, 4, 0, 0))


if __name__ == "__main__":
    unittest.main()
