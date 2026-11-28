"""The Google adapter with fake services: API parameters, retries, errors, sign-in and revoking.

None of these tests need the Google client libraries or the network.
"""

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import fakes
from receipt_logger import config, core, google_adapter as ga


def setUpModule():
    fakes.block_network(unittest.addModuleCleanup)


class FakeRequest:
    def __init__(self, log, path, kwargs, response):
        self.log, self.path, self.kwargs, self.response = log, path, kwargs, response

    def execute(self, num_retries=0):
        self.log.append((self.path, self.kwargs, num_retries))
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


class FakeResource:
    """drive.files().list(q=...) style chains; calls with keyword arguments become requests."""

    def __init__(self, log, responses, prefix=""):
        self._log, self._responses, self._prefix = log, responses, prefix

    def __getattr__(self, name):
        path = f"{self._prefix}.{name}" if self._prefix else name

        def call(**kwargs):
            if not kwargs:
                return FakeResource(self._log, self._responses, path)
            response = self._responses.get(path, {})
            if isinstance(response, list):
                response = response.pop(0)
            return FakeRequest(self._log, path, kwargs, response)
        return call


class FakeHttpError(Exception):
    def __init__(self, status, reason=""):
        super().__init__(reason)
        self.status_code, self.reason = status, reason


class FakeRefreshError(Exception):
    pass


class FakeTransportError(Exception):
    pass


