from pathlib import Path
from struct import Struct
import sys
import tempfile
import unittest
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sequencing-results" / "scripts"))
from trace_quality import summarize_archive


class QualityTests(unittest.TestCase):
    def test_archive_summary_includes_unreadable_traces(self):
        entry = Struct(">4sIHHIIII")
        scores = bytes([14, 19, 20, 21, 25, 40])
        header = b"ABIF\x00\x65" + entry.pack(b"tdir", 1, 1023, 28, 1, 28, 34, 0)
        record = entry.pack(b"PCON", 2, 2, 1, 6, 6, 62, 0)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "trace.zip")
            with ZipFile(path, "w") as archive:
                archive.writestr("sample.ab1", header + record + scores)
                archive.writestr("no-quality.ab1", b"bad trace")
            report = summarize_archive(path)
        self.assertEqual(report["traces"], 2)
        self.assertEqual(report["readable_quality"], 1)
        self.assertEqual(report["q20_median"], 4)
        self.assertEqual(report["quality_unavailable"], ["no-quality.ab1"])
