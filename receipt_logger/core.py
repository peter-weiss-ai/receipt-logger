"""Receipt logic: validate a receipt, name its file, build its sheet row, catch duplicates.

This module is standard library only. The few steps that talk to Google go
through a small client object (google_adapter.GoogleClient in real use, a fake
in the tests), so the whole filing workflow here runs without the network.
"""

from __future__ import annotations

import hashlib
import re
import stat
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Iterable, List, Mapping, Optional, Sequence

# Sheet fields, in the default column order, with the header written for each.
FIELDS = {
    "service_date": "Date of service",
    "provider": "Provider",
    "amount": "Amount",
    "category": "Category",
    "person": "For",
    "link": "Receipt link",
    "file_name": "File name",
    "sha256": "SHA-256",
    "notes": "Notes",
}
SKIP_COLUMN = "-"
DEFAULT_COLUMNS = list(FIELDS)
REQUIRED_COLUMNS = ("service_date", "provider", "amount", "link")
DEFAULT_TAB = "Receipts"
DEFAULT_CATEGORIES = ["Medical", "Dental", "Vision", "Pharmacy", "Therapy", "Equipment", "Other"]

# Google OAuth scopes by their short names; google_adapter.scope_urls() gives the full URLs.
SCOPE_DRIVE_FILE = "drive.file"
SCOPE_DRIVE = "drive"
SCOPE_SHEETS = "spreadsheets"
KNOWN_SCOPES = (SCOPE_DRIVE_FILE, SCOPE_DRIVE, SCOPE_SHEETS)

FOLDER_MIME = "application/vnd.google-apps.folder"
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_AMOUNT = Decimal("1000000")
EARLIEST_YEAR = 2000
MAX_TEXT = {"provider": 100, "category": 40, "person": 60, "notes": 200}
SHEETS_EPOCH = date(1899, 12, 30)  # day 0 of Google Sheets date serial numbers

# Words kept upper case when a provider name typed in all caps or all lower case is re-cased.
_UPPER_WORDS = {"LLC", "PLLC", "LLP", "PC", "PA", "MD", "DDS", "DMD", "OD", "NP", "DPT", "RN", "USA"}
_SMALL_WORDS = {"of", "and", "the", "for", "at", "in", "on", "de", "la"}


class ReceiptError(ValueError):
    """A problem with what the user typed, the file they gave, or the sheet. Shown as is."""


class RemoteError(Exception):
    """A Google API call failed. The message is shown as is."""


@dataclass(frozen=True)
class Match:
    kind: str     # "same file" or "same details"
    where: str    # "sheet row 12" or "an entry in this computer's ledger"
    summary: str

    def describe(self) -> str:
        return f"{self.kind} as {self.where}: {self.summary}"


class DuplicateError(ReceiptError):
    """The receipt matches one already logged; nothing was uploaded."""

    def __init__(self, matches: Sequence[Match]):
        self.matches = list(matches)
        lines = ["This receipt looks like one that is already logged:"]
        lines += ["  " + m.describe() for m in self.matches]
        lines.append("Nothing was uploaded. If it really is a separate expense, "
                     "run the same command again with --allow-duplicate. To correct a row that was "
                     "logged with the wrong details, delete that row from the sheet and run add again.")
        super().__init__("\n".join(lines))


@dataclass(frozen=True)
class FileKind:
    label: str
    ext: str
    mime: str


KINDS = {
    "pdf": FileKind("PDF", ".pdf", "application/pdf"),
    "png": FileKind("PNG image", ".png", "image/png"),
    "jpg": FileKind("JPEG image", ".jpg", "image/jpeg"),
    "gif": FileKind("GIF image", ".gif", "image/gif"),
    "webp": FileKind("WebP image", ".webp", "image/webp"),
    "tiff": FileKind("TIFF image", ".tiff", "image/tiff"),
    "heic": FileKind("HEIC photo", ".heic", "image/heic"),
}
_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}


# ---------- text ----------

_UNPRINTABLE = {"Cc", "Cf", "Cs", "Zl", "Zp"}


def printable(value: object) -> str:
    """Text that is safe to print: control, format and line-separator characters become "?".

    A receipt's file name can hold terminal escape sequences or bidirectional
    overrides; printed as is, they could retitle the terminal, recolour it, or
    make the output (which an agent may read) say something it doesn't. Tabs
    are kept.
    """
    return "".join(ch if ch == "\t" or unicodedata.category(ch) not in _UNPRINTABLE else "?"
                   for ch in str(value))


