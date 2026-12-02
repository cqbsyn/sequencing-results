from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import random
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sequencing-results" / "scripts"))
from comparison import ExistingReadAligner, summarize_sample, target_evidence
from quality_policy import assess_segments, start_limit, trusted_window


class ReleasePolicyTests(unittest.TestCase):
    def test_tail_segment_starts_inside_window(self):
        self.assertEqual(trusted_window([5] * 9 + [25] * 90 + [10, 18] + [25] * 40)[:2], (9, 99))
        self.assertEqual(trusted_window([25] * 60 + [9, 19] + [25] * 220)[:2], (0, 282))
        self.assertEqual(trusted_window([25] * 60 + [9, 19] + [25] * 218)[:2], (0, 60))

    def test_unrecognized_reference_has_no_builtin_limit(self):
        self.assertIsNone(start_limit("example", "sample.dna"))
        self.assertIsNone(start_limit("", "other.dna"))

    def test_short_segment_is_only_admitted_with_matching_bases(self):
        read = "AAA"
        positions = {0: 0, 1: 1, 2: 2}
        good = assess_segments(read, [12]*3, [(0, 3)], read, {0, 1, 2}, positions, positions, False)
        self.assertEqual(good.accepted, {0, 1, 2})
        bad = assess_segments("ATA", [12]*3, [(0, 3)], read, {0, 1, 2}, positions, positions, False)
        self.assertTrue(bad.needs_review)
        self.assertEqual(bad.accepted, set())

    def test_gap_thresholds_are_cumulative_with_reverse_coordinates(self):
        for total in (3, 4, 5, 6):
            with self.subTest(total=total):
                quality = assess_segments("TTTTTTTT", [11]*total + [25]*(8-total), [(0, total)], "AAAAAAAA",
                                          set(range(8)), {i: 7-i for i in range(8)}, {}, True)
                self.assertEqual(len(quality.gaps), total)
                self.assertEqual(quality.needs_notice, total in {4, 5})
                self.assertEqual(quality.needs_review, total == 6)
                self.assertEqual(quality.accepted, set())

    def test_unmapped_target_regardless_of_gap_count_is_reviewed(self):
        quality = assess_segments("AAAA", [11]*4, [(1, 3)], "AAAA", {1, 2}, {0: 0, 3: 1},
                                  {1: 1, 2: 2}, False)
        self.assertTrue(quality.needs_review)

    def test_align_path_start_limit_and_gene_evidence(self):
        randomizer = random.Random(247)
        bases = "".join(randomizer.choices("ACGT", k=550))
        reader = ExistingReadAligner()
        reader.read = lambda *_: SimpleNamespace(seq=bases)
        scores = [1]*59 + [35]*(len(bases)-59)
        with patch("comparison.quality_scores", return_value=scores):
            flagged = reader.compare(b"", bases, set(range(60, 450)), set(), False, limit=59)
            accepted = reader.compare(b"", bases, set(range(60, 450)), set(), False, limit=200)
        self.assertEqual(summarize_sample(bases, set(range(60, 450)), [flagged])[0], "试跑起点超限，待复核")
        self.assertTrue(target_evidence(bases, 60, [("example.ab1", accepted)])[0])
        self.assertFalse(target_evidence(bases, 0, [("example.ab1", accepted)])[0])


if __name__ == "__main__":
    unittest.main()
