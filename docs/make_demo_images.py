"""Draw the demo images in docs/images/ from the repository's own sample files. Standard library only.

    python3 docs/make_demo_images.py            # rewrite the SVG images
    python3 docs/make_demo_images.py --check    # exit 1 if any image is out of date or missing
    python3 docs/make_demo_images.py --receipt  # also render receipt.png again (macOS: qlmanage and sips)

- receipt.png:        examples/sample-receipt.pdf rendered by Quick Look, on a grey mat, metadata removed.
                      --check only confirms it is there and is a plain PNG, since renderers differ by system.
- confirm-fields.svg: the skill's confirm step (skill/SKILL.md, "Filing a receipt", step 4) for the values in
                      examples/sample-fields.json, with the receipt line each one was read from.
- dry-run.svg:        an excerpt of the real `add --fields-json examples/sample-fields.json --dry-run` output, run
                      with an empty home folder and no Google client, as tests/test_examples.py does.
"""
from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "images"
EXAMPLES = ROOT / "examples"
SANS = "-apple-system, Segoe UI, Helvetica, Arial, sans-serif"
MONO = "SFMono-Regular, Menlo, Consolas, Liberation Mono, monospace"
INK, MUTED, LINE, BG, PANEL = "#1f2328", "#59636e", "#d0d7de", "#ffffff", "#f6f8fa"
TERM_BG, TERM_INK, TERM_DIM, AMBER, GREEN = "#0d1117", "#e6edf3", "#8b949e", "#d29922", "#3fb950"
COMMAND = ["add", "examples/sample-receipt.pdf", "--fields-json", "examples/sample-fields.json", "--dry-run"]
COLS = 112
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_METADATA = (b"tEXt", b"iTXt", b"zTXt", b"eXIf", b"tIME")

# Where each field of examples/sample-fields.json is printed on the sample receipt: the start of its line,
# HEADING for the receipt's first line, or None when it is not on the receipt and Claude infers it.
HEADING = object()
SOURCES = {"date": "Date of service:", "provider": HEADING, "amount": "Patient paid (card)", "category": None,
           "for": "Patient:", "notes": "Visit:"}
LABELS = {"date": "Date of service", "provider": "Provider", "amount": "Amount paid", "category": "Category",
          "for": "For", "notes": "Notes"}


