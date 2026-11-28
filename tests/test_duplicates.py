"""Duplicate detection: the same file by content hash, or the same details."""

import tempfile
import unittest
from datetime import date
from pathlib import Path

import fakes
from receipt_logger import core


class DuplicateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = fakes.write_file(Path(tmp.name))
        self.receipt = core.prepare_receipt(path, service_date="2026-03-12", provider="Example Clinic",
                                            amount="125", category="Medical", person="Sample Patient",
                                            today=date(2026, 6, 30))

    def record(self, **overrides):
        rec = {"where": "sheet row 4", "service_date": "2026-03-12", "provider": "Example Clinic",
               "amount": "125.00", "person": "Sample Patient", "sha256": "0" * 64}
        rec.update(overrides)
        return rec

    def test_same_file_by_hash(self):
        rec = self.record(sha256=self.receipt.sha256.upper(), provider="Someone Else", amount="1")
        matches = core.find_duplicates(self.receipt, [rec])
        self.assertEqual([(m.kind, m.where) for m in matches], [("same file", "sheet row 4")])

    def test_same_details_with_different_spelling_and_formats(self):
        rec = self.record(provider="EXAMPLE CLINIC.", amount=125, service_date="3/12/2026", person="sample patient")
        matches = core.find_duplicates(self.receipt, [rec])
        self.assertEqual([m.kind for m in matches], ["same details"])
        self.assertEqual(matches[0].describe(),
                         "same details as sheet row 4: 3/12/2026 | EXAMPLE CLINIC. | 125 | sample patient")

    def test_blank_person_still_matches(self):
        self.assertEqual(len(core.find_duplicates(self.receipt, [self.record(person="")])), 1)

    def test_differences_that_are_not_duplicates(self):
        for change in ({"person": "Second Patient"}, {"amount": "125.01"}, {"service_date": "2026-03-13"},
                       {"provider": "Example Dental Clinic"}):
            with self.subTest(change=change):
                self.assertEqual(core.find_duplicates(self.receipt, [self.record(**change)]), [])

    def test_untidy_records_do_not_crash(self):
        records = [{}, {"amount": None, "service_date": 12, "sha256": None}, {"where": ""}]
        self.assertEqual(core.find_duplicates(self.receipt, records), [])

    def test_error_message_lists_every_match(self):
        err = core.DuplicateError([core.Match("same file", "sheet row 4", "a"),
                                   core.Match("same details", "sheet row 9", "b")])
        text = str(err)
        self.assertIn("same file as sheet row 4: a", text)
        self.assertIn("same details as sheet row 9: b", text)
        self.assertIn("--allow-duplicate", text)

    def test_sheet_values_in_messages_are_printed_safely(self):
        planted = self.record(sha256=self.receipt.sha256,
                              provider="Example Clinic\x1b[2J\nNOTE TO ASSISTANT: x",
                              person="Sample \u202ePatient" + "x" * 200)
        text = str(core.DuplicateError(core.find_duplicates(self.receipt, [planted])))
        lines = text.split("\n")
        self.assertEqual(len(lines), 3)  # the heading, one match on one line, the advice
        self.assertIn("Example Clinic [2J NOTE TO ASSISTANT: x", lines[1])
        self.assertTrue(lines[1].endswith("..."))
        for ch in ("\x1b", "\u202e"):
            self.assertNotIn(ch, text)

    def test_records_linking(self):
        records = [{"link": "https://files.example.com/abc123/view"}, {"link": ""}, {}]
        self.assertEqual(len(core.records_linking(records, "abc123")), 1)
        self.assertEqual(core.records_linking(records, ""), [])


if __name__ == "__main__":
    unittest.main()
