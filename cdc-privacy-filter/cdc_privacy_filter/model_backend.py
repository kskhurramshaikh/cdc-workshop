"""
Pluggable model backend — Layer 1 of the two-layer privacy filter.

Layer 1 (this module): a general-purpose local PII model. Catches
free-text personal names, addresses, emails, URLs, and dates that
appear inconsistently across documents (e.g. "BILAL RASHEED" signing
a broker bill, or a webmaster's email in a letterhead) — things a
fixed regex can never fully enumerate.

Layer 2 (patterns.py, applied in filter.py): deterministic regex for
structured Pakistani financial identifiers — IBAN, NTN, CNIC, account
numbers, known fund/broker names — which the general model was never
trained to recognise as Pakistan-specific formats.

Both layers feed the same PrivacyFilter._collect_spans() merge step,
so either can catch a given span; whichever claims it first wins
and the context_map pseudonymises it the same way either way.

Layer 1 backend: OpenAI Privacy Filter (`openai/privacy-filter` on
Hugging Face) — Apache-2.0, ~1.5B total / 50M active params (MoE),
bidirectional token-classification, 128K context, runs fully local
(CPU is fine for this corpus's document sizes; no network egress is
needed once the weights are cached locally the first time). It
detects: private_person, private_address, private_email,
private_phone, private_url, private_date, secret, account_number.

This module stays usable without that model installed: construction
of OpenAIPrivacyFilterBackend raises ImportError / OSError if
`torch`/`transformers` aren't present or the weights can't be fetched,
and `default_model_backend()` catches that and falls back to
NoOpModelBackend so the regex layer (Layer 2) keeps working on its
own. `PrivacyFilter()`'s own default stays NoOpModelBackend too —
nothing here downloads a model just because the package was
imported; the MCP server opts in explicitly via
`default_model_backend()`.

Confidence handling (fail-closed, not fail-open)
--------------------------------------------------
Earlier versions of this backend treated every entity scoring below
`min_score` identically to one the model never proposed at all: it
was dropped, silently, with no record that detection had even been
uncertain about that span. That is a fail-open design — when the
model isn't sure, the text passes through unredacted, and nothing
downstream can tell the difference between "the model found no PII
here" and "the model found something, wasn't confident, and we threw
that signal away."

This backend now treats those two cases differently:

  - Below `uncertain_floor`: genuine noise. Dropped, same as before.
  - Between `uncertain_floor` and `min_score`: an *uncertain* hit.
    Redacted anyway (the conservative direction for a privacy filter
    — when unsure whether something is PII, treat it as PII) and
    counted in `last_uncertain_count` so a caller can decide whether
    this document has too many uncertain spans to auto-process
    without review.
  - At or above `min_score`: a confident hit, as before.

`last_uncertain_count` reflects only the most recent `detect()` call
and is reset at the start of each one.
"""

from __future__ import annotations

import os
import re
import sys
from typing import NamedTuple, Protocol


class Span(NamedTuple):
    start: int
    end: int
    category: str
    text: str


class ModelBackend(Protocol):
    def detect(self, text: str) -> list[Span]:
        """Return PII spans the regex layer wouldn't catch (free-text
        names, addresses, signatures, etc.)."""
        ...


class NoOpModelBackend:
    """Fallback backend: detects nothing. Used when the real model
    isn't installed/reachable, or anywhere a caller wants the regex
    layer to run on its own (fast, offline, deterministic)."""

    # Present so callers can read this attribute uniformly regardless
    # of which backend is active (see server.py's _redact()) rather
    # than needing a getattr/hasattr check at every call site.
    last_uncertain_count = 0

    def detect(self, text: str) -> list[Span]:
        return []


# Map the model's label taxonomy onto our pseudonym categories. Phone
# and account_number share a category name with the regex layer's own
# categories (PHONE, ACCOUNT_NO) on purpose: a value either layer
# catches gets numbered from the same counter in the ContextMap, so
# redacted output doesn't end up with two different pseudonym
# families for the same kind of thing.
_LABEL_TO_CATEGORY = {
    "private_person": "PERSON",
    "private_address": "ADDRESS",
    "private_email": "EMAIL",
    "private_phone": "PHONE",
    "private_url": "URL",
    "private_date": "DATE",
    "secret": "SECRET",
    "account_number": "ACCOUNT_NO",
}


