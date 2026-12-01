"""The command line: every command, its messages and exit codes, with fakes for Google."""

import contextlib
import errno
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fakes
from receipt_logger import __version__, cli, config, core, google_adapter

SHEET_ID = "example_sheet_id_01"     # init accepts a pasted link or a bare id
FOLDER_ID = "example_folder_id_01"
SAMPLE_ARGS = ["add", "examples/sample-receipt.pdf", "--date", "2026-03-12", "--provider", "example clinic",
               "--amount", "$125", "--category", "medical", "--for", "Sample Patient", "--notes", "Office visit"]


def setUpModule():
    fakes.block_network(unittest.addModuleCleanup)


def save_sign_in(home, *scopes):
    """A saved sign-in in `home` that grants the given scopes (and holds no real token)."""
    config.ensure_private_dir(home)
    token = Path(home) / config.TOKEN_NAME
    token.write_text(json.dumps({"refresh_token": "placeholder", "scopes": google_adapter.scope_urls(scopes)}))
    os.chmod(token, 0o600)
    return token


WIDER = ("the saved sign-in grants more than this config asks for: drive (all of your Google Drive). To drop the "
         'wider access, run "python3 -m receipt_logger logout --revoke", then connect to sign in again.')


class NoGoogle:
    """A client factory that fails the test if a command tries to reach Google."""

    def __call__(self, *args):
        raise AssertionError("this command should not contact Google")


class CliCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.prompts = []
        self.factory_calls = 0
        cwd = os.getcwd()
        os.chdir(fakes.REPO)  # commands use paths relative to the repository, as in the README
        self.addCleanup(os.chdir, cwd)

    def run_cli(self, *argv, answers=None, client=None, factory=None, revoke=None, environ=None, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        replies = iter(answers or [])

        def ask(prompt):
            self.prompts.append(prompt)
            try:
                return next(replies)
            except StopIteration:
                raise EOFError from None

        def client_factory(ctx, cfg, secrets_flag):
            self.factory_calls += 1
            return client

        if factory is None:
            factory = client_factory if client is not None else NoGoogle()
        code = cli.main(["--home", str(self.home), *argv], ask=ask, environ=environ or {},
                        client_factory=factory, revoke=revoke, out=out, err=err, stdin=stdin)
        return code, out.getvalue(), err.getvalue()

    def assertCleanError(self, result, message):
        code, out, err = result
        self.assertEqual(code, 1)
        self.assertTrue(err.startswith("error: "), err)
        self.assertIn(message, err)
        self.assertNotIn("Traceback", out + err)

    def config(self):
        return config.load_config(self.home / config.CONFIG_NAME)


class HelpTests(unittest.TestCase):
    def test_every_command_has_help(self):
        for argv in ([], ["init"], ["connect"], ["add"], ["status"], ["logout"]):
            with self.subTest(argv=argv):
                out = io.StringIO()
                with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as ctx:
                    cli.main([*argv, "--help"])
                self.assertEqual(ctx.exception.code, 0)
                self.assertIn("usage: python3 -m receipt_logger", out.getvalue())

    def test_missing_command_is_a_usage_error(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
            cli.main([])
        self.assertEqual(ctx.exception.code, 2)

    def test_module_entry_point(self):
        result = subprocess.run([sys.executable, "-m", "receipt_logger", "--version"], cwd=str(fakes.REPO),
                                capture_output=True, text=True, timeout=60)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, f"receipt-logger {__version__}"))


