"""Sheet layout: ranges, columns, row encoding, reading rows back, ids and scopes."""

import unittest

from receipt_logger import core


class RangeTests(unittest.TestCase):
    def test_parse_variants(self):
        r = core.parse_sheet_range("Receipts!A:I")
        self.assertEqual((r.tab, r.first_col, r.last_col, r.start_row, r.width), ("Receipts", "A", "I", 1, 9))
        r = core.parse_sheet_range("'Receipt log'!b2:j")
        self.assertEqual((r.tab, r.first_col, r.last_col, r.start_row), ("Receipt log", "B", "J", 2))
        r = core.parse_sheet_range("'It''s mine'!A1:C500")
        self.assertEqual((r.tab, r.last_col, r.start_row), ("It's mine", "C", 1))

    def test_a1_forms(self):
        r = core.parse_sheet_range("'Receipt log'!B2:J")
        self.assertEqual(r.a1(), "'Receipt log'!B2:J")
        self.assertEqual(r.header_cell(), "'Receipt log'!B2")
        self.assertEqual(r.header_range(), "'Receipt log'!B2:J2")
        self.assertEqual(r.row_range(7), "'Receipt log'!B7:J7")
        self.assertEqual(r.column_letter(0), "B")
        self.assertEqual(r.column_letter(25), "AA")
        self.assertEqual(str(r), "'Receipt log'!B2:J")
        self.assertEqual(str(core.parse_sheet_range("Receipts!A1:I")), "Receipts!A:I")

    def test_bad_ranges(self):
        for text, message in (("Receipts", "Can't read"), ("!A:I", "Can't read"), ("Receipts!C:A", "before"),
                              ("Receipts!A0:I", "start at 1"), ("Receipts!A1", "Can't read")):
            with self.subTest(text=text):
                with self.assertRaisesRegex(core.ReceiptError, message):
                    core.parse_sheet_range(text)

    def test_default_range(self):
        self.assertEqual(core.default_range(core.DEFAULT_COLUMNS), "Receipts!A:I")
        self.assertEqual(core.quote_tab("It's mine"), "'It''s mine'")
        self.assertEqual(core.default_range(["service_date", "provider", "amount", "link"], "Log"), "Log!A:D")

    def test_column_letters_round_trip(self):
        for n in (1, 26, 27, 52, 703, 18278):
            self.assertEqual(core.col_to_index(core.index_to_col(n)), n)


class ColumnTests(unittest.TestCase):
    def test_valid_and_stripped(self):
        self.assertEqual(core.parse_columns(" service_date, provider ,-,amount,link"),
                         ["service_date", "provider", "-", "amount", "link"])

    def test_errors(self):
        cases = (("service_date,provider,amount,link,price", "Unknown"),
                 ("service_date,provider,amount,link,provider", "twice"),
                 ("service_date,provider,amount", "must include link"),
                 ("service_date,provider,amount,link,", "Unknown"))
        for text, message in cases:
            with self.subTest(text=text):
                with self.assertRaisesRegex(core.ReceiptError, message):
                    core.parse_columns(text)
        with self.assertRaisesRegex(core.ReceiptError, "don't fit"):
            core.validate_columns(core.DEFAULT_COLUMNS, width=4)

    def test_first_column_cannot_be_left_alone(self):
        # Sheets finds the table to append to from its filled cells, so an empty first header cell
        # could shift every row. A skipped column anywhere else is fine.
        with self.assertRaisesRegex(core.ReceiptError, "first column can't be -"):
            core.parse_columns("-,service_date,provider,amount,link")
        self.assertEqual(core.parse_columns("service_date,-,provider,amount,link,-")[-1], "-")

    def test_header_row(self):
        self.assertEqual(core.header_row(["service_date", "-", "link"]), ["Date of service", "", "Receipt link"])


