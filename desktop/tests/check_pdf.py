#!/usr/bin/env python3
"""Check a PDF that the app saved: its labelled figures, then its whole text."""

from pathlib import Path
import sys

import pdfplumber

GOLDEN = Path(__file__).parents[2] / (
    "tests/general/data/test_run_with_example_files_report.txt"
)
# The report does not show the taxable gain.
FIGURES = [
    "Number of disposals 4",
    "Total disposal proceeds £43,836.90",
    "Total allowable costs £18,666.33",
    "Total capital gain after loss £25,170.57",
]

with pdfplumber.open(sys.argv[1]) as pdf:
    text = "".join(f"{page.extract_text()}\n" for page in pdf.pages)
missing = [line for line in FIGURES if line not in text.splitlines()]
if missing:
    sys.exit(f"The PDF lacks: {', '.join(missing)}")
if text != GOLDEN.read_text(encoding="utf-8"):
    sys.exit("The PDF's text differs from the command line's report.")
