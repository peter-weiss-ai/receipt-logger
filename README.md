# receipt-logger

A command-line tool, with an optional Claude Code skill, that files medical receipts, for example for a health savings account (HSA) or flexible spending account (FSA): it uploads each receipt to a Google Drive folder you choose and adds a row to a Google Sheet, so the paperwork for a reimbursement is in one place years later.

[![tests](https://github.com/peter-weiss-ai/receipt-logger/actions/workflows/tests.yml/badge.svg)](https://github.com/peter-weiss-ai/receipt-logger/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.9 to 3.13](https://img.shields.io/badge/python-3.9%20to%203.13-blue.svg)

## What it does

- Checks a receipt before anything leaves your computer: the file must really be a PDF or an image (judged by its first bytes, not its extension), the date of service can't be in the future or have a two-digit year, and the amount must be positive with at most two decimals.
- Uploads the file into a subfolder per year under a stable name such as `2026-03-12_example-clinic_sample-patient_125.00_7c09bc5c.pdf`, then appends a row: date of service, provider, amount, category, who it was for, a link to the file, the file name, its SHA-256 and a note. The column order is yours to set.
- Refuses to log the same receipt twice: the same file (same SHA-256), or the same details (date, provider, amount and person, ignoring case, spacing and punctuation in the provider name, with `&` read as "and"). A real run checks the sheet and looks in Drive for an earlier upload of the same file; a dry run checks a local ledger of the receipts logged from this computer.
- Reads the new row back from the sheet and reports any cell that differs from what it wrote.
- `--dry-run` prints exactly what would be uploaded and logged without contacting Google. It works on a fresh clone with nothing installed.
- The optional Claude Code skill in `skill/SKILL.md` reads a receipt you drop in, extracts the fields, confirms them with you, then runs the tool with the fields in a JSON file (`--fields-json`), so text read off a receipt never becomes part of a shell command. The skill tells Claude to treat the receipt's text as data and to report any instructions it finds; that is guidance to the model, not an enforced control, so the confirm step and the dry run are the real checks.

## My part

Claude Code wrote most of the code under my direction and review. My part:

- **Nothing filed on a guess.** My rule for the skill: Claude shows the fields it read, says which ones it inferred, and waits for a yes before anything is uploaded or logged.
- **Caught: a misfiled receipt.** An early version put a receipt outside its year folder, with the sheet link pointing at the wrong place. Now the tool picks the year folder itself, writes the link only after the upload, and reads the row back to check it.
- **Photos too.** I wanted photos and screenshots filed as well as PDFs; the tool takes PNG, JPEG, GIF, WebP, TIFF and HEIC images.
- **For anyone's account.** I asked for it to be packaged as a skill anyone can install and point at their own Drive folder and sheet, with their own Google sign-in, and I had a separate agent review it for security before it went public.

The repository contains only synthetic example data.

## Quick start

From a fresh clone, with Python 3.9 or newer and no packages installed:

```bash
python3 -m unittest discover -s tests
python3 -m receipt_logger add examples/sample-receipt.pdf --date 2026-03-12 \
  --provider "example clinic" --amount '$125' --category medical --for "Sample Patient" \
  --notes "Office visit" --dry-run
```

The dry run reads the fictional receipt in `examples/` and prints (this output is also in `examples/dry-run.txt`, and `add examples/sample-receipt.pdf --fields-json examples/sample-fields.json --dry-run` prints the same):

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
3. Run `python3 -m receipt_logger init`. It asks a few questions; pressing Enter at each one gives a new folder "Receipts", a new sheet "Receipt log", the default columns and a subfolder per year. Nothing is sent to Google. The config goes to the tool's home folder: `--home DIR` if given, else `$RECEIPT_LOGGER_HOME`, else `receipt-logger` inside `$XDG_CONFIG_HOME` or `~/.config` (`%APPDATA%` on Windows). `status` shows the folder in use.
4. Run `python3 -m receipt_logger connect --client-secrets PATH`, where PATH is the JSON file from step 2. Your browser opens to sign in (the tool waits up to 5 minutes); then it creates the folder and the sheet and writes the header row. If it stops partway, for example because an API isn't enabled yet, fix the cause and run the same command again: it reuses what it already created.
5. File receipts with `add` as in the dry run above, without `--dry-run`. Instead of the detail flags you can pass `--fields-json PATH`, a file holding one JSON object with the keys `date`, `provider`, `amount`, `category` and optionally `for` and `notes` (like `examples/sample-fields.json`; `-` reads it from standard input). Other keys are refused, and the values go through the same checks as the flags. If a run fails partway, run the same command again (see "Design decisions"). To correct a receipt logged with the wrong details, delete its row in the sheet and run `add` again with the right ones.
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

`core.py` makes every decision (validation, the file name, the row, duplicate checks, the filing steps) using only the standard library, and talks to Google through a small client object. `google_adapter.py` is that client: the only module that imports the Google libraries, and only when you connect or upload. `cli.py` wires the commands together. Before uploading, a real run also looks in Drive for a file with the same stable name, left by an earlier run that stopped before the sheet step, and reuses it. A dry run checks only the local ledger, then prints the plan.

## Design decisions

- **Least-privilege Google access.** By default the tool creates its own folder and sheet and asks only for the `drive.file` scope, which reaches the files this app created and nothing else in your Drive. Uploading into a folder you made yourself needs the full `drive` scope (drive.file can't see that folder), and logging to a sheet you made yourself adds the `spreadsheets` scope. `init` picks the narrowest scope for your answers and says what it allows, and the saved sign-in grants exactly that (`status` shows it). Trade-off: to stay on drive.file, older receipts have to be moved into the tool's folder by hand.
- **Every step can be repeated safely.** A file's name is built from the date, provider, person, amount and the first 8 hex digits of its SHA-256. If a run uploads the file and then fails before adding the row, running the same command again finds that upload and reuses it. `connect` saves each new folder or sheet id as soon as Google returns it and redoes the later steps on the next run. receipt-logger never retries appends or creates itself (`num_retries=0`), because a retry after a lost reply would add a second row or file; reads, renames and resumable uploads are retried. Trade-off: if you change the details between two runs, the first upload stays in Drive unused.
- **Standard-library core behind a thin adapter.** Everything except the API calls runs against an in-memory fake of Drive and Sheets in the tests. The only network calls go to Google's sign-in, Drive, Sheets and token-revocation endpoints. Trade-off: the adapter itself is checked against the real client libraries with recorded HTTP replies, not against a live account.
- **Cells that survive any sheet locale.** Amounts are sent as JSON numbers, dates as YYYY-MM-DD and the Drive link as Drive returns it. Every other text cell gets a leading apostrophe, which makes Sheets store it exactly as typed: a provider name like `=IMPORTXML(...)` printed on a receipt can't run as a formula, and a note like `March 3` or `3 pm` isn't turned into a date or time. The read-back asks for unformatted values with dates as serial numbers. Trade-off: those cells are always text, so a note like `12/03` won't sort as a date.
- **The sheet is the record; a local ledger covers dry runs.** Each logged receipt is also recorded in `ledger.json`, so a dry run can warn about duplicates without signing in. On a real run the sheet decides: a match that is only in the ledger is reported but doesn't stop the run, so deleting a wrong row and filing the receipt again works. Trade-off: the ledger only knows about receipts logged from this computer.
- **Text from a receipt, a file name or the sheet stays text.** The skill passes a receipt's details in a JSON file, so they never go through a shell; the tool reads only the six known keys and runs them through the same checks as the flags. File names, and anything read back from Drive or the sheet (folder and sheet names, cells in duplicate and read-back messages), are printed with control and format characters replaced, so an escape sequence in a file name or a cell can't retitle the terminal or add lines to the output that Claude reads. Trade-off: those characters appear as `?` in a printed file name.
- **Owner-only files, written atomically.** The config, the saved sign-in (`token.json`) and the ledger are written to a temporary file and moved into place with `os.replace`. Files get mode 0600, a folder the tool creates gets 0700, and `status` warns if other users can read the sign-in. On macOS and Linux an `add` holds a lock in the home folder, so two at once can't both log the same receipt. The tool never copies the OAuth client file and never prints the client secret or anything from the saved sign-in except its scopes; the `.gitignore` excludes `client_secret*.json` and `token.json`.

## How I know it works

- `python3 -m unittest discover -s tests` runs 186 tests. Without the Google libraries, 6 of them are skipped; the CI workflow installs the libraries and runs all 186 on Python 3.10 and 3.13. Locally they pass on Python 3.9 (with the libraries) and 3.13 (without).
- Covered: date, amount, provider-name and file-type validation, including receipt paths that can't be checked; reading the details from a JSON file or standard input (unknown, repeated or missing keys, wrong types, mixing it with the flags, and a provider such as `Example Clinic'; touch pwned; echo '` reaching the sheet as plain text); escape sequences in a file name and in sheet cells, folder names and tab names kept out of the output; sheet range parsing (a skipped first column is refused) and row encoding; duplicate detection; the `connect` and `add` workflows against an in-memory Drive and Sheets, including a `connect` that fails right after creating the sheet, a failed append followed by a re-run, a failed read-back, correcting a receipt by deleting its row, formula-like and date-like text, a read-back mismatch and a custom range with a skipped column; every command's messages and exit codes, including a home folder that is a file or can't be written, a ledger that can't be updated after an upload, and a second `add` while one is running; sign-in handling with fake credentials (token saved with mode 0600, refresh, a sign-in revoked while in use, a permission left unticked on the consent screen, signing in again when the needed scopes change); revoking; and that importing the package never imports the Google libraries.
- The 6 library tests run the adapter against the real Google client libraries with recorded HTTP replies. The libraries check every parameter name against their bundled API descriptions, so a misspelled option fails the test.
- Tests also check that the example PDF is regenerated byte for byte by `python3 examples/make_sample_receipt.py`, that the dry-run output in `examples/` and in this README is what the code prints (from the flags and from `examples/sample-fields.json`), and that every `add` in the skill takes its details from `--fields-json` and that the skill doesn't quote an instruction-override phrase.
- No test uses the network: socket connections are blocked in the tests that drive the CLI and the adapter.
- Not tested: a live run against a real Google account.

## Limits

- It keeps records; it is not tax advice. Whether an expense can be reimbursed from an HSA or FSA depends on your plan and the tax rules, so check with your plan administrator or a tax professional.
- Real uploads need your own Google Cloud OAuth client, and Google may show an "unverified app" warning when you sign in to a personal app like this.
- With drive.file, the tool only sees files created through your Google Cloud project. If you set up a new project, it can't see the old folder.
- Duplicate checks compare against the sheet (and, in a dry run, this computer's ledger). A receipt typed into the sheet by hand with a different provider spelling or amount won't be caught.
- The tool doesn't read receipts; you type the details, or the Claude Code skill reads the receipt and asks you to confirm.
- One receipt file per row, no refunds or negative amounts, and no editing or deleting rows: fix those in the sheet. When you correct a receipt by deleting its row and filing it again with other details, the earlier upload stays in Drive under its old name until you delete it. HEIC photos are uploaded as they are.
- The HTTP library underneath resends a request once when a reused connection closes without a reply. Normally that means Google never received it, but in a rare case an append could be applied twice and leave two identical rows.
- The lock that keeps two `add` runs apart uses `flock`, so it works on macOS and Linux; on Windows, run one at a time. Tested on macOS and, in CI, on Ubuntu. Windows paths are handled but not tested.

## Where to look first

- `receipt_logger/core.py`: validation, file naming, row encoding, duplicate checks and the filing workflow (`file_receipt`).
- `receipt_logger/google_adapter.py`: the only code that talks to Google, with lazy imports, timeouts, no retries on appends, sign-in and revoking.
- `receipt_logger/cli.py`: the commands, reading `--fields-json`, the `init` questions and the scope explanations.
- `tests/test_filing.py`: end-to-end tests of `connect` and `add` against the in-memory Drive and Sheets in `tests/fakes.py`.
- `tests/test_google_libraries.py`: the adapter against the real Google client libraries.
- `skill/SKILL.md`: the Claude Code skill and its safety rules.

## License

MIT. See [LICENSE](LICENSE). Not affiliated with or endorsed by Google.
