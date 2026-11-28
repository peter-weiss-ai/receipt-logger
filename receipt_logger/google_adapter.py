"""Thin adapter between receipt-logger and the Google Drive and Sheets APIs.

The Google client libraries are imported inside load_google(), never when this
module is imported, so the rest of the package (and its tests) needs only the
standard library. Everything that decides what to upload or log lives in
core.py; this module only turns those decisions into API calls.
"""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Optional, Sequence

from . import config, core

SHEET_MIME = "application/vnd.google-apps.spreadsheet"
SCOPE_URL = "https://www.googleapis.com/auth/{}"  # the standard form of Google OAuth scopes
HTTP_TIMEOUT = 60       # seconds allowed for any single request to Google
READ_RETRIES = 3        # for reads, renames and resumable uploads, which are safe to repeat
NO_RETRY = 0            # for appends and creates: a retry after a lost reply would add a second copy
SIGN_IN_TIMEOUT = 300   # seconds to finish signing in in the browser
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
SIGN_IN_AGAIN = "Run logout, then connect, to sign in again."

_HINTS = {
    401: "The saved sign-in is no longer valid. " + SIGN_IN_AGAIN,
    403: "If Google says an API is disabled or hasn't been used in the project, enable it in Google Cloud "
         "Console, wait a minute and run the same command again. Otherwise the sign-in doesn't allow "
         "this: run status to see the access it grants.",
    404: "Not found, or not visible to receipt-logger. With drive.file access it can only see "
         "the folder, sheet and files it created through your Google Cloud project.",
    429: "Google is limiting requests. Wait a minute and try again.",
}


def load_google() -> SimpleNamespace:
    """Import the Google client libraries, or explain how to install them."""
    with warnings.catch_warnings():
        # Old Python versions make these libraries print end-of-life warnings on import.
        warnings.simplefilter("ignore")
        try:
            import httplib2
            from google.auth.exceptions import RefreshError, TransportError
            from google.oauth2.credentials import Credentials
            from google_auth_httplib2 import AuthorizedHttp, Request
            from google_auth_oauthlib.flow import InstalledAppFlow
            from googleapiclient.discovery import build
            from googleapiclient.errors import HttpError
            from googleapiclient.http import MediaFileUpload
        except ImportError as exc:
            missing = getattr(exc, "name", None) or "a Google client library"
            raise config.ConfigError(
                f"Connecting to Google needs the Google client libraries, and {missing} is not "
                f"installed. Install them with: {config.INSTALL_HINT}") from None
    return SimpleNamespace(
        httplib2=httplib2, RefreshError=RefreshError, TransportError=TransportError,
        Credentials=Credentials, AuthorizedHttp=AuthorizedHttp, Request=Request,
        InstalledAppFlow=InstalledAppFlow, build=build, HttpError=HttpError,
        MediaFileUpload=MediaFileUpload,
    )


# ---------- sign-in ----------

def scope_urls(scopes: Sequence[str]) -> list:
    """Full OAuth scope URLs for short names such as drive.file."""
    return [SCOPE_URL.format(config.short_scope(s)) for s in scopes]


def save_token(path: Path, creds) -> None:
    config.ensure_private_dir(path.parent)
    config.atomic_write_text(path, creds.to_json(), 0o600)


def get_credentials(g, token_path: Path, find_secrets: Callable[[], Path], scopes: Sequence[str],
                    say: Callable[[str], None]):
    """Load the saved sign-in, refresh it, or sign in again in the browser."""
    creds = None
    if token_path.exists():
        if config.scopes_covered(config.token_scopes(token_path), list(scopes)):
            info = config.read_json(token_path, "saved sign-in")
            try:
                creds = g.Credentials.from_authorized_user_info(info)
            except (ValueError, TypeError, KeyError, AttributeError):
                say("The saved sign-in is incomplete, so you need to sign in again.")
        else:
            say("The saved sign-in can't be read or doesn't cover the access this config needs, "
                "so you need to sign in again.")
    if creds is not None and creds.valid:
        return creds
    if creds is not None and creds.refresh_token:
        try:
            creds.refresh(g.Request(g.httplib2.Http(timeout=HTTP_TIMEOUT)))
            save_token(token_path, creds)
            return creds
        except g.RefreshError:
            say("The saved Google sign-in expired or was revoked, so you need to sign in again.")
        except g.TransportError as exc:
            raise core.RemoteError(f"Couldn't reach Google to refresh the sign-in: {exc}") from None

    secrets = find_secrets()
    config.check_client_secrets(secrets)
    flow = g.InstalledAppFlow.from_client_secrets_file(str(secrets), scopes=scope_urls(scopes))
    say("Opening your browser to sign in to Google. Access requested: " + core.describe_scopes(scopes))
    try:
        creds = flow.run_local_server(
            port=0, open_browser=True, timeout_seconds=SIGN_IN_TIMEOUT,
            authorization_prompt_message="If the browser doesn't open, visit this address:\n{url}\n",
            success_message="receipt-logger is signed in. You can close this tab.")
    except Warning as exc:  # oauthlib raises a bare Warning when Google grants other scopes than asked
        raise core.RemoteError(scope_change_text(exc, scopes)) from None
    except Exception as exc:  # the flow raises unrelated types, including on timeout
        raise core.RemoteError(f"Google sign-in didn't finish ({type(exc).__name__}). Run the command again "
                               f"and approve access in the browser within {SIGN_IN_TIMEOUT // 60} minutes.") from None
    save_token(token_path, creds)
    say(f"Saved the sign-in to {config.display_path(token_path)} (readable only by you).")
    return creds