class InitTests(CliCase):
    def test_defaults(self):
        code, out, _ = self.run_cli("init", "--defaults", "--people", "Sample Patient, Second Patient")
        self.assertEqual(code, 0)
        cfg = self.config()
        self.assertEqual(cfg.scopes, [core.SCOPE_DRIVE_FILE])
        self.assertEqual((cfg.drive_folder_id, cfg.drive_folder_name), (None, "Receipts"))
        self.assertEqual(cfg.people, ["Sample Patient", "Second Patient"])
        self.assertIn("ask only for drive.file access", out)
        self.assertIn(f"connect --client-secrets PATH --home {config.display_path(self.home)}", out)
        self.assertEqual(self.prompts, [])

    def test_interactive_with_an_existing_sheet(self):
        answers = ["", "", f"/spreadsheets/d/{SHEET_ID}/edit", "", "", "Sample Patient, Second Patient", "", "no"]
        code, out, _ = self.run_cli("init", answers=answers)
        self.assertEqual(code, 0, out)
        cfg = self.config()
        self.assertEqual(cfg.spreadsheet_id, SHEET_ID)
        self.assertIsNone(cfg.spreadsheet_title)
        self.assertEqual(cfg.scopes, [core.SCOPE_DRIVE_FILE, core.SCOPE_SHEETS])
        self.assertFalse(cfg.year_folders)
        self.assertIn("spreadsheets scope, which covers all of your Google Sheets", out)
        self.assertEqual(len(self.prompts), 8)
        self.assertTrue(self.prompts[1].endswith("[Receipts]: "))

    def test_bad_answers_are_asked_again(self):
        answers = ["not a link", "", "", "", "", "price,provider", "", "", "", "", "maybe", "yes"]
        code, out, _ = self.run_cli("init", answers=answers)
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("Try again."), 3)
        self.assertTrue(self.config().year_folders)

    def test_no_answer(self):
        self.assertCleanError(self.run_cli("init"), "no answer was given")
        self.assertFalse((self.home / config.CONFIG_NAME).exists())

    def test_existing_folder_needs_full_drive_access(self):
        code, out, _ = self.run_cli("init", "--defaults", "--folder", FOLDER_ID, "--no-year-folders")
        self.assertEqual(code, 0)
        cfg = self.config()
        self.assertEqual((cfg.drive_folder_id, cfg.scopes, cfg.year_folders),
                         (FOLDER_ID, [core.SCOPE_DRIVE], False))
        self.assertIn("needs full Drive access", out)

    def test_a_wider_saved_sign_in_is_named_instead_of_promising_narrow_access(self):
        # set up with a folder of your own (full Drive access), sign in, then switch to a folder the tool creates
        self.assertEqual(self.run_cli("init", "--defaults", "--folder", FOLDER_ID)[0], 0)
        save_sign_in(self.home, core.SCOPE_DRIVE)
        code, out, _ = self.run_cli("init", "--defaults", "--force")
        self.assertEqual((code, self.config().scopes), (0, [core.SCOPE_DRIVE_FILE]))
        self.assertIn("Google access: this config asks for drive.file (only files receipt-logger creates), but "
                      + WIDER, out)
        self.assertNotIn("ask only for drive.file access", out)
        self.assertNotIn("nothing else in your Drive", out)
        self.assertEqual(len([line for line in out.splitlines() if "saved sign-in" in line]), 1, "one line")
        # an existing sheet keeps Drive at drive.file, which the old sign-in still exceeds
        code, out, _ = self.run_cli("init", "--defaults", "--sheet", SHEET_ID, "--force")
        self.assertIn(WIDER, out)
        self.assertNotIn("Drive access stays limited", out)
        # once the sign-in matches the config, the usual note is back
        save_sign_in(self.home, core.SCOPE_DRIVE_FILE)
        code, out, _ = self.run_cli("init", "--defaults", "--force")
        self.assertIn("ask only for drive.file access", out)
        self.assertNotIn("saved sign-in", out)

    def test_custom_layout(self):
        code, _, _ = self.run_cli("init", "--defaults", "--columns", "service_date,provider,amount,-,link",
                                  "--range", "'Receipt log'!B2:F", "--categories", "Dental, Vision")
        self.assertEqual(code, 0)
        cfg = self.config()
        self.assertEqual((cfg.sheet_range, cfg.categories), ("'Receipt log'!B2:F", ["Dental", "Vision"]))

    def test_bad_flag_values(self):
        self.assertCleanError(self.run_cli("init", "--defaults", "--range", "Receipts!A:C"), "don't fit")
        self.assertCleanError(self.run_cli("init", "--defaults", "--people", "Sample, sample"), "listed twice")
        self.assertCleanError(self.run_cli("init", "--defaults", "--categories", " , "), "at least one")

    def test_refuses_to_overwrite_without_force(self):
        self.assertEqual(self.run_cli("init", "--defaults")[0], 0)
        self.assertCleanError(self.run_cli("init", "--defaults", "--no-year-folders"), "--force")
        self.assertTrue(self.config().year_folders)
        self.assertEqual(self.run_cli("init", "--defaults", "--no-year-folders", "--force")[0], 0)
        self.assertFalse(self.config().year_folders)


