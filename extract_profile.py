#!/usr/bin/env python3
"""
extract_profile.py — one-time (re-run on demand) profile PDF -> plain-text summary.

Reads your LinkedIn profile PDF and writes profile_summary.txt, which the daily
pipeline feeds to the scorer. Re-run whenever you update your profile/PDF.

Usage:
  python extract_profile.py "path/to/Profile.pdf"
  python extract_profile.py "path/to/Profile.pdf" --out profile_summary.txt

This does NOT call an LLM — it just extracts text. If you want a tighter,
hand-curated summary (recommended), edit profile_summary.txt afterwards to lead
with your strongest, most role-relevant skills and case studies.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path


def extract_text(pdf_path: Path) -> str:
    try:
        import pdfplumber
    except ImportError:
        sys.exit("pip install pdfplumber  (see requirements.txt)")
    parts: list[str] = []
    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            parts.append(page.extract_text() or "")
    text = "\n".join(parts)
    # Collapse excessive blank lines.
    lines = [ln.rstrip() for ln in text.splitlines()]
    cleaned: list[str] = []
    blank = 0
    for ln in lines:
        if ln.strip():
            blank = 0
            cleaned.append(ln)
        else:
            blank += 1
            if blank <= 1:
                cleaned.append("")
    return "\n".join(cleaned).strip()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("pdf", help="Path to your profile PDF")
    ap.add_argument("--out", default="profile_summary.txt")
    args = ap.parse_args()

    pdf_path = Path(args.pdf)
    if not pdf_path.exists():
        sys.exit(f"No such file: {pdf_path}")

    summary = extract_text(pdf_path)
    out_path = Path(args.out)
    out_path.write_text(summary, encoding="utf-8")
    print(f"Wrote {len(summary)} chars to {out_path}.")
    print("TIP: edit it to lead with your strongest, most role-relevant points.")


if __name__ == "__main__":
    main()
