"""
Thin PDF-text extraction helper. Prefers the system `pdftotext` (poppler)
for layout-preserving extraction (what the regex patterns were tuned
against). Falls back to pdfplumber's own layout-aware extraction if
poppler isn't installed, and only drops to pypdf's extract_text() —
which does NOT reconstruct column layout — as a last resort if
pdfplumber isn't installed either.

Found live during the 2026-12-03 Faysal Bank demo: `pdftotext` was not
on PATH on the demo machine, so every call was silently falling
through to the pypdf branch below. pypdf's extract_text() reads a
PDF's content stream in whatever order the PDF itself stores text runs
in — not left-to-right/top-to-bottom visual order — so for a
multi-column bank-statement table (date | description | debit | credit
| balance) that order frequently does NOT match the visual columns,
and debit/credit/balance figures came back attached to the wrong
transaction row. Confirmed across the live statement sweep: 10 of 11
tested multi-column statements showed this; the one statement that
didn't (NBP NITIMMF) is a single flat table with no multi-column
layout to scramble in the first place — consistent with this being a
reading-order artifact of the fallback extractor, not a one-off PDF
issue.

pdfplumber's `extract_text(layout=True)` reconstructs the visual
column order from each character's actual x/y position on the page —
the same idea as `pdftotext -layout` — and needs no system binary, so
it closes this gap without depending on poppler being installed on
whatever machine happens to run this server.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path


def _extract_with_pdftotext(pdf_path: Path) -> str | None:
    if not shutil.which("pdftotext"):
        return None
    result = subprocess.run(
        ["pdftotext", "-layout", str(pdf_path), "-"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout
    return None


_AMOUNT_WORD = re.compile(r"^\(?-?[\d,]+\.\d{2}\)?(?:\s?(?:Dr|Cr|DR|CR))?$")


def _extract_with_rows(pdf_path: Path, cw: float = 4.2, line_tol: float = 3.0) -> str | None:
    """Rebuild each printed line from the PDF's word positions: words on the same baseline stay on one line,
    text starts where it is printed, and amounts end where they are printed, so a debit stays under "Debit"
    and a credit under "Credit". Returns None (so the next method is tried) if pdfplumber is missing, the PDF
    cannot be read, or it has no text layer (a scan)."""
    try:
        import pdfplumber
    except ImportError:
        return None
    try:
        pages = []
        with pdfplumber.open(str(pdf_path)) as pdf:
            for page in pdf.pages:
                words = page.extract_words(x_tolerance=1.5, y_tolerance=2, keep_blank_chars=False)
                words.sort(key=lambda w: (round(w["top"], 1), w["x0"]))
                lines, cur, top = [], [], None
                for w in words:
                    if top is None or w["top"] - top > line_tol:
                        if cur:
                            lines.append(cur)
                        cur, top = [w], w["top"]
                    else:
                        cur.append(w)
                if cur:
                    lines.append(cur)
                out = []
                for ln in lines:
                    buf: list[str] = []
                    for w in sorted(ln, key=lambda w: w["x0"]):
                        t = w["text"]
                        if _AMOUNT_WORD.match(t):
                            start = max(0, round(w["x1"] / cw) - len(t))
                        else:
                            start = round(w["x0"] / cw)
                        start = max(start, len(buf) + (1 if buf else 0))
                        buf.extend(" " * (start - len(buf)))
                        buf.extend(t)
                    out.append("".join(buf).rstrip())
                pages.append("\n".join(out))
    except Exception:
        return None
    text = "\n\n".join(pages).strip("\n") + "\n"
    return text if text.strip() else None


def _extract_with_pdfplumber(pdf_path: Path) -> str | None:
    try:
        import pdfplumber
    except ImportError:
        return None
    try:
        pages_text = []
        with pdfplumber.open(str(pdf_path)) as pdf:
            for page in pdf.pages:
                pages_text.append(page.extract_text(layout=True) or "")
        text = "\n".join(pages_text)
    except Exception:
        return None
    text = _tidy_layout(text)
    return text if text.strip() else None


def _tidy_layout(text: str) -> str:
    """pdfplumber's layout mode pads every line to the page width and keeps every empty row of the page grid.
    Found in the spAIne UC2 run on Windows (no pdftotext there): a one-page statement with 1,528 characters of
    text came back as 220,115 characters, and the privacy model, which reads every character, took 7 minutes on
    it. Keep the layout's meaning (columns stay separated, lines stay in order) and drop the padding: trailing
    spaces go, runs of 4+ spaces become 3, and runs of empty lines become one."""
    import re
    lines = [ln.rstrip() for ln in text.splitlines()]
    text = "\n".join(re.sub(r" {4,}", "   ", ln) for ln in lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip("\n") + "\n"


def extract_text(pdf_path: Path) -> str:
    # 0. Rows rebuilt from word positions — keeps every printed line whole
    #    and every amount under its own column heading. Found in the spAIne
    #    UC2 repeatability test: `pdftotext -layout` split the ABHI statement's
    #    amounts away from their rows, the Reader had to guess which column an
    #    amount belonged to, and one run in three read three debits as credits.
    #    Same amounts and the same masking as pdftotext on all 20 sample
    #    statements; no value masked on one path is visible on the other.
    text = _extract_with_rows(pdf_path)
    if text is not None:
        return text

    # 1. pdftotext -layout (poppler) — best fidelity, matches what the
    #    regex patterns were originally tuned against.
    text = _extract_with_pdftotext(pdf_path)
    if text is not None:
        return text

    # 2. pdfplumber, layout-aware — pure Python, no system binary
    #    required, preserves column order via real character positions.
    text = _extract_with_pdfplumber(pdf_path)
    if text is not None:
        return text

    # 3. Last resort: pypdf (pure Python, always available). Does NOT
    #    preserve column layout — a multi-column table can come back
    #    with debit/credit/balance figures attached to the wrong row.
    #    Only reached if neither pdftotext nor pdfplumber is available.
    from pypdf import PdfReader

    reader = PdfReader(str(pdf_path))
    return "\n".join(page.extract_text() or "" for page in reader.pages)
