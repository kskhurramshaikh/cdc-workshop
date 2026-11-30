"""
Regression tests added alongside xlsx-format support:

1. find_contextual_person_spans no longer lets a name candidate cross a
   newline into the next line's label (real leak, found via xlsx
   extraction but format-agnostic — reproduces on plain text too).
2. CNIC's dashed 5-7-1 form is no longer partially swallowed by NTN's
   looser 7-1 bare-digit fallback (real leak: left the CNIC's leading
   5 digits as plaintext).
3. A labeled account number with 3 dash-separated groups (e.g.
   "Account No: 0112-3456789-01") is no longer partially swallowed by
   NTN's bare 7-1 fallback (real leak: left the account number's
   leading/trailing digits as plaintext around the hole).
4. xlsx_extract.extract_text() produces label/value and tabular text in
   a shape Layer 2's existing anchors can actually match.

None of these are xlsx-specific bugs at the pattern level (1-3 reproduce
on ordinary extracted text, PDF included) — they were found while
building and testing xlsx support, not caused by it.
"""

from pathlib import Path

import pytest

from cdc_privacy_filter.filter import PrivacyFilter


def _fresh_filter() -> PrivacyFilter:
    return PrivacyFilter()


def test_name_candidate_does_not_cross_newline():
    pf = _fresh_filter()
    text = "Account Title: MUHAMMAD ASIF KHAN\nCNIC: 42101-1234567-1\n"
    redacted = pf.redact(text)
    assert "MUHAMMAD ASIF KHAN" not in redacted
    assert "42101-1234567-1" not in redacted
    # the two fields must stay on two separate lines, each fully redacted
    assert redacted.splitlines()[0].startswith("Account Title: [PERSON_")
    assert redacted.splitlines()[1].startswith("CNIC: [CNIC_")


def test_dashed_cnic_not_swallowed_by_ntn():
    pf = _fresh_filter()
    text = "CNIC: 42101-1234567-1\nNTN: 1234567-8\n"
    redacted = pf.redact(text)
    assert "42101-1234567-1" not in redacted
    assert "1234567-8" not in redacted
    assert redacted.count("[CNIC_") == 1
    assert redacted.count("[NTN_") == 1


def test_labeled_account_number_fully_redacted():
    pf = _fresh_filter()
    text = "Account No: 0112-3456789-01\n"
    redacted = pf.redact(text)
    assert "0112-3456789-01" not in redacted
    assert "0112-" not in redacted
    assert "-01" not in redacted
    assert redacted.count("[ACCOUNT_NO_") == 1


def test_xlsx_extraction_shape(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    from xlsx_extract import extract_text

    wb = openpyxl.Workbook()
    ref = wb.active
    ref.title = "Account Reference"
    ref.append(["Account Title", "MUHAMMAD ASIF KHAN"])
    ref.append(["CNIC", "42101-1234567-1"])
    data = wb.create_sheet("Holdings")
    data.append(["Date", "Beneficiary Customer", "Amount"])
    data.append(["2026-10-01", "BILAL AHMED SIDDIQUI", "125,000"])
    path = tmp_path / "fixture.xlsx"
    wb.save(str(path))

    text = extract_text(path)
    assert "# Account Reference" in text
    assert "Account Title: MUHAMMAD ASIF KHAN" in text
    assert "CNIC: 42101-1234567-1" in text
    assert "# Holdings" in text
    assert "2026-10-01 BILAL AHMED SIDDIQUI 125,000" in text


def test_xlsx_extraction_feeds_layer2_cleanly(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    from xlsx_extract import extract_text

    wb = openpyxl.Workbook()
    ref = wb.active
    ref.title = "Account Reference"
    ref.append(["Account Title", "MUHAMMAD ASIF KHAN"])
    ref.append(["CNIC", "42101-1234567-1"])
    ref.append(["Account No", "0112-3456789-01"])
    ref.append(["IBAN", "PK36SCBL0000001123456702"])
    path = tmp_path / "fixture.xlsx"
    wb.save(str(path))

    text = extract_text(path)
    redacted = _fresh_filter().redact(text)
    for leaked in (
        "MUHAMMAD ASIF KHAN",
        "42101-1234567-1",
        "0112-3456789-01",
        "PK36SCBL0000001123456702",
    ):
        assert leaked not in redacted
