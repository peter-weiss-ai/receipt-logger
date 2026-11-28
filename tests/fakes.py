"""Test doubles: an in-memory Drive and Sheets client, sample files and a network guard."""

from __future__ import annotations

import itertools
import re
import socket
from datetime import date
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SAMPLE_PDF = REPO / "examples" / "sample-receipt.pdf"
FOLDER = "application/vnd.google-apps.folder"
SHEET = "application/vnd.google-apps.spreadsheet"


def block_network(case_or_module_cleanup) -> None:
    """Make any attempt to open a socket fail loudly for the rest of the test module."""
    def refuse(*args, **kwargs):
        raise AssertionError("a test tried to use the network")
    for patcher in (mock.patch.object(socket.socket, "connect", refuse),
                    mock.patch.object(socket, "create_connection", refuse)):
        patcher.start()
        case_or_module_cleanup(patcher.stop)


def write_file(directory: Path, name: str = "receipt.pdf", body: bytes = b"") -> Path:
    path = Path(directory) / name
    path.write_bytes(b"%PDF-1.4\n% test receipt\n" + body)
    return path


_A1 = re.compile(r"^'((?:[^']|'')+)'(?:!([A-Z]+)(\d+)(?::([A-Z]+)(\d*))?)?$")


def _col(letters: str) -> int:
    n = 0
    for ch in letters:
        n = n * 26 + ord(ch) - 64
    return n