def shown(value: object, limit: int = 80) -> str:
    """A value read from the sheet, Drive or the ledger, made safe and short enough to print.

    Control and format characters become spaces, whitespace (including line
    breaks) collapses to single spaces, and long values are cut with "...". So
    a cell can't add escape sequences or extra lines to the tool's output.
    """
    text = "".join(" " if unicodedata.category(ch).startswith("C") else ch
                   for ch in str("" if value is None else value))
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:max(limit - 3, 0)].rstrip() + "..."


def clean_text(value: object, field: str, *, required: bool = True) -> str:
    """Collapse whitespace, drop control characters and enforce a length limit."""
    text = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in str(value or ""))
    text = " ".join(text.split())
    label = field.replace("_", " ")
    if required and not text:
        raise ReceiptError(f"The {label} can't be empty.")
    limit = MAX_TEXT.get(field)
    if limit and len(text) > limit:
        raise ReceiptError(f"The {label} is longer than {limit} characters. Shorten it.")
    return text


def _recase_word(word: str, first: bool) -> str:
    if word.upper().strip(".,") in _UPPER_WORDS or re.fullmatch(r"(?:[A-Za-z]\.){2,}", word.rstrip(",")):
        return word.upper()  # LLC, MD, M.D.
    if not first and word.lower() in _SMALL_WORDS:
        return word.lower()
    out = []
    for part in word.split("-"):
        low = part.lower()
        if re.fullmatch(r"[a-z]'[a-z]+", low):  # o'example -> O'Example
            out.append(low[0].upper() + "'" + low[2].upper() + low[3:])
        else:
            out.append(low[:1].upper() + low[1:])
    return "-".join(out)


def provider_key(name: object) -> str:
    """Comparison key for provider names: case, spacing and punctuation ignored, & read as "and".

    Apostrophes join (O'Example = OExample); other punctuation separates words
    (Sample-Care = Sample Care, "Example Clinic, LLC." = Example Clinic LLC).
    """
    text = str(name or "").casefold().replace("&", " and ")
    text = re.sub(r"['\u2019`]", "", text)
    text = re.sub(r"[^\w\s]|_", " ", text)
    return " ".join(text.split())


def normalize_provider(name: object, aliases: Optional[Mapping[str, str]] = None) -> str:
    """Tidy a provider name so the same provider is spelled the same way every time.

    Applies an alias from the config if one matches; otherwise trims stray
    punctuation and re-cases names typed in all caps or all lower case. Names
    with deliberate mixed case (for example "ExampleCare Clinic") are kept.
    """
    text = clean_text(name, "provider").rstrip(",;:").strip()
    if not text:
        raise ReceiptError("The provider can't be empty.")
    if aliases:
        key = provider_key(text)
        for alias, canonical in aliases.items():
            if provider_key(alias) == key:
                return clean_text(canonical, "provider")
    letters = [ch for ch in text if ch.isalpha()]
    if letters and (all(ch.isupper() for ch in letters) or all(ch.islower() for ch in letters)):
        text = " ".join(_recase_word(w, i == 0) for i, w in enumerate(text.split(" ")))
    return text


def match_choice(value: object, choices: Sequence[str], field: str) -> str:
    """Return the configured spelling of value from choices, ignoring case and spacing."""
    text = clean_text(value, field)
    for choice in choices:
        if " ".join(choice.split()).casefold() == text.casefold():
            return choice
    raise ReceiptError(f"'{text}' is not one of your {field} choices: {', '.join(choices)}. "
                       "Pick one, or add it to the config.")


def normalize_person(value: object, people: Sequence[str]) -> str:
    """Who the expense was for. Required, and one of the names, when the config lists people."""
    if people:
        if not clean_text(value, "person", required=False):
            raise ReceiptError(f"Say who the expense was for (--for): one of {', '.join(people)}.")
        return match_choice(value, people, "person")
    return clean_text(value, "person", required=False)


def slugify(text: str, max_len: int = 40, fallback: str = "receipt") -> str:
    ascii_text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    slug = slug[:max_len].rstrip("-")
    return slug or fallback


def protect_text(value: str) -> str:
    """Stop Google Sheets from reading a text cell as a formula, number, date, time or boolean.

    Rows are written with USER_ENTERED so the date of service becomes a real
    date. Every other non-empty text cell except the Drive link gets a leading
    apostrophe, which makes Sheets store it as plain text (the apostrophe
    itself is not stored). So a
    provider name such as "=IMPORTXML(...)" copied off a receipt can never run as
    a formula, and a note such as "March 3" or "3 pm" stays as typed.
    """
    return "'" + value if value else value


# ---------- dates and amounts ----------

_DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%b %d %Y", "%B %d %Y", "%d %b %Y", "%d %B %Y")


def parse_date_loose(text: object) -> Optional[date]:
    """Read a date in any supported format, or return None. No range checks."""
    t = " ".join(str(text or "").replace(",", " ").split())
    if t.endswith("."):
        t = t[:-1]
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    return None


