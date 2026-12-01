"""Local files: where they live, the config, the ledger, and safe writes.

Everything receipt-logger keeps on disk sits in one private directory: the
--home flag, else $RECEIPT_LOGGER_HOME, else receipt-logger inside
$XDG_CONFIG_HOME or ~/.config (%APPDATA% on Windows). It holds:

  config.json   folder and sheet ids, sheet range, column order, categories
  token.json    the saved Google sign-in (written by connect, owner-only)
  ledger.json   receipts logged from this computer, for offline duplicate checks
  add.lock      held while an add runs, so two adds can't log the same receipt

The OAuth client file is not copied here; its path comes from a flag or an
environment variable (or you can save it here as client_secret.json).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Mapping, Optional

from . import core

APP_DIR = "receipt-logger"
ENV_HOME = "RECEIPT_LOGGER_HOME"
ENV_CLIENT_SECRETS = "RECEIPT_LOGGER_CLIENT_SECRETS"
CONFIG_NAME = "config.json"
TOKEN_NAME = "token.json"
LEDGER_NAME = "ledger.json"
CLIENT_NAME = "client_secret.json"
LOCK_NAME = "add.lock"
CONFIG_VERSION = 1
INSTALL_HINT = "python3 -m pip install -r requirements.txt"
HOME_HINT = f"Point --home (or {ENV_HOME}) at a folder you can write to."


class ConfigError(Exception):
    """A problem with local setup. The message is shown to the user as is."""


# ---------- paths ----------

def default_home(environ: Optional[Mapping[str, str]] = None, platform: Optional[str] = None,
                 user_home: Optional[Path] = None) -> Path:
    environ = os.environ if environ is None else environ
    platform = sys.platform if platform is None else platform
    user_home = Path.home() if user_home is None else user_home
    if platform.startswith("win") and environ.get("APPDATA"):
        return Path(environ["APPDATA"]) / APP_DIR
    base = environ.get("XDG_CONFIG_HOME") or str(user_home / ".config")
    return Path(base) / APP_DIR


def resolve_home(flag: Optional[str], environ: Optional[Mapping[str, str]] = None) -> Path:
    """The --home flag wins, then RECEIPT_LOGGER_HOME, then the platform default."""
    environ = os.environ if environ is None else environ
    if flag:
        return Path(flag).expanduser()
    if environ.get(ENV_HOME):
        return Path(environ[ENV_HOME]).expanduser()
    return default_home(environ)


def display_path(path: Path, user_home: Optional[Path] = None) -> str:
    """Show a path with the home directory written as ~ so output can be shared safely.

    Control and format characters in the path are shown as "?" (see core.printable).
    """
    user_home = Path.home() if user_home is None else user_home
    p = Path(path)
    try:
        if p.is_absolute():
            return core.printable(Path("~") / p.relative_to(user_home))
    except ValueError:
        pass
    return core.printable(p)


def ensure_private_dir(path: Path) -> None:
    """Create the directory owner-only. An existing directory is left as it is."""
    path = Path(path)
    try:
        if path.is_dir():
            return
        path.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            os.chmod(path, 0o700)
    except FileExistsError:
        raise ConfigError(f"{display_path(path)} is a file, not a folder. {HOME_HINT}") from None
    except OSError as exc:
        raise ConfigError(f"Can't create the folder {display_path(path)}: {exc.strerror or exc}. "
                          f"{HOME_HINT}") from None


@contextlib.contextmanager
def exclusive_lock(home: Path) -> Iterator[None]:
    """Hold add.lock in home for the duration, or fail at once if another process holds it.

    Uses flock, which the system releases when the process ends, so a crash
    never leaves a stale lock. Where flock doesn't exist (Windows), this does
    nothing.
    """
    try:
        import fcntl
    except ImportError:
        yield
        return
    ensure_private_dir(home)
    path = Path(home) / LOCK_NAME
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ConfigError("Another receipt-logger add is running with this home folder. "
                              "Wait for it to finish, then run this one again.") from None
        yield
    finally:
        os.close(fd)  # closing the file releases the lock


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """Write text so a crash leaves either the old file or the new one, never half of one.

    The temporary file is created with owner-only permissions before any data
    is written, so a token is never readable by other users, even briefly.
    """
    path = Path(path)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix="." + path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name == "posix":
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: Path, what: str) -> object:
    """Load a JSON file. A missing file raises FileNotFoundError; anything else wrong, ConfigError."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
        if isinstance(exc, json.JSONDecodeError):
            reason = f"not valid JSON (line {exc.lineno}, column {exc.colno})"
        raise ConfigError(f"Can't read the {what} at {display_path(path)}: {reason}. "
                          "Fix it, or move it aside and start again.") from None


# ---------- config ----------