def _letters(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


_MONTH_DAY = re.compile(r"(?i)(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]* \d{1,2}")
_TIME = re.compile(r"(?i)\d{1,2}(:\d{2})? ?[ap]m")


def user_entered(value):
    """Roughly what Google Sheets stores for a value written with USER_ENTERED."""
    if isinstance(value, (int, float)):
        return value
    text = str(value)
    if text.startswith("'"):
        return text[1:]
    if text.startswith("="):
        return "#FORMULA-RAN"
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        return (date(int(m.group(1)), int(m.group(2)), int(m.group(3))) - date(1899, 12, 30)).days
    if re.fullmatch(r"-?\d+(\.\d+)?", text):
        return float(text)
    if text.upper() in ("TRUE", "FALSE"):
        return text.upper() == "TRUE"
    if _MONTH_DAY.fullmatch(text) or _TIME.fullmatch(text):
        return 46000.5  # Sheets turns these into a date or time serial number
    return text


class FakeClient:
    """Same methods as google_adapter.GoogleClient, backed by dictionaries."""

    def __init__(self):
        self.files = {}    # id -> {"name", "mimeType", "parents", "trashed", "content"}
        self.sheets = {}   # id -> {"title": str, "tabs": {tab: {row: [cells]}}}
        self.calls = []
        self.fail_once = {}        # method name -> exception raised on its next call
        self.mangle_reads = {}     # column index -> value returned instead when reading a row back
        self._appended = set()
        self._ids = itertools.count(1)

    # helpers for tests
    def new_id(self, prefix: str) -> str:
        return f"{prefix}{next(self._ids):012d}"

    def add_folder(self, name, parent=None, trashed=False) -> str:
        fid = self.new_id("folder")
        self.files[fid] = {"name": name, "mimeType": FOLDER, "parents": [parent] if parent else [],
                           "trashed": trashed}
        return fid

    def add_sheet(self, title, tabs=("Sheet1",), rows=None) -> str:
        sid = self.new_id("sheet")
        self.sheets[sid] = {"title": title, "tabs": {t: {} for t in tabs}}
        for tab, grid in (rows or {}).items():
            self.sheets[sid]["tabs"][tab].update(grid)
        self.files[sid] = {"name": title, "mimeType": SHEET, "parents": [], "trashed": False}
        return sid

    def tab(self, sid, tab):
        return self.sheets[sid]["tabs"][tab]

    def uploads(self):
        return [f for f in self.files.values() if "content" in f]

    def _call(self, name):
        self.calls.append(name)
        exc = self.fail_once.pop(name, None)
        if exc is not None:
            raise exc

    def _parse(self, sid, a1):
        m = _A1.match(a1)
        assert m, f"unexpected range {a1}"
        tab = m.group(1).replace("''", "'")
        if m.group(2) is None:  # the whole tab
            return self.tab(sid, tab), tab, 1, 18278, 1, None
        first_col, first_row = _col(m.group(2)), int(m.group(3))
        last_col = _col(m.group(4)) if m.group(4) else first_col
        if m.group(4) is None:
            last_row = first_row
        else:
            last_row = int(m.group(5)) if m.group(5) else None
        return self.tab(sid, tab), tab, first_col, last_col, first_row, last_row

    # the client interface
    def get_file(self, file_id):
        self._call("get_file")
        f = self.files[file_id]
        return {"id": file_id, "name": f["name"], "mimeType": f["mimeType"], "trashed": f["trashed"]}

    def find_children(self, parent_id, name, folder=False):
        self._call("find_children")
        return [{"id": i, "name": f["name"], "mimeType": f["mimeType"], "webViewLink": f.get("webViewLink")}
                for i, f in self.files.items()
                if parent_id in f["parents"] and f["name"] == name and not f["trashed"]
                and (not folder or f["mimeType"] == FOLDER)]

    def create_folder(self, name, parent_id=None):
        self._call("create_folder")
        return self.add_folder(name, parent_id)

    def create_spreadsheet(self, title, parent_id):
        self._call("create_spreadsheet")
        sid = self.add_sheet(title, tabs=("Sheet1",))  # Google's default first tab
        self.files[sid]["parents"] = [parent_id]
        return sid

    def rename_tab(self, sid, old_title, new_title):
        self._call("rename_tab")
        tabs = self.sheets[sid]["tabs"]
        tabs[new_title] = tabs.pop(old_title)

    def spreadsheet_info(self, sid):
        self._call("spreadsheet_info")
        return self.sheets[sid]["title"], list(self.sheets[sid]["tabs"])

    def read_values(self, sid, a1):
        self._call("read_values")
        grid, _, c1, c2, r1, r2 = self._parse(sid, a1)
        last = max(grid) if grid else 0
        rows = []
        for r in range(r1, (r2 if r2 is not None else last) + 1):
            row = list(grid.get(r, []))[c1 - 1:c2]
            if r1 == r2 and r1 in self._appended:
                row = [self.mangle_reads.get(i, v) for i, v in enumerate(row)]
            while row and row[-1] in ("", None):
                row.pop()
            rows.append(row)
        while rows and not rows[-1]:
            rows.pop()
        return rows

    def write_values(self, sid, a1, rows):
        self._call("write_values")
        grid, _, c1, _, r1, _ = self._parse(sid, a1)
        for i, values in enumerate(rows):
            row = list(grid.get(r1 + i, []))
            row += [""] * (c1 - 1 + len(values) - len(row))
            row[c1 - 1:c1 - 1 + len(values)] = list(values)
            grid[r1 + i] = row

    def append_row(self, sid, a1, row):
        self._call("append_row")
        grid, tab, c1, _, r1, _ = self._parse(sid, a1)
        used = [r for r, cells in grid.items() if r >= r1 and any(c not in ("", None) for c in cells)]
        target = (max(used) if used else r1 - 1) + 1
        cells = [""] * (c1 - 1) + [user_entered(v) for v in row]
        grid[target] = cells
        self._appended.add(target)
        quoted = "'" + tab.replace("'", "''") + "'"
        return f"{quoted}!{_letters(c1)}{target}:{_letters(c1 + len(row) - 1)}{target}"

    def upload(self, path, name, mime, parent_id):
        self._call("upload")
        fid = self.new_id("file")
        link = f"https://files.example.com/{fid}/view"
        self.files[fid] = {"name": name, "mimeType": mime, "parents": [parent_id], "trashed": False,
                           "content": Path(path).read_bytes(), "webViewLink": link}
        return fid, link
