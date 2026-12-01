"""Local files: paths, atomic owner-only writes, config validation, ledger, OAuth client file."""

import json
import os
import stat
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from receipt_logger import config, core, google_adapter

POSIX = os.name == "posix"


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class PathTests(unittest.TestCase):
    def test_default_home(self):
        home = Path("/opt/example-home")
        self.assertEqual(config.default_home({}, "linux", home), home / ".config" / "receipt-logger")
        self.assertEqual(config.default_home({"XDG_CONFIG_HOME": "/cfg"}, "darwin", home),
                         Path("/cfg/receipt-logger"))
        self.assertEqual(config.default_home({"APPDATA": "D:/AppData/Roaming"}, "win32", home),
                         Path("D:/AppData/Roaming/receipt-logger"))

    def test_resolve_home_precedence(self):
        env = {config.ENV_HOME: "/from/env", "XDG_CONFIG_HOME": "/cfg"}
        self.assertEqual(config.resolve_home("/from/flag", env), Path("/from/flag"))
        self.assertEqual(config.resolve_home(None, env), Path("/from/env"))
        self.assertEqual(config.resolve_home(None, {"XDG_CONFIG_HOME": "/cfg"}), Path("/cfg/receipt-logger"))

    def test_display_path_hides_the_home_folder(self):
        home = Path("/opt/example-home")
        self.assertEqual(config.display_path(home / ".config" / "x.json", home), str(Path("~/.config/x.json")))
        self.assertEqual(config.display_path(Path("/etc/x"), home), str(Path("/etc/x")))
        self.assertEqual(config.display_path(Path("relative/x"), home), str(Path("relative/x")))


class FileWriteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_atomic_write_is_owner_only_and_leaves_no_temp_files(self):
        path = self.dir / "token.json"
        config.atomic_write_text(path, "first")
        config.atomic_write_text(path, "second")
        self.assertEqual(path.read_text(), "second")
        self.assertEqual(os.listdir(self.dir), ["token.json"])
        if POSIX:
            self.assertEqual(mode(path), 0o600)

    def test_failed_write_keeps_the_old_file(self):
        path = self.dir / "config.json"
        path.write_text("old")
        with mock.patch.object(config.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                config.atomic_write_text(path, "new")
        self.assertEqual(path.read_text(), "old")
        self.assertEqual(os.listdir(self.dir), ["config.json"])

    @unittest.skipUnless(POSIX, "permissions are POSIX-only")
    def test_private_dir(self):
        new = self.dir / "a" / "b"
        config.ensure_private_dir(new)
        self.assertEqual(mode(new), 0o700)
        existing = self.dir / "shared"
        existing.mkdir()
        os.chmod(existing, 0o755)
        config.ensure_private_dir(existing)
        self.assertEqual(mode(existing), 0o755)  # someone else's folder is left alone

    def test_read_json_errors(self):
        bad = self.dir / "bad.json"
        bad.write_text("{not json")
        with self.assertRaisesRegex(config.ConfigError, "not valid JSON .line 1"):
            config.read_json(bad, "config")
        with self.assertRaises(FileNotFoundError):
            config.read_json(self.dir / "missing.json", "config")


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "home" / "config.json"

    def test_defaults_round_trip(self):
        cfg = config.Config(people=["Sample Patient"], provider_aliases={"example clnc": "Example Clinic"})
        config.save_config(self.path, cfg)
        loaded = config.load_config(self.path)
        self.assertEqual(loaded.to_dict(), cfg.to_dict())
        self.assertEqual(loaded.range.a1(), "'Receipts'!A1:I")
        if POSIX:
            self.assertEqual(mode(self.path), 0o600)
            self.assertEqual(mode(self.path.parent), 0o700)

    def test_column_names_are_tidied(self):
        cfg = config.Config.from_dict({"columns": [" service_date", "provider ", "amount", "link"],
                                       "sheet_range": "Log!A:D"})
        self.assertEqual(cfg.columns, ["service_date", "provider", "amount", "link"])

    def test_invalid_settings(self):
        cases = [
            ([], "JSON object"),
            ({"colour": "blue"}, "Unknown setting"),
            ({"version": 2}, "version 2"),
            ({"drive_folder_id": "short"}, "Google Drive folder id"),
            ({"drive_folder_name": None}, "drive_folder_name"),
            ({"spreadsheet_title": 7}, "must be text"),
            ({"sheet_range": "Receipts!A:C"}, "don't fit"),
            ({"sheet_range": 5}, "must be text"),
            ({"columns": "provider"}, "list of field names"),
            ({"categories": []}, "can't be empty"),
            ({"people": ["Sample Patient", "sample  patient"]}, "same name twice"),
            ({"people": [""]}, "list of names"),
            ({"provider_aliases": {"x": ""}}, "provider_aliases"),
            ({"year_folders": "yes"}, "true or false"),
            ({"scopes": ["https://example.com/scope"]}, "scopes"),
            ({"scopes": [core.SCOPE_SHEETS]}, "Drive scope"),
        ]
        for data, message in cases:
            with self.subTest(data=data):
                with self.assertRaisesRegex(config.ConfigError, message):
                    config.Config.from_dict(data)

    def test_load_messages(self):
        with self.assertRaisesRegex(config.ConfigError, "No config at .* init"):
            config.load_config(self.path)
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"year_folders": 1}))
        with self.assertRaisesRegex(config.ConfigError, "is not valid: 'year_folders'"):
            config.load_config(self.path)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "ledger.json"

    def test_append_and_load(self):
        self.assertEqual(config.load_ledger(self.path), [])
        now = datetime(2026, 3, 12, 15, 30, 5, 123, tzinfo=timezone.utc)
        config.append_ledger(self.path, {"sha256": "a"}, now=now)
        config.append_ledger(self.path, {"sha256": "b"}, now=now)
        entries = config.load_ledger(self.path)
        self.assertEqual([e["sha256"] for e in entries], ["a", "b"])
        self.assertEqual(entries[0]["logged_at"], "2026-03-12T15:30:05+00:00")
        self.assertEqual(config.ledger_records(entries)[0]["where"], config.LEDGER_WHERE)

    def test_bad_ledger(self):
        self.path.write_text(json.dumps([1, 2]))
        with self.assertRaisesRegex(config.ConfigError, "Move it aside"):
            config.load_ledger(self.path)


