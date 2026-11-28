"""Write examples/sample-receipt.pdf: a small, fictional, text-only receipt.

Standard library only and deterministic (no timestamps or random ids), so
running it again reproduces the committed file byte for byte:

    python3 examples/make_sample_receipt.py
"""

from __future__ import annotations

import argparse
from pathlib import Path

# (font, size, text). F1 is Helvetica-Bold, F2 is Helvetica, F3 is Courier.
LINES = [
    ("F1", 18, "Example Clinic"),
    ("F2", 9, "Fictional sample receipt for testing receipt-logger"),
    ("F2", 9, ""),
    ("F3", 10, "Patient:          Sample Patient"),
    ("F3", 10, "Date of service:  March 12, 2026"),
    ("F3", 10, "Visit:            Office visit"),
    ("F3", 10, ""),
    ("F3", 10, "Charges                   $210.00"),
    ("F3", 10, "Insurance adjustment      -$85.00"),
    ("F3", 10, "Patient paid (card)       $125.00"),
    ("F3", 10, "Paid on:          March 12, 2026"),
    ("F3", 10, ""),
    ("F2", 9, "Receipt 0001. Questions: 555-0100."),
]
PAGE_WIDTH, PAGE_HEIGHT = 360, 300
DEFAULT_OUT = Path(__file__).resolve().parent / "sample-receipt.pdf"


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_pdf(lines=LINES) -> bytes:
    """A one-page PDF 1.4 file with the given lines of text."""
    y = PAGE_HEIGHT - 48
    ops = []
    for font, size, text in lines:
        if text:
            ops.append(f"BT /{font} {size} Tf 36 {y} Td ({_escape(text)}) Tj ET")
        y -= size + 8
    stream = "\n".join(ops).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_WIDTH} {PAGE_HEIGHT}] "
         "/Resources << /Font << /F1 4 0 R /F2 5 0 R /F3 6 0 R >> >> /Contents 7 0 R >>").encode("ascii"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
        b"<< /Length " + str(len(stream)).encode("ascii") + b" >>\nstream\n" + stream + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode("ascii")
    out += (f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_at}\n%%EOF\n").encode("ascii")
    return bytes(out)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Write the fictional sample receipt PDF.")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT,
                        help="where to write it (default: sample-receipt.pdf next to this script)")
    args = parser.parse_args(argv)
    args.out.write_bytes(build_pdf())
    print(f"Wrote {args.out.name} ({args.out.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
