import email.message
import json
import os
import datetime
from pathlib import Path
import subprocess
from struct import pack
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from openpyxl import Workbook, load_workbook


SCRIPT = Path(__file__).resolve().parents[1] / "sequencing-results" / "scripts" / "intake.py"
sys.path.insert(0, str(SCRIPT.parent))
from gmail_inbox import scan_service, validate_download
ORDER = "TSS20261118-0755-02026"


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.work = self.root / "测序"
        self.order_dir = self.work / "测序文件" / f"2026-11-18_{ORDER}"
        self.result = self.order_dir / "结果.xlsx"
        self.reference_dir = self.work / "常用参考"
        self.reference_dir.mkdir(parents=True)
        features = b'<Features><Feature name="Feature-A"/></Features>'
        fixture = pack(">BI8sHHH", 9, 14, b"SnapGene", 1, 1, 1) + pack(">BI", 10, len(features)) + features
        (self.reference_dir / "reference.dna").write_bytes(fixture)

    def run_cli(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--root", str(self.work), *map(str, args)],
            capture_output=True, env={**os.environ, "PYTHONUTF8": "1"},
            encoding="utf-8",
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        return json.loads(result.stdout) if result.stdout else None

    def batch(self, number, sample, subject=None):
        path = self.root / f"batch-{number}.eml"
        msg = email.message.EmailMessage()
        msg["From"] = "擎科生物 <shenzhen-seq@tsingke.com.cn>"
        msg["Subject"] = subject or f"{ORDER}测序结果第{number}次邮件"
        msg["Message-ID"] = f"<batch-{number}@example.com>"
        msg.set_content(f"""<html><p>订单编号：{ORDER}</p><p>送样日期：2026-11-18</p>
<table><tr><th>样品名称</th><th>状态</th></tr><tr><td>{sample}</td><td>已发送</td></tr></table>
<a href="https://sctrack.sendcloud.net/full">全部结果文档.zip</a>
<a href="https://sctrack.sendcloud.net/batch">本次结果文档.zip</a></html>""", subtype="html")
        path.write_bytes(msg.as_bytes())
        archive = self.root / f"batch-{number}.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr(f"{sample}.seq", "test fixture")
        return path, archive

    def mapping(self, *rows):
        wb = Workbook()
        wb.active.title = "测序样本登记单"
        sheet = wb.create_sheet("参考映射")
        for column, name in ((1, "样品名称（必填）"), (11, "参考文件名"), (12, "参考标记名")):
            sheet.cell(9, column, name)
        for number, (sample, filename, label) in enumerate(rows, 14):
            for column, value in ((1, sample), (11, filename), (12, label)):
                sheet.cell(number, column, value)
        path = self.root / "mapping.xlsx"
        wb.save(path)
        wb.close()
        return path

    def test_replay_repeat_receipt_and_supplement(self):
        first, archive = self.batch(1, "w9-1")
        status = self.run_cli("replay", first, archive)
        self.assertEqual(status["missing_mapping"], ["w9-1"])
        self.assertEqual(status["new_messages"], 1)
        self.assertEqual(self.run_cli("replay", first, archive)["new_messages"], 0)
        second, supplement = self.batch(2, "w9-2")
        self.run_cli("replay", second, supplement)
        receipt, receipt_zip = self.batch(3, "w9-3", f"收到{ORDER}测序订单")
        self.assertEqual(self.run_cli("replay", receipt, receipt_zip)["status"], "ignored")
        self.assertEqual(len(list((self.order_dir / "原始文件").glob("*.zip"))), 2)
        wb = load_workbook(self.result, read_only=True)
        try:
            self.assertEqual(wb.sheetnames, ["比对", "加测", "返样"])
            self.assertEqual([row[0] for row in list(wb["比对"].values)[1:]], ["w9-1", "w9-2"])
        finally:
            wb.close()

    def test_missing_mapping_retry_and_manual_sheet_survive(self):
        first, archive = self.batch(1, "w9-1")
        self.run_cli("replay", first, archive)
        wb = load_workbook(self.result)
        wb["加测"].append(["w9-1", "w9", "用户备注"])
        wb.save(self.result)
        wb.close()
        mapping = self.mapping(("w9", "reference.dna", "Feature-A"))
        original = mapping.read_bytes()
        status = self.run_cli("retry", ORDER, "--mapping", mapping)
        self.assertEqual(status["missing_mapping"], [])
        self.assertEqual(status["reference_unavailable"], [])
        wb = load_workbook(self.result, read_only=True)
        try:
            self.assertEqual(wb["比对"]["C2"].value, "reference.dna")
            self.assertEqual(wb["加测"]["C2"].value, "用户备注")
        finally:
            wb.close()
        self.assertEqual(mapping.read_bytes(), original)

    def test_non_zip_response_does_not_consume_message(self):
        first, archive = self.batch(1, "w9-1")
        invalid = self.root / "invalid.zip"
        invalid.write_bytes(b"not zip")
        self.run_cli("replay", first, invalid, expected=2)
        self.assertEqual(self.run_cli("replay", first, archive)["new_messages"], 1)

    def test_same_result_in_two_mailboxes_is_archived_once(self):
        first, archive = self.batch(1, "w9-1")
        other = self.root / "qq.eml"
        other.write_bytes(first.read_bytes().replace(b"<batch-1@example.com>", b"<qq-copy@example.com>"))
        self.assertEqual(self.run_cli("replay", first, archive)["new_messages"], 1)
        self.assertEqual(self.run_cli("replay", other, archive)["new_messages"], 0)
        self.assertEqual(len(list((self.order_dir / "原始文件").glob("*.zip"))), 1)

    def test_qq_connector_import_shares_the_result_index(self):
        first, archive = self.batch(1, "w9-1")
        record = self.root / "qq.json"
        record.write_text(json.dumps({
            "sender": "shenzhen-seq@tsingke.com.cn", "subject": f"{ORDER}测序结果第1次邮件",
            "message_id": "record-1", "body_text": f"订单编号：{ORDER} 送样日期：2026-11-18",
            "download_url": "https://sctrack.sendcloud.net/batch", "samples": ["w9-1"],
        }), encoding="utf-8")
        self.assertEqual(self.run_cli("import-qq", record, "--archive", archive)["new_messages"], 1)
        self.assertEqual(self.run_cli("replay", first, archive)["new_messages"], 0)
        self.assertEqual(self.run_cli("import-qq", record, "--archive", archive)["new_messages"], 0)

    def test_conflicting_mapping_is_reported(self):
        first, archive = self.batch(1, "w9-1")
        mapping = self.mapping(("w9", "reference.dna", "A"), ("w9", "reference.dna", "B"))
        status = self.run_cli("replay", first, archive, "--mapping", mapping)
        self.assertEqual(status["mapping_conflicts"], ["w9-1"])

    def test_unknown_feature_is_not_reported_as_complete(self):
        first, archive = self.batch(1, "w9-1")
        mapping = self.mapping(("w9", "reference.dna", "Unknown"))
        status = self.run_cli("replay", first, archive, "--mapping", mapping)
        self.assertEqual(status["reference_unavailable"], ["w9-1"])

    def test_only_samples_present_in_delivery_are_included(self):
        message, archive = self.batch(1, "w9-1")
        modified = message.read_text(encoding="ascii")
        modified = modified.replace("</table>", "<tr><td>w9-10</td><td>Pending</td></tr></table>")
        message.write_text(modified, encoding="ascii")
        status = self.run_cli("replay", message, archive)
        self.assertEqual(status["sample_count"], 1)
        self.assertEqual(status["missing_mapping"], ["w9-1"])

    def test_retry_all_uses_existing_archives(self):
        first, archive = self.batch(1, "w9-1")
        self.run_cli("replay", first, archive)
        status = self.run_cli("retry-all")["orders"]
        self.assertEqual([entry["order"] for entry in status], [ORDER])

    def test_draft_replay_uses_confirmed_rows_and_separates_actions(self):
        first, archive = self.batch(1, "w9-1")
        self.run_cli("replay", first, archive)
        wb = load_workbook(self.result)
        wb["加测"].append(["w9-1", "w9", "", "已确认的引物信息", "待回复", "", "第1次结果.zip"])
        wb["加测"].append(["w9-2", "w9", "", "", "待回复", "", "第1次结果.zip"])
        wb["返样"].append(["w9-3", "质粒和菌液", "待回复", "", "第1次结果.zip"])
        wb.save(self.result)
        wb.close()
        status = self.run_cli("draft", ORDER, "第1次结果.zip")
        self.assertEqual(status["waiting_for_primers"], ["w9-2"])
        self.assertEqual(len(status["drafts"]), 2)
        for path in status["drafts"]:
            self.assertTrue(Path(path).is_file())

    def test_mock_gmail_downloads_once_on_repeated_checks(self):
        first, archive = self.batch(1, "w9-1")
        raws = [("gmail-test", first.read_bytes())]
        with patch("gmail_inbox.new_messages", return_value=raws), patch(
            "gmail_inbox.fetch_zip", side_effect=lambda url, hosts, output: output.write(archive.read_bytes())
        ) as fetch, patch("gmail_inbox.sent_workbooks", return_value=[]):
            first_result = scan_service(self.work, object(), datetime.date(2026, 11, 18), set())
            second_result = scan_service(self.work, object(), datetime.date(2026, 11, 18), set())
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(first_result["new_results"][0]["new_messages"], 1)
        self.assertEqual(second_result["new_results"], [])
        self.assertEqual(second_result["orders"][0]["missing_mapping"], ["w9-1"])

    def test_mock_gmail_binds_a_unique_sent_table(self):
        first, archive = self.batch(1, "w9-1")
        table = self.mapping(("w9", "reference.dna", "Feature-A"))
        raws = [("gmail-test", first.read_bytes())]
        with patch("gmail_inbox.new_messages", return_value=raws), patch(
            "gmail_inbox.fetch_zip", side_effect=lambda url, hosts, output: output.write(archive.read_bytes())
        ), patch("gmail_inbox.sent_workbooks", return_value=[table.read_bytes()], create=True):
            report = scan_service(self.work, object(), datetime.date(2026, 11, 18), set())
        self.assertEqual(report["new_results"][0]["missing_mapping"], [])
        self.assertEqual(len(list((self.order_dir / "送样表").glob("*.xlsx"))), 1)

    def test_download_rejects_unapproved_destination(self):
        validate_download("https://sctrack.sendcloud.net/result", set())
        with self.assertRaises(ValueError):
            validate_download("https://tsingke.com.cn.example.invalid/result", set())

    def test_collect_copies_only_reviewed_result_files(self):
        first, archive = self.batch(1, "w9-1")
        self.run_cli("replay", first, archive)
        wb = load_workbook(self.result)
        wb["比对"]["I2"] = "w9-1.seq"
        wb["比对"]["J2"] = "是"
        wb.save(self.result)
        wb.close()
        result = self.run_cli("collect", ORDER, "第1次结果.zip")
        self.assertEqual(result["copied"], ["w9-1.seq"])
        self.assertEqual((self.order_dir / "比对上" / "第1次结果" / "w9-1.seq").read_text(), "test fixture")
        self.assertEqual(self.run_cli("collect", ORDER, "第1次结果.zip")["copied"], [])


if __name__ == "__main__":
    unittest.main()
