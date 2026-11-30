"""
Thin xlsx-text extraction helper, mirroring pdf_extract.py's shape so the
same extracted-text pipeline (Layer 1 + Layer 2) can run on either format
without change.

Cell layout matters for Layer 2's label-anchored patterns (e.g.
"Account No: 123..."), so this isn't a blind cell dump:
  - A 2-cell row (label, value) is joined as "label: value" — the common
    shape of reference sheets like Accounts Detail / AMC Info, where
    column A is a field name and column B is its value.
  - Any other row (headers, multi-column data tables) is joined with a
    single space between non-empty cells, left to right.
  - Each sheet is preceded by a "# <sheet name>" line so a document with
    several tabs still extracts as one text blob, same as multi-page PDFs
    already do.
"""

from __future__ import annotations

from pathlib import Path


def extract_text(xlsx_path: Path) -> str:
    from openpyxl import load_workbook

    wb = load_workbook(str(xlsx_path), data_only=True, read_only=True)
    lines: list[str] = []
    for sheet in wb.worksheets:
        lines.append(f"# {sheet.title}")
        for row in sheet.iter_rows(values_only=True):
            cells = [str(c).strip() for c in row if c is not None and str(c).strip() != ""]
            if not cells:
                continue
            if len(cells) == 2:
                lines.append(f"{cells[0]}: {cells[1]}")
            else:
                lines.append(" ".join(cells))
    return "\n".join(lines)