def parse_date(text: object, *, today: Optional[date] = None, field: str = "date of service") -> date:
    """Read the date of service strictly: no two-digit years, no future dates."""
    raw = " ".join(str(text or "").split())
    if not raw:
        raise ReceiptError(f"The {field} can't be empty.")
    if re.fullmatch(r"\d{1,2}/\d{1,2}/\d{2}", raw):
        raise ReceiptError(f"The {field} '{raw}' has a two-digit year. Use YYYY-MM-DD, for example 2026-01-15.")
    d = parse_date_loose(raw)
    if d is None:
        raise ReceiptError(f"Can't read the {field} '{shown(raw, 40)}'. Use YYYY-MM-DD, for example 2026-01-15 "
                           "(M/D/YYYY and 'Jan 15, 2026' also work).")
    today = today or date.today()
    if d > today:
        raise ReceiptError(f"The {field} {d.isoformat()} is in the future. Check the date.")
    if d.year < EARLIEST_YEAR:
        raise ReceiptError(f"The {field} {d.isoformat()} is before {EARLIEST_YEAR}. Check the year.")
    return d


_THOUSANDS = re.compile(r"^\d{1,3}(,\d{3})+(\.\d+)?$")
_PLAIN_AMOUNT = re.compile(r"^(\d+(\.\d{1,2})?|\.\d{1,2})$")


def parse_amount(text: object) -> Decimal:
    """Read an amount paid such as "125", "$1,234.50" or "0.99" as an exact Decimal.

    Spaces are allowed only around the amount and after the "$": "12 34" is a
    typo, not 1234.
    """
    raw = " ".join(str(text or "").split())
    t = raw
    if t.startswith(("-", "(", "$-", "$ -")):
        raise ReceiptError(f"The amount '{shown(raw, 40)}' is negative. Log what was paid; refunds aren't supported.")
    if t.startswith("$"):
        t = t[1:].lstrip()
    if _THOUSANDS.match(t):
        t = t.replace(",", "")
    if not _PLAIN_AMOUNT.match(t):
        raise ReceiptError(f"Can't read the amount '{shown(raw, 40)}'. Use a number with at most two decimals, "
                           "for example 125.00 or $1,234.50.")
    value = Decimal(t)  # the pattern above guarantees a valid number
    if value <= 0:
        raise ReceiptError("The amount must be more than zero.")
    if value >= MAX_AMOUNT:
        raise ReceiptError(f"The amount {value} looks like a typo (one million or more).")
    return value.quantize(Decimal("0.01"))


def parse_amount_loose(text: object) -> Optional[Decimal]:
    """Read an amount as Sheets may return it ("125", "$125.00", "1,234.5", 125.5), or None."""
    t = "".join(str("" if text is None else text).split()).replace("$", "").replace(",", "")
    if not t:
        return None
    try:
        value = Decimal(t).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def format_amount(value: Decimal) -> str:
    return f"{value:.2f}"


# ---------- files ----------

def detect_kind(head: bytes) -> Optional[FileKind]:
    """Identify a receipt file from its first bytes. Returns None for anything else.

    A PDF must start with its %PDF- header; only a byte-order mark or
    whitespace may come before it.
    """
    if head.lstrip(b"\xef\xbb\xbf \t\r\n\x0c").startswith(b"%PDF-"):
        return KINDS["pdf"]
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return KINDS["png"]
    if head.startswith(b"\xff\xd8\xff"):
        return KINDS["jpg"]
    if head.startswith((b"GIF87a", b"GIF89a")):
        return KINDS["gif"]
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return KINDS["webp"]
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return KINDS["tiff"]
    if head[4:8] == b"ftyp" and head[8:12] in _HEIF_BRANDS:
        return KINDS["heic"]
    return None


def sha256_file(path: Path, chunk_size: int = 1 << 16) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk_size), b""):
            digest.update(block)
    return digest.hexdigest()


def build_file_name(service_date: date, provider: str, person: str, amount: Decimal,
                    sha256: str, ext: str) -> str:
    """Stable Drive file name: the same receipt and details always give the same name.

    Example: 2026-01-15_example-clinic_sample-patient_125.00_3f2a9c1d.pdf
    """
    parts = [service_date.isoformat(), slugify(provider, 40, "provider")]
    if person:
        parts.append(slugify(person, 24, "person"))
    parts += [format_amount(amount), sha256[:8]]
    return "_".join(parts) + ext


