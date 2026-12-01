"""Command line: init, connect, add, status and logout.

Run "python3 -m receipt_logger COMMAND --help" for the options of each command.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import stat
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import IO, Callable, Mapping, Optional, Sequence

from . import __version__, config, core

PROG = "python3 -m receipt_logger"
GOOGLE_MODULES = ("googleapiclient", "google_auth_oauthlib", "google_auth_httplib2")
PERMISSIONS_PAGE = "https://myaccount.google.com/permissions"

# Keys of an add --fields-json file, with the receipt detail each one gives.
FIELD_KEYS = {"date": "service_date", "provider": "provider", "amount": "amount", "category": "category",
              "for": "person", "notes": "notes"}
REQUIRED_FIELD_KEYS = ("date", "provider", "amount", "category")
DETAIL_FLAGS = {"date": "--date", "provider": "--provider", "amount": "--amount", "category": "--category",
                "person": "--for", "notes": "--notes"}
MAX_FIELDS_CHARS = 64 * 1024

SCOPE_NOTES = {
    (core.SCOPE_DRIVE_FILE,):
        "receipt-logger will ask only for drive.file access, so it can see and change the folder, "
        "sheet and files it creates, and nothing else in your Drive.",
    (core.SCOPE_DRIVE_FILE, core.SCOPE_SHEETS):
        "Using a sheet you already have needs the spreadsheets scope, which covers all of your "
        "Google Sheets. Drive access stays limited to files receipt-logger creates (drive.file). "
        "To avoid the wider scope, let receipt-logger create the sheet.",
    (core.SCOPE_DRIVE,):
        "Uploading into a folder you already have needs full Drive access, because drive.file only "
        "reaches files receipt-logger created. To avoid that, let it create a new folder and move "
        "older receipts into it yourself.",
}


def wider_access_note(home: Path, wanted: Sequence[str]) -> Optional[str]:
    """One line saying the saved sign-in grants more than the config asks for, or None when it doesn't.

    The sign-in is reused as long as it covers the config, so narrowing the
    config (say, from a folder of your own to one the tool creates) does not
    narrow the access. Nothing is blocked; the line says how to drop it.
    Scope names read from the token file are untrusted text, hence shown().
    """
    extra = config.extra_scopes(config.token_scopes(Path(home) / config.TOKEN_NAME), list(wanted))
    if not extra:
        return None
    access = core.shown(core.describe_scopes(extra), 200)
    return (f"the saved sign-in grants more than this config asks for: {access}. "
            f'To drop the wider access, run "{PROG} logout --revoke", then connect to sign in again.')


@dataclass
class Context:
    home: Path
    environ: Mapping[str, str]
    ask: Callable[[str], str]
    say: Callable[..., None]
    client_factory: Callable
    revoke: Callable[[Path], bool]
    home_flag: Optional[str] = None
    stdin: Optional[IO[str]] = None


# ---------- parser ----------

def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--home", metavar="DIR", default=argparse.SUPPRESS,
                        help=f"folder for the config, saved sign-in and ledger (default: ${config.ENV_HOME}, "
                             "else receipt-logger in $XDG_CONFIG_HOME or ~/.config, or in %%APPDATA%% on "
                             "Windows; status shows the folder in use)")
    secrets = argparse.ArgumentParser(add_help=False)
    secrets.add_argument("--client-secrets", metavar="PATH",
                         help=f"Google OAuth client file (Desktop app), needed only to sign in. Default: "
                              f"${config.ENV_CLIENT_SECRETS}, else {config.CLIENT_NAME} in the home folder")

    parser = argparse.ArgumentParser(
        prog=PROG, parents=[common],
        description="File medical receipts, for example for a health savings or flexible spending account "
                    "(HSA or FSA): upload each one to a Google Drive folder you choose and log it as a row "
                    "in a Google Sheet.",
        epilog="Start with: init, then connect, then add. Use add --dry-run to preview without Google.")
    parser.add_argument("--version", action="version", version=f"receipt-logger {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)

    p = sub.add_parser("init", parents=[common], help="create the config (asks a few questions)",
                       description="Create the config file. Asks where receipts go unless --defaults is given. "
                                   "Nothing is sent to Google.")
    p.add_argument("--folder", metavar="LINK", help="link to (or id of) a Drive folder you already have; "
                                                    "default: connect creates a new one")
    p.add_argument("--folder-name", metavar="NAME", help='name for a new Drive folder (default "Receipts")')
    p.add_argument("--sheet", metavar="LINK", help="link to (or id of) a Google Sheet you already have; "
                                                   "default: connect creates a new one in the folder")
    p.add_argument("--sheet-title", metavar="TITLE", help='title for a new sheet (default "Receipt log")')
    p.add_argument("--columns", metavar="LIST", help="fields in sheet order, separated by commas, - for a column "
                                                     f"to leave alone (default: {','.join(core.DEFAULT_COLUMNS)})")
    p.add_argument("--range", metavar="RANGE", help="tab and columns of the log, e.g. Receipts!A:I "
                                                    "(default: tab Receipts, starting at column A)")
    p.add_argument("--people", metavar="NAMES", help="names of the people expenses can be for, separated by commas")
    p.add_argument("--categories", metavar="LIST", help="categories, separated by commas "
                                                        f"(default: {', '.join(core.DEFAULT_CATEGORIES)})")
    p.add_argument("--no-year-folders", action="store_true", help="put receipts directly in the folder, "
                                                                  "not in a subfolder per year")
    p.add_argument("--defaults", action="store_true", help="ask nothing: use the flags given and defaults")
    p.add_argument("--force", action="store_true", help="replace an existing config")

    sub.add_parser("connect", parents=[common, secrets],
                   help="sign in to Google, then create or check the folder and sheet",
                   description="Sign in to Google (opens a browser the first time), create the Drive folder "
                               "and sheet if the config says to, and write the sheet's header row.")

    p = sub.add_parser("add", parents=[common, secrets], help="file one receipt",
                       description="Upload one receipt to Drive and add its row to the sheet. "
                                   "Stops without changing anything if the receipt is already logged. "
                                   "Give the details with --date, --provider, --amount and --category "
                                   "(and optionally --for and --notes), or all of them in --fields-json.")
    p.add_argument("file", help="the receipt: a PDF or an image (PNG, JPEG, GIF, WebP, TIFF or HEIC)")
    p.add_argument("--fields-json", metavar="PATH",
                   help="read the details from a JSON file ('-' for standard input) holding one object with the "
                        "keys date, provider, amount, category and optionally for and notes, instead of the "
                        "flags below; keeps text read off a receipt out of the command line")
    p.add_argument("--date", help="date of service: YYYY-MM-DD (M/D/YYYY and 'Jan 15, 2026' work)")
    p.add_argument("--provider", help="who provided the care or sold the item")
    p.add_argument("--amount", help="the amount you paid, for example 125 or 1,234.50")
    p.add_argument("--category", help="one of the categories in the config")
    p.add_argument("--for", dest="person", metavar="NAME",
                   help="who the expense was for (required when the config lists people)")
    p.add_argument("--notes", help="a short note for the sheet")
    p.add_argument("--dry-run", action="store_true",
                   help="show what would be uploaded and logged, without contacting Google")
    p.add_argument("--allow-duplicate", action="store_true",
                   help="log it even though it matches a receipt already logged")

    sub.add_parser("status", parents=[common], help="show the config, sign-in and ledger",
                   description="Show where receipts go, whether a sign-in is saved, and how many receipts "
                               "this computer has logged. Never prints secrets.")

    p = sub.add_parser("logout", parents=[common], help="remove the saved Google sign-in",
                       description="Delete the saved sign-in from this computer.")
    p.add_argument("--revoke", action="store_true",
                   help="also ask Google to revoke it first (needs the network)")
    return parser


# ---------- init ----------

def _split_names(text: str, field: str, required: bool) -> list:
    names = [core.clean_text(n, field) for n in str(text).split(",") if n.strip()]
    if required and not names:
        raise core.ReceiptError(f"Give at least one {field}.")
    folded = [n.casefold() for n in names]
    if len(set(folded)) != len(folded):
        raise core.ReceiptError(f"A {field} is listed twice.")
    return names


def _yes_no(text: str) -> bool:
    t = str(text).strip().lower()
    if t in ("y", "yes", "true"):
        return True
    if t in ("n", "no", "false"):
        return False
    raise core.ReceiptError("Answer yes or no.")


def _optional_id(what: str) -> Callable[[str], Optional[str]]:
    return lambda text: core.parse_drive_id(text, what) if text.strip() else None


def _question(ctx: Context, interactive: bool, question: str, default: str, parse: Callable):
    if not interactive:
        return parse(default)
    prompt = f"{question} [{default}]: " if default else f"{question}: "
    while True:
        try:
            answer = ctx.ask(prompt)
        except EOFError:
            raise config.ConfigError("init stopped because no answer was given. Run it in a terminal, "
                                     "or pass --defaults with the flags you need.") from None
        try:
            return parse(answer.strip() or default)
        except (core.ReceiptError, config.ConfigError) as exc:
            ctx.say(f"  {exc} Try again.")


def cmd_init(args, ctx: Context) -> int:
    path = ctx.home / config.CONFIG_NAME
    if path.exists() and not args.force:
        raise config.ConfigError(f"A config already exists at {config.display_path(path)}. "
                                 "Pass --force to replace it (the saved sign-in and ledger are kept).")
    ask = not args.defaults
    if ask:
        ctx.say("Setting up receipt-logger. Press Enter to accept the answer in brackets.")

    folder = _question(ctx, ask, "Drive folder: paste a link to a folder you already have, "
                       "or press Enter to create a new one", args.folder or "", _optional_id("Drive folder"))
    folder_name = None
    if folder is None:
        folder_name = _question(ctx, ask, "Name for the new Drive folder", args.folder_name or "Receipts",
                                lambda t: core.clean_text(t, "folder name"))
    sheet = _question(ctx, ask, "Google Sheet: paste a link to a sheet you already have, "
                      "or press Enter to create a new one", args.sheet or "", _optional_id("Sheet"))
    sheet_title = None
    if sheet is None:
        sheet_title = _question(ctx, ask, "Title for the new sheet", args.sheet_title or "Receipt log",
                                lambda t: core.clean_text(t, "sheet title"))
    if ask:
        ctx.say("Fields you can log: " + ", ".join(core.FIELDS) + " (- leaves a column alone).")
    columns = _question(ctx, ask, "Columns, in sheet order", args.columns or ",".join(core.DEFAULT_COLUMNS),
                        core.parse_columns)

    def parse_range(text: str) -> core.SheetRange:
        rng = core.parse_sheet_range(text)
        core.validate_columns(columns, rng.width)
        return rng

    rng = _question(ctx, ask, "Sheet tab and columns", args.range or core.default_range(columns), parse_range)
    people = _question(ctx, ask, "Who can expenses be for? Names separated by commas, or Enter for no fixed list",
                       args.people or "", lambda t: _split_names(t, "name", required=False))
    categories = _question(ctx, ask, "Categories, separated by commas",
                           args.categories or ", ".join(core.DEFAULT_CATEGORIES),
                           lambda t: _split_names(t, "category", required=True))
    year_folders = _question(ctx, ask, "Put each year's receipts in a subfolder named after the year? (yes/no)",
                             "no" if args.no_year_folders else "yes", _yes_no)

    cfg = config.Config(drive_folder_id=folder, drive_folder_name=folder_name, spreadsheet_id=sheet,
                        spreadsheet_title=sheet_title, sheet_range=str(rng), columns=columns,
                        categories=categories, people=people, year_folders=year_folders,
                        scopes=core.scopes_for(folder is not None, sheet is not None))
    config.save_config(path, cfg)

    ctx.say(f"Saved the config to {config.display_path(path)}")
    ctx.say(f"  Drive folder  {_folder_text(cfg)}")
    ctx.say(f"  Sheet         {_sheet_text(cfg)}")
    ctx.say(f"  Columns       {', '.join(cfg.columns)}")
    ctx.say(f"  People        {', '.join(cfg.people) or '(no fixed list)'}")
    ctx.say(f"  Categories    {', '.join(cfg.categories)}")
    wider = wider_access_note(ctx.home, cfg.scopes)
    if wider:  # the usual note would promise limits that the saved sign-in doesn't have
        ctx.say(f"Google access: this config asks for {core.describe_scopes(cfg.scopes)}, but {wider}")
    else:
        ctx.say("Google access: " + SCOPE_NOTES[tuple(cfg.scopes)])
    home = f" --home {config.display_path(ctx.home)}" if ctx.home_flag else ""
    ctx.say("Next, get a Google OAuth client file (step 2 of \"Real uploads\" in the README), then run:")
    ctx.say(f"  {PROG} connect --client-secrets PATH{home}")
    return 0


def _folder_text(cfg: config.Config) -> str:
    # Names saved from Drive are untrusted text, so they are printed with shown().
    if cfg.drive_folder_id:
        name = f'"{core.shown(cfg.drive_folder_name)}" ' if cfg.drive_folder_name else ""
        text = f"{name}(id {cfg.drive_folder_id})"
    else:
        text = f'new folder "{core.shown(cfg.drive_folder_name)}", created by connect'
    return text + (", with a subfolder per year" if cfg.year_folders else "")


def _sheet_text(cfg: config.Config) -> str:
    if cfg.spreadsheet_id:
        name = f'"{core.shown(cfg.spreadsheet_title)}" ' if cfg.spreadsheet_title else ""
        text = f"{name}(id {cfg.spreadsheet_id})"
    else:
        text = f'new sheet "{core.shown(cfg.spreadsheet_title)}", created by connect'
    return f"{text}, range {core.shown(cfg.range)}"


# ---------- connect and add ----------

def google_client_factory(ctx: Context, cfg: config.Config, secrets_flag: Optional[str]):
    from . import google_adapter  # stdlib-only module; it imports the Google libraries itself
    return google_adapter.open_client(
        ctx.home, lambda: config.find_client_secrets(secrets_flag, ctx.environ, ctx.home), cfg.scopes, ctx.say)


def _default_revoke(token_path: Path) -> bool:
    from . import google_adapter
    return google_adapter.revoke_token(token_path)


def _warn_if_wider(ctx: Context, cfg: config.Config) -> None:
    """Before a command uses the saved sign-in: say so, in one line, if it grants more than the config needs."""
    wider = wider_access_note(ctx.home, cfg.scopes)
    if wider:
        ctx.say(f"Warning: {wider}")


def cmd_connect(args, ctx: Context) -> int:
    path = ctx.home / config.CONFIG_NAME
    cfg = config.load_config(path)
    _warn_if_wider(ctx, cfg)
    client = ctx.client_factory(ctx, cfg, args.client_secrets)
    core.ensure_destination(client, cfg, save=lambda c: config.save_config(path, c), say=ctx.say)
    return 0


def check_add_args(parser: argparse.ArgumentParser, args) -> None:
    """add takes the details either as flags or from --fields-json, never both (a usage error, exit 2)."""
    given = [flag for attr, flag in DETAIL_FLAGS.items() if getattr(args, attr) is not None]
    if args.fields_json is not None:
        if given:
            parser.error(f"give the receipt details with --fields-json or with flags, not both "
                         f"(also given: {', '.join(given)})")
        return
    missing = [DETAIL_FLAGS[a] for a in ("date", "provider", "amount", "category") if getattr(args, a) is None]
    if missing:
        parser.error(f"add needs {', '.join(missing)}, or --fields-json PATH")


def _refuse_repeated_keys(pairs: list) -> dict:
    keys = [k for k, _ in pairs]
    repeated = sorted({k for k in keys if keys.count(k) > 1})
    if repeated:
        raise core.ReceiptError(f"The fields file repeats the key(s): {core.shown(', '.join(repeated))}.")
    return dict(pairs)


def _refuse_constant(name: str):
    raise ValueError(f"{name} is not a number")


def load_fields(source: str, stdin: Optional[IO[str]] = None) -> dict:
    """The receipt details in an add --fields-json file, as prepare_receipt takes them.

    The file holds one JSON object with the keys date, provider, amount and
    category, and optionally for and notes. Values are text (the amount may also
    be a JSON number). Any other key, a repeated key or a value of another type
    is refused. The values then go through the same checks as the flags, so a
    provider such as "x'; touch pwned; '" is logged as that text and nothing more.
    """
    from_stdin = source == "-"
    label = "standard input" if from_stdin else config.display_path(Path(source).expanduser())
    try:
        if from_stdin:
            text = (stdin if stdin is not None else sys.stdin).read(MAX_FIELDS_CHARS + 1).lstrip("\ufeff")
        else:
            with open(Path(source).expanduser(), encoding="utf-8-sig") as fh:  # -sig: a byte-order mark is fine
                text = fh.read(MAX_FIELDS_CHARS + 1)
    except (FileNotFoundError, NotADirectoryError):
        raise core.ReceiptError(f"Fields file not found: {label}") from None
    except UnicodeDecodeError:
        raise core.ReceiptError(f"The fields file {label} is not UTF-8 text.") from None
    except OSError as exc:
        raise core.ReceiptError(f"Can't read the fields file {label}: {exc.strerror or core.printable(exc)}") from None
    if len(text) > MAX_FIELDS_CHARS:
        raise core.ReceiptError(f"The fields file {label} is over 64 KB. It should hold one receipt's details.")
    try:
        data = json.loads(text, parse_float=Decimal, parse_constant=_refuse_constant,
                          object_pairs_hook=_refuse_repeated_keys)
    except json.JSONDecodeError as exc:
        raise core.ReceiptError(f"The fields file {label} is not valid JSON (line {exc.lineno}, "
                                f"column {exc.colno}).") from None
    except core.ReceiptError:
        raise
    except ValueError as exc:
        raise core.ReceiptError(f"The fields file {label} is not valid: {exc}.") from None
    if not isinstance(data, dict):
        raise core.ReceiptError(f"The fields file {label} must hold one JSON object, such as "
                                '{"date": "2026-03-12", "provider": "Example Clinic", "amount": "125.00", '
                                '"category": "Medical"}.')
    unknown = sorted(set(data) - set(FIELD_KEYS))
    if unknown:
        raise core.ReceiptError(f"Unknown key(s) in the fields file: {core.shown(', '.join(unknown))}. "
                                f"Use {', '.join(FIELD_KEYS)}.")
    missing = [k for k in REQUIRED_FIELD_KEYS if k not in data]
    if missing:
        raise core.ReceiptError(f"The fields file is missing {', '.join(missing)}.")
    fields = {"person": "", "notes": ""}
    for key, value in data.items():
        if key == "amount" and isinstance(value, (int, Decimal)) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str):
            raise core.ReceiptError(f"'{key}' in the fields file must be text in double quotes.")
        fields[FIELD_KEYS[key]] = value
    return fields


def cmd_add(args, ctx: Context) -> int:
    path = ctx.home / config.CONFIG_NAME
    configured = path.exists()
    if configured:
        cfg = config.load_config(path)
    elif args.dry_run:
        cfg = config.Config()
    else:
        raise config.ConfigError(f"No config at {config.display_path(path)}. Create one with: {PROG} init")

    if args.fields_json is not None:
        details = load_fields(args.fields_json, ctx.stdin)
    else:
        details = {attr: getattr(args, attr) or "" for attr in DETAIL_FLAGS}
        details["service_date"] = details.pop("date")
    receipt = core.prepare_receipt(
        Path(args.file).expanduser(), categories=cfg.categories, people=cfg.people,
        aliases=cfg.provider_aliases, **details)
    ledger_path = ctx.home / config.LEDGER_NAME

    if args.dry_run:
        matches = core.find_duplicates(receipt, config.ledger_records(config.load_ledger(ledger_path)))
        for line in core.dry_run_lines(receipt, cfg, matches, args.file):
            ctx.say(line)
        if not configured:
            ctx.say(f'No config yet, so this used the default layout. Run "{PROG} init" before a real upload.')
        return 1 if matches and not args.allow_duplicate else 0

    if not cfg.drive_folder_id or not cfg.spreadsheet_id:
        raise config.ConfigError(f"The Drive folder and sheet aren't set up yet. Run: {PROG} connect")
    with config.exclusive_lock(ctx.home):  # read the ledger and the sheet, then write, with no other add between
        prior = config.ledger_records(config.load_ledger(ledger_path))
        _warn_if_wider(ctx, cfg)
        client = ctx.client_factory(ctx, cfg, args.client_secrets)
        filed = core.file_receipt(client, cfg, receipt, prior, allow_duplicate=args.allow_duplicate, say=ctx.say)
        try:
            config.append_ledger(ledger_path, filed.ledger_entry)
            ledger_problem = None
        except (OSError, config.ConfigError) as exc:
            ledger_problem = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)

    where = f"row {filed.row_number}" if filed.row_number else "a new row"
    if filed.problems:
        ctx.say(f"Uploaded the receipt and added {where} to the sheet.")
    else:
        ctx.say(f"Logged in sheet {where}, and the row reads back as written.")
    ctx.say(f"Receipt link: {core.printable(filed.link)}")
    trouble = []
    if filed.problems:
        trouble.append("Checking the new row found a problem:\n  " + "\n  ".join(filed.problems)
                       + "\nCheck that row in the sheet.")
    if ledger_problem:
        trouble.append(f"The receipt is logged in the sheet, but this computer's ledger couldn't be updated "
                       f"({ledger_problem}), so a dry run won't know about it. The sheet check still "
                       "catches it if you add it again.")
    if trouble:
        raise core.ReceiptError("\n".join(trouble))
    return 0


# ---------- status and logout ----------

def _libraries_installed() -> bool:
    for name in GOOGLE_MODULES:
        try:
            if importlib.util.find_spec(name) is None:
                return False
        except (ImportError, ValueError):
            return False
    return True


def cmd_status(args, ctx: Context) -> int:
    say = ctx.say
    cfg_path = ctx.home / config.CONFIG_NAME
    say(f"Home         {config.display_path(ctx.home)}")
    if cfg_path.exists():
        cfg = config.load_config(cfg_path)
        say(f"Config       {config.display_path(cfg_path)}")
        say(f"Drive        {_folder_text(cfg)}")
        say(f"Sheet        {_sheet_text(cfg)}")
        say(f"Columns      {', '.join(cfg.columns)}")
        say(f"People       {', '.join(cfg.people) or '(no fixed list)'}")
        say(f"Categories   {', '.join(cfg.categories)}")
        if cfg.provider_aliases:
            say("Aliases      " + "; ".join(f"{k} -> {v}" for k, v in cfg.provider_aliases.items()))
        say(f"Access       {core.describe_scopes(cfg.scopes)}")
    else:
        say(f"Config       none yet (run: {PROG} init)")

    token = ctx.home / config.TOKEN_NAME
    if token.exists():
        note = ""
        if os.name == "posix":
            mode = stat.S_IMODE(token.stat().st_mode)
            note = (", readable only by you" if not mode & 0o077 else
                    f", WARNING: other users can read it (mode {mode:o}); run chmod 600 on it")
        say(f"Sign-in      saved at {config.display_path(token)}{note}")
        granted = config.token_scopes(token)
        if granted:
            say(f"             grants {core.shown(core.describe_scopes(granted), 200)}")
        wider = wider_access_note(ctx.home, cfg.scopes) if cfg_path.exists() else None
        if wider:
            say(f"             WARNING: {wider}")
    else:
        say("Sign-in      none saved (connect signs in)")

    ledger = config.load_ledger(ctx.home / config.LEDGER_NAME)
    say(f"Ledger       {len(ledger)} receipt(s) logged from this computer")
    libs = ("installed" if _libraries_installed() else
            f"not installed (needed for connect and uploads: {config.INSTALL_HINT})")
    say(f"Google libs  {libs}")
    return 0


def cmd_logout(args, ctx: Context) -> int:
    token = ctx.home / config.TOKEN_NAME
    if not token.exists():
        ctx.say("No saved sign-in to remove.")
        return 0
    revoked = False
    if args.revoke:
        try:
            revoked = ctx.revoke(token)
        except core.RemoteError as exc:
            raise core.RemoteError(f"{exc} Nothing was removed. Try again, or revoke access at "
                                   f"{PERMISSIONS_PAGE} and then run logout without --revoke.") from None
        ctx.say("Google revoked the sign-in." if revoked else "Google says the sign-in was already invalid.")
    try:
        token.unlink()
    except OSError as exc:
        raise config.ConfigError(f"Can't remove {config.display_path(token)}: {exc.strerror or exc}. "
                                 "Delete it yourself.") from None
    ctx.say(f"Removed {config.display_path(token)}.")
    if not revoked:
        ctx.say(f"Google may still list receipt-logger as allowed. Remove it at {PERMISSIONS_PAGE} "
                "(or use logout --revoke next time).")
    return 0


COMMANDS = {"init": cmd_init, "connect": cmd_connect, "add": cmd_add, "status": cmd_status, "logout": cmd_logout}


def main(argv: Optional[Sequence[str]] = None, *, ask: Callable[[str], str] = input,
         environ: Optional[Mapping[str, str]] = None, client_factory: Optional[Callable] = None,
         revoke: Optional[Callable[[Path], bool]] = None, out=None, err=None, stdin=None) -> int:
    """Run one command and return its exit status (0 ok, 1 error or duplicate, 2 bad usage)."""
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "add":
        check_add_args(parser, args)
    env = os.environ if environ is None else environ
    home_flag = getattr(args, "home", None)

    def say(text: str = "") -> None:
        print(text, file=out, flush=True)

    ctx = Context(home=config.resolve_home(home_flag, env), environ=env, ask=ask, say=say,
                  client_factory=client_factory or google_client_factory,
                  revoke=revoke or _default_revoke, home_flag=home_flag, stdin=stdin)
    try:
        if ctx.home.exists() and not ctx.home.is_dir():
            raise config.ConfigError(f"{config.display_path(ctx.home)} is a file, not a folder. {config.HOME_HINT}")
        return COMMANDS[args.command](args, ctx)
    except (core.ReceiptError, core.RemoteError, config.ConfigError) as exc:
        out.flush()
        print(f"error: {exc}", file=err)
        return 1
    except OSError as exc:  # a local file or folder that can't be read or written
        out.flush()
        where = f": {config.display_path(Path(exc.filename))}" if isinstance(exc.filename, str) else ""
        print(f"error: {exc.strerror or exc}{where}", file=err)
        return 1
    except KeyboardInterrupt:
        print("Stopped.", file=err)
        return 130