class ClientTests(unittest.TestCase):
    def make(self, drive=None, sheets=None, media=None):
        self.log = []
        self.media_calls = []

        def media_factory(path, mimetype, resumable):
            self.media_calls.append((path, mimetype, resumable))
            if media:
                raise media
            return "MEDIA"
        return ga.GoogleClient(FakeResource(self.log, drive or {}), FakeResource(self.log, sheets or {}),
                               http_error=FakeHttpError, refresh_error=FakeRefreshError,
                               transport_errors=(OSError,), media_upload=media_factory)

    def test_find_children_escapes_the_query(self):
        client = self.make(drive={"files.list": {"files": [{"id": "f1", "name": "x"}]}})
        self.assertEqual(client.find_children("root_id_123", "Sample's 2026\\", folder=True),
                         [{"id": "f1", "name": "x"}])
        path, kwargs, retries = self.log[0]
        self.assertEqual(path, "files.list")
        self.assertEqual(kwargs["q"], "'root_id_123' in parents and name = 'Sample\\'s 2026\\\\' and "
                                      "trashed = false and mimeType = 'application/vnd.google-apps.folder'")
        self.assertTrue(kwargs["supportsAllDrives"] and kwargs["includeItemsFromAllDrives"])
        self.assertEqual(retries, ga.READ_RETRIES)

    def test_creates_and_appends_are_never_retried(self):
        client = self.make(drive={"files.create": [{"id": "folder1"}, {"id": "folder2"}]},
                           sheets={"values.append": {"updates": {"updatedRange": "'Receipts'!A7:I7"}}})
        self.assertEqual(client.create_folder("Receipts"), "folder1")
        self.assertEqual(client.create_folder("2026", "folder1"), "folder2")
        self.assertEqual(client.append_row("sheet1", "'Receipts'!A1:I", ["2026-03-12", 125.0]), "'Receipts'!A7:I7")
        (_, first, r1), (_, second, r2), (path, append, r3) = self.log
        self.assertNotIn("parents", first["body"])
        self.assertEqual(second["body"]["parents"], ["folder1"])
        self.assertEqual((r1, r2, r3), (ga.NO_RETRY, ga.NO_RETRY, ga.NO_RETRY))
        self.assertEqual(path, "values.append")
        self.assertEqual((append["valueInputOption"], append["insertDataOption"]), ("USER_ENTERED", "INSERT_ROWS"))
        self.assertEqual(append["body"], {"values": [["2026-03-12", 125.0]]})

    def test_append_without_a_range_in_the_reply(self):
        self.assertEqual(self.make(sheets={"values.append": {}}).append_row("s", "'R'!A1:B", ["x"]), "")

    def test_read_values_asks_for_locale_independent_values(self):
        client = self.make(sheets={"values.get": [{"values": [["a"]]}, {}]})
        self.assertEqual(client.read_values("sheet1", "'Receipts'!A1:I"), [["a"]])
        self.assertEqual(client.read_values("sheet1", "'Receipts'!A1:I"), [])
        kwargs = self.log[0][1]
        self.assertEqual((kwargs["valueRenderOption"], kwargs["dateTimeRenderOption"]),
                         ("UNFORMATTED_VALUE", "SERIAL_NUMBER"))

    def test_write_header_is_raw(self):
        client = self.make()
        client.write_values("sheet1", "'Receipts'!A1", [["Date of service"]])
        self.assertEqual(self.log[0][1]["valueInputOption"], "RAW")

    def test_create_spreadsheet_is_one_call_that_is_never_retried(self):
        client = self.make(drive={"files.create": {"id": "s1"}})
        self.assertEqual(client.create_spreadsheet("Receipt log", "folder1"), "s1")
        (path, kwargs, retries), = self.log
        self.assertEqual((path, retries), ("files.create", ga.NO_RETRY))
        self.assertEqual(kwargs["body"], {"name": "Receipt log", "mimeType": ga.SHEET_MIME, "parents": ["folder1"]})

    def test_rename_tab_finds_the_tab_id(self):
        client = self.make(sheets={"get": {"sheets": [{"properties": {"sheetId": 3, "title": "Other"}},
                                                      {"properties": {"sheetId": 7, "title": "Sheet1"}}]}})
        client.rename_tab("s1", "Sheet1", "Receipts")
        self.assertEqual([p for p, _, _ in self.log], ["get", "batchUpdate"])
        rename = self.log[1][1]["body"]["requests"][0]["updateSheetProperties"]
        self.assertEqual(rename, {"properties": {"sheetId": 7, "title": "Receipts"}, "fields": "title"})
        with self.assertRaisesRegex(core.RemoteError, "no tab named 'Gone'"):
            client.rename_tab("s1", "Gone", "Receipts")

    def test_spreadsheet_info_and_get_file(self):
        client = self.make(drive={"files.get": {"id": "f", "name": "Receipts", "mimeType": core.FOLDER_MIME}},
                           sheets={"get": {"properties": {"title": "Log"},
                                           "sheets": [{"properties": {"title": "A"}}, {"properties": {"title": "B"}}]}})
        self.assertEqual(client.spreadsheet_info("s"), ("Log", ["A", "B"]))
        self.assertEqual(client.get_file("f")["name"], "Receipts")

    def test_upload_is_resumable_and_returns_the_view_link(self):
        link = "https://files.example.com/file1/view"
        client = self.make(drive={"files.create": {"id": "file1", "webViewLink": link}})
        self.assertEqual(client.upload(Path("r.pdf"), "name.pdf", "application/pdf", "year1"), ("file1", link))
        self.assertEqual(self.media_calls, [("r.pdf", "application/pdf", True)])
        path, kwargs, retries = self.log[0]
        self.assertEqual((kwargs["body"], kwargs["media_body"], kwargs["fields"], retries),
                         ({"name": "name.pdf", "parents": ["year1"]}, "MEDIA", "id, webViewLink", ga.READ_RETRIES))

    def test_unreadable_upload_file(self):
        client = self.make(media=PermissionError(13, "Permission denied"))
        with self.assertRaisesRegex(core.ReceiptError, "Permission denied"):
            client.upload(Path("r.pdf"), "n.pdf", "application/pdf", "p")
        self.assertEqual(self.log, [])

    def test_errors_become_readable_messages(self):
        client = self.make(drive={"files.list": FakeHttpError(404, "File not found: root.")})
        with self.assertRaises(core.RemoteError) as ctx:
            client.find_children("root_id_123", "2026")
        text = str(ctx.exception)
        self.assertIn("Google refused to search the Drive folder: HTTP 404 (File not found: root.).", text)
        self.assertIn("drive.file access", text)
        client = self.make(sheets={"values.get": OSError("timed out")})
        with self.assertRaisesRegex(core.RemoteError, "Couldn't reach Google to read the sheet: timed out"):
            client.read_values("s", "'R'!A1:B")

    def test_sign_in_revoked_while_in_use(self):
        # The libraries try to refresh on a 401; if access was revoked, the refresh fails.
        client = self.make(sheets={"values.get": FakeRefreshError("invalid_grant")})
        with self.assertRaises(core.RemoteError) as ctx:
            client.read_values("s", "'R'!A1:B")
        self.assertIn("expired or was revoked. Run logout, then connect", str(ctx.exception))

    def test_http_error_text(self):
        resp_only = SimpleNamespace(resp=SimpleNamespace(status=403), reason="")
        self.assertTrue(ga.http_error_text(resp_only).startswith("HTTP 403. If Google says an API is disabled"))
        self.assertIn("Run logout, then connect", ga.http_error_text(SimpleNamespace(status_code=401, reason="")))
        self.assertEqual(ga.http_error_text(SimpleNamespace(status_code=418, reason="teapot")), "HTTP 418 (teapot).")
        self.assertEqual(ga.http_error_text(Exception("x")), "an error.")

    def test_drive_quote(self):
        self.assertEqual(ga.drive_quote("a'b\\c"), "a\\'b\\\\c")