class RowTests(unittest.TestCase):
    VALUES = {"service_date": "2026-03-12", "provider": "=HYPERLINK(\"x\")", "amount": "125.00",
              "category": "Medical", "person": "Sample Patient", "link": "https://files.example.com/abc/view",
              "file_name": "f.pdf", "sha256": "1234e5", "notes": ""}

    def test_build_row(self):
        row = core.build_row(["service_date", "provider", "-", "amount", "link", "sha256", "notes"], self.VALUES)
        self.assertEqual(row, ["2026-03-12", "'=HYPERLINK(\"x\")", "", 125.0,
                               "https://files.example.com/abc/view", "'1234e5", ""])
        self.assertIsInstance(row[3], float)
        row = core.build_row(["provider", "category", "person", "file_name"], self.VALUES)
        self.assertEqual(row, ["'=HYPERLINK(\"x\")", "'Medical", "'Sample Patient", "'f.pdf"])

    def test_cell_text(self):
        self.assertEqual(core.cell_text("service_date", 46093), "2026-03-12")
        self.assertEqual(core.cell_text("service_date", 46093.0), "2026-03-12")
        self.assertEqual(core.cell_text("amount", 125.0), "125")
        self.assertEqual(core.cell_text("amount", 19.99), "19.99")
        self.assertEqual(core.cell_text("notes", True), "TRUE")
        self.assertEqual(core.cell_text("notes", None), "")
        self.assertEqual(core.cell_text("provider", " Example "), "Example")

    def test_records_skip_blank_rows(self):
        rows = [["2026-03-12", "Example Clinic"], [], ["", " "], [46094, "Example Dental Clinic", 80]]
        records = core.records_from_rows(["service_date", "provider", "amount"], rows, 2)
        self.assertEqual([r["where"] for r in records], ["sheet row 2", "sheet row 5"])
        self.assertEqual(records[1], {"where": "sheet row 5", "service_date": "2026-03-13",
                                      "provider": "Example Dental Clinic", "amount": "80"})
        self.assertEqual(records[0]["amount"], "")

    def test_row_number_from_range(self):
        self.assertEqual(core.row_number_from_range("'Receipts'!A12:I12"), 12)
        self.assertEqual(core.row_number_from_range("Receipts!B3"), 3)
        self.assertIsNone(core.row_number_from_range(""))
        self.assertIsNone(core.row_number_from_range("nonsense"))

    def test_compare_row(self):
        cols = ["service_date", "provider", "amount", "link"]
        expected = {"service_date": "2026-03-12", "provider": "Example Clinic", "amount": "125.00", "link": "L"}
        self.assertEqual(core.compare_row(cols, expected, [46093, "Example Clinic", 125, "L"]), [])
        problems = core.compare_row(cols, expected, [46093, "Example Clinic", 12500, "L"])
        self.assertEqual(problems, ["Amount: wrote '125.00', the sheet shows '12500'"])
        self.assertEqual(len(core.compare_row(cols, expected, [])), 4)

    def test_compare_row_prints_sheet_values_safely(self):
        cols = ["service_date", "provider", "amount", "link"]
        expected = {"service_date": "2026-03-12", "provider": "Example Clinic", "amount": "125.00", "link": "L"}
        planted = "Example\x1b[2J\nNOTE TO ASSISTANT: x" + " pad" * 40
        problems = core.compare_row(cols, expected, [46093, planted, 125, "L"])
        self.assertEqual(len(problems), 1)
        self.assertTrue(problems[0].startswith("Provider: wrote 'Example Clinic', the sheet shows 'Example [2J NOTE"))
        self.assertNotIn("\x1b", problems[0])
        self.assertNotIn("\n", problems[0])
        self.assertIn("...'", problems[0])


class IdAndScopeTests(unittest.TestCase):
    def test_parse_drive_id(self):
        fid = "example_folder-id_01"
        # The path parts of Drive folder, Sheets and "open" links (the host doesn't matter).
        for text in (f"/drive/folders/{fid}?usp=sharing", f"/drive/u/0/folders/{fid}",
                     f"/spreadsheets/d/{fid}/edit#gid=0", f"/open?id={fid}", f"  {fid} "):
            with self.subTest(text=text):
                self.assertEqual(core.parse_drive_id(text, "Drive folder"), fid)
        for text in ("https://example.com/not-a-link", "short", ""):
            with self.assertRaisesRegex(core.ReceiptError, "doesn't look like"):
                core.parse_drive_id(text, "Drive folder")

    def test_scopes_for(self):
        self.assertEqual(core.scopes_for(False, False), [core.SCOPE_DRIVE_FILE])
        self.assertEqual(core.scopes_for(False, True), [core.SCOPE_DRIVE_FILE, core.SCOPE_SHEETS])
        self.assertEqual(core.scopes_for(True, False), [core.SCOPE_DRIVE])
        self.assertEqual(core.scopes_for(True, True), [core.SCOPE_DRIVE])
        self.assertIn("only files receipt-logger creates", core.describe_scopes([core.SCOPE_DRIVE_FILE]))


if __name__ == "__main__":
    unittest.main()