@dataclass
class Config:
    drive_folder_id: Optional[str] = None
    drive_folder_name: Optional[str] = "Receipts"
    spreadsheet_id: Optional[str] = None
    spreadsheet_title: Optional[str] = "Receipt log"
    sheet_range: str = core.default_range(core.DEFAULT_COLUMNS)
    columns: list = field(default_factory=lambda: list(core.DEFAULT_COLUMNS))
    categories: list = field(default_factory=lambda: list(core.DEFAULT_CATEGORIES))
    people: list = field(default_factory=list)
    provider_aliases: dict = field(default_factory=dict)
    year_folders: bool = True
    scopes: list = field(default_factory=lambda: [core.SCOPE_DRIVE_FILE])
    version: int = CONFIG_VERSION

    @property
    def range(self) -> core.SheetRange:
        return core.parse_sheet_range(self.sheet_range)

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "drive_folder_id": self.drive_folder_id,
            "drive_folder_name": self.drive_folder_name,
            "spreadsheet_id": self.spreadsheet_id,
            "spreadsheet_title": self.spreadsheet_title,
            "sheet_range": self.sheet_range,
            "columns": list(self.columns),
            "categories": list(self.categories),
            "people": list(self.people),
            "provider_aliases": dict(self.provider_aliases),
            "year_folders": self.year_folders,
            "scopes": list(self.scopes),
        }

    @classmethod
    def from_dict(cls, data: object) -> "Config":
        if not isinstance(data, dict):
            raise ConfigError("The config must be a JSON object.")
        unknown = sorted(set(data) - set(cls().to_dict()))
        if unknown:
            raise ConfigError(f"Unknown setting(s): {', '.join(unknown)}.")
        cfg = cls(**data)
        cfg.validate()
        return cfg

    def validate(self) -> None:
        """Check every setting; also tidies column names. Raises ConfigError."""
        def text_list(name: str, value: object, allow_empty: bool) -> None:
            if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
                raise ConfigError(f"'{name}' must be a list of names.")
            if not allow_empty and not value:
                raise ConfigError(f"'{name}' can't be empty.")
            folded = [" ".join(v.split()).casefold() for v in value]
            if len(set(folded)) != len(folded):
                raise ConfigError(f"'{name}' lists the same name twice.")

        if self.version != CONFIG_VERSION or isinstance(self.version, bool):
            raise ConfigError(f"This config is version {self.version!r}; this receipt-logger reads "
                              f"version {CONFIG_VERSION}.")
        for id_key, name_key, what in (("drive_folder_id", "drive_folder_name", "Drive folder"),
                                       ("spreadsheet_id", "spreadsheet_title", "sheet")):
            value, name = getattr(self, id_key), getattr(self, name_key)
            if value is not None and not (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{10,}", value)):
                raise ConfigError(f"'{id_key}' doesn't look like a Google {what} id.")
            if name is not None and not isinstance(name, str):
                raise ConfigError(f"'{name_key}' must be text.")
            if value is None and not (name and name.strip()):
                raise ConfigError(f"Set '{id_key}', or '{name_key}' so receipt-logger can create the {what}.")
        if not isinstance(self.sheet_range, str):
            raise ConfigError("'sheet_range' must be text such as Receipts!A:I.")
        if not isinstance(self.columns, list):
            raise ConfigError("'columns' must be a list of field names.")
        try:
            rng = core.parse_sheet_range(self.sheet_range)
            self.columns = core.validate_columns(self.columns, rng.width)
        except core.ReceiptError as exc:
            raise ConfigError(str(exc)) from None
        text_list("categories", self.categories, allow_empty=False)
        text_list("people", self.people, allow_empty=True)
        if not isinstance(self.provider_aliases, dict) or not all(
                isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
                for k, v in self.provider_aliases.items()):
            raise ConfigError("'provider_aliases' must map a name as typed to the name to log.")
        if not isinstance(self.year_folders, bool):
            raise ConfigError("'year_folders' must be true or false.")
        if (not isinstance(self.scopes, list) or not self.scopes
                or not all(s in core.KNOWN_SCOPES for s in self.scopes)):
            raise ConfigError("'scopes' must list Google scopes from: " + ", ".join(core.KNOWN_SCOPES))
        if not ({core.SCOPE_DRIVE_FILE, core.SCOPE_DRIVE} & set(self.scopes)):
            raise ConfigError("'scopes' must include a Drive scope (drive.file or drive).")


def load_config(path: Path) -> Config:
    try:
        data = read_json(path, "config")
    except FileNotFoundError:
        raise ConfigError(f"No config at {display_path(path)}. Create one with: "
                          "python3 -m receipt_logger init") from None
    try:
        return Config.from_dict(data)
    except ConfigError as exc:
        raise ConfigError(f"The config at {display_path(path)} is not valid: {exc}") from None


def save_config(path: Path, cfg: Config) -> None:
    cfg.validate()
    ensure_private_dir(path.parent)
    atomic_write_text(path, json.dumps(cfg.to_dict(), indent=2) + "\n")


# ---------- ledger ----------

LEDGER_WHERE = "an entry in this computer's ledger"


def load_ledger(path: Path) -> list:
    try:
        data = read_json(path, "ledger")
    except FileNotFoundError:
        return []
    if not isinstance(data, dict) or not isinstance(data.get("receipts"), list):
        raise ConfigError(f"The ledger at {display_path(path)} is not in the expected format. "
                          "Move it aside to start a new one.")
    return [r for r in data["receipts"] if isinstance(r, dict)]


def ledger_records(entries: list) -> list:
    return [dict(e, where=LEDGER_WHERE) for e in entries]


def append_ledger(path: Path, entry: Mapping[str, str], now: Optional[datetime] = None) -> None:
    entries = load_ledger(path)
    stamp = (now or datetime.now(timezone.utc)).replace(microsecond=0).isoformat()
    entries.append(dict(entry, logged_at=stamp))
    ensure_private_dir(path.parent)
    atomic_write_text(path, json.dumps({"version": 1, "receipts": entries}, indent=2) + "\n")


# ---------- OAuth client file and saved sign-in ----------

def find_client_secrets(flag: Optional[str], environ: Optional[Mapping[str, str]], home: Path) -> Path:
    """The --client-secrets flag, then RECEIPT_LOGGER_CLIENT_SECRETS, then client_secret.json in home."""
    environ = os.environ if environ is None else environ
    if flag:
        path = Path(flag).expanduser()
    elif environ.get(ENV_CLIENT_SECRETS):
        path = Path(environ[ENV_CLIENT_SECRETS]).expanduser()
    else:
        path = home / CLIENT_NAME
        if not path.exists():
            raise ConfigError(
                "Signing in needs a Google OAuth client file. Create a Desktop app client in Google Cloud "
                'Console (step 2 of "Real uploads" in the README), then pass --client-secrets PATH, '
                f"set {ENV_CLIENT_SECRETS}, or save it as {display_path(path)}.")
    if not path.is_file():
        raise ConfigError(f"OAuth client file not found: {display_path(path)}")
    return path


def check_client_secrets(path: Path) -> None:
    """Make sure the file is a Desktop app OAuth client. Never echoes any value from it."""
    data = read_json(path, "OAuth client file")
    if not isinstance(data, dict):
        raise ConfigError(f"{display_path(path)} is not a Google OAuth client file.")
    if "installed" not in data:
        kind = "a web app client" if "web" in data else (
            "a service account key" if data.get("type") == "service_account" else "not an OAuth client file")
        raise ConfigError(f"{display_path(path)} is {kind}. Create an OAuth client of type "
                          "'Desktop app' in Google Cloud Console and use its JSON file.")
    installed = data["installed"]
    if not isinstance(installed, dict) or not installed.get("client_id") or not installed.get("client_secret"):
        raise ConfigError(f"{display_path(path)} is missing its client id or secret. Download it again.")


def short_scope(scope: str) -> str:
    """'https://.../auth/drive.file' -> 'drive.file'. Short names pass through unchanged."""
    return scope.rstrip("/").rsplit("/", 1)[-1]


def token_scopes(path: Path) -> list:
    """Short names of the scopes recorded in a saved sign-in (and nothing else from it), or []."""
    try:
        data = read_json(path, "saved sign-in")
    except (FileNotFoundError, ConfigError):
        return []
    scopes = data.get("scopes") if isinstance(data, dict) else None
    if isinstance(scopes, str):
        scopes = scopes.split()
    return [short_scope(s) for s in scopes if isinstance(s, str)] if isinstance(scopes, list) else []


def scopes_covered(granted: list, wanted: list) -> bool:
    """True if a sign-in with the granted scopes can do everything the wanted scopes allow."""
    have = {short_scope(s) for s in granted}
    for scope in map(short_scope, wanted):
        if scope in have:
            continue
        if core.SCOPE_DRIVE in have and scope in (core.SCOPE_DRIVE_FILE, core.SCOPE_SHEETS):
            continue  # full Drive access also covers drive.file and the Sheets API
        return False
    return True


def extra_scopes(granted: list, wanted: list) -> list:
    """The granted scopes (short names, in order, once each) that reach further than the wanted scopes do.

    A saved sign-in is reused whenever it covers what the config needs, so one
    made for an earlier, wider config keeps that access after the config is
    narrowed. This is what it still has beyond the config: for a drive sign-in
    and a drive.file config, ["drive"].
    """
    extra = []
    for scope in map(short_scope, granted):
        if scope not in extra and not scopes_covered(list(wanted), [scope]):
            extra.append(scope)
    return extra