def receipt_lines():
    """The text lines of the sample receipt, from the script that writes the PDF."""
    spec = importlib.util.spec_from_file_location("make_sample_receipt", EXAMPLES / "make_sample_receipt.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [text for _font, _size, text in module.LINES]


def receipt_line(lines, prefix):
    for line in lines:
        if line.startswith(prefix):
            return " ".join(line.split())
    raise SystemExit("the sample receipt has no line starting with {!r}".format(prefix))


def dry_run_output():
    """The real dry-run output: an empty home folder, no environment, and a Google client that may not be used."""
    sys.path.insert(0, str(ROOT))
    from receipt_logger import cli

    def no_google(*args):
        raise AssertionError("a dry run must not contact Google")

    out, err = io.StringIO(), io.StringIO()
    cwd = os.getcwd()
    with tempfile.TemporaryDirectory() as tmp:
        os.chdir(str(ROOT))
        try:
            code = cli.main(["--home", str(Path(tmp) / "empty"), *COMMAND], environ={}, client_factory=no_google,
                            out=out, err=err)
        finally:
            os.chdir(cwd)
    if code != 0:
        raise SystemExit("the dry run failed: " + err.getvalue())
    return out.getvalue().rstrip("\n").splitlines()


def wrap(line, cols=COLS):
    """Wrap a long line at spaces, keeping its indentation and indenting continuations by two more."""
    if len(line) <= cols:
        return [line]
    lead = line[: len(line) - len(line.lstrip(" "))]
    out, cur = [], lead
    for word in line.lstrip(" ").split(" "):
        if cur.strip() and len(cur) + 1 + len(word) > cols:
            out.append(cur)
            cur = lead + "  " + word
        else:
            cur = cur + word if not cur.strip() else cur + " " + word
    return out + [cur]


def dry_run_excerpt(lines):
    """The lines that tell the story, in order. Each stretch left out becomes one dim "…" line, and the duplicate
    check keeps its first sentence and ends in "…" (the rest of the output follows it)."""
    keep = ("Dry run:", "Upload as", "Into", "Log to", "Row to append:", "  A ", "  B ", "  C ", "  D ", "  E ")
    out, gap = [], None
    for i, line in enumerate(lines):
        if line.startswith("Duplicate check:"):
            if gap is not None:
                out.append((gap + "…", TERM_DIM))
            out.append((line.split(". ")[0] + ". …", GREEN))
            return out
        blank_before_kept = line == "" and i + 1 < len(lines) and lines[i + 1].startswith("Row to append:")
        if line.startswith(keep) or blank_before_kept:
            if gap is not None:
                out.append((gap + "…", TERM_DIM))
                gap = None
            out.append((line, AMBER if line.startswith("Dry run:") else TERM_INK))
        elif gap is None and line:
            gap = line[: len(line) - len(line.lstrip(" "))]
    raise SystemExit("the dry-run output has no duplicate check line")


def dry_run_svg():
    command = "$ python3 -m receipt_logger " + " ".join(COMMAND)
    lines = [(w, GREEN) for w in wrap(command)] + [(w, c) for text, c in dry_run_excerpt(dry_run_output())
                                                   for w in wrap(text)]
    lh, top, char = 19, 50, 7.83
    width = int(22 + COLS * char + 22)
    height = top + lh * (len(lines) - 1) + 22
    body = ['<rect width="100%" height="100%" rx="10" fill="{}"/>'.format(TERM_BG)]
    for k, c in enumerate(("#ff5f57", "#febc2e", "#28c840")):
        body.append('<circle cx="{}" cy="20" r="6" fill="{}"/>'.format(22 + 20 * k, c))
    body.append('<text x="{}" y="24" fill="{}" font-family="{}" font-size="12" text-anchor="end">'
                'excerpt of the real output</text>'.format(width - 22, TERM_DIM, SANS))
    for i, (text, fill) in enumerate(lines):
        body.append('<text x="22" y="{}" fill="{}" xml:space="preserve">{}</text>'.format(top + lh * i, fill,
                                                                                          escape(text)))
    return svg(width, height, body, "Dry run of receipt-logger on the sample receipt: the stable file name, the Drive "
               "folder, the sheet and the row to append, and the duplicate check. Nothing is uploaded or logged.",
               MONO, 13)


def confirm_svg():
    fields = json.loads((EXAMPLES / "sample-fields.json").read_text(encoding="utf-8"))
    if set(fields) != set(SOURCES):
        raise SystemExit("examples/sample-fields.json has other keys than " + ", ".join(SOURCES))
    lines = receipt_lines()
    width, x1, x2, x3 = 900, 28, 190, 410
    body = ['<rect x="0.5" y="0.5" width="{}" height="{{height}}" rx="10" fill="{}" stroke="{}"/>'.format(
                width - 1, BG, LINE),
            '<text x="{}" y="34" font-size="13" fill="{}"><tspan font-weight="600">Claude</tspan>'
            '<tspan fill="{}">  ·  receipt-logger skill, before filing</tspan></text>'.format(x1, INK, MUTED),
            '<text x="{}" y="64" font-size="14" fill="{}">I read sample-receipt.pdf. Please check these fields '
            'before I file it:</text>'.format(x1, INK)]
    top, rh = 82, 32
    body.append('<rect x="16" y="{}" width="{}" height="28" fill="{}"/>'.format(top, width - 32, PANEL))
    for x, head in ((x1, "Field"), (x2, "Value to file"), (x3, "On the receipt")):
        body.append('<text x="{}" y="{}" font-size="12" font-weight="600" fill="{}">{}</text>'.format(
            x, top + 19, MUTED, head))
    y = top + 28
    inferred = []
    for key, value in fields.items():
        source = SOURCES[key]
        if source is None:
            inferred.append(LABELS[key].lower())
            body.append('<rect x="16" y="{}" width="{}" height="{}" fill="#fff8e1"/>'.format(y, width - 32, rh))
        body.append('<line x1="16" y1="{0}" x2="{1}" y2="{0}" stroke="{2}"/>'.format(y, width - 16, LINE))
        base = y + 21
        body.append('<text x="{}" y="{}" fill="{}">{}</text>'.format(x1, base, INK, escape(LABELS[key])))
        body.append('<text x="{}" y="{}" font-family="{}" fill="{}">{}</text>'.format(
            x2, base, MONO, INK, escape(value)))
        if source is None:
            pill = x2 + int(len(value) * 7.83) + 12
            body.append('<rect x="{}" y="{}" width="62" height="19" rx="9.5" fill="#fff1c2" stroke="#d4a72c"/>'
                        .format(pill, y + 7))
            body.append('<text x="{}" y="{}" font-size="11" fill="#7d4e00" text-anchor="middle">inferred</text>'
                        .format(pill + 31, y + 20))
            body.append('<text x="{}" y="{}" font-style="italic" fill="{}">not printed on the receipt</text>'
                        .format(x3, base, MUTED))
        else:
            quoted = lines[0] if source is HEADING else receipt_line(lines, source)
            note = {HEADING: "  (heading)"}.get(source, "")
            if key == "amount":
                note = "  (what was paid, not the {} charge)".format(receipt_line(lines, "Charges").split()[-1])
            body.append('<text x="{}" y="{}" fill="{}"><tspan font-family="{}">{}</tspan><tspan fill="{}" '
                        'font-size="12" xml:space="preserve">{}</tspan></text>'.format(
                            x3, base, INK, MONO, escape(quoted), MUTED, escape(note)))
        y += rh
    body.append('<line x1="16" y1="{0}" x2="{1}" y2="{0}" stroke="{2}"/>'.format(y, width - 16, LINE))
    if inferred:
        body.append('<text x="{}" y="{}" font-size="14" fill="{}">I inferred the {}; the rest is printed on the '
                    'receipt.</text>'.format(x1, y + 34, INK, " and the ".join(inferred)))
    body.append('<text x="{}" y="{}" font-size="14" font-weight="600" fill="{}">File it? Reply yes, or tell me '
                'what to change.</text>'.format(x1, y + 62, INK))
    height = y + 84
    body[0] = body[0].format(height=height - 1)
    return svg(width, height, body, "The confirm step: Claude lists each field with the receipt line it came from, "
               "marks the category as inferred, and asks before filing.", SANS, 13)


def svg(width, height, body, label, font, size):
    return "\n".join(['<svg xmlns="http://www.w3.org/2000/svg" width="{0}" height="{1}" viewBox="0 0 {0} {1}" '
                      'font-family="{2}" font-size="{3}" role="img" aria-label="{4}">'.format(
                          width, height, font, size, escape(label, {'"': "&quot;"}))]
                     + body + ["</svg>"]) + "\n"


def png_chunks(data):
    """[(type, body)] of a PNG file, or None if it is not one."""
    if not data.startswith(PNG_SIGNATURE):
        return None
    chunks, i = [], len(PNG_SIGNATURE)
    while i + 8 <= len(data):
        n, kind = struct.unpack(">I4s", data[i:i + 8])
        chunks.append((kind, data[i + 8:i + 8 + n]))
        i += 12 + n
    return chunks


def receipt_png_problem(path):
    if not path.exists():
        return "missing (run python3 docs/make_demo_images.py --receipt on a Mac)"
    chunks = png_chunks(path.read_bytes())
    if not chunks or chunks[0][0] != b"IHDR" or chunks[-1][0] != b"IEND":
        return "not a PNG file"
    if any(kind in PNG_METADATA for kind, _ in chunks):
        return "carries text or EXIF metadata (run --receipt again)"
    return None


def render_receipt(path):
    """Render the sample PDF with Quick Look, put it on a grey mat with sips, and drop the metadata chunks."""
    if not (shutil.which("qlmanage") and shutil.which("sips")):
        raise SystemExit("--receipt needs macOS (qlmanage and sips)")
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["qlmanage", "-t", "-s", "900", "-o", tmp, str(EXAMPLES / "sample-receipt.pdf")],
                       check=True, capture_output=True, timeout=120)
        png = Path(tmp) / "sample-receipt.pdf.png"
        subprocess.run(["sips", "--padToHeightWidth", "782", "932", "--padColor", "D0D7DE", str(png)],
                       check=True, capture_output=True, timeout=120)
        data = png.read_bytes()
    out, i = bytearray(PNG_SIGNATURE), len(PNG_SIGNATURE)
    while i + 8 <= len(data):
        n, kind = struct.unpack(">I4s", data[i:i + 8])
        if kind not in PNG_METADATA:
            out += data[i:i + 12 + n]
        i += 12 + n
    path.write_bytes(bytes(out))


IMAGES = {"confirm-fields.svg": confirm_svg, "dry-run.svg": dry_run_svg}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if any image is out of date or missing")
    ap.add_argument("--receipt", action="store_true", help="also render receipt.png again (macOS only)")
    a = ap.parse_args(argv)
    stale = []
    for name, make in IMAGES.items():
        text, path = make(), OUT / name
        if a.check:
            if not path.exists() or path.read_text(encoding="utf-8") != text:
                stale.append(name)
        else:
            OUT.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            print("wrote", path.relative_to(ROOT))
    receipt = OUT / "receipt.png"
    if a.receipt and not a.check:
        render_receipt(receipt)
        print("wrote", receipt.relative_to(ROOT))
    problem = receipt_png_problem(receipt)
    if problem:
        stale.append("receipt.png: " + problem)
    if stale:
        print("out of date: " + ", ".join(stale) + " (run python3 docs/make_demo_images.py)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
