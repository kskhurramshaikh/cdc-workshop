"""
Regression tests for remote_detector.py's large-document chunking and
cross-chunk redaction-consistency pass.

Covers: _split_into_chunks never cuts a line in half, detect_remote
correctly offsets + merges spans from chunked calls back into the
original text's coordinate space, and _propagate_known_pii_values closes
the gap where the same PII string is caught on one occurrence but missed
on a verbatim repeat elsewhere in the document. These run with no
network and no model — _ConnectionPool/_PersistentConnection are
monkeypatched out so only the logic under test actually runs.
"""

import os
import sys

os.environ.setdefault("CDC_DISABLE_PII_MODEL", "1")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# remote_detector.py imports cdc_privacy_filter; mirror server.py's own
# sys.path setup (see remote_detector.py's module docstring) so this test
# can import it standalone, without going through server.py first.
sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "cdc-privacy-filter",
    ),
)

import pytest

import remote_detector as rd
from cdc_privacy_filter.model_backend import Span


def test_split_into_chunks_small_text_is_one_chunk():
    text = "line one\nline two\n"
    chunks = rd._split_into_chunks(text, max_chars=6000)
    assert chunks == [(0, text)]


def test_split_into_chunks_never_cuts_a_line():
    lines = [f"txn {i:04d} debit 1,234.56 balance 9,876.54" for i in range(400)]
    text = "\n".join(lines) + "\n"
    chunks = rd._split_into_chunks(text, max_chars=500)
    assert len(chunks) > 1

    # Every chunk boundary lands right after a newline (or at EOF), and
    # concatenating chunks back together reconstructs the original text
    # with no characters dropped, duplicated, or reordered.
    rebuilt = []
    for offset, chunk_text in chunks:
        assert text[offset: offset + len(chunk_text)] == chunk_text
        if offset > 0:
            assert text[offset - 1] == "\n"
        rebuilt.append(chunk_text)
    assert "".join(rebuilt) == text


def test_split_into_chunks_keeps_one_oversized_line_whole():
    # A single line longer than max_chars must not be split mid-line.
    long_line = "A" * 2000
    text = f"short line\n{long_line}\nanother short line\n"
    chunks = rd._split_into_chunks(text, max_chars=100)
    chunk_texts = [c for _, c in chunks]
    assert any(long_line in c for c in chunk_texts)
    for _, c in chunks:
        if long_line in c:
            # the oversized line wasn't fragmented across multiple chunks
            assert c.count(long_line) == 1


class _FakePool:
    """Stands in for _ConnectionPool: returns spans relative to whatever
    chunk text it's given, as the real pool/Sarhad would, so the test can
    verify detect_remote's own offset-correction step."""

    def __init__(self, spans_by_chunk):
        # spans_by_chunk: dict[chunk_text] -> list[Span] (chunk-relative)
        self._spans_by_chunk = spans_by_chunk

    def submit(self, text):
        return list(self._spans_by_chunk.get(text, []))


def test_detect_remote_offsets_and_merges_chunk_spans(monkeypatch):
    # Two lines, forced into two separate chunks, each containing one
    # PII span near the start of its own line.
    line_a = "IBAN PK00BLOC0000000000000001 holder AHMED KHAN"
    line_b = "IBAN PK00BLOC0000000000000002 holder BILAL RASHEED"
    text = f"{line_a}\n{line_b}\n"

    chunk_a = f"{line_a}\n"
    chunk_b = f"{line_b}\n"
    assert text == chunk_a + chunk_b  # sanity check on the fixture itself

    span_in_a = Span(start=5, end=29, category="IBAN", text="PK00BLOC0000000000000001")
    span_in_b = Span(start=5, end=29, category="IBAN", text="PK00BLOC0000000000000002")

    fake_pool = _FakePool({chunk_a: [span_in_a], chunk_b: [span_in_b]})
    monkeypatch.setattr(rd, "_get_pool", lambda base_url, api_key: fake_pool)
    monkeypatch.setattr(rd, "_MAX_CHUNK_CHARS", len(chunk_a))  # force a 2-chunk split

    spans = rd.detect_remote(text, base_url="https://example.invalid", api_key=None)

    assert [s.text for s in spans] == ["PK00BLOC0000000000000001", "PK00BLOC0000000000000002"]
    for s in spans:
        assert text[s.start:s.end] == s.text
    # chunk_b's span offset must be corrected by len(chunk_a), not left
    # as chunk_b-relative.
    offsets = [s.start for s in spans]
    assert offsets == sorted(offsets)
    assert offsets[1] == len(chunk_a) + 5