class FakeCreds:
    def __init__(self, info, g):
        self.info, self.g = dict(info), g
        self.valid = bool(info.get("valid"))
        self.refresh_token = info.get("refresh_token")

    def refresh(self, request):
        self.g.refresh_requests.append(request)
        if self.g.refresh_error:
            raise self.g.refresh_error
        self.valid = True
        self.info["refreshed"] = True

    def to_json(self):
        return json.dumps(self.info)


def fake_google(flow_error=None, refresh_error=None):
    g = SimpleNamespace(refresh_requests=[], refresh_error=refresh_error, flows=[], RefreshError=FakeRefreshError,
                        TransportError=FakeTransportError)

    def from_info(info):
        if "client_id" not in info:
            raise ValueError("missing client_id")
        return FakeCreds(info, g)

    class Flow:
        def __init__(self, path, scopes):
            self.path, self.scopes, self.kwargs = path, scopes, None
            g.flows.append(self)

        @classmethod
        def from_client_secrets_file(cls, path, scopes):
            return cls(path, scopes)

        def run_local_server(self, **kwargs):
            self.kwargs = kwargs
            if flow_error:
                raise flow_error
            return FakeCreds({"client_id": "c", "refresh_token": "new", "scopes": self.scopes, "valid": True}, g)

    g.Credentials = SimpleNamespace(from_authorized_user_info=from_info)
    g.InstalledAppFlow = Flow
    g.Request = lambda http: ("request", http)
    g.httplib2 = SimpleNamespace(Http=lambda timeout: ("http", timeout))
    return g


class SignInTests(unittest.TestCase):
    SCOPES = [core.SCOPE_DRIVE_FILE]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.token = self.home / config.TOKEN_NAME
        self.secrets = Path(tmp.name) / "client.json"
        self.secrets.write_text(json.dumps({"installed": {"client_id": "c", "client_secret": "s"}}))
        self.lines = []
        self.secret_lookups = 0

    def find_secrets(self):
        self.secret_lookups += 1
        return self.secrets

    def save_token(self, **info):
        self.home.mkdir(parents=True, exist_ok=True)
        self.token.write_text(json.dumps(info))

    def sign_in(self, g, scopes=None):
        return ga.get_credentials(g, self.token, self.find_secrets, scopes or self.SCOPES, self.lines.append)

    def test_valid_saved_sign_in_is_used(self):
        self.save_token(client_id="c", refresh_token="r", scopes=self.SCOPES, valid=True)
        g = fake_google()
        creds = self.sign_in(g)
        self.assertTrue(creds.valid)
        self.assertEqual((g.flows, self.secret_lookups), ([], 0))

    def test_first_sign_in_saves_an_owner_only_token(self):
        g = fake_google()
        creds = self.sign_in(g)
        self.assertEqual(json.loads(self.token.read_text())["refresh_token"], "new")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.token.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.home.stat().st_mode), 0o700)
        flow = g.flows[0]
        self.assertEqual((flow.path, flow.scopes), (str(self.secrets), ga.scope_urls(self.SCOPES)))
        self.assertTrue(flow.scopes[0].endswith("/auth/drive.file"))
        self.assertEqual((flow.kwargs["port"], flow.kwargs["timeout_seconds"]), (0, ga.SIGN_IN_TIMEOUT))
        self.assertTrue(creds.valid)
        self.assertIn("drive.file", self.lines[0])

    def test_narrower_saved_sign_in_means_signing_in_again(self):
        self.save_token(client_id="c", refresh_token="r", scopes=[core.SCOPE_DRIVE_FILE], valid=True)
        g = fake_google()
        self.sign_in(g, scopes=[core.SCOPE_DRIVE])
        self.assertEqual(len(g.flows), 1)
        self.assertIn("doesn't cover", self.lines[0])

    def test_expired_sign_in_is_refreshed_with_a_timeout(self):
        self.save_token(client_id="c", refresh_token="r", scopes=self.SCOPES, valid=False)
        g = fake_google()
        self.sign_in(g)
        self.assertEqual(g.refresh_requests, [("request", ("http", ga.HTTP_TIMEOUT))])
        self.assertTrue(json.loads(self.token.read_text())["refreshed"])
        self.assertEqual(g.flows, [])

    def test_revoked_sign_in_falls_back_to_the_browser(self):
        self.save_token(client_id="c", refresh_token="r", scopes=self.SCOPES)
        g = fake_google(refresh_error=FakeRefreshError("invalid_grant"))
        self.sign_in(g)
        self.assertEqual(len(g.flows), 1)
        self.assertIn("expired or was revoked", self.lines[0])

    def test_incomplete_token_falls_back_to_the_browser(self):
        self.save_token(refresh_token="r", scopes=self.SCOPES)
        g = fake_google()
        self.sign_in(g)
        self.assertEqual(len(g.flows), 1)
        self.assertIn("incomplete", self.lines[0])

    def test_offline_refresh_is_a_clear_error(self):
        self.save_token(client_id="c", refresh_token="r", scopes=self.SCOPES)
        with self.assertRaisesRegex(core.RemoteError, "Couldn't reach Google to refresh"):
            self.sign_in(fake_google(refresh_error=FakeTransportError("offline")))

    def test_permission_left_unticked_on_the_consent_screen(self):
        warning = Warning('Scope has changed from "a" to "b".')
        warning.old_scope, warning.new_scope = ga.scope_urls([core.SCOPE_DRIVE_FILE, core.SCOPE_SHEETS]), \
            ga.scope_urls([core.SCOPE_DRIVE_FILE])
        with self.assertRaises(core.RemoteError) as ctx:
            self.sign_in(fake_google(flow_error=warning), scopes=[core.SCOPE_DRIVE_FILE, core.SCOPE_SHEETS])
        self.assertIn("not granted: spreadsheets", str(ctx.exception))
        self.assertIn("tick every permission", str(ctx.exception))
        self.assertFalse(self.token.exists())
        self.assertIn("different access", ga.scope_change_text(Warning("x"), []))
        wider = Warning("x")
        wider.new_scope = ga.scope_urls([core.SCOPE_DRIVE])  # covers drive.file, so nothing is missing
        self.assertIn("asked for (drive (all of your Google Drive))",
                      ga.scope_change_text(wider, [core.SCOPE_DRIVE_FILE]))

    def test_unfinished_browser_sign_in(self):
        with self.assertRaisesRegex(core.RemoteError, "didn't finish .AttributeError.*5 minutes"):
            self.sign_in(fake_google(flow_error=AttributeError("'NoneType' object has no attribute 'replace'")))
        self.assertFalse(self.token.exists())

    def test_bad_client_file_stops_before_the_browser(self):
        self.secrets.write_text(json.dumps({"web": {}}))
        g = fake_google()
        with self.assertRaisesRegex(config.ConfigError, "web app client"):
            self.sign_in(g)
        self.assertEqual(g.flows, [])


