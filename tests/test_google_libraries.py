"""The adapter against the real Google client libraries, with recorded HTTP instead of the network.

These tests check that every call uses parameter names the real Drive v3 and
Sheets v4 APIs accept (the libraries validate them against their bundled
discovery documents). They are skipped when the libraries are not installed.
"""

import json
import tempfile
import unittest
import urllib.parse
import warnings
from pathlib import Path

import fakes
from receipt_logger import config, core, google_adapter as ga

try:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        from googleapiclient.discovery import build
        from googleapiclient.http import HttpMockSequence
    HAVE_LIBRARIES = True
except ImportError:
    HAVE_LIBRARIES = False


def setUpModule():
    fakes.block_network(unittest.addModuleCleanup)


def ok(body):
    return ({"status": "200"}, json.dumps(body))


@unittest.skipUnless(HAVE_LIBRARIES, "Google client libraries not installed (pip install -r requirements.txt)")
class RealLibraryTests(unittest.TestCase):
    def client(self, responses):
        self.http = HttpMockSequence(responses)
        g = ga.load_google()
        drive = build("drive", "v3", http=self.http, cache_discovery=False, static_discovery=True)
        sheets = build("sheets", "v4", http=self.http, cache_discovery=False, static_discovery=True)
        return ga.GoogleClient(drive, sheets.spreadsheets(), http_error=g.HttpError, refresh_error=g.RefreshError,
                               transport_errors=(g.TransportError, g.httplib2.HttpLib2Error, OSError),
                               media_upload=g.MediaFileUpload)

    def request(self, index):
        uri, method, body, headers = self.http.request_sequence[index]
        parsed = urllib.parse.urlparse(uri)
        return parsed.path, urllib.parse.parse_qs(parsed.query), method, body

    def test_find_children(self):
        client = self.client([ok({"files": [{"id": "y1", "name": "2026", "mimeType": core.FOLDER_MIME}]})])
        self.assertEqual(client.find_children("root1234567", "2026", folder=True)[0]["id"], "y1")
        path, query, method, _ = self.request(0)
        self.assertEqual((path, method), ("/drive/v3/files", "GET"))
        self.assertIn("'root1234567' in parents and name = '2026'", query["q"][0])
        self.assertEqual(query["supportsAllDrives"], ["true"])
        self.assertEqual(query["includeItemsFromAllDrives"], ["true"])

    def test_read_and_append(self):
        client = self.client([ok({"values": [["Date of service"]]}),
                              ok({"updates": {"updatedRange": "'Receipts'!A2:C2"}})])
        self.assertEqual(client.read_values("sheet1234567", "'Receipts'!A1:I"), [["Date of service"]])
        self.assertEqual(client.append_row("sheet1234567", "'Receipts'!A1:I", ["2026-03-12", "'=x", 125.0]),
                         "'Receipts'!A2:C2")
        path, query, _, _ = self.request(0)
        self.assertEqual(urllib.parse.unquote(path), "/v4/spreadsheets/sheet1234567/values/'Receipts'!A1:I")
        self.assertEqual((query["valueRenderOption"], query["dateTimeRenderOption"]),
                         (["UNFORMATTED_VALUE"], ["SERIAL_NUMBER"]))
        path, query, method, body = self.request(1)
        self.assertTrue(path.endswith(":append"))
        self.assertEqual((method, query["valueInputOption"], query["insertDataOption"]),
                         ("POST", ["USER_ENTERED"], ["INSERT_ROWS"]))
        self.assertEqual(json.loads(body), {"values": [["2026-03-12", "'=x", 125.0]]})

    def test_create_spreadsheet_rename_tab_and_header(self):
        client = self.client([ok({"id": "sheet1234567"}),
                              ok({"properties": {"title": "Receipt log"},
                                  "sheets": [{"properties": {"title": "Sheet1"}}]}),
                              ok({"sheets": [{"properties": {"sheetId": 0, "title": "Sheet1"}}]}),
                              ok({}), ok({})])
        self.assertEqual(client.create_spreadsheet("Receipt log", "folder1234567"), "sheet1234567")
        self.assertEqual(client.spreadsheet_info("sheet1234567"), ("Receipt log", ["Sheet1"]))
        client.rename_tab("sheet1234567", "Sheet1", "Receipts")
        client.write_values("sheet1234567", "'Receipts'!A1", [core.header_row(core.DEFAULT_COLUMNS)])
        _, _, _, body = self.request(0)
        self.assertEqual(json.loads(body), {"name": "Receipt log", "mimeType": ga.SHEET_MIME,
                                            "parents": ["folder1234567"]})
        path, _, _, body = self.request(3)
        self.assertTrue(path.endswith(":batchUpdate"))
        rename = json.loads(body)["requests"][0]["updateSheetProperties"]
        self.assertEqual(rename, {"properties": {"sheetId": 0, "title": "Receipts"}, "fields": "title"})
        path, query, method, body = self.request(4)
        self.assertEqual((method, query["valueInputOption"]), ("PUT", ["RAW"]))
        self.assertEqual(json.loads(body)["values"][0][0], "Date of service")

    def test_resumable_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = fakes.write_file(Path(tmp))
            link = "https://files.example.com/file1234567/view"
            client = self.client([({"status": "200", "location": "https://upload.example.invalid/session"}, ""),
                                  ok({"id": "file1234567", "webViewLink": link})])
            self.assertEqual(client.upload(path, "receipt.pdf", "application/pdf", "year1234567"),
                             ("file1234567", link))
        _, query, method, body = self.request(0)
        self.assertEqual((method, query["uploadType"]), ("POST", ["resumable"]))
        self.assertEqual(json.loads(body), {"name": "receipt.pdf", "parents": ["year1234567"]})
        self.assertEqual(self.http.request_sequence[1][0], "https://upload.example.invalid/session")

    def test_http_errors_are_readable(self):
        client = self.client([({"status": "404"}, json.dumps({"error": {"code": 404, "message": "File not found."}}))])
        with self.assertRaisesRegex(core.RemoteError, r"HTTP 404 \(File not found.\)\. Not found, or not visible"):
            client.get_file("folder1234567")

    def test_saved_sign_in_loads_without_the_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / "token.json"
            fake = "not-a-real-value"
            token.write_text(json.dumps(dict(
                token=fake, refresh_token=fake, client_id="id.apps.example", client_secret=fake,
                scopes=ga.scope_urls([core.SCOPE_DRIVE_FILE]), expiry="2099-01-01T00:00:00Z")))

            def no_secrets():
                raise AssertionError("a valid saved sign-in should not need the client file")
            g = ga.load_google()
            creds = ga.get_credentials(g, token, no_secrets, [core.SCOPE_DRIVE_FILE], lambda s: None)
            self.assertTrue(creds.valid)
            client = ga.GoogleClient.from_credentials(g, creds)
            self.assertIsInstance(client, ga.GoogleClient)
            self.assertIs(client._refresh_error, g.RefreshError)
            self.assertEqual(config.token_scopes(token), [core.SCOPE_DRIVE_FILE])


if __name__ == "__main__":
    unittest.main()