def scope_change_text(exc: BaseException, wanted: Sequence[str]) -> str:
    """Explain a sign-in that finished with different access than receipt-logger asked for."""
    granted = getattr(exc, "new_scope", None) or []
    if isinstance(granted, str):
        granted = granted.split()
    have = sorted({config.short_scope(s) for s in granted if isinstance(s, str)})
    missing = [s for s in map(config.short_scope, wanted) if not config.scopes_covered(have, [s])]
    if missing:
        return ("Google sign-in finished without all the access receipt-logger needs (not granted: "
                f"{core.describe_scopes(missing)}). Run the command again and tick every permission on "
                "Google's consent screen. Nothing was saved.")
    return ("Google sign-in returned different access than receipt-logger asked for "
            f"({core.describe_scopes(have) or 'none'}). Run the command again. Nothing was saved.")


def open_client(home: Path, find_secrets: Callable[[], Path], scopes: Sequence[str],
                say: Callable[[str], None]) -> "GoogleClient":
    g = load_google()
    creds = get_credentials(g, home / config.TOKEN_NAME, find_secrets, scopes, say)
    return GoogleClient.from_credentials(g, creds)


def revoke_token(token_path: Path, opener: Optional[Callable] = None, timeout: float = 15) -> bool:
    """Ask Google to revoke the saved sign-in. True if revoked, False if it was already invalid."""
    info = config.read_json(token_path, "saved sign-in")
    token = (info.get("refresh_token") or info.get("token")) if isinstance(info, dict) else None
    if not token:
        return False
    data = urllib.parse.urlencode({"token": token}).encode("ascii")
    request = urllib.request.Request(REVOKE_URL, data=data, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    opener = opener or urllib.request.urlopen
    try:
        with opener(request, timeout=timeout) as response:
            return 200 <= response.status < 300
    except urllib.error.HTTPError as exc:
        if exc.code == 400:  # Google's answer for a token that is already invalid
            return False
        raise core.RemoteError(f"Google couldn't revoke the sign-in (HTTP {exc.code}).") from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise core.RemoteError(f"Couldn't reach Google to revoke the sign-in: {reason}") from None


# ---------- Drive and Sheets calls ----------

def drive_quote(text: str) -> str:
    """Escape a value for a single-quoted string in a Drive search query."""
    return str(text).replace("\\", "\\\\").replace("'", "\\'")


def http_error_text(exc: BaseException) -> str:
    status = getattr(exc, "status_code", None) or getattr(getattr(exc, "resp", None), "status", None)
    try:
        status = int(status)
    except (TypeError, ValueError):
        status = None
    reason = str(getattr(exc, "reason", "") or "").strip()
    text = f"HTTP {status}" if status else "an error"
    if reason:
        text += f" ({reason})"
    hint = _HINTS.get(status) if status else None
    return f"{text}. {hint}" if hint else text + "."


class GoogleClient:
    """The handful of Drive and Sheets calls receipt-logger makes, with readable errors."""

    def __init__(self, drive, sheets, *, http_error=(), refresh_error=(), transport_errors=(), media_upload=None):
        self._drive = drive                      # a Drive v3 service
        self._sheets = sheets                    # a Sheets v4 spreadsheets() resource
        self._http_error = http_error
        self._refresh_error = refresh_error      # the sign-in was revoked while in use
        self._transport = tuple(transport_errors)
        self._media = media_upload

    @classmethod
    def from_credentials(cls, g, creds) -> "GoogleClient":
        def http():
            return g.AuthorizedHttp(creds, http=g.httplib2.Http(timeout=HTTP_TIMEOUT))
        drive = g.build("drive", "v3", http=http(), cache_discovery=False)
        sheets = g.build("sheets", "v4", http=http(), cache_discovery=False).spreadsheets()
        return cls(drive, sheets, http_error=g.HttpError, refresh_error=g.RefreshError,
                   transport_errors=(g.TransportError, g.httplib2.HttpLib2Error, OSError),
                   media_upload=g.MediaFileUpload)

    def _run(self, request, what: str, retries: int = READ_RETRIES):
        try:
            return request.execute(num_retries=retries)
        except self._http_error as exc:
            raise core.RemoteError(f"Google refused to {what}: {http_error_text(exc)}") from None
        except self._refresh_error:
            raise core.RemoteError(f"Couldn't {what}: the saved Google sign-in expired or was revoked. "
                                   + SIGN_IN_AGAIN) from None
        except self._transport as exc:
            raise core.RemoteError(f"Couldn't reach Google to {what}: {exc}") from None

    def get_file(self, file_id: str) -> dict:
        return self._run(self._drive.files().get(
            fileId=file_id, fields="id, name, mimeType, trashed", supportsAllDrives=True),
            "read the Drive folder")

    def find_children(self, parent_id: str, name: str, folder: bool = False) -> list:
        q = f"'{drive_quote(parent_id)}' in parents and name = '{drive_quote(name)}' and trashed = false"
        if folder:
            q += f" and mimeType = '{core.FOLDER_MIME}'"
        res = self._run(self._drive.files().list(
            q=q, fields="files(id, name, mimeType, webViewLink)", pageSize=10, spaces="drive",
            supportsAllDrives=True, includeItemsFromAllDrives=True), "search the Drive folder")
        return list(res.get("files", []))

    def create_folder(self, name: str, parent_id: Optional[str] = None) -> str:
        body = {"name": name, "mimeType": core.FOLDER_MIME}
        if parent_id:
            body["parents"] = [parent_id]
        res = self._run(self._drive.files().create(body=body, fields="id", supportsAllDrives=True),
                        f"create the Drive folder '{name}'", retries=NO_RETRY)
        return res["id"]

    def create_spreadsheet(self, title: str, parent_id: str) -> str:
        """Create an empty sheet in the folder with one call, and return its id at once.

        The new sheet's single tab has Google's default name; connect renames it
        as a separate step, so a failure there never loses the new sheet's id.
        """
        res = self._run(self._drive.files().create(
            body={"name": title, "mimeType": SHEET_MIME, "parents": [parent_id]},
            fields="id", supportsAllDrives=True), f"create the sheet '{title}'", retries=NO_RETRY)
        return res["id"]

    def rename_tab(self, sheet_id: str, old_title: str, new_title: str) -> None:
        info = self._run(self._sheets.get(spreadsheetId=sheet_id, fields="sheets.properties(sheetId,title)"),
                         "read the sheet")
        ids = [s["properties"].get("sheetId", 0) for s in info.get("sheets", [])
               if s["properties"].get("title") == old_title]
        if not ids:
            raise core.RemoteError(f"The sheet has no tab named '{old_title}' to rename. Run connect again.")
        rename = {"updateSheetProperties": {"properties": {"sheetId": ids[0], "title": new_title},
                                            "fields": "title"}}
        self._run(self._sheets.batchUpdate(spreadsheetId=sheet_id, body={"requests": [rename]}),
                  "name the sheet tab")

    def spreadsheet_info(self, sheet_id: str) -> tuple:
        info = self._run(self._sheets.get(spreadsheetId=sheet_id, fields="properties.title,sheets.properties.title"),
                         "read the sheet")
        return info["properties"]["title"], [s["properties"]["title"] for s in info.get("sheets", [])]

    def read_values(self, sheet_id: str, a1: str) -> list:
        # Unformatted values with dates as serial numbers read the same in every sheet locale.
        res = self._run(self._sheets.values().get(
            spreadsheetId=sheet_id, range=a1, majorDimension="ROWS",
            valueRenderOption="UNFORMATTED_VALUE", dateTimeRenderOption="SERIAL_NUMBER"), "read the sheet")
        return res.get("values", [])

    def write_values(self, sheet_id: str, a1: str, rows: list) -> None:
        self._run(self._sheets.values().update(
            spreadsheetId=sheet_id, range=a1, valueInputOption="RAW", body={"values": rows}),
            "write the header row")

    def append_row(self, sheet_id: str, a1: str, row: list) -> str:
        res = self._run(self._sheets.values().append(
            spreadsheetId=sheet_id, range=a1, valueInputOption="USER_ENTERED", insertDataOption="INSERT_ROWS",
            body={"values": [row]}), "add the row", retries=NO_RETRY)
        return str(res.get("updates", {}).get("updatedRange", ""))

    def upload(self, path: Path, name: str, mime: str, parent_id: str) -> tuple:
        """Upload a file and return (file id, the link Drive gives for viewing it)."""
        try:
            media = self._media(str(path), mimetype=mime, resumable=True)
        except OSError as exc:
            reason = exc.strerror or core.printable(exc)
            raise core.ReceiptError(f"Can't read {core.printable(path)}: {reason}") from None
        # Resumable uploads are safe to retry: chunks go to one upload session.
        res = self._run(self._drive.files().create(
            body={"name": name, "parents": [parent_id]}, media_body=media, fields="id, webViewLink",
            supportsAllDrives=True), f"upload {name}")
        return res["id"], res.get("webViewLink", "")