class AddTests(CliCase):
    def connect(self, *init_flags):
        self.assertEqual(self.run_cli("init", "--defaults", *init_flags)[0], 0)
        self.client = fakes.FakeClient()
        code, out, err = self.run_cli("connect", client=self.client)
        self.assertEqual(code, 0, err)
        return out

    def ledger(self):
        return config.load_ledger(self.home / config.LEDGER_NAME)

    def test_dry_run_duplicate_from_the_ledger(self):
        receipt = core.prepare_receipt(fakes.SAMPLE_PDF, service_date="2026-03-12", provider="Example Clinic",
                                       amount="125", category="Medical")
        config.ensure_private_dir(self.home)
        config.append_ledger(self.home / config.LEDGER_NAME, core.ledger_entry(receipt, "L"))
        code, out, _ = self.run_cli(*SAMPLE_ARGS, "--dry-run")
        self.assertEqual(code, 1)
        self.assertIn("same file as an entry in this computer's ledger", out)
        self.assertIn("A real run checks the sheet and stops if the sheet still has a matching row", out)
        self.assertEqual(self.run_cli(*SAMPLE_ARGS, "--dry-run", "--allow-duplicate")[0], 0)

    def test_real_add_needs_a_config(self):
        self.assertCleanError(self.run_cli(*SAMPLE_ARGS), "No config at")

    def test_real_add_before_connect_does_not_sign_in(self):
        self.assertEqual(self.run_cli("init", "--defaults")[0], 0)
        self.assertCleanError(self.run_cli(*SAMPLE_ARGS), "aren't set up yet. Run: python3 -m receipt_logger connect")

    def test_connect_then_add(self):
        out = self.connect()
        self.assertIn('Created the Drive folder "Receipts"', out)
        cfg = self.config()
        self.assertIsNotNone(cfg.drive_folder_id)
        self.assertIsNotNone(cfg.spreadsheet_id)

        code, out, err = self.run_cli(*SAMPLE_ARGS, client=self.client)
        self.assertEqual(code, 0, err)
        self.assertIn("Logged in sheet row 2, and the row reads back as written.", out)
        self.assertIn("Receipt link: https://files.example.com/file", out)
        self.assertEqual(len(self.ledger()), 1)

        code, out, err = self.run_cli(*SAMPLE_ARGS, client=self.client)
        self.assertEqual(code, 1)
        self.assertIn("already logged:\n  same file as sheet row 2", err)
        self.assertIn("delete that row from the sheet and run add again", err)
        self.assertEqual(len(self.client.uploads()), 1)
        self.assertNotIn(3, self.client.tab(cfg.spreadsheet_id, "Receipts"))

    def test_connect_and_add_warn_once_about_a_wider_saved_sign_in_and_carry_on(self):
        self.assertEqual(self.run_cli("init", "--defaults")[0], 0)
        save_sign_in(self.home, core.SCOPE_DRIVE)
        self.client = fakes.FakeClient()
        code, out, err = self.run_cli("connect", client=self.client)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.splitlines()[0], "Warning: " + WIDER)
        self.assertEqual(out.count("saved sign-in"), 1, "one warning line")
        self.assertIn("Connected.", out)
        code, out, err = self.run_cli(*SAMPLE_ARGS, client=self.client)
        self.assertEqual((code, err), (0, ""), "the warning does not block the run")
        self.assertEqual(out.splitlines()[0], "Warning: " + WIDER)
        self.assertEqual(out.count("saved sign-in"), 1)
        self.assertIn("Logged in sheet row 2", out)
        self.assertEqual(len(self.ledger()), 1)
        code, out, _ = self.run_cli(*SAMPLE_ARGS, "--dry-run")
        self.assertNotIn("Warning", out, "a dry run does not sign in, so it has nothing to warn about")
        # with a sign-in that matches the config there is no warning
        save_sign_in(self.home, core.SCOPE_DRIVE_FILE)
        code, out, _ = self.run_cli("connect", client=self.client)
        self.assertNotIn("Warning", out)

    def test_read_back_problem_is_an_error_but_still_recorded(self):
        self.connect()
        self.client.mangle_reads = {1: "Someone Else"}
        result = self.run_cli(*SAMPLE_ARGS, client=self.client)
        self.assertCleanError(result, "Checking the new row found a problem:\n  Provider: wrote 'Example Clinic'")
        self.assertIn("Uploaded the receipt and added row 2 to the sheet.\nReceipt link: https://", result[1])
        self.assertEqual(len(self.ledger()), 1)

    def test_failed_read_back_still_records_the_receipt(self):
        self.connect()
        real_read = self.client.read_values

        def read(sid, a1):
            if "append_row" in self.client.calls:
                raise core.RemoteError("Couldn't reach Google to read the sheet: timed out")
            return real_read(sid, a1)
        self.client.read_values = read
        result = self.run_cli(*SAMPLE_ARGS, client=self.client)
        self.assertCleanError(result, "couldn't read the row back: Couldn't reach Google to read the sheet")
        self.assertIn("Receipt link: https://files.example.com/file", result[1])
        self.assertEqual(len(self.ledger()), 1)
        code, out, _ = self.run_cli(*SAMPLE_ARGS, "--dry-run")
        self.assertIn("same file as an entry in this computer's ledger", out)

    def test_ledger_write_failure_still_shows_the_link(self):
        self.connect()
        with mock.patch.object(config, "atomic_write_text", side_effect=PermissionError(errno.EACCES,
                                                                                       "Permission denied")):
            result = self.run_cli(*SAMPLE_ARGS, client=self.client)
        self.assertCleanError(result, "ledger couldn't be updated (Permission denied)")
        self.assertIn("Logged in sheet row 2", result[1])
        self.assertIn("Receipt link: https://files.example.com/file", result[1])
        self.assertEqual(self.ledger(), [])

    def test_a_second_add_waits_for_the_first(self):
        self.connect()
        with config.exclusive_lock(self.home):
            if os.name == "posix":
                self.assertCleanError(self.run_cli(*SAMPLE_ARGS, client=self.client), "Another receipt-logger add")
                self.assertEqual(self.client.uploads(), [])
        code, _, err = self.run_cli(*SAMPLE_ARGS, client=self.client)
        self.assertEqual(code, 0, err)

    def test_receipt_path_that_cannot_be_checked(self):
        args = list(SAMPLE_ARGS)
        args[1] = str(self.tmp / ("x" * 300 + ".pdf"))
        if os.name == "posix":
            self.assertCleanError(self.run_cli(*args, "--dry-run"), "Can't read")

    def test_people_list_is_enforced(self):
        self.connect("--people", "Second Patient")
        self.assertCleanError(self.run_cli(*SAMPLE_ARGS, client=self.client), "not one of your person choices")

    def test_input_errors_are_clean(self):
        self.connect()
        cases = (("--amount", "12,34", "Can't read the amount"), ("--date", "3/12/26", "two-digit year"),
                 ("--category", "groceries", "not one of your category choices"))
        for flag, value, message in cases:
            with self.subTest(flag=flag):
                args = list(SAMPLE_ARGS)
                args[args.index(flag) + 1] = value
                self.assertCleanError(self.run_cli(*args, client=self.client), message)
        args = list(SAMPLE_ARGS)
        args[1] = "examples/missing.pdf"
        self.assertCleanError(self.run_cli(*args, client=self.client), "File not found")
        self.assertEqual(self.client.uploads(), [])

    def test_google_errors_are_clean(self):
        self.connect()
        self.client.fail_once["read_values"] = core.RemoteError("Couldn't reach Google to read the sheet: offline")
        self.assertCleanError(self.run_cli(*SAMPLE_ARGS, client=self.client), "offline")
        self.assertEqual(self.ledger(), [])


