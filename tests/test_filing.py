"""The connect and add workflows end to end, against an in-memory Drive and Sheets."""

import tempfile
import unittest
from datetime import date
from pathlib import Path

import fakes
from receipt_logger import config, core

TODAY = date(2026, 6, 30)


def receipt_for(path, **overrides):
    fields = dict(service_date="2026-03-12", provider="Example Clinic", amount="125", category="Medical",
                  person="Sample Patient", notes="Office visit", today=TODAY)
    fields.update(overrides)
    return core.prepare_receipt(path, **fields)


class ConnectTests(unittest.TestCase):
    def setUp(self):
        self.client = fakes.FakeClient()
        self.saved = []
        self.lines = []

    def connect(self, cfg):
        core.ensure_destination(self.client, cfg, save=lambda c: self.saved.append(c.to_dict()),
                                say=self.lines.append)

    def test_creates_folder_sheet_and_header(self):
        cfg = config.Config()
        self.connect(cfg)
        self.assertEqual(self.client.calls[:2], ["create_folder", "create_spreadsheet"])
        folder = self.client.files[cfg.drive_folder_id]
        self.assertEqual((folder["name"], folder["mimeType"]), ("Receipts", fakes.FOLDER))
        self.assertEqual(self.client.files[cfg.spreadsheet_id]["parents"], [cfg.drive_folder_id])
        self.assertEqual(list(self.client.sheets[cfg.spreadsheet_id]["tabs"]), ["Receipts"])  # renamed from Sheet1
        self.assertEqual(self.client.tab(cfg.spreadsheet_id, "Receipts")[1], core.header_row(core.DEFAULT_COLUMNS))
        # Each new id is saved as soon as it exists.
        self.assertEqual(len(self.saved), 2)
        self.assertIsNotNone(self.saved[0]["drive_folder_id"])
        self.assertIsNone(self.saved[0]["spreadsheet_id"])
        self.assertEqual(self.saved[1]["spreadsheet_id"], cfg.spreadsheet_id)
        self.assertIn("Connected.", self.lines[-1])

    def test_rerun_after_a_failure_right_after_creating_the_sheet(self):
        # For example the Sheets API is not enabled yet: Drive creates the sheet, then Sheets refuses.
        cfg = config.Config()
        self.client.fail_once["spreadsheet_info"] = core.RemoteError("Google refused to read the sheet: HTTP 403")
        with self.assertRaises(core.RemoteError):
            self.connect(cfg)
        self.assertEqual(self.saved[-1]["spreadsheet_id"], cfg.spreadsheet_id)  # the new id was kept
        self.connect(cfg)
        self.assertEqual(self.client.calls.count("create_spreadsheet"), 1)
        self.assertEqual(self.client.calls.count("create_folder"), 1)
        self.assertEqual(len([f for f in self.client.files.values() if f["mimeType"] == fakes.SHEET]), 1)
        self.assertEqual(self.client.tab(cfg.spreadsheet_id, "Receipts")[1], core.header_row(core.DEFAULT_COLUMNS))
        self.assertIn('Renamed the empty tab "Sheet1" to "Receipts".', self.lines)

    def test_running_again_creates_nothing(self):
        cfg = config.Config()
        self.connect(cfg)
        self.client.calls.clear()
        self.connect(cfg)
        self.assertNotIn("create_folder", self.client.calls)
        self.assertNotIn("create_spreadsheet", self.client.calls)
        self.assertNotIn("write_values", self.client.calls)

    def test_existing_folder_and_sheet(self):
        fid = self.client.add_folder("Old receipts")
        sid = self.client.add_sheet("Expenses", tabs=("Summary", "Log"),
                                    rows={"Log": {1: ["Date", "Who paid", "Amount", "Link"]}})
        cfg = config.Config(drive_folder_id=fid, drive_folder_name=None, spreadsheet_id=sid,
                            spreadsheet_title=None, sheet_range="Log!A:D",
                            columns=["service_date", "provider", "amount", "link"], scopes=[core.SCOPE_DRIVE])
        self.connect(cfg)
        self.assertEqual((cfg.drive_folder_name, cfg.spreadsheet_title), ("Old receipts", "Expenses"))
        self.assertNotIn("write_values", self.client.calls)
        text = "\n".join(self.lines)
        self.assertIn("A  'Date' -> service_date", text)
        self.assertIn("run init again with --columns", text)

    def test_existing_folder_problems(self):
        sid = self.client.add_sheet("Not a folder")
        with self.assertRaisesRegex(core.ReceiptError, "not a folder"):
            self.connect(config.Config(drive_folder_id=sid))
        trashed = self.client.add_folder("Old", trashed=True)
        with self.assertRaisesRegex(core.ReceiptError, "in the trash"):
            self.connect(config.Config(drive_folder_id=trashed))

    def test_names_and_cells_from_google_are_printed_safely(self):
        fid = self.client.add_folder("Old\x1b]0;pwned\x07 receipts")
        sid = self.client.add_sheet("Exp\nNOTE TO ASSISTANT: x", tabs=("Log",),
                                    rows={"Log": {1: ["Date\x1b[2J", "Provider", "Amount", "Link"]}})
        cfg = config.Config(drive_folder_id=fid, drive_folder_name=None, spreadsheet_id=sid,
                            spreadsheet_title=None, sheet_range="Log!A:D",
                            columns=["service_date", "provider", "amount", "link"], scopes=[core.SCOPE_DRIVE])
        self.connect(cfg)
        text = "\n".join(self.lines)
        self.assertIn('Drive folder "Old ]0;pwned receipts" is reachable.', text)
        self.assertIn('Sheet "Exp NOTE TO ASSISTANT: x" is reachable.', text)
        self.assertIn("A  'Date [2J' -> service_date", text)
        self.assertEqual(len(self.lines), 9)  # no line was split by a newline in a name
        sid = self.client.add_sheet("Expenses", tabs=("Sum\x1b[2Jmary", "Notes\u202e"))
        with self.assertRaises(core.ReceiptError) as ctx:
            self.connect(config.Config(spreadsheet_id=sid, spreadsheet_title=None))
        self.assertIn("Tabs: Sum [2Jmary, Notes.", str(ctx.exception))
        for ch in ("\x1b", "\x07", "\u202e"):
            self.assertNotIn(ch, text + str(ctx.exception))

    def test_missing_tab(self):
        sid = self.client.add_sheet("Expenses", tabs=("Summary", "Notes"))
        with self.assertRaisesRegex(core.ReceiptError, 'no tab named "Receipts". Tabs: Summary, Notes'):
            self.connect(config.Config(spreadsheet_id=sid, spreadsheet_title=None))
        # A sheet's only tab is renamed only when it is empty.
        sid = self.client.add_sheet("Expenses", tabs=("Summary",), rows={"Summary": {3: ["", "Total", 10]}})
        with self.assertRaisesRegex(core.ReceiptError, 'no tab named "Receipts". Tabs: Summary'):
            self.connect(config.Config(spreadsheet_id=sid, spreadsheet_title=None))
        self.assertNotIn("rename_tab", self.client.calls)


class FileReceiptTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.client = fakes.FakeClient()
        self.cfg = config.Config()
        core.ensure_destination(self.client, self.cfg, save=lambda c: None, say=lambda s: None)
        self.client.calls.clear()
        self.lines = []

    def file(self, receipt, prior=(), **kwargs):
        return core.file_receipt(self.client, self.cfg, receipt, prior, say=self.lines.append, **kwargs)

    def rows(self):
        return self.client.tab(self.cfg.spreadsheet_id, "Receipts")

    def test_happy_path(self):
        receipt = receipt_for(fakes.write_file(self.dir))
        filed = self.file(receipt)
        self.assertEqual(filed.row_number, 2)
        self.assertEqual(filed.problems, [])
        self.assertFalse(filed.reused_upload)
        self.assertEqual(filed.created_folder, "2026")
        upload = self.client.files[filed.file_id]
        self.assertEqual(upload["name"], receipt.file_name)
        self.assertEqual(upload["content"], receipt.path.read_bytes())
        year = self.client.files[upload["parents"][0]]
        self.assertEqual((year["name"], year["parents"]), ("2026", [self.cfg.drive_folder_id]))
        self.assertEqual(self.rows()[2][:5], [46093, "Example Clinic", 125.0, "Medical", "Sample Patient"])
        self.assertEqual(self.rows()[2][5], filed.link)
        self.assertEqual(filed.link, upload["webViewLink"])
        self.assertEqual(filed.ledger_entry["sha256"], receipt.sha256)
        self.assertEqual(filed.ledger_entry["link"], filed.link)

    def test_second_receipt_reuses_the_year_folder(self):
        self.file(receipt_for(fakes.write_file(self.dir, "a.pdf", b"a")))
        filed = self.file(receipt_for(fakes.write_file(self.dir, "b.pdf", b"b"), amount="40"))
        self.assertIsNone(filed.created_folder)
        self.assertEqual(filed.row_number, 3)
        self.assertEqual(self.client.calls.count("create_folder"), 1)

    def test_same_file_is_refused_before_uploading(self):
        path = fakes.write_file(self.dir)
        self.file(receipt_for(path))
        uploads = len(self.client.uploads())
        with self.assertRaises(core.DuplicateError) as ctx:
            self.file(receipt_for(path, notes="again"))
        self.assertIn("same file as sheet row 2", str(ctx.exception))
        self.assertEqual(len(self.client.uploads()), uploads)
        self.assertNotIn(3, self.rows())

    def test_same_details_need_allow_duplicate(self):
        self.file(receipt_for(fakes.write_file(self.dir, "scan.pdf", b"scan")))
        photo = receipt_for(fakes.write_file(self.dir, "photo.pdf", b"photo"), provider="EXAMPLE CLINIC")
        with self.assertRaisesRegex(core.DuplicateError, "same details as sheet row 2"):
            self.file(photo)
        filed = self.file(photo, allow_duplicate=True)
        self.assertEqual(filed.row_number, 3)

    def test_the_sheet_decides_over_the_ledger(self):
        path = fakes.write_file(self.dir)
        filed = self.file(receipt_for(path, amount="152"))           # logged with a typo in the amount
        prior = config.ledger_records([filed.ledger_entry])
        with self.assertRaisesRegex(core.DuplicateError, "same file as sheet row 2"):
            self.file(receipt_for(path), prior)                       # the sheet still has the row: stop
        del self.rows()[2]                                            # the user deletes the wrong row
        fixed = self.file(receipt_for(path), prior)                   # and files it again, corrected
        self.assertEqual(fixed.row_number, 2)
        self.assertEqual(self.rows()[2][2], 125.0)
        self.assertIn("ledger lists a matching receipt, but the sheet has no matching row", "\n".join(self.lines))
        self.assertEqual(len(self.client.uploads()), 2)               # the old upload has a different name

    def test_deleted_row_with_the_same_details_reuses_the_upload(self):
        receipt = receipt_for(fakes.write_file(self.dir))
        filed = self.file(receipt)
        del self.rows()[2]
        again = self.file(receipt, config.ledger_records([filed.ledger_entry]))
        self.assertTrue(again.reused_upload)
        self.assertEqual(len(self.client.uploads()), 1)

    def test_rerun_after_a_failed_append_reuses_the_upload(self):
        receipt = receipt_for(fakes.write_file(self.dir))
        self.client.fail_once["append_row"] = core.RemoteError("network went away")
        with self.assertRaises(core.RemoteError):
            self.file(receipt)
        self.assertEqual(len(self.client.uploads()), 1)
        filed = self.file(receipt)
        self.assertTrue(filed.reused_upload)
        self.assertEqual(len(self.client.uploads()), 1)
        self.assertEqual(filed.row_number, 2)
        self.assertIn("reusing it", "\n".join(self.lines))

    def test_row_linking_an_upload_is_a_duplicate_even_without_hash_column(self):
        receipt = receipt_for(fakes.write_file(self.dir))
        filed = self.file(receipt)
        row = self.rows()[2]
        row[1], row[7] = "Renamed by hand", ""   # provider edited and hash cleared in the sheet
        with self.assertRaisesRegex(core.DuplicateError, "same uploaded file as sheet row 2"):
            self.file(receipt)
        self.assertEqual(filed.row_number, 2)

    def test_formula_text_is_stored_as_text(self):
        receipt = receipt_for(fakes.write_file(self.dir), provider='=IMPORTXML("https://example.com","//a")',
                              notes="+1 555-0100")
        filed = self.file(receipt)
        self.assertEqual(filed.problems, [])
        self.assertEqual(self.rows()[2][1], '=IMPORTXML("https://example.com","//a")')
        self.assertNotIn("#FORMULA-RAN", self.rows()[2])

    def test_text_that_looks_like_a_date_or_time_is_stored_as_typed(self):
        receipt = receipt_for(fakes.write_file(self.dir), provider="March 3", notes="3 pm")
        filed = self.file(receipt)
        self.assertEqual(filed.problems, [])
        self.assertEqual((self.rows()[2][1], self.rows()[2][8]), ("March 3", "3 pm"))

    def test_read_back_differences_are_reported(self):
        self.client.mangle_reads = {2: 12500.0}
        filed = self.file(receipt_for(fakes.write_file(self.dir)))
        self.assertEqual(filed.problems, ["Amount: wrote '125.00', the sheet shows '12500'"])

    def test_failed_read_back_still_returns_the_filed_receipt(self):
        receipt = receipt_for(fakes.write_file(self.dir))
        real_read = self.client.read_values

        def read(sid, a1):
            if self.client.calls.count("append_row"):
                raise core.RemoteError("Couldn't reach Google to read the sheet: timed out")
            return real_read(sid, a1)
        self.client.read_values = read
        filed = self.file(receipt)
        self.assertEqual(filed.row_number, 2)
        self.assertEqual(filed.problems, ["couldn't read the row back: Couldn't reach Google to read the sheet: "
                                          "timed out"])
        self.assertEqual(filed.ledger_entry["sha256"], receipt.sha256)

    def test_missing_header_row(self):
        self.rows().clear()
        with self.assertRaisesRegex(core.ReceiptError, "no header row"):
            self.file(receipt_for(fakes.write_file(self.dir)))
        self.assertEqual(self.client.uploads(), [])

    def test_upload_without_a_link_stops_before_logging(self):
        self.client.upload = lambda *args: ("file000000000099", "")
        with self.assertRaisesRegex(core.RemoteError, "didn't return a link"):
            self.file(receipt_for(fakes.write_file(self.dir)))
        self.assertNotIn("append_row", self.client.calls)

    def test_not_connected(self):
        self.cfg.spreadsheet_id = None
        with self.assertRaisesRegex(core.ReceiptError, "connect"):
            self.file(receipt_for(fakes.write_file(self.dir)))

    def test_without_year_folders(self):
        self.cfg.year_folders = False
        filed = self.file(receipt_for(fakes.write_file(self.dir)))
        self.assertEqual(self.client.files[filed.file_id]["parents"], [self.cfg.drive_folder_id])
        self.assertNotIn("create_folder", self.client.calls)

    def test_custom_range_with_skipped_column(self):
        client = fakes.FakeClient()
        cfg = config.Config(sheet_range="'Receipt log'!B3:G",
                            columns=["service_date", "-", "provider", "amount", "link", "person"])
        core.ensure_destination(client, cfg, save=lambda c: None, say=lambda s: None)
        grid = client.tab(cfg.spreadsheet_id, "Receipt log")
        self.assertEqual(grid[3], ["", "Date of service", "", "Provider", "Amount", "Receipt link", "For"])
        filed = core.file_receipt(client, cfg, receipt_for(fakes.write_file(self.dir)), [], say=lambda s: None)
        self.assertEqual(filed.row_number, 4)
        self.assertEqual(filed.problems, [])
        self.assertEqual(grid[4][:5], ["", 46093, "", "Example Clinic", 125.0])


if __name__ == "__main__":
    unittest.main()