def test_detect_remote_single_chunk_unchanged_path(monkeypatch):
    text = "short document, no PII here\n"
    fake_pool = _FakePool({text: []})
    monkeypatch.setattr(rd, "_get_pool", lambda base_url, api_key: fake_pool)
    # default _MAX_CHUNK_CHARS is far bigger than this text — exercises
    # the untouched, pre-chunking single-call path.
    spans = rd.detect_remote(text, base_url="https://example.invalid", api_key=None)
    assert spans == []


def test_detect_remote_propagates_chunk_failure(monkeypatch):
    from fastmcp.exceptions import McpError

    class _FailingPool:
        def submit(self, text):
            raise RuntimeError("boom")

    text = "a" * 20 + "\n" + "b" * 20 + "\n"
    monkeypatch.setattr(rd, "_get_pool", lambda base_url, api_key: _FailingPool())
    monkeypatch.setattr(rd, "_MAX_CHUNK_CHARS", 21)  # force a multi-chunk split

    with pytest.raises(rd.RemoteDetectionError):
        rd.detect_remote(text, base_url="https://example.invalid", api_key=None)


# -- _propagate_known_pii_values / cross-chunk consistency -----------------

def test_propagate_fills_in_missed_repeat_of_same_value():
    # "Abdul Latif" caught on its first appearance, missed on a verbatim
    # repeat later in the same document — the exact ZTBL failure mode.
    text = (
        "Title: Abdul Latif Available Balance: 1.00\n"
        "more lines in between\n"
        "Title: Abdul Latif Available Balance: 2.00\n"
    )
    first_idx = text.index("Abdul Latif")
    span = Span(start=first_idx, end=first_idx + len("Abdul Latif"), category="PERSON", text="Abdul Latif")

    result = rd._propagate_known_pii_values(text, [span])

    assert len(result) == 2
    for s in result:
        assert s.text == "Abdul Latif"
        assert s.category == "PERSON"
        assert text[s.start:s.end] == "Abdul Latif"


def test_propagate_does_not_duplicate_already_caught_spans():
    text = "IBAN PK00BLOC0001 and again IBAN PK00BLOC0001\n"
    idx1 = text.index("PK00BLOC0001")
    idx2 = text.index("PK00BLOC0001", idx1 + 1)
    span1 = Span(start=idx1, end=idx1 + 12, category="IBAN", text="PK00BLOC0001")
    span2 = Span(start=idx2, end=idx2 + 12, category="IBAN", text="PK00BLOC0001")

    result = rd._propagate_known_pii_values(text, [span1, span2])

    # both occurrences were already independently caught — nothing to add
    assert len(result) == 2
    assert sorted(s.start for s in result) == sorted([idx1, idx2])


def test_propagate_ignores_short_or_lowercase_values():
    text = "voucher voucher voucher\n"
    span = Span(start=0, end=len("voucher"), category="MISC", text="voucher")
    # "voucher" is 7 chars (>= _MIN_PROPAGATION_LEN) but all-lowercase —
    # an ordinary repeated word, not something that looks like PII — so
    # it must not get propagated to its other bare occurrences.
    result = rd._propagate_known_pii_values(text, [span])
    assert result == [span]


def test_propagate_uses_majority_category_on_conflicting_detections():
    text = "AHMED KHAN here, AHMED KHAN there, AHMED KHAN again\n"
    idxs = []
    start = 0
    for _ in range(3):
        idx = text.index("AHMED KHAN", start)
        idxs.append(idx)
        start = idx + 1
    spans = [
        Span(start=idxs[0], end=idxs[0] + 10, category="PERSON", text="AHMED KHAN"),
        Span(start=idxs[1], end=idxs[1] + 10, category="PERSON", text="AHMED KHAN"),
        Span(start=idxs[2], end=idxs[2] + 10, category="ORG", text="AHMED KHAN"),
    ]
    # Only 2 of the 3 occurrences are in `spans` here to force propagation
    # to actually add the missing one; give it the two already-detected
    # plus a text with a 4th bare occurrence to fill in.
    text_with_extra = text + "AHMED KHAN once more\n"
    result = rd._propagate_known_pii_values(text_with_extra, spans)
    new_span = [s for s in result if s.start not in idxs][0]
    assert new_span.category == "PERSON"  # majority of the 3 inputs (2 PERSON vs 1 ORG)
