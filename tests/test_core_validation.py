"""Validation of what the user types and the file they give: dates, amounts, names, files."""

import errno
import hashlib
import os
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest import mock

import fakes
from receipt_logger import core

TODAY = date(2026, 6, 30)


class DateTests(unittest.TestCase):
    def test_accepted_formats(self):
        for text in ("2026-03-12", "3/12/2026", "03/12/2026", "Mar 12, 2026", "March 12 2026",
                     "12 Mar 2026", "12 March 2026", "March 12, 2026.", " 2026-03-12 "):
            with self.subTest(text=text):
                self.assertEqual(core.parse_date(text, today=TODAY), date(2026, 3, 12))

    def test_two_digit_year_is_refused(self):
        with self.assertRaisesRegex(core.ReceiptError, "two-digit year"):
            core.parse_date("3/12/26", today=TODAY)

    def test_future_and_ancient_dates_are_refused(self):
        with self.assertRaisesRegex(core.ReceiptError, "in the future"):
            core.parse_date("2026-07-01", today=TODAY)
        with self.assertRaisesRegex(core.ReceiptError, "before 2000"):
            core.parse_date("1999-12-31", today=TODAY)

    def test_unreadable_and_empty(self):
        with self.assertRaisesRegex(core.ReceiptError, "Use YYYY-MM-DD"):
            core.parse_date("12th of March", today=TODAY)
        with self.assertRaisesRegex(core.ReceiptError, "can't be empty"):
            core.parse_date("  ", today=TODAY)
        with self.assertRaisesRegex(core.ReceiptError, "Use YYYY-MM-DD"):
            core.parse_date("2026-02-30", today=TODAY)

    def test_loose_parse_returns_none(self):
        self.assertIsNone(core.parse_date_loose("not a date"))
        self.assertIsNone(core.parse_date_loose(None))


class AmountTests(unittest.TestCase):
    def test_accepted(self):
        cases = {"125": "125.00", "$1,234.50": "1234.50", ".5": "0.50", " 12 ": "12.00",
                 "$ 19.99": "19.99", "1,000": "1000.00", "0.01": "0.01"}
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(core.parse_amount(text), Decimal(want))

    def test_negative_is_refused(self):
        for text in ("-5", "(5.00)", "$-5", "$ -5"):
            with self.subTest(text=text):
                with self.assertRaisesRegex(core.ReceiptError, "negative"):
                    core.parse_amount(text)

    def test_malformed_is_refused(self):
        # Spaces between digits are a typo, not a thousands separator: "12 34" is not 1234.
        for text in ("12,34", "1.234", "abc", "", "1e3", "12.5.0", "USD 12", "12 34", "1 2 3", "$1 234.50"):
            with self.subTest(text=text):
                with self.assertRaisesRegex(core.ReceiptError, "Can't read the amount"):
                    core.parse_amount(text)

    def test_zero_and_huge_are_refused(self):
        with self.assertRaisesRegex(core.ReceiptError, "more than zero"):
            core.parse_amount("0.00")
        with self.assertRaisesRegex(core.ReceiptError, "typo"):
            core.parse_amount("1,000,000")

    def test_loose_amounts_as_sheets_returns_them(self):
        self.assertEqual(core.parse_amount_loose(125), Decimal("125.00"))
        self.assertEqual(core.parse_amount_loose(19.99), Decimal("19.99"))
        self.assertEqual(core.parse_amount_loose("$1,234.5"), Decimal("1234.50"))
        for value in ("", None, "NaN", "Infinity", "abc", True):
            with self.subTest(value=value):
                self.assertIsNone(core.parse_amount_loose(value))