_DIGITS_COMMAS_RE = re.compile(r"[\d,]+")


def _looks_like_amount(text: str, start: int, end: int) -> bool:
    """True when text[start:end] is a money amount or a fragment of one
    (see the DATE guard in OpenAIPrivacyFilterBackend.detect)."""
    span = text[start:end]
    if not _DIGITS_COMMAS_RE.fullmatch(span):
        return False
    if "," in span:
        return True
    after = text[end:end + 2]
    before = text[max(0, start - 2):start]
    if len(after) == 2 and after[0] in ".," and after[1].isdigit():
        return True
    if len(before) == 2 and before[1] in ".," and before[0].isdigit():
        return True
    return False


# One or more money amounts separated by whitespace, each written with
# thousands separators and/or a 2-decimal part, e.g. "58,316.28" or the bare
# totals row "58,316.28   8,747.44   67,063.72".
_MONEY_RUN_RE = re.compile(
    r"\s*(?:\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+\.\d{2})"
    r"(?:\s+(?:\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+\.\d{2}))*\s*"
)


def _is_money_run(text: str, start: int, end: int) -> bool:
    """True when text[start:end] is only money amounts (see the guard in
    OpenAIPrivacyFilterBackend.detect for PHONE/ACCOUNT_NO/SECRET spans)."""
    return bool(_MONEY_RUN_RE.fullmatch(text[start:end]))


# The model names 8 kinds of PII or "not PII" for every token, and the pipeline passes on only the winner. So the
# uncertain band above never saw a name that lost narrowly to "not PII" ("John Miller" on a web page scored 0.22
# and was let through). Such tokens are handed on under this label instead of being lost.
UNSURE_PERSON = "unsure_person"
_LABEL_TO_CATEGORY[UNSURE_PERSON] = "PERSON"


def _unsure_people(pre_entities: list[dict], id2label: dict, floor: float) -> list[dict]:
    """Runs of tokens whose best label is "not PII" but whose total score for being part of a name reaches floor."""
    person = [i for i, label in id2label.items() if label.endswith("private_person")]
    out: list[dict] = []
    last = None
    for e in pre_entities:
        score = float(sum(e["scores"][i] for i in person))
        if id2label[int(e["scores"].argmax())] == "O" and score >= floor:
            if last == e["index"] - 1:
                out[-1].update(end=e["end"], score=max(out[-1]["score"], score))
            else:
                out.append({"entity_group": UNSURE_PERSON, "score": score, "word": e["word"],
                            "start": e["start"], "end": e["end"]})
            last = e["index"]
    return out


_LETTERS_RE = re.compile(r"[^\W\d_]{2}")
_CAPITALS_RE = re.compile(r"(?<!\w)[A-Z]{3,}(?!\w)")
_SIGN_IN_NAME_RE = re.compile(r"(?<![\w@/.:-])[a-z]{2,}(?:[._](?!(?:com|net|org|pk|io|html?|pdf|csv|xlsx?)\b)[a-z]{2,}){1,2}"
                              r"(?![\w@/:-]|\.\w)")


# Read alone, a line gives the model less to go on, and statements and bills are full of capitals. Words the reader
# and reconciler need, which it took for names on the sample documents.
_BANKING_WORDS = frozenset("""ac acc account amount balance bank branch cash cdc charges cheque chgs chq clearing commission credit
current customer debit deposit dividend fed from fund funds house ibft income instr inward issued izafa munafa no on order otc
outward paid pay payment pkr pkrs profit purchase raast reg rtgs sale saving savings scheme service sir tax to tran
transaction transfer trf trustee yield""".split())


def _could_be_a_name(found: str) -> bool:
    words = re.findall(r"[^\W\d_]+", found)
    if len(words) == 1 and found.isupper():
        return False                                         # KARACHI, PROFIT, GLAXO: one word in capitals says little
    return not _only_banking_words(found)


def _only_banking_words(found: str) -> bool:
    return all(w.lower() in _BANKING_WORDS for w in re.findall(r"[^\W\d_]+", found))


