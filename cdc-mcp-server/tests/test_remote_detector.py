"""
Regression tests for remote_detector.py's large-document chunking.

Covers: _split_into_chunks never cuts a line in half, and detect_remote
correctly offsets + merges spans from chunked calls back into the
original text's coordinate space. These run with no network and no
model — _ConnectionPool/_PersistentConnection are monkeypatched out so
only the chunking/offsetting logic under test actually runs.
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