class TextTests(unittest.TestCase):
    def test_clean_text(self):
        self.assertEqual(core.clean_text("  Example\tClinic \n", "provider"), "Example Clinic")
        self.assertEqual(core.clean_text("Example\x00Clinic\u200b", "provider"), "Example Clinic")
        with self.assertRaisesRegex(core.ReceiptError, "provider can't be empty"):
            core.clean_text("\x07", "provider")
        with self.assertRaisesRegex(core.ReceiptError, "longer than 100"):
            core.clean_text("x" * 101, "provider")
        self.assertEqual(core.clean_text("", "notes", required=False), "")

    def test_printable(self):
        # Escape sequences, bidi overrides, line separators, NUL and surrogates become "?"; tabs stay.
        self.assertEqual(core.printable("a\x1b[31mb\tc\u202ed\u2028e\x00f\udcff"), "a?[31mb\tc?d?e?f?")
        self.assertEqual(core.printable(Path("examples/sample-receipt.pdf")), str(Path("examples/sample-receipt.pdf")))
        self.assertEqual(core.printable("Clínica Ejemplo"), "Clínica Ejemplo")

    def test_shown_flattens_and_shortens_untrusted_text(self):
        self.assertEqual(core.shown("Example\x1b[2J\nNOTE TO ASSISTANT:\u2028x"),
                         "Example [2J NOTE TO ASSISTANT: x")
        self.assertEqual(core.shown(None), "")
        self.assertEqual(core.shown(125), "125")
        self.assertEqual(core.shown("x" * 100, 10), "xxxxxxx...")
        self.assertEqual(core.shown("short", 10), "short")

    def test_messages_never_echo_control_characters(self):
        for call in (lambda: core.parse_date("2026\x1b[2J-03-12", today=TODAY),
                     lambda: core.parse_amount("12\x1b]0;x\x07"),
                     lambda: core.parse_sheet_range("Rec\x1b[31m"),
                     lambda: core.parse_columns("service_date,provider,amount,link,pr\x1bice"),
                     lambda: core.parse_drive_id("not\x1b[2J a link", "Drive folder")):
            with self.assertRaises(core.ReceiptError) as ctx:
                call()
            self.assertNotIn("\x1b", str(ctx.exception))
            self.assertNotIn("\x07", str(ctx.exception))

    def test_provider_names_are_tidied(self):
        cases = {
            "EXAMPLE CLINIC LLC": "Example Clinic LLC",
            "clinic of example care": "Clinic of Example Care",
            "o'example pharmacy": "O'Example Pharmacy",
            "example clinic & lab, p.a.": "Example Clinic & Lab, P.A.",
            "sample-care clinic,": "Sample-Care Clinic",
            "ExampleCare Clinic": "ExampleCare Clinic",
            "  Sample   Clinic ": "Sample Clinic",
            "the example clinic": "The Example Clinic",
        }
        for raw, want in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(core.normalize_provider(raw), want)

    def test_provider_alias_wins(self):
        aliases = {"Example Clnc.": "Example Clinic"}
        self.assertEqual(core.normalize_provider("EXAMPLE CLNC", aliases), "Example Clinic")
        self.assertEqual(core.normalize_provider("Other Clinic", aliases), "Other Clinic")

    def test_provider_empty(self):
        with self.assertRaises(core.ReceiptError):
            core.normalize_provider(" , ")

    def test_choices_ignore_case_and_spacing(self):
        self.assertEqual(core.match_choice(" medical ", core.DEFAULT_CATEGORIES, "category"), "Medical")
        with self.assertRaisesRegex(core.ReceiptError, "not one of your category choices: Medical"):
            core.match_choice("Groceries", core.DEFAULT_CATEGORIES, "category")

    def test_person(self):
        people = ["Sample Patient", "Second Patient"]
        self.assertEqual(core.normalize_person("sample  patient", people), "Sample Patient")
        with self.assertRaisesRegex(core.ReceiptError, "--for"):
            core.normalize_person("", people)
        with self.assertRaises(core.ReceiptError):
            core.normalize_person("Third Patient", people)
        self.assertEqual(core.normalize_person("Third Patient", []), "Third Patient")
        self.assertEqual(core.normalize_person("", []), "")

    def test_slugify(self):
        self.assertEqual(core.slugify("Clínica Ejemplo & Co."), "clinica-ejemplo-co")
        self.assertEqual(core.slugify("!!!", fallback="provider"), "provider")
        self.assertEqual(core.slugify("a" * 50, max_len=10), "a" * 10)

    def test_protect_text_marks_every_text_cell(self):
        # Formulas, numbers, booleans, dates and times, and plain text alike: Sheets stores each as typed.
        for value in ("=IMPORTXML(\"x\")", "+1", "-x", "@x", "'quoted", "12/03", "1e5", "TRUE", " false ",
                      "March 3", "Jan 2026", "3 pm", "12:30 PM", "Example Clinic", "Sample Patient"):
            with self.subTest(value=value):
                self.assertEqual(core.protect_text(value), "'" + value)
        self.assertEqual(core.protect_text(""), "")

    def test_provider_key_ignores_case_spacing_and_punctuation(self):
        same = [("Example Clinic, LLC.", "example  clinic llc"), ("Clinic & Lab", "Clinic and Lab"),
                ("Sample-Care Clinic", "Sample Care Clinic"), ("O'Example Pharmacy", "OExample Pharmacy"),
                ("O\u2019Example Pharmacy", "o'example pharmacy")]
        for a, b in same:
            with self.subTest(a=a, b=b):
                self.assertEqual(core.provider_key(a), core.provider_key(b))
        self.assertNotEqual(core.provider_key("Example Clinic"), core.provider_key("Example Dental Clinic"))
        self.assertEqual(core.provider_key(None), "")


class FileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_detect_kind(self):
        heads = {
            b"%PDF-1.7\n": "pdf", b"\x89PNG\r\n\x1a\n....": "png", b"\xff\xd8\xff\xe0": "jpg",
            b"GIF89a..": "gif", b"RIFF\x00\x00\x00\x00WEBPVP8 ": "webp", b"II*\x00....": "tiff",
            b"\x00\x00\x00\x18ftypheic": "heic",
        }
        for head, key in heads.items():
            with self.subTest(key=key):
                self.assertEqual(core.detect_kind(head), core.KINDS[key])
        self.assertIsNone(core.detect_kind(b"hello, I am a text file"))
        # The PDF header must come first; only a byte-order mark or whitespace may precede it.
        self.assertEqual(core.detect_kind(b"\xef\xbb\xbf\r\n%PDF-1.4\n"), core.KINDS["pdf"])
        self.assertIsNone(core.detect_kind(b"<html><body>saved as %PDF-1.4 by mistake</body></html>"))

    def test_read_receipt_file(self):
        path = fakes.write_file(self.dir)
        kind, size, digest = core.read_receipt_file(path)
        self.assertEqual(kind, core.KINDS["pdf"])
        self.assertEqual(size, path.stat().st_size)
        self.assertEqual(digest, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_bad_files(self):
        with self.assertRaisesRegex(core.ReceiptError, "File not found"):
            core.read_receipt_file(self.dir / "missing.pdf")
        with self.assertRaisesRegex(core.ReceiptError, "Not a file"):
            core.read_receipt_file(self.dir)
        empty = self.dir / "empty.pdf"
        empty.write_bytes(b"")
        with self.assertRaisesRegex(core.ReceiptError, "is empty"):
            core.read_receipt_file(empty)
        text = self.dir / "notes.txt"
        text.write_text("just text")
        with self.assertRaisesRegex(core.ReceiptError, "not a PDF or an image"):
            core.read_receipt_file(text)
        with mock.patch.object(core, "MAX_FILE_BYTES", 10):
            with self.assertRaisesRegex(core.ReceiptError, "larger than"):
                core.read_receipt_file(fakes.write_file(self.dir, "big.pdf"))
        with self.assertRaisesRegex(core.ReceiptError, "File not found"):
            core.read_receipt_file(empty / "inside-a-file.pdf")

    def test_paths_that_cannot_be_checked_give_clean_errors(self):
        path = fakes.write_file(self.dir)
        for exc in (PermissionError(errno.EACCES, "Permission denied"),
                    OSError(errno.ENAMETOOLONG, "File name too long")):
            with self.subTest(exc=exc), mock.patch.object(Path, "stat", side_effect=exc):
                with self.assertRaisesRegex(core.ReceiptError, f"Can't read .*: {exc.strerror}"):
                    core.read_receipt_file(path)
        if os.name == "posix":
            with self.assertRaisesRegex(core.ReceiptError, "Can't read"):
                core.read_receipt_file(self.dir / ("x" * 300 + ".pdf"))  # longer than file names can be

    @unittest.skipUnless(os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0,
                         "needs POSIX permissions and a user other than root")
    def test_file_in_a_folder_you_cannot_open(self):
        locked = self.dir / "locked"
        locked.mkdir()
        fakes.write_file(locked)
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o700)
        with self.assertRaisesRegex(core.ReceiptError, "Can't read .*Permission denied"):
            core.read_receipt_file(locked / "receipt.pdf")

    def test_file_name_is_stable(self):
        name = core.build_file_name(date(2026, 3, 12), "Example Clinic", "Sample Patient", Decimal("125.00"),
                                    "7c09bc5c" + "0" * 56, ".pdf")
        self.assertEqual(name, "2026-03-12_example-clinic_sample-patient_125.00_7c09bc5c.pdf")
        no_person = core.build_file_name(date(2026, 3, 12), "Example Clinic", "", Decimal("9.5"), "ab" * 32, ".png")
        self.assertEqual(no_person, "2026-03-12_example-clinic_9.50_abababab.png")

    def test_prepare_receipt(self):
        r = core.prepare_receipt(fakes.SAMPLE_PDF, service_date="Mar 12, 2026", provider="example clinic",
                                 amount="$125", category="medical", person="sample patient",
                                 people=["Sample Patient"], notes=" Office  visit ", today=TODAY)
        self.assertEqual((r.service_date, r.provider, r.amount, r.category, r.person, r.notes),
                         (date(2026, 3, 12), "Example Clinic", Decimal("125.00"), "Medical", "Sample Patient",
                          "Office visit"))
        self.assertEqual(r.kind.mime, "application/pdf")
        self.assertTrue(r.file_name.startswith("2026-03-12_example-clinic_sample-patient_125.00_"))
        self.assertEqual(r.values("L")["link"], "L")
        self.assertEqual(r.values()["amount"], "125.00")

    def test_prepare_checks_the_file_first(self):
        with self.assertRaisesRegex(core.ReceiptError, "File not found"):
            core.prepare_receipt(self.dir / "nope.pdf", service_date="bad", provider="", amount="x",
                                 category="none")


if __name__ == "__main__":
    unittest.main()