@dataclass(frozen=True)
class Receipt:
    path: Path
    service_date: date
    provider: str
    amount: Decimal
    category: str
    person: str
    notes: str
    sha256: str
    kind: FileKind
    size: int

    @property
    def file_name(self) -> str:
        return build_file_name(self.service_date, self.provider, self.person, self.amount,
                               self.sha256, self.kind.ext)

    def values(self, link: str = "") -> dict:
        """The logical value of every sheet field for this receipt."""
        return {
            "service_date": self.service_date.isoformat(),
            "provider": self.provider,
            "amount": format_amount(self.amount),
            "category": self.category,
            "person": self.person,
            "link": link,
            "file_name": self.file_name,
            "sha256": self.sha256,
            "notes": self.notes,
        }


def read_receipt_file(path: Path) -> tuple:
    """Check the file is a readable PDF or image of sane size; return (kind, size, sha256)."""
    label = printable(path)  # the file name may hold escape sequences
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        raise ReceiptError(f"File not found: {label}") from None
    except OSError as exc:  # for example a folder you can't open, or a name that is too long
        raise ReceiptError(f"Can't read {label}: {exc.strerror or printable(exc)}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ReceiptError(f"Not a file: {label}")
    try:
        size = info.st_size
        if size == 0:
            raise ReceiptError(f"The file {label} is empty.")
        if size > MAX_FILE_BYTES:
            raise ReceiptError(f"The file {label} is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB. "
                               "Is it really a receipt? Save a smaller PDF or photo.")
        with open(path, "rb") as fh:
            head = fh.read(1024)
        kind = detect_kind(head)
        if kind is None:
            raise ReceiptError(f"{label} is not a PDF or an image (PNG, JPEG, GIF, WebP, TIFF or HEIC). "
                               "Save the receipt in one of those formats first.")
        return kind, size, sha256_file(path)
    except OSError as exc:
        raise ReceiptError(f"Can't read {label}: {exc.strerror or printable(exc)}") from None


def prepare_receipt(path: Path, *, service_date: object, provider: object, amount: object,
                    category: object, person: object = "", notes: object = "",
                    categories: Sequence[str] = DEFAULT_CATEGORIES, people: Sequence[str] = (),
                    aliases: Optional[Mapping[str, str]] = None, today: Optional[date] = None) -> Receipt:
    """Validate everything about one receipt before anything is uploaded."""
    kind, size, digest = read_receipt_file(Path(path))
    when = parse_date(service_date, today=today)
    paid = parse_amount(amount)
    name = normalize_provider(provider, aliases)
    cat = match_choice(category, categories, "category")
    who = normalize_person(person, people)
    note = clean_text(notes, "notes", required=False)
    return Receipt(Path(path), when, name, paid, cat, who, note, digest, kind, size)


# ---------- sheet layout ----------

def col_to_index(letters: str) -> int:
    n = 0
    for ch in letters.upper():
        n = n * 26 + (ord(ch) - 64)
    return n


def index_to_col(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def quote_tab(tab: str) -> str:
    """A tab name as an A1 range covering the whole tab, for example 'Sheet1'."""
    return "'" + tab.replace("'", "''") + "'"


@dataclass(frozen=True)
class SheetRange:
    tab: str
    first_col: str
    last_col: str
    start_row: int  # the header row; receipts go below it

    @property
    def width(self) -> int:
        return col_to_index(self.last_col) - col_to_index(self.first_col) + 1

    @property
    def quoted_tab(self) -> str:
        return quote_tab(self.tab)

    def a1(self) -> str:
        """The whole table, for reading and appending, for example 'Receipts'!A1:I."""
        return f"{self.quoted_tab}!{self.first_col}{self.start_row}:{self.last_col}"

    def header_cell(self) -> str:
        return f"{self.quoted_tab}!{self.first_col}{self.start_row}"

    def header_range(self) -> str:
        return f"{self.quoted_tab}!{self.first_col}{self.start_row}:{self.last_col}{self.start_row}"

    def row_range(self, row: int) -> str:
        return f"{self.quoted_tab}!{self.first_col}{row}:{self.last_col}{row}"

    def column_letter(self, offset: int) -> str:
        return index_to_col(col_to_index(self.first_col) + offset)

    def __str__(self) -> str:
        tab = self.tab if re.fullmatch(r"[A-Za-z0-9_]+", self.tab) else self.quoted_tab
        start = "" if self.start_row == 1 else str(self.start_row)
        return f"{tab}!{self.first_col}{start}:{self.last_col}"


_RANGE = re.compile(r"^(?:'((?:[^']|'')+)'|([^'!]+))!([A-Za-z]{1,3})(\d*):([A-Za-z]{1,3})\d*$")


def parse_sheet_range(text: str) -> SheetRange:
    """Parse a range like Receipts!A:I, 'Receipt log'!B2:J or Receipts!A1:I."""
    m = _RANGE.match(str(text).strip())
    if not m:
        raise ReceiptError(f"Can't read the sheet range '{shown(text, 60)}'. Use TAB!A:I, for example Receipts!A:I "
                           "(quote tab names with spaces: 'Receipt log'!A:I).")
    tab = m.group(1).replace("''", "'") if m.group(1) else m.group(2).strip()
    first, row, last = m.group(3).upper(), m.group(4), m.group(5).upper()
    if not tab:
        raise ReceiptError("The sheet range needs a tab name before the '!'.")
    if col_to_index(last) < col_to_index(first):
        raise ReceiptError(f"In the sheet range '{shown(text, 60)}' the last column comes before the first.")
    start = int(row) if row else 1
    if start < 1:
        raise ReceiptError("Sheet rows start at 1.")
    return SheetRange(tab, first, last, start)


def default_range(columns: Sequence[str], tab: str = DEFAULT_TAB) -> str:
    return str(SheetRange(tab, "A", index_to_col(len(columns)), 1))


def validate_columns(columns: Sequence[object], width: Optional[int] = None) -> list:
    """Check a column order and return it with names stripped.

    The first column can't be "-": Sheets appends a row at the start of the
    table it detects from the filled cells, so with an empty first header cell
    the rows could land one column off. Start the range one column later instead.
    """
    cols = [str(c).strip() for c in columns]
    unknown = [c for c in cols if c != SKIP_COLUMN and c not in FIELDS]
    if unknown:
        raise ReceiptError(f"Unknown column name(s): {shown(', '.join(unknown), 80) or '(blank)'}. "
                           f"Use {', '.join(FIELDS)}, or - for a column to leave alone.")
    if cols and cols[0] == SKIP_COLUMN:
        raise ReceiptError("The first column can't be - (left alone). Start the sheet range one column "
                           "later instead, for example Receipts!B:J.")
    named = [c for c in cols if c != SKIP_COLUMN]
    repeated = sorted({c for c in named if named.count(c) > 1})
    if repeated:
        raise ReceiptError(f"Column(s) listed twice: {', '.join(repeated)}.")
    missing = [c for c in REQUIRED_COLUMNS if c not in named]
    if missing:
        raise ReceiptError(f"The columns must include {', '.join(missing)}.")
    if width is not None and len(cols) > width:
        raise ReceiptError(f"{len(cols)} columns don't fit in a sheet range {width} columns wide. "
                           "Widen the range or drop columns.")
    return cols


def parse_columns(text: str) -> list:
    return validate_columns(str(text).split(","))


def header_row(columns: Sequence[str]) -> list:
    return [FIELDS.get(c, "") for c in columns]


def build_row(columns: Sequence[str], values: Mapping[str, str]) -> list:
    """Encode a receipt's values as one sheet row in the configured column order.

    The amount is sent as a JSON number so the sheet's locale can't misread the
    decimal point; the date goes as YYYY-MM-DD, which Sheets reads as a date in
    every locale; the Drive link goes as is; every other text field is
    protected from formula parsing.
    """
    row: List[object] = []
    for col in columns:
        value = values.get(col, "")
        if col == SKIP_COLUMN:
            row.append("")
        elif col == "amount":
            number = parse_amount_loose(value)
            row.append(float(number) if number is not None else "")
        elif col in ("service_date", "link"):
            row.append(value)
        else:
            row.append(protect_text(value))
    return row


def cell_text(column: str, value: object) -> str:
    """A cell value returned by Sheets (unformatted) as text; date serial numbers become YYYY-MM-DD."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        if column == "service_date" and 0 < value < 2958466:  # up to 9999-12-31
            return (SHEETS_EPOCH + timedelta(days=int(value))).isoformat()
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)
    return str(value).strip()


def row_to_record(columns: Sequence[str], row: Sequence[object], where: str) -> dict:
    record = {"where": where}
    for i, col in enumerate(columns):
        if col != SKIP_COLUMN:
            record[col] = cell_text(col, row[i]) if i < len(row) else ""
    return record


def records_from_rows(columns: Sequence[str], rows: Sequence[Sequence[object]], first_row: int) -> list:
    """Turn sheet rows into records for duplicate checks, skipping blank rows."""
    out = []
    for i, row in enumerate(rows):
        if any(str(cell).strip() for cell in row if cell is not None):
            out.append(row_to_record(columns, row, f"sheet row {first_row + i}"))
    return out


_UPDATED = re.compile(r"![A-Za-z]{1,3}(\d+)(?::[A-Za-z]{1,3}\d+)?$")


def row_number_from_range(updated_range: str) -> Optional[int]:
    """Row number from an A1 range such as Receipts!A12:I12 (as the append call reports it)."""
    m = _UPDATED.search(str(updated_range or ""))
    return int(m.group(1)) if m else None


def compare_row(columns: Sequence[str], expected: Mapping[str, str], got: Sequence[object]) -> list:
    """List the fields whose read-back value differs from what was written."""
    problems = []
    record = row_to_record(columns, got, "")
    for col in columns:
        if col == SKIP_COLUMN:
            continue
        want, have = expected.get(col, ""), record.get(col, "")
        if col == "amount":
            same = parse_amount_loose(have) == parse_amount_loose(want)
        elif col == "service_date":
            same = parse_date_loose(have) == parse_date_loose(want)
        else:
            same = have == want
        if not same:  # the sheet's value is untrusted text: print it safely
            problems.append(f"{FIELDS[col]}: wrote '{shown(want)}', the sheet shows '{shown(have)}'")
    return problems


# ---------- duplicates ----------

def summarize_record(record: Mapping[str, object]) -> str:
    """One line describing a sheet row or ledger entry. Values are made safe to print."""
    parts = [record.get("service_date", ""), record.get("provider", ""), record.get("amount", ""),
             record.get("person", "")]
    texts = (shown(p, 60) for p in parts if p)
    return " | ".join(t for t in texts if t)


def _same_person(a: object, b: object) -> bool:
    a_key, b_key = " ".join(str(a or "").split()).casefold(), " ".join(str(b or "").split()).casefold()
    return not a_key or not b_key or a_key == b_key


def find_duplicates(receipt: Receipt, records: Iterable[Mapping[str, object]]) -> list:
    """Earlier records that are the same file (content hash) or have the same details.

    Same details means the same date of service, provider, amount and person
    (when both say who it was for): a photo and a PDF of one receipt have
    different hashes but are still caught.
    """
    matches = []
    key = provider_key(receipt.provider)
    for rec in records:
        if str(rec.get("sha256") or "").strip().lower() == receipt.sha256:
            kind = "same file"
        elif (parse_date_loose(rec.get("service_date")) == receipt.service_date
              and parse_amount_loose(rec.get("amount")) == receipt.amount
              and provider_key(rec.get("provider")) == key
              and _same_person(rec.get("person"), receipt.person)):
            kind = "same details"
        else:
            continue
        matches.append(Match(kind, str(rec.get("where") or "an earlier record"), summarize_record(rec)))
    return matches


def records_linking(records: Iterable[Mapping[str, object]], file_id: str) -> list:
    """Records whose link points at the given Drive file id."""
    if not file_id:
        return []
    return [r for r in records if file_id in str(r.get("link") or "")]


# ---------- ids and scopes ----------

_ID = re.compile(r"^[A-Za-z0-9_-]{10,}$")


def parse_drive_id(text: str, what: str) -> str:
    """Accept a Google Drive or Sheets link, or a bare id, and return the id."""
    t = str(text or "").strip()
    m = re.search(r"/(?:folders|d)/([A-Za-z0-9_-]{10,})", t) or re.search(r"[?&]id=([A-Za-z0-9_-]{10,})", t)
    if m:
        return m.group(1)
    if _ID.match(t):
        return t
    raise ReceiptError(f"That doesn't look like a link to a Google {what} or its id: '{shown(t, 100)}'.")


def scopes_for(existing_folder: bool, existing_sheet: bool) -> list:
    """The narrowest Google scopes that can reach the folder and sheet.

    drive.file only reaches files and folders this tool creates, which is
    enough when it creates both. A sheet you made yourself needs the
    spreadsheets scope; a folder you made yourself needs full Drive access
    (which also covers Sheets).
    """
    if existing_folder:
        return [SCOPE_DRIVE]
    if existing_sheet:
        return [SCOPE_DRIVE_FILE, SCOPE_SHEETS]
    return [SCOPE_DRIVE_FILE]


def describe_scopes(scopes: Sequence[str]) -> str:
    names = {
        SCOPE_DRIVE_FILE: "drive.file (only files receipt-logger creates)",
        SCOPE_DRIVE: "drive (all of your Google Drive)",
        SCOPE_SHEETS: "spreadsheets (all of your Google Sheets)",
    }
    return "; ".join(names.get(s, s) for s in scopes)


# ---------- dry run ----------

def destination_text(cfg, year: Optional[int] = None) -> str:
    """Where a receipt goes in Drive; with no year, describes the per-year subfolders."""
    # The folder name may come from Drive, so it is printed with shown().
    root = f'"{shown(cfg.drive_folder_name)}"' if cfg.drive_folder_name else "the folder in your config"
    if not cfg.year_folders:
        return f"Drive folder {root}"
    return f'Drive folder {root} / "{year}"' if year else f"a subfolder per year in Drive folder {root}"


def sheet_text(cfg) -> str:
    title = f'"{shown(cfg.spreadsheet_title)}"' if cfg.spreadsheet_title else "the sheet in your config"
    return f"sheet {title}, range {shown(cfg.range)}"


def dry_run_lines(receipt: Receipt, cfg, matches: Sequence[Match], file_label: str) -> list:
    """What a real run would upload and log, as printable lines."""
    rng = cfg.range
    values = receipt.values(link="(Drive link, added after the upload)")
    lines = [
        "Dry run: nothing is uploaded or logged.",
        "",
        f"Receipt     {printable(file_label)} ({receipt.kind.label}, {receipt.size:,} bytes)",
        f"SHA-256     {receipt.sha256}",
        f"Upload as   {receipt.file_name}",
        f"Into        {destination_text(cfg, receipt.service_date.year)}",
        f"Log to      {sheet_text(cfg)}",
        "",
        "Row to append:",
    ]
    width = max(len(FIELDS.get(c, "(not used)")) for c in cfg.columns)
    for i, col in enumerate(cfg.columns):
        label = FIELDS.get(col, "(not used)")
        lines.append(f"  {rng.column_letter(i):<3}{label:<{width}}  {values.get(col, '')}".rstrip())
    lines.append("")
    if matches:
        lines.append("Duplicate check: this matches a receipt already logged:")
        lines += ["  " + m.describe() for m in matches]
        lines.append("A real run checks the sheet and stops if the sheet still has a matching row. "
                     "If it really is a separate expense, add --allow-duplicate.")
    else:
        lines.append("Duplicate check: no match in this computer's ledger. "
                     "A real run also checks the sheet and Drive before writing anything.")
    return lines


# ---------- talking to Google through a client ----------

@dataclass
class Filed:
    file_name: str
    file_id: str
    link: str
    row_number: Optional[int]
    reused_upload: bool
    created_folder: Optional[str]
    problems: list
    ledger_entry: dict


def ledger_entry(receipt: Receipt, link: str) -> dict:
    v = receipt.values(link)
    return {k: v[k] for k in ("service_date", "provider", "amount", "category", "person",
                              "file_name", "sha256", "link")}


def ensure_destination(client, cfg, save: Callable[[object], None], say: Callable[[str], None]) -> None:
    """Create or check the Drive folder, the sheet and its header row (the connect command).

    Each create is a single call whose new id is saved as soon as it returns,
    and every later step (naming the tab, writing the header) is checked and
    redone on the next run. So a run that fails partway can simply be
    repeated: it never creates a second folder or sheet.
    """
    rng = cfg.range
    if cfg.drive_folder_id is None:
        cfg.drive_folder_id = client.create_folder(cfg.drive_folder_name)
        save(cfg)
        say(f'Created the Drive folder "{cfg.drive_folder_name}" in My Drive.')
    else:
        info = client.get_file(cfg.drive_folder_id)
        if info.get("mimeType") != FOLDER_MIME:
            raise ReceiptError("The Drive id in the config is not a folder. Run init again with a folder link.")
        # Names, titles and cells read from Drive and Sheets are untrusted text: print them with shown().
        if info.get("trashed"):
            raise ReceiptError(f'The Drive folder "{shown(info.get("name"))}" is in the trash. '
                               "Restore it, or run init again.")
        if info.get("name") and info["name"] != cfg.drive_folder_name:
            cfg.drive_folder_name = info["name"]
            save(cfg)
        say(f'Drive folder "{shown(cfg.drive_folder_name)}" is reachable.')

    created = cfg.spreadsheet_id is None
    if created:
        cfg.spreadsheet_id = client.create_spreadsheet(cfg.spreadsheet_title, cfg.drive_folder_id)
        save(cfg)
        say(f'Created the sheet "{shown(cfg.spreadsheet_title)}" inside that folder.')
    title, tabs = client.spreadsheet_info(cfg.spreadsheet_id)
    if rng.tab not in tabs:
        # A new sheet has one empty tab with a default name: give it the configured name.
        if len(tabs) == 1 and not client.read_values(cfg.spreadsheet_id, quote_tab(tabs[0])):
            client.rename_tab(cfg.spreadsheet_id, tabs[0], rng.tab)
            say(f'Renamed the empty tab "{shown(tabs[0])}" to "{shown(rng.tab)}".')
        else:
            raise ReceiptError(f'The sheet "{shown(title)}" has no tab named "{shown(rng.tab)}". '
                               f'Tabs: {shown(", ".join(tabs), 200)}. Run init again with --range.')
    if title != cfg.spreadsheet_title:
        cfg.spreadsheet_title = title
        save(cfg)
    if not created:
        say(f'Sheet "{shown(title)}" is reachable.')

    rows = client.read_values(cfg.spreadsheet_id, rng.header_range())
    cells = rows[0] if rows else []
    if not any(str(c).strip() for c in cells if c is not None):
        client.write_values(cfg.spreadsheet_id, rng.header_cell(), [header_row(cfg.columns)])
        say(f"Wrote the header row to {rng.header_range()}.")
    else:
        say("The header row is already there. Each column will hold:")
        differs = False
        for i, col in enumerate(cfg.columns):
            have = cell_text("", cells[i]) if i < len(cells) else ""
            field = "(left alone)" if col == SKIP_COLUMN else col
            say(f"  {rng.column_letter(i):<3}'{shown(have, 40)}' -> {field}")
            differs = differs or (col != SKIP_COLUMN and have.casefold() != FIELDS[col].casefold())
        if differs:
            say("Some headers differ from the field names. If a column holds something else, "
                "run init again with --columns.")
    say(f"Connected. Receipts will go to {destination_text(cfg)}, and rows to the {sheet_text(cfg)}.")


def file_receipt(client, cfg, receipt: Receipt, prior: Iterable[Mapping[str, object]], *,
                 allow_duplicate: bool = False, say: Callable[[str], None] = print) -> Filed:
    """Upload one receipt and append its row, checking the sheet for duplicates first.

    The sheet is the record: a match there stops the run. A match only in this
    computer's ledger (prior) is reported but doesn't stop it, because the row
    may have been deleted from the sheet on purpose, to file the receipt again
    with corrected details.

    Safe to repeat after a failure: the stable file name lets a re-run find an
    upload whose sheet row was never written, and reuse it instead of
    uploading the file twice.
    """
    if not cfg.drive_folder_id or not cfg.spreadsheet_id:
        raise ReceiptError("The Drive folder and sheet aren't set up yet. Run: python3 -m receipt_logger connect")
    rng = cfg.range
    say("Checking the sheet and Drive for duplicates...")
    rows = client.read_values(cfg.spreadsheet_id, rng.a1())
    if not rows or not any(str(c).strip() for c in rows[0] if c is not None):
        raise ReceiptError(f"The sheet has no header row at {rng.header_range()}. "
                           "Run connect to add it, or fix the range with init.")
    sheet_records = records_from_rows(cfg.columns, rows[1:], rng.start_row + 1)

    year_name = str(receipt.service_date.year) if cfg.year_folders else None
    target = cfg.drive_folder_id
    if year_name:
        found = client.find_children(cfg.drive_folder_id, year_name, folder=True)
        target = found[0]["id"] if found else None
    existing, existing_link = None, ""
    if target:
        same_name = client.find_children(target, receipt.file_name, folder=False)
        if same_name:
            existing, existing_link = same_name[0]["id"], same_name[0].get("webViewLink", "")

    matches = find_duplicates(receipt, sheet_records)
    for rec in records_linking(sheet_records, existing or ""):
        if not any(m.where == rec["where"] for m in matches):
            matches.append(Match("same uploaded file", rec["where"], summarize_record(rec)))
    if matches and not allow_duplicate:
        raise DuplicateError(matches)
    if not matches and find_duplicates(receipt, prior):
        say("This computer's ledger lists a matching receipt, but the sheet has no matching row "
            "(it may have been deleted from the sheet), so it is logged again.")
    if existing and not matches:
        # An earlier run uploaded this exact file, and the sheet has no row for it: finish that run.
        say("Found this file in Drive from an earlier run, with no row in the sheet; reusing it.")

    created = None
    if target is None:
        target = client.create_folder(year_name, cfg.drive_folder_id)
        created = year_name
        say(f'Created the Drive folder "{year_name}".')
    if existing:
        file_id, link = existing, existing_link
    else:
        say(f"Uploading {receipt.file_name}...")
        file_id, link = client.upload(receipt.path, receipt.file_name, receipt.kind.mime, target)
    if not link:
        raise RemoteError(f"Google didn't return a link for {receipt.file_name}. Run the same command again.")

    values = receipt.values(link)
    updated = client.append_row(cfg.spreadsheet_id, rng.a1(), build_row(cfg.columns, values))
    row_no = row_number_from_range(updated)
    if row_no is None:
        problems = [f"the sheet didn't say which row it added (it reported '{shown(updated)}')"]
    else:
        try:
            got = client.read_values(cfg.spreadsheet_id, rng.row_range(row_no))
        except RemoteError as exc:  # the row is in; only the check failed
            problems = [f"couldn't read the row back: {exc}"]
        else:
            problems = compare_row(cfg.columns, values, got[0] if got else [])
    return Filed(receipt.file_name, file_id, link, row_no, bool(existing), created, problems,
                 ledger_entry(receipt, link))