class ClientSecretsTests(unittest.TestCase):
    CANARY = "canary-value-that-must-never-be-printed"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)

    def write(self, name, data):
        path = self.home / name
        path.write_text(json.dumps(data))
        return path

    def test_lookup_order(self):
        flag = self.write("flag.json", {})
        env = self.write("env.json", {})
        default = self.write(config.CLIENT_NAME, {})
        environ = {config.ENV_CLIENT_SECRETS: str(env)}
        self.assertEqual(config.find_client_secrets(str(flag), environ, self.home), flag)
        self.assertEqual(config.find_client_secrets(None, environ, self.home), env)
        self.assertEqual(config.find_client_secrets(None, {}, self.home), default)

    def test_missing(self):
        with self.assertRaisesRegex(config.ConfigError, "--client-secrets PATH"):
            config.find_client_secrets(None, {}, self.home)
        with self.assertRaisesRegex(config.ConfigError, "not found"):
            config.find_client_secrets(str(self.home / "nope.json"), {}, self.home)

    def test_kinds_of_file(self):
        ok = self.write("ok.json", {"installed": {"client_id": "id", "client_secret": self.CANARY}})
        config.check_client_secrets(ok)
        cases = [({"web": {"client_id": "id", "client_secret": self.CANARY}}, "web app client"),
                 ({"type": "service_account", "private_key": self.CANARY}, "service account key"),
                 ({"installed": {"client_id": "id"}}, "missing its client id or secret"),
                 (["x"], "not a Google OAuth client file")]
        for data, message in cases:
            with self.subTest(message=message):
                path = self.write("c.json", data)
                with self.assertRaisesRegex(config.ConfigError, message) as ctx:
                    config.check_client_secrets(path)
                self.assertNotIn(self.CANARY, str(ctx.exception))


class TokenScopeTests(unittest.TestCase):
    def test_token_scopes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token.json"
            self.assertEqual(config.token_scopes(path), [])
            urls = google_adapter.scope_urls([core.SCOPE_DRIVE_FILE, core.SCOPE_DRIVE, core.SCOPE_SHEETS])
            path.write_text(json.dumps({"scopes": urls[:1], "refresh_token": "r"}))
            self.assertEqual(config.token_scopes(path), [core.SCOPE_DRIVE_FILE])
            path.write_text(json.dumps({"scopes": " ".join(urls[1:])}))
            self.assertEqual(config.token_scopes(path), [core.SCOPE_DRIVE, core.SCOPE_SHEETS])
            path.write_text("garbage")
            self.assertEqual(config.token_scopes(path), [])

    def test_scopes_covered(self):
        f, d, s = core.SCOPE_DRIVE_FILE, core.SCOPE_DRIVE, core.SCOPE_SHEETS
        self.assertTrue(config.scopes_covered([f], [f]))
        self.assertTrue(config.scopes_covered([d], [f, s]))
        self.assertTrue(config.scopes_covered([f, s], [f]))
        self.assertFalse(config.scopes_covered([f], [f, s]))
        self.assertFalse(config.scopes_covered([f, s], [d]))
        self.assertFalse(config.scopes_covered([], [f]))
        self.assertTrue(config.scopes_covered(google_adapter.scope_urls([d]), [f, s]))

    def test_extra_scopes_are_what_a_sign_in_grants_beyond_the_config(self):
        f, d, s = core.SCOPE_DRIVE_FILE, core.SCOPE_DRIVE, core.SCOPE_SHEETS
        self.assertEqual(config.extra_scopes([f], [f]), [])
        self.assertEqual(config.extra_scopes([d], [f]), [d])
        self.assertEqual(config.extra_scopes([d], [f, s]), [d])
        self.assertEqual(config.extra_scopes([f, s], [f]), [s])
        self.assertEqual(config.extra_scopes([f, s], [d]), [], "full Drive access covers both")
        self.assertEqual(config.extra_scopes([f], [f, s]), [], "a narrower sign-in has nothing extra")
        self.assertEqual(config.extra_scopes(google_adapter.scope_urls([d, d, f]), [f]), [d], "full names, once each")
        self.assertEqual(config.extra_scopes([], [f]), [])


if __name__ == "__main__":
    unittest.main()