class FieldsJsonTests(CliCase):
    """add --fields-json: receipt text arrives in a file, never through a shell."""

    SHELL_TEXT = "Example Clinic'; touch pwned; echo '"
    NOTES = "$(touch pwned2) `touch pwned3` && echo done"

    def fields_file(self, data, name="fields.json"):
        path = self.tmp / name
        path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return str(path)

    def details(self, **overrides):
        data = {"date": "2026-03-12", "provider": "example clinic", "amount": "$125", "category": "medical",
                "for": "Sample Patient", "notes": "Office visit"}
        data.update(overrides)
        return data

    def add(self, source, *extra, **kwargs):
        return self.run_cli("add", "examples/sample-receipt.pdf", "--fields-json", source, *extra, **kwargs)

    def test_shell_text_reaches_the_sheet_as_plain_text(self):
        self.assertEqual(self.run_cli("init", "--defaults")[0], 0)
        client = fakes.FakeClient()
        self.assertEqual(self.run_cli("connect", client=client)[0], 0)
        path = self.fields_file(self.details(provider=self.SHELL_TEXT, notes=self.NOTES))
        code, out, err = self.add(path, "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn(f"Provider         {self.SHELL_TEXT}", out)
        code, out, err = self.add(path, client=client)
        self.assertEqual(code, 0, err)
        row = client.tab(self.config().spreadsheet_id, "Receipts")[2]
        self.assertEqual((row[1], row[8]), (self.SHELL_TEXT, self.NOTES))
        for folder in (self.tmp, fakes.REPO):
            self.assertEqual([p.name for p in folder.glob("pwned*")], [])

    def test_from_standard_input(self):
        code, out, err = self.add("-", "--dry-run", stdin=io.StringIO("\ufeff" + json.dumps(self.details())))
        self.assertEqual(code, 0, err)
        self.assertIn("Provider         Example Clinic", out)

    def test_amount_may_be_a_json_number_and_text_is_cleaned(self):
        data = '{"date": "2026-03-12", "provider": "Example\\u001b[2J Clinic", "amount": 125.5, "category": "Medical"}'
        code, out, err = self.add(self.fields_file(data), "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("Amount           125.50", out)
        self.assertIn("Provider         Example [2J Clinic", out)
        self.assertNotIn("\x1b", out)

    def test_bad_fields_files_give_clean_errors(self):
        cases = [
            ("{not json", "not valid JSON (line 1"),
            ('["2026-03-12"]', "must hold one JSON object"),
            (json.dumps(self.details(rate="5%")), "Unknown key(s) in the fields file: rate"),
            ('{"date": "2026-03-12", "date": "2026-03-13", "provider": "x", "amount": "1", "category": "Medical"}',
             "repeats the key(s): date"),
            (json.dumps({"date": "2026-03-12", "provider": "x", "category": "Medical"}), "missing amount"),
            (json.dumps(self.details(provider=["Example Clinic"])), "'provider' in the fields file must be text"),
            (json.dumps(self.details(amount=True)), "'amount' in the fields file must be text"),
            ('{"date": "2026-03-12", "provider": "x", "amount": NaN, "category": "Medical"}', "NaN is not a number"),
            (json.dumps(self.details(amount="12 34")), "Can't read the amount '12 34'"),
            (" " * (cli.MAX_FIELDS_CHARS + 1), "over 64 KB"),
        ]
        for data, message in cases:
            with self.subTest(message=message):
                self.assertCleanError(self.add(self.fields_file(data), "--dry-run"), message)
        bad = self.tmp / "latin1.json"
        bad.write_bytes(b'{"provider": "Cl\xednica"}')
        self.assertCleanError(self.add(str(bad), "--dry-run"), "is not UTF-8 text")
        self.assertCleanError(self.add(str(self.tmp / "missing.json"), "--dry-run"), "Fields file not found")

    def test_flags_and_a_fields_file_do_not_mix(self):
        path = self.fields_file(self.details())
        for argv, message in (
                (["--fields-json", path, "--provider", "Other Clinic"], "not both (also given: --provider)"),
                (["--date", "2026-03-12", "--category", "medical"],
                 "add needs --provider, --amount, or --fields-json")):
            with self.subTest(message=message):
                err = io.StringIO()
                with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                    cli.main(["--home", str(self.home), "add", "examples/sample-receipt.pdf", *argv, "--dry-run"])
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn(message, err.getvalue())


class EscapeSequenceTests(CliCase):
    """File names and text from Google can't put terminal control sequences into the output."""

    @unittest.skipUnless(os.name == "posix", "needs a file system that allows control characters in names")
    def test_file_name_with_escape_sequences(self):
        name = "evil\x1b]0;pwned\x07\x1b[31m\u202e.pdf"
        path = fakes.write_file(self.tmp, name)
        args = list(SAMPLE_ARGS)
        args[1] = str(path)
        code, out, err = self.run_cli(*args, "--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("evil?]0;pwned??[31m?.pdf (PDF", out)
        args[1] = str(self.tmp / "missing\x1b[2J.pdf")
        result = self.run_cli(*args, "--dry-run")
        self.assertCleanError(result, "File not found: ")
        for text in (out, result[2]):
            for ch in ("\x1b", "\x07", "\u202e"):
                self.assertNotIn(ch, text)

    def test_names_saved_from_drive_are_printed_safely(self):
        self.assertEqual(self.run_cli("init", "--defaults", "--folder", FOLDER_ID, "--sheet", SHEET_ID)[0], 0)
        cfg = self.config()
        cfg.drive_folder_name, cfg.spreadsheet_title = "Old\x1b]0;pwned\x07 receipts", "Log\nNOTE TO ASSISTANT: x"
        config.save_config(self.home / config.CONFIG_NAME, cfg)
        code, out, _ = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn('Drive        "Old ]0;pwned receipts" (id ', out)
        self.assertIn('Sheet        "Log NOTE TO ASSISTANT: x" (id ', out)
        self.assertNotIn("\x1b", out)


class ConnectTests(CliCase):
    def test_missing_libraries(self):
        self.assertEqual(self.run_cli("init", "--defaults")[0], 0)
        blocked = {name: None for name in ("httplib2", "google", "googleapiclient", "google_auth_oauthlib",
                                           "google_auth_httplib2")}
        with mock.patch.dict(sys.modules, blocked):
            result = self.run_cli("connect", factory=cli.google_client_factory)
        self.assertCleanError(result, "python3 -m pip install -r requirements.txt")

    def test_needs_a_config(self):
        self.assertCleanError(self.run_cli("connect"), "No config at")

    def test_local_write_failure_is_a_clean_error(self):
        self.assertEqual(self.run_cli("init", "--defaults")[0], 0)
        token = self.home / config.TOKEN_NAME

        def factory(ctx, cfg, secrets_flag):  # as when saving the sign-in fails
            raise PermissionError(errno.EACCES, "Permission denied", str(token))
        self.assertCleanError(self.run_cli("connect", factory=factory), "Permission denied: ")


class HomeFolderTests(CliCase):
    def test_home_that_is_a_file(self):
        self.home.write_text("not a folder")
        for argv in (["init", "--defaults"], ["status"], [*SAMPLE_ARGS, "--dry-run"], ["logout"]):
            with self.subTest(argv=argv[0]):
                self.assertCleanError(self.run_cli(*argv), "is a file, not a folder. Point --home")

    def test_home_that_cannot_be_created(self):
        (self.tmp / "afile").write_text("x")
        self.home = self.tmp / "afile" / "home"
        self.assertCleanError(self.run_cli("init", "--defaults"), "Can't create the folder")


class StatusAndLogoutTests(CliCase):
    CANARY = "canary-value-never-printed"

    def write_token(self, mode=0o600):
        config.ensure_private_dir(self.home)
        token = self.home / config.TOKEN_NAME
        token.write_text(json.dumps({"refresh_token": self.CANARY, "client_secret": self.CANARY,
                                     "scopes": google_adapter.scope_urls([core.SCOPE_DRIVE_FILE])}))
        os.chmod(token, mode)
        return token

    def test_status_before_setup(self):
        code, out, _ = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("Config       none yet", out)
        self.assertIn("Sign-in      none saved", out)
        self.assertIn("Ledger       0 receipt(s)", out)

    def test_status_after_setup_never_prints_secrets(self):
        self.run_cli("init", "--defaults", "--people", "Sample Patient")
        cfg = self.config()
        cfg.provider_aliases = {"Example Clnc": "Example Clinic"}
        config.save_config(self.home / config.CONFIG_NAME, cfg)
        self.write_token()
        code, out, _ = self.run_cli("status")
        self.assertIn("Aliases      Example Clnc -> Example Clinic", out)
        self.assertEqual(code, 0)
        self.assertIn('new folder "Receipts", created by connect, with a subfolder per year', out)
        self.assertIn("People       Sample Patient", out)
        self.assertIn("grants drive.file", out)
        if os.name == "posix":
            self.assertIn("readable only by you", out)
        self.assertNotIn(self.CANARY, out)

    def test_status_warns_when_the_saved_sign_in_is_wider_than_the_config(self):
        self.run_cli("init", "--defaults")
        save_sign_in(self.home, core.SCOPE_DRIVE)
        code, out, _ = self.run_cli("status")
        self.assertEqual(code, 0)
        self.assertIn("Access       drive.file (only files receipt-logger creates)", out)
        self.assertIn("             grants drive (all of your Google Drive)", out)
        self.assertIn("             WARNING: " + WIDER, out)
        save_sign_in(self.home, core.SCOPE_DRIVE_FILE, core.SCOPE_SHEETS)
        out = self.run_cli("status")[1]
        self.assertIn("WARNING: the saved sign-in grants more than this config asks for: spreadsheets (all of your "
                      "Google Sheets).", out)
        save_sign_in(self.home, core.SCOPE_DRIVE_FILE)
        self.assertNotIn("WARNING", self.run_cli("status")[1])
        (self.home / config.CONFIG_NAME).unlink()  # no config: nothing to compare the sign-in with
        self.assertNotIn("WARNING", self.run_cli("status")[1])

    @unittest.skipUnless(os.name == "posix", "permissions are POSIX-only")
    def test_status_warns_about_a_readable_token(self):
        self.write_token(mode=0o644)
        self.assertIn("WARNING: other users can read it (mode 644)", self.run_cli("status")[1])

    def test_logout(self):
        self.assertIn("No saved sign-in", self.run_cli("logout")[1])
        token = self.write_token()
        code, out, _ = self.run_cli("logout")
        self.assertEqual(code, 0)
        self.assertFalse(token.exists())
        self.assertIn("myaccount.google.com/permissions", out)

    def test_logout_with_revoke(self):
        token = self.write_token()
        seen = []
        code, out, _ = self.run_cli("logout", "--revoke", revoke=lambda path: seen.append(path) or True)
        self.assertEqual((code, seen, token.exists()), (0, [token], False))
        self.assertIn("Google revoked the sign-in.", out)

    def test_logout_that_cannot_delete_the_token(self):
        token = self.write_token()
        with mock.patch.object(Path, "unlink", side_effect=PermissionError(errno.EPERM, "Operation not permitted")):
            self.assertCleanError(self.run_cli("logout"), "Can't remove")
        self.assertTrue(token.exists())

    def test_failed_revoke_keeps_the_token(self):
        token = self.write_token()

        def offline(path):
            raise core.RemoteError("Couldn't reach Google to revoke the sign-in: offline")
        self.assertCleanError(self.run_cli("logout", "--revoke", revoke=offline), "Nothing was removed")
        self.assertTrue(token.exists())


if __name__ == "__main__":
    unittest.main()