class RevokeTests(unittest.TestCase):
    ACCESS, REFRESH = "fake-access-1", "fake/refresh-1"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.token = Path(tmp.name) / "token.json"
        self.token.write_text(json.dumps(dict(token=self.ACCESS, refresh_token=self.REFRESH)))
        self.requests = []

    def opener(self, response=None, error=None):
        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def open_(request, timeout):
            self.requests.append((request, timeout))
            if error:
                raise error
            return response or Response()
        return open_

    def test_revoke_posts_the_refresh_token(self):
        self.assertTrue(ga.revoke_token(self.token, self.opener()))
        request, timeout = self.requests[0]
        self.assertEqual((request.full_url, request.get_method(), timeout), (ga.REVOKE_URL, "POST", 15))
        self.assertEqual(request.data, b"token=fake%2Frefresh-1")

    def test_already_invalid(self):
        err = urllib.error.HTTPError(ga.REVOKE_URL, 400, "Bad Request", {}, None)
        self.assertFalse(ga.revoke_token(self.token, self.opener(error=err)))

    def test_failures(self):
        err = urllib.error.HTTPError(ga.REVOKE_URL, 503, "Unavailable", {}, None)
        with self.assertRaisesRegex(core.RemoteError, "HTTP 503"):
            ga.revoke_token(self.token, self.opener(error=err))
        with self.assertRaisesRegex(core.RemoteError, "Couldn't reach Google to revoke"):
            ga.revoke_token(self.token, self.opener(error=urllib.error.URLError("no route")))

    def test_nothing_to_revoke(self):
        self.token.write_text(json.dumps({"scopes": []}))
        self.assertFalse(ga.revoke_token(self.token, self.opener()))
        self.assertEqual(self.requests, [])


class LazyImportTests(unittest.TestCase):
    GOOGLE = ("httplib2", "google", "googleapiclient", "google_auth_oauthlib", "google_auth_httplib2")

    def test_missing_libraries_give_install_instructions(self):
        with mock.patch.dict(sys.modules, {name: None for name in self.GOOGLE}):
            with self.assertRaisesRegex(config.ConfigError, "pip install -r requirements.txt"):
                ga.load_google()

    def test_importing_the_package_does_not_import_google_libraries(self):
        code = ("import sys\n"
                "before = set(sys.modules)\n"
                "import receipt_logger.cli, receipt_logger.core, receipt_logger.config, "
                "receipt_logger.google_adapter\n"
                f"roots = {self.GOOGLE!r}\n"
                "print(sorted(m for m in set(sys.modules) - before if m.split('.')[0] in roots))\n")
        result = subprocess.run([sys.executable, "-c", code], cwd=str(fakes.REPO), capture_output=True,
                                text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "[]")


if __name__ == "__main__":
    unittest.main()