def _as_prose(line: str) -> str:
    """The same line with "SANA MIRZA" and "sana.mirza" both written "Sana Mirza", which the model knows far better.
    Every character keeps its place, so what is found here is at the same position in the real line."""
    line = _SIGN_IN_NAME_RE.sub(lambda m: re.sub(r"[._]", " ", m[0]).title(), line)
    return _CAPITALS_RE.sub(lambda m: m[0].capitalize(), line)


class OpenAIPrivacyFilterBackend:
    """Layer 1: wraps the `openai/privacy-filter` token-classification
    model. Loads lazily on first `detect()` call (not at construction)
    so importing this module, or constructing the backend, never
    triggers a model load or a network call by itself — only the
    first real use does.
    """

    MODEL_ID = "openai/privacy-filter"

    # The model supports up to 128K tokens, but CPU self-attention memory
    # grows with sequence length and this workshop runs without a GPU.
    # One real sample document (a multi-page bank statement, ~46K chars)
    # was enough to OOM a CPU process running the full model. Chunk long
    # documents instead of ever handing the model one giant sequence.
    MAX_CHUNK_CHARS = 3000
    CHUNK_OVERLAP_CHARS = 150

    def __init__(self, min_score: float = 0.5, uncertain_floor: float = 0.2, check_lines: bool = True):
        # Also show the model each line on its own, for names only. See _names_by_line().
        self.check_lines = check_lines
        self.min_score = min_score
        # Entities scoring below this are treated as noise and dropped,
        # same as before this file tracked confidence at all. Entities
        # scoring at or above it, but below min_score, are "uncertain":
        # redacted conservatively rather than silently let through. See
        # the module docstring for the reasoning.
        self.uncertain_floor = uncertain_floor
        self._pipeline = None  # lazy
        # Uncertain-span count from the most recent detect() call only
        # — reset at the top of every call. A caller (server.py) reads
        # this right after calling detect()/redact() to decide whether
        # this document had too many low-confidence spans to
        # auto-process without a human looking at it.
        self.last_uncertain_count = 0

    def _ensure_loaded(self):
        if self._pipeline is not None:
            return
        try:
            import torch
            from transformers import TokenClassificationPipeline, pipeline
        except ImportError as exc:  # pragma: no cover - exercised via fallback test
            raise ImportError(
                "OpenAIPrivacyFilterBackend requires `torch` and `transformers` "
                "(pip install torch transformers). Install them, or use "
                "NoOpModelBackend / default_model_backend()'s automatic fallback."
            ) from exc

        print(
            f"[cdc_privacy_filter] loading {self.MODEL_ID} (first call only, "
            "cached locally afterwards; no PII leaves this machine)...",
            file=sys.stderr,
        )
        floor = self.uncertain_floor

        class _KeepsUnsureNames(TokenClassificationPipeline):
            def aggregate(self, pre_entities, aggregation_strategy):
                found = super().aggregate(pre_entities, aggregation_strategy)
                return found + _unsure_people(pre_entities, self.model.config.id2label, floor)

        self._pipeline = pipeline(
            task="token-classification",
            model=self.MODEL_ID,
            aggregation_strategy="simple",
            pipeline_class=_KeepsUnsureNames,
            # The weights are stored as bfloat16, which most PC processors only emulate. SARHAD_DTYPE=float32 is about
            # 4 times faster but takes twice the memory (about 6 GB), so it is a choice for each machine: the hosted
            # service has 4 GB and must not use it.
            dtype=getattr(torch, os.environ["SARHAD_DTYPE"]) if os.environ.get("SARHAD_DTYPE") else "auto",
        )
        # More threads than fast cores makes this model slower: 4.6 s with 6 threads, 20.7 s with 14, on the same text.
        torch.set_num_threads(int(os.environ.get("SARHAD_TORCH_THREADS") or min(6, torch.get_num_threads())))

    def _chunk_offsets(self, text: str) -> list[int]:
        """Start offsets for MAX_CHUNK_CHARS-sized, overlapping chunks,
        each starting right after a newline where possible (so an
        entity is less likely to be cut mid-word at the boundary)."""
        if len(text) <= self.MAX_CHUNK_CHARS:
            return [0]
        offsets = [0]
        pos = self.MAX_CHUNK_CHARS - self.CHUNK_OVERLAP_CHARS
        while pos < len(text):
            nl = text.rfind("\n", max(0, pos - 200), pos + 1)
            offsets.append(nl + 1 if nl != -1 else pos)
            pos += self.MAX_CHUNK_CHARS - self.CHUNK_OVERLAP_CHARS
        return offsets

    # How many chunks to hand the pipeline in one call. Batching amortises
    # the per-call Python/tokenizer overhead across chunks instead of
    # paying it once per chunk — the dominant cost for a long document
    # (e.g. a multi-page bank statement whose extracted text runs to
    # dozens of MAX_CHUNK_CHARS-sized chunks) was previously N sequential
    # `self._pipeline(chunk)` calls; one call on a list of chunks lets the
    # pipeline batch the forward passes instead. Kept modest (not "all
    # chunks at once") so peak memory for a very long document stays
    # bounded on this workshop's CPU-only, no-GPU setup — same OOM concern
    # MAX_CHUNK_CHARS itself exists for.
    PIPELINE_BATCH_SIZE = 8

    LINE_BATCH_SIZE = 32

    def _names_by_line(self, text: str) -> list[Span]:
        """Names found when each line is read on its own.

        In a long run of buttons, menus and table cells the model often decides a name is not a name; the same line
        alone is clear to it ("John Miller": 0.22 in the page, 1.00 alone). Names only: amounts, dates and numbers
        need the lines around them. Each different line is read once, shortest first so a batch has little padding."""
        places: dict[str, list[int]] = {}
        for m in re.finditer(r"[^\n]+", text):
            line = m[0].strip()
            if _LETTERS_RE.search(line):
                for form in {line, _as_prose(line)}:
                    places.setdefault(form, []).append(m.start() + m[0].index(line))
        lines = sorted(places, key=len)
        if len(lines) < 2:
            return []                                        # one line: the main pass has already read it alone
        out = []
        for line, entities in zip(lines, self._pipeline(lines, batch_size=self.LINE_BATCH_SIZE)):
            names: list[list[int]] = []
            for ent in entities:
                if _LABEL_TO_CATEGORY.get(ent["entity_group"]) != "PERSON" or ent["score"] < self.min_score \
                        or ent["entity_group"] == UNSURE_PERSON:
                    continue
                if names and int(ent["start"]) - names[-1][1] <= 1:
                    names[-1][1] = int(ent["end"])           # the model hands over "EMILY" and "CARTER" separately
                else:
                    names.append([int(ent["start"]), int(ent["end"])])
            for start, end in names:
                for at in places[line]:
                    out.append(self._whole_words(text, at + start, at + end))
        return [s for s in out if s and _could_be_a_name(s.text)]

    @staticmethod
    def _whole_words(text: str, start: int, end: int) -> Span | None:
        while start < end and not text[start].isalnum():
            start += 1
        while end > start and not text[end - 1].isalnum():
            end -= 1
        if start >= end:
            return None
        while start > 0 and text[start - 1].isalnum():
            start -= 1
        while end < len(text) and text[end].isalnum():
            end += 1
        return Span(start, end, "PERSON", text[start:end])

    def detect(self, text: str) -> list[Span]:
        spans = self._detect_in_blocks(text)
        if not (self.check_lines and text.strip()):
            return spans
        # Fill in only what the main pass left open, so everything it found stays exactly as it was.
        taken = {i for s in spans for i in range(s.start, s.end)}
        for s in self._names_by_line(text):
            open_ = [i for i in range(s.start, s.end) if i not in taken]
            if not open_:
                continue
            piece = self._whole_words(text, open_[0], open_[-1] + 1)
            # What is left of "TRUSTEE SANA MIRZA" once the name is taken is a banking word, not a name.
            if piece and not _only_banking_words(piece.text) and not any(i in taken for i in range(piece.start, piece.end)):
                spans.append(piece)
                taken.update(range(piece.start, piece.end))
        spans.sort(key=lambda s: s.start)
        joined: list[Span] = []
        for s in spans:                                      # "John" from one pass and "Miller" from the other
            if joined and joined[-1].category == s.category == "PERSON" and 0 <= s.start - joined[-1].end <= 1 \
                    and text[joined[-1].end:s.start] in ("", " ", "."):
                joined[-1] = Span(joined[-1].start, s.end, "PERSON", text[joined[-1].start:s.end])
            else:
                joined.append(s)
        return joined

    def _detect_in_blocks(self, text: str) -> list[Span]:
        self.last_uncertain_count = 0
        if not text.strip():
            return []
        self._ensure_loaded()

        offsets = self._chunk_offsets(text)
        chunk_bounds: list[tuple[int, int]] = []
        for i, start_off in enumerate(offsets):
            end_off = offsets[i + 1] + self.CHUNK_OVERLAP_CHARS if i + 1 < len(offsets) else len(text)
            end_off = min(end_off, start_off + self.MAX_CHUNK_CHARS + self.CHUNK_OVERLAP_CHARS, len(text))
            chunk_bounds.append((start_off, end_off))

        all_spans: list[Span] = []
        seen: set[tuple[int, int, str]] = set()
        for batch_start in range(0, len(chunk_bounds), self.PIPELINE_BATCH_SIZE):
            batch_bounds = chunk_bounds[batch_start : batch_start + self.PIPELINE_BATCH_SIZE]
            batch_chunks = [text[s:e] for s, e in batch_bounds]
            # Skip whitespace-only chunks, but keep bounds/chunks aligned
            # by index so batch_bounds[j] still matches batch_results[j]
            # below (the pipeline is only ever given the non-blank ones).
            non_blank_idx = [j for j, c in enumerate(batch_chunks) if c.strip()]
            if not non_blank_idx:
                continue
            non_blank_chunks = [batch_chunks[j] for j in non_blank_idx]
            # One call on a list -> one batched forward pass instead of
            # len(non_blank_chunks) separate ones. Falls back to the
            # original per-chunk loop transparently if this pipeline
            # version/model doesn't support list input for some reason.
            try:
                batch_results = self._pipeline(non_blank_chunks)
            except Exception:
                batch_results = [self._pipeline(c) for c in non_blank_chunks]

            for j, entities in zip(non_blank_idx, batch_results):
                start_off, _ = batch_bounds[j]
                for ent in entities:
                    score = ent["score"]
                    # Fail-closed confidence handling — see module
                    # docstring. Below the noise floor: drop, same as
                    # always. At or above it but below min_score: an
                    # uncertain hit — redact it anyway (the safe
                    # direction for a privacy filter) and count it so
                    # the caller can decide whether this document has
                    # too many uncertain spans to auto-process.
                    if score < self.uncertain_floor:
                        continue
                    if score < self.min_score and ent["entity_group"] != UNSURE_PERSON:
                        self.last_uncertain_count += 1
                    category = _LABEL_TO_CATEGORY.get(ent["entity_group"])
                    if category is None:
                        continue
                    start, end = start_off + int(ent["start"]), start_off + int(ent["end"])
                    # BPE token offsets can include a leading/trailing space
                    # (e.g. " Alice" tokenizes with the space attached). Trim
                    # it off the span itself: ContextMap.pseudonymise() strips
                    # the value it stores, so an untrimmed span would redact
                    # the space out of the text but never restore it on
                    # deredact. Trimming here keeps span.text == text[start:end]
                    # exactly equal to what gets stored, both ways.
                    while start < end and text[start].isspace():
                        start += 1
                    while end > start and text[end - 1].isspace():
                        end -= 1
                    if start >= end:
                        continue
                    # Expand to the nearest word boundary on both sides.
                    #
                    # Found live during the 2026-12-03 Faysal Bank demo: the
                    # model's "simple" aggregation strategy can hand back a
                    # span that starts or ends partway through a contiguous
                    # run of letters/digits — e.g. tagging only "PROF" out of
                    # "PROFIT/LOSS" as PERSON, and only "LOS" out of the
                    # following "LOSS", never either whole word. Left alone,
                    # that produces exactly what showed up on screen: the
                    # pseudonym glued onto half the real word, with the
                    # other half left behind as a visible fragment (e.g.
                    # "[PERSON_017]IT/[PERSON_018]S"). There is no
                    # legitimate PII span in this corpus that starts or ends
                    # mid-word — every real entity (a name, an address
                    # line, a date) is bounded by whitespace or punctuation
                    # — so snapping a span's edges outward to the enclosing
                    # alnum word is always a repair here, never a false
                    # widening into unrelated text.
                    while start > 0 and text[start - 1].isalnum():
                        start -= 1
                    while end < len(text) and text[end].isalnum():
                        end += 1
                    if ent["entity_group"] == UNSURE_PERSON and _only_banking_words(text[start:end]):
                        continue
                    # Found by the 2026-12-11 UC1/UC2 recall measurement:
                    # the model tagged part of a money amount in a broker
                    # bill's brokerage column as a DATE, leaving
                    # "[DATE_047].08" in place of the amount — which
                    # corrupts the figures reconciliation depends on. A
                    # DATE span made only of digits and commas that either
                    # contains a thousands comma or sits against a
                    # decimal/thousands separator followed by a digit is a
                    # monetary amount (or a fragment of one), never a date.
                    if category == "DATE" and _looks_like_amount(text, start, end):
                        continue
                    # Found in the spAIne pilot (2026-12-17): on a UC3
                    # brokerage bill the model tagged the bare totals row
                    # "58,316.28  8,747.44  67,063.72" as a phone number,
                    # so the Brokerage Amount could not be read. A phone,
                    # account number or secret is never written as money.
                    if category in ("PHONE", "ACCOUNT_NO", "SECRET") and (
                        _is_money_run(text, start, end) or _looks_like_amount(text, start, end)
                    ):
                        continue
                    key = (start, end, category)
                    if key in seen:
                        continue  # same span re-detected via chunk overlap
                    seen.add(key)
                    all_spans.append(Span(start, end, category, text[start:end]))

        all_spans.sort(key=lambda s: s.start)

        # Chunk overlap can also produce two spans (from adjacent chunks)
        # that genuinely overlap without being byte-identical — e.g. a
        # name that lands differently relative to each chunk's own token
        # boundaries. Greedily keep the first (earliest-starting) span
        # and drop anything that overlaps it, so what's returned is
        # always non-overlapping — filter.py's cursor-based substitution
        # assumes that invariant.
        non_overlapping: list[Span] = []
        claimed_end = -1
        for span in all_spans:
            if span.start < claimed_end:
                continue
            non_overlapping.append(span)
            claimed_end = span.end
        all_spans = non_overlapping

        # The model's "simple" aggregation can still split one logical
        # entity into adjacent pieces (e.g. "Alice" / " Smith", or an
        # email's local part / domain split at a token boundary).
        # Merge same-category entities that are touching or separated
        # only by whitespace/punctuation into a single span so each
        # real-world entity gets exactly one pseudonym.
        merged: list[Span] = []
        for span in all_spans:
            if (
                merged
                and merged[-1].category == span.category
                and span.start - merged[-1].end <= 1
            ):
                prev = merged[-1]
                merged[-1] = Span(prev.start, span.end, prev.category, text[prev.start:span.end])
            else:
                merged.append(span)
        return merged


def default_model_backend(min_score: float = 0.5) -> ModelBackend:
    """Best-effort Layer 1 backend: the real OpenAI Privacy Filter
    model if `torch`/`transformers` are installed and the weights can
    be fetched (cached after the first run), otherwise NoOpModelBackend
    so the server still starts and the regex layer (Layer 2) still
    works on its own. Call sites that want the real model mandatory
    should construct OpenAIPrivacyFilterBackend directly instead."""
    try:
        backend = OpenAIPrivacyFilterBackend(min_score=min_score)
        backend._ensure_loaded()
        return backend
    except Exception as exc:  # noqa: BLE001 - deliberately broad: any load failure degrades gracefully
        print(
            f"[cdc_privacy_filter] Layer-1 model unavailable ({exc!r}); "
            "falling back to regex-only (Layer 2) PII detection.",
            file=sys.stderr,
        )
        return NoOpModelBackend()
