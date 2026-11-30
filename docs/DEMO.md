# Demo

One receipt, from the file you drop in to a dry run that shows where it would be filed. The receipt and its fields
are made up and live in `examples/`, and no Google account is touched. [make_demo_images.py](make_demo_images.py)
draws the images from those files, and a test checks they are up to date.

## 1. Drop in a receipt

<img src="images/receipt.png" width="560" alt="The sample receipt: Example Clinic, office visit on March 12, 2026, charges $210.00, insurance adjustment -$85.00, patient paid $125.00">

The skill reads a PDF or a photo of the receipt. This one is fictional; `examples/make_sample_receipt.py` writes it.

## 2. Confirm the fields

![The confirm step: date, provider, amount, category, person and notes, each with the receipt line it came from; the category is marked as inferred; then the question "File it?"](images/confirm-fields.svg)

Claude lists each field with the receipt line it came from, marks what it inferred, and waits for a yes. The values
then go into a JSON file like `examples/sample-fields.json`, so receipt text never reaches a shell command.

## 3. Dry run

![Dry run, excerpt: the file name built from the receipt's details, the Drive folder "Receipts" / "2026", the sheet range, the first five cells of the row, and the duplicate check](images/dry-run.svg)

The tool checks and tidies the fields (`example clinic` becomes `Example Clinic`, `$125` becomes `125.00`), names
the file, and shows the Drive folder, the sheet row and the duplicate check. This is a dry run: nothing is uploaded
or logged. The card is an excerpt of [examples/dry-run.txt](../examples/dry-run.txt).

## Run it yourself

```text
python3 -m unittest discover -s tests
python3 -m receipt_logger add examples/sample-receipt.pdf --fields-json examples/sample-fields.json --dry-run
```

Python 3.9 or later, nothing to install, no Google account. Real uploads need your own Google account; see
[Real uploads](../README.md#real-uploads) in the README.
