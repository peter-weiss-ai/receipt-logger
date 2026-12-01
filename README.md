# receipt-logger

A command-line tool, with an optional Claude Code skill, that files medical receipts, for example for a health savings account (HSA) or flexible spending account (FSA): it uploads each receipt to a Google Drive folder and adds a row to a Google Sheet, so the paperwork for a reimbursement is in one place years later.

[![tests](https://github.com/peter-weiss-ai/receipt-logger/actions/workflows/tests.yml/badge.svg)](https://github.com/peter-weiss-ai/receipt-logger/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.9 to 3.13](https://img.shields.io/badge/python-3.9%20to%203.13-blue.svg)

![A dry run on the sample receipt, excerpt: the file name built from its details, the Drive folder, the sheet and the row it would add, and the duplicate check; nothing is uploaded or logged](docs/images/dry-run.svg)

**[See a receipt go through →](docs/DEMO.md)**

**What it shows:** an AI helper that confirms what it read before it files anything and keeps receipt text out of shell commands, a tool that by default can reach only the Drive files it created, and filing steps that can be re-run safely after a failure without adding a second row or file.

## What it does

- Checks a receipt before anything leaves your computer: the file must really be a PDF or an image (judged by its first bytes, not its extension), the date of service can't be in the future or have a two-digit year, and the amount must be positive with at most two decimals.
- Uploads the file into a subfolder per year under a name built from its details, such as `2026-03-12_example-clinic_sample-patient_125.00_7c09bc5c.pdf`, then appends a row: date of service, provider, amount, category, who it was for, a link to the file, the file name, its SHA-256 (a fingerprint of the file's contents) and a note, in the column order you set.
- Refuses to log the same receipt twice: the same file (same SHA-256), or the same details (date, provider, amount and person, ignoring case, spacing and punctuation in the provider name). A real run checks the sheet and Drive; a dry run checks a local ledger of the receipts logged from this computer.
- Reads the new row back from the sheet and reports any cell that differs from what it wrote.
- `--dry-run` prints exactly what would be uploaded and logged without contacting Google. It works on a fresh clone with nothing installed.
- The optional Claude Code skill in `skill/SKILL.md` reads a receipt you drop in, extracts the fields, confirms them with you, then runs the tool with the fields in a JSON file (`--fields-json`), so text read off a receipt never becomes part of a shell command. The skill also tells Claude to treat receipt text as data; that is guidance to the model, not an enforced control, so the confirm step and the dry run are the real checks.

## Quick start

From a fresh clone, with Python 3.9 or newer and no packages installed:

```bash
python3 -m unittest discover -s tests
python3 -m receipt_logger add examples/sample-receipt.pdf --date 2026-03-12 \
  --provider "example clinic" --amount '$125' --category medical --for "Sample Patient" \
  --notes "Office visit" --dry-run
```

The dry run reads the fictional receipt in `examples/` and prints:

```text
Dry run: nothing is uploaded or logged.

Receipt     examples/sample-receipt.pdf (PDF, 1,389 bytes)
SHA-256     7c09bc5c29231e36113a400c341c541878eb9bb5eb9e9f1c07ad4ada4d7356cf
Upload as   2026-03-12_example-clinic_sample-patient_125.00_7c09bc5c.pdf
Into        Drive folder "Receipts" / "2026"
Log to      sheet "Receipt log", range Receipts!A:I

Row to append:
  A  Date of service  2026-03-12
  B  Provider         Example Clinic
  C  Amount           125.00
  D  Category         Medical
  E  For              Sample Patient
  F  Receipt link     (Drive link, added after the upload)
  G  File name        2026-03-12_example-clinic_sample-patient_125.00_7c09bc5c.pdf
  H  SHA-256          7c09bc5c29231e36113a400c341c541878eb9bb5eb9e9f1c07ad4ada4d7356cf
  I  Notes            Office visit

Duplicate check: no match in this computer's ledger. A real run also checks the sheet and Drive before writing anything.
No config yet, so this used the default layout. Run "python3 -m receipt_logger init" before a real upload.
```

### Real uploads

These steps need your own Google account, so they can't run on a fresh clone without setup.

1. Install the Google client libraries: `python3 -m pip install -r requirements.txt`. If pip refuses with "externally-managed-environment" (Homebrew Python, recent Debian and Ubuntu), use a virtual environment instead: `python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt`, then type `.venv/bin/python` wherever these steps say `python3`.
2. Create an OAuth client for yourself in Google Cloud Console:
   - create a project and enable the Google Drive API and the Google Sheets API;
   - on the OAuth consent screen choose "External" and add your own Google account as a test user;
   - create an OAuth client ID of type "Desktop app" and download its JSON file.

   While the app is in Testing mode, Google expires the sign-in after 7 days and the tool opens the browser to sign in again. Publishing the app on the consent screen lifts that limit.
3. Run `python3 -m receipt_logger init`. It asks a few questions; pressing Enter at each one gives a new folder "Receipts", a new sheet "Receipt log", the default columns and a subfolder per year. Nothing is sent to Google. The config goes to the tool's home folder, `receipt-logger` under `~/.config` by default (`--home DIR` or `$RECEIPT_LOGGER_HOME` change it, and `status` shows it).
4. Run `python3 -m receipt_logger connect --client-secrets PATH`, where PATH is the JSON file from step 2. Your browser opens to sign in; then it creates the folder and the sheet and writes the header row. If it stops partway, for example because an API isn't enabled yet, fix the cause and run the same command again: it reuses what it already created.
5. File receipts with `add` as in the dry run above, without `--dry-run`, or pass `--fields-json PATH` instead of the detail flags: one JSON object with the keys `date`, `provider`, `amount`, `category` and optionally `for` and `notes` (like `examples/sample-fields.json`; `-` reads standard input). If a run fails partway, run the same command again. To correct a receipt, delete its row in the sheet and run `add` again with the right details.
6. To sign out, run `python3 -m receipt_logger logout --revoke`: it asks Google to revoke the sign-in, then deletes the saved copy. You can also remove the app at https://myaccount.google.com/permissions and run `logout`.

`python3 -m receipt_logger status` shows the current setup at any time. To log a provider under one spelling however it is typed, add aliases to `config.json` in the home folder, for example `"provider_aliases": {"Example Clnc": "Example Clinic"}`; `status` lists them.

To use the Claude Code skill, copy it with the package and this README next to it, then start a new Claude Code session:

```bash
mkdir -p ~/.claude/skills/receipt-logger
cp -R skill/SKILL.md README.md receipt_logger requirements.txt ~/.claude/skills/receipt-logger/
```

## How it works

```mermaid
flowchart LR
    A[Receipt file and details] --> B[Validate file type, date, amount, names]
    B --> C{Already in the sheet?<br/>same file, same details}
    C -- yes --> X[Stop and show the match]
    C -- no --> D[Upload to Drive<br/>folder / year / stable name]
    D --> E[Append the row]
    E --> F[Read the row back and compare]
    F --> G[Record in the local ledger]
```

`core.py` makes every decision (validation, the file name, the row, duplicate checks, the filing steps) using only the standard library, and talks to Google through a small client object. `google_adapter.py` is that client: the only module that imports the Google libraries, and only when you connect or upload. `cli.py` wires the commands together. Before uploading, a real run looks in Drive for a file with the same stable name, left by an earlier run that stopped before the sheet step, and reuses it.

## Design decisions

- **Least-privilege Google access.** By default the tool creates its own folder and sheet and asks only for the `drive.file` scope, which reaches the files this app created and nothing else in your Drive. Using a folder or sheet you made yourself needs a wider scope; `init` picks the narrowest scope for your answers and says what it allows (`status` shows it). A saved sign-in is reused as long as it covers the config, so narrowing the config later does not narrow the access by itself: while the saved sign-in grants more than the config asks for, `init`, `status`, `connect` and `add` say so in one line, and `logout --revoke` followed by `connect` drops it. Trade-off: to stay on drive.file, older receipts have to be moved into the tool's folder by hand.
- **Every step can be repeated safely.** A file's name is built from the date, provider, person, amount and the first 8 hex digits of its SHA-256, so if a run uploads the file and then fails before adding the row, running the same command again finds that upload and reuses it. `connect` saves each new folder or sheet id as soon as Google returns it. Appends and creates are never retried (`num_retries=0`), because a retry after a lost reply would add a second row or file; reads, renames and resumable uploads are. Trade-off: if you change the details between two runs, the first upload stays in Drive unused.
- **Standard-library core behind a thin adapter.** Everything except the API calls runs against an in-memory fake of Drive and Sheets in the tests, and the only network calls go to Google. Trade-off: the adapter itself is checked against the real client libraries with recorded HTTP replies, not against a live account.
- **Cells that survive any sheet locale.** Amounts are sent as numbers and dates as YYYY-MM-DD; every other text cell gets a leading apostrophe, which makes Sheets store it exactly as typed, so a provider name like `=IMPORTXML(...)` printed on a receipt can't run as a formula, and a note like `March 3` isn't turned into a date. Trade-off: those cells are always text, so a note like `12/03` won't sort as a date.
- **The sheet is the record; a local ledger covers dry runs.** Each logged receipt is also recorded in `ledger.json`, so a dry run can warn about duplicates without signing in. On a real run the sheet decides, so deleting a wrong row and filing the receipt again works. Trade-off: the ledger only knows about receipts logged from this computer.
- **Text from a receipt, a file name or the sheet stays text.** The skill passes a receipt's details in a JSON file, so they never go through a shell, and the tool reads only the six known keys and runs them through the same checks as the flags. File names and anything read back from Drive or the sheet are printed with control characters replaced, so an escape sequence can't retitle the terminal or add lines to the output that Claude reads. Trade-off: those characters appear as `?`.
- **Owner-only files, written atomically.** The config, the saved sign-in (`token.json`) and the ledger are written to a temporary file and moved into place, with mode 0600 (0700 for folders the tool creates), and `status` warns if other users can read the sign-in. On macOS and Linux an `add` holds a lock, so two at once can't both log the same receipt. The tool never copies the OAuth client file and never prints the client secret or the saved sign-in token.

## How I know it works

- `python3 -m unittest discover -s tests` runs 191 tests. Without the Google libraries, 6 of them are skipped; the CI workflow installs the libraries and runs all 191 on Python 3.10 and 3.13. Locally they pass on Python 3.9 (with the libraries) and 3.13 (without).
- Covered: validation of dates, amounts, provider names and file types; reading the details from a JSON file (unknown, repeated or missing keys, wrong types, and a provider name built to break out of a shell command reaching the sheet as plain text); escape sequences kept out of the output; duplicate detection; the `connect` and `add` workflows against an in-memory Drive and Sheets, including a failed `connect`, a failed append followed by a re-run, a failed read-back, formula-like and date-like text, and a read-back mismatch; every command's messages and exit codes; sign-in handling with fake credentials, including a sign-in revoked while in use and the warning when a saved sign-in grants more than the config asks for; and that importing the package never imports the Google libraries.
- The 6 library tests run the adapter against the real Google client libraries with recorded HTTP replies. The libraries check every parameter name against their bundled API descriptions, so a misspelled option fails the test.
- Tests also check that the example PDF, the dry-run output in `examples/` and in this README, and the demo images in `docs/images/` match what the code produces, and that every `add` in the skill takes its details from `--fields-json`.
- No test uses the network: socket connections are blocked in the tests that drive the CLI and the adapter.
- Not tested: a live run against a real Google account.

## Limits

- It keeps records; it is not tax advice. Whether an expense can be reimbursed from an HSA or FSA depends on your plan and the tax rules, so check with your plan administrator or a tax professional.
- Real uploads need your own Google Cloud OAuth client, and Google may show an "unverified app" warning when you sign in to a personal app like this.
- With drive.file, the tool only sees files created through your Google Cloud project. If you set up a new project, it can't see the old folder.
- Duplicate checks compare against the sheet (and, in a dry run, this computer's ledger). A receipt typed into the sheet by hand with a different provider spelling or amount won't be caught.
- The tool doesn't read receipts; you type the details, or the Claude Code skill reads the receipt and asks you to confirm.
- One receipt file per row, no refunds or negative amounts, and no editing or deleting rows: fix those in the sheet, and delete an earlier upload in Drive by hand. HEIC photos are uploaded as they are.
- The HTTP library underneath resends a request once when a reused connection closes without a reply. Normally that means Google never received it, but in a rare case an append could be applied twice and leave two identical rows.
- The lock that keeps two `add` runs apart uses `flock`, so on Windows run one at a time. Tested on macOS and, in CI, on Ubuntu; Windows paths are handled but not tested.

## Where to look first

- `receipt_logger/core.py`: validation, file naming, row encoding, duplicate checks and the filing workflow (`file_receipt`).
- `receipt_logger/google_adapter.py`: the only code that talks to Google, with lazy imports, timeouts, no retries on appends, sign-in and revoking.
- `receipt_logger/cli.py`: the commands, reading `--fields-json`, the `init` questions and the scope explanations.
- `tests/test_filing.py`: end-to-end tests of `connect` and `add` against the in-memory Drive and Sheets in `tests/fakes.py`.
- `tests/test_google_libraries.py`: the adapter against the real Google client libraries.
- `skill/SKILL.md`: the Claude Code skill and its safety rules.

## Credits

Designed by me, built with Claude Code. The repository contains only synthetic example data.

More projects: [github.com/peter-weiss-ai](https://github.com/peter-weiss-ai).

## License

MIT. See [LICENSE](LICENSE). Not affiliated with or endorsed by Google.
