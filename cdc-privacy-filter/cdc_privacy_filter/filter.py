"""
PrivacyFilter — "CDC Privacy Filter by Blockverse"

Redacts Pakistani financial PII out of document text before it is ever
returned to Claude, and de-redacts Claude's (pseudonym-laden) output back
to real values before it is written to a final FMS file. All of this
runs locally; nothing here makes a network call.
"""

from __future__ import annotations

import re

from collections import Counter, defaultdict

from .context_map import ContextMap
from .fuzzy_names import find_fuzzy_name_spans
from .model_backend import ModelBackend, NoOpModelBackend, Span
from .patterns import (
    ACCOUNT_NO_RE,
    NAME_CANON,
    NAME_PATTERNS,
    STRUCTURED_PATTERNS,
    INSTRUMENT_REF_RE,
    find_contextual_person_spans,
)

# ---------------------------------------------------------------------------
# Cross-occurrence redaction consistency.
#
# Found live on a real ZTBL statement: the same account-holder header
# repeats verbatim across many account pages in one combined statement.
# Layer 1 (the model) isn't guaranteed to classify an identical string the
# same way on every occurrence it's shown within one document — nothing
# about a single whole-document model call makes that consistent. Result: a
# name or address caught and pseudonymised on its first occurrence came
# back as plain, unredacted text on a later verbatim repeat of the exact
# same line in the exact same document ("Abdul Latif" leaked this way).
#
# This was first fixed for the Render-hosted remote-detection client
# (cdc-mcp-server/remote_detector.py's _propagate_known_pii_values), which
# protects documents chunked and sent to the Sarhad service over MCP. That
# left the in-process path used by this filter itself (the local
# model_backend, called directly via _collect_spans — no chunking, no
# client involved) with no equivalent protection: the same model
# inconsistency can occur there too, on one single-shot call over the full
# text, and the real ZTBL leak above came in exactly through this
# in-process path, not the remote one. Fixing it once here, in
# _collect_spans itself, covers both the in-process redact() path and the
# collect_spans() entry point the Render host uses — nothing upstream of
# this needs to change.
#
# Deterministic consistency pass over already-detected spans: once ANY
# span flags an exact substring as PII, every other verbatim occurrence of
# that same substring in the document is treated as PII too, using
# whichever category was flagged most often for it. Can't invent a
# category neither Layer 1 nor Layer 2 ever found; only makes an
# already-made detection decision consistent across repeats.
_MIN_PROPAGATION_LEN = 6  # shorter than this risks catching ordinary
                           # repeated words; every real PII value in this
                           # corpus (names, IBANs, account/branch numbers,
                           # addresses) comfortably clears it.


def _propagate_known_pii_values(text: str, spans: list[Span]) -> list[Span]:
    if not spans:
        return spans

    # Only propagate values that look like actual PII content, not an
    # ordinary repeated word/label (e.g. "Voucher", "RTGS OUTFLOW"): every
    # real PII span text in this corpus contains a digit or an uppercase
    # letter, so a value that's purely lowercase letters/spaces is
    # excluded. (islower() is False for strings with no cased characters
    # at all, e.g. pure digits — so numeric values like account/branch
    # numbers still qualify.)
    category_by_text: dict[str, Counter] = defaultdict(Counter)
    for span in spans:
        if len(span.text) >= _MIN_PROPAGATION_LEN and not span.text.islower():
            category_by_text[span.text][span.category] += 1

    if not category_by_text:
        return spans

    claimed = [(s.start, s.end) for s in spans]

    def _overlaps(start: int, end: int) -> bool:
        return any(not (end <= cs or start >= ce) for cs, ce in claimed)

    extra_spans: list[Span] = []
    for value, counts in category_by_text.items():
        category = counts.most_common(1)[0][0]
        search_start = 0
        while True:
            idx = text.find(value, search_start)
            if idx == -1:
                break
            end = idx + len(value)
            if not _overlaps(idx, end):
                extra_spans.append(Span(start=idx, end=end, category=category, text=value))
                claimed.append((idx, end))
            search_start = idx + 1

    if not extra_spans:
        return spans
    merged = spans + extra_spans
    merged.sort(key=lambda s: s.start)
    return merged



def _name_forms_re(name: str) -> re.Pattern | None:
    """Every usual way of writing a full name: "Sana Mirza", "SANA MIRZA", "sana.mirza", "sana_mirza", "smirza"."""
    words = re.findall(r"[^\W\d_]+", name)
    if len(words) < 2 or len(words[0]) < 2 or len(words[-1]) < 3:
        return None
    first, last = re.escape(words[0]), re.escape(words[-1])
    whole = r"[ ._-]?".join(map(re.escape, words))
    if len(words) > 2 and len(words[1]) >= 3:                # "SANA MIRZA MEEZAN BANK": the person is the first two
        whole += rf"|{first}[ ._-]?{re.escape(words[1])}"
    forms = [whole, rf"{first}[ ._-]?{last}"] + ([rf"{first[0]}[._]?{last}"] if len(last) >= 4 else [])
    return re.compile(rf"(?<![^\W_])(?:{'|'.join(forms)})(?![^\W_])", re.IGNORECASE)


def _propagate_name_forms(text: str, spans: list[Span], known: set[str] = frozenset()) -> list[Span]:
    """Once a full name is known in a text, its other spellings there are the same person and are masked too."""
    out = list(spans)
    for name in {" ".join(s.text.split()).lower() for s in spans if s.category == "PERSON"} | known:
        pattern = _name_forms_re(name)
        for m in pattern.finditer(text) if pattern else ():
            touching = [s for s in out if s.start < m.end() and m.start() < s.end]
            if any(s.category != "PERSON" or (s.start <= m.start() and m.end() <= s.end) for s in touching):
                continue                                     # already covered, or part of something else masked
            start, end = min([m.start(), *(s.start for s in touching)]), max([m.end(), *(s.end for s in touching)])
            out = [s for s in out if s not in touching] + [Span(start, end, "PERSON", text[start:end])]
    return out


# A pseudonym this filter itself produced, e.g. [BROKER_003] or [ACCOUNT_NO_012].
_PLACEHOLDER_RE = re.compile(r"\[[A-Z][A-Z_]*_\d{3,}\]")

class PrivacyFilter:
    def __init__(
        self,
        context_map: ContextMap | None = None,
        model_backend: ModelBackend | None = None,
    ):
        self.context_map = context_map if context_map is not None else ContextMap()
        self.model_backend = model_backend if model_backend is not None else NoOpModelBackend()
        # Names the app already knows, such as who is signed in. Always masked, in every spelling, whatever the
        # model thinks: a sign-in name like "asiddiqui" can look like nothing at all to it.
        self.known_names: set[str] = set()

    # -- redaction ----------------------------------------------------

    def _collect_spans(self, text: str) -> list[Span]:
        spans: list[Span] = []
        # Sarhad's own placeholders (e.g. [FUND_001], [ACCOUNT_NO_012]) are
        # already safe: pre-claim them so no layer can mask them again.
        # Found in the spAIne pilot (2026-12-17): agents pass masked text
        # on to other agents, Sarhad runs again at the SmartRouter gate, and
        # Layer 1 tagged "[FUND_001]" itself as a secret, producing
        # "[[SECRET_001]]" and breaking the fund match downstream.
        claimed: list[tuple[int, int]] = [m.span() for m in _PLACEHOLDER_RE.finditer(text)]
        # A cheque or instrument number printed after its label ("Cheque No. 67582901", "Instr No: 1234567") is a
        # banking reference, not personal data, and reconciliation links rows by it. Found in the spAIne pilot
        # (2026-12-19): a 7-digit instrument number was masked as a tax number (NTN), so the reconciler could not
        # tell whether a credit pointed back to a cheque debit, and decided differently from run to run.
        claimed += [m.span(1) for m in INSTRUMENT_REF_RE.finditer(text)]

        def overlaps(a_start: int, a_end: int) -> bool:
            return any(a_start < c_end and c_start < a_end for c_start, c_end in claimed)

        # 1. Structured identifiers, in priority order (IBAN before the
        #    looser NTN/CNIC bare-digit fallbacks, etc.)
        for category, pattern in STRUCTURED_PATTERNS:
            for m in pattern.finditer(text):
                if m.lastindex is not None:
                    # Pattern has a capturing group — e.g. ACCOUNT_NO_RE's
                    # "Account No: 123" / bare-fallback alternation, or
                    # PHONE_LABELED_RE's "Phone #: 123-4" — so only
                    # pseudonymise the captured value, not the label text
                    # itself. lastindex is whichever group actually
                    # participated in the match (the right one when the
                    # pattern is an alternation of several groups).
                    g = m.lastindex
                    start, end = m.start(g), m.end(g)
                else:
                    start, end = m.start(), m.end()
                if overlaps(start, end):
                    continue
                spans.append(Span(start, end, category, text[start:end]))
                claimed.append((start, end))

        # 2. Known fund / broker names. Canonicalise the matched text to
        #    its one fixed spelling from KNOWN_FUND_NAMES/KNOWN_BROKER_NAMES
        #    before it reaches the ContextMap: the match itself is already
        #    case-insensitive, but without this the *pseudonym* would
        #    depend on which casing variant appeared in this particular
        #    document, splitting one real broker/fund across two tokens.
        #    This only changes what gets pseudonymised, not the span's
        #    start/end — the original text is still replaced in place.
        for category, pattern in NAME_PATTERNS:
            for m in pattern.finditer(text):
                start, end = m.start(), m.end()
                if overlaps(start, end):
                    continue
                matched = text[start:end]
                canonical = NAME_CANON.get(category, {}).get(matched.lower(), matched)
                spans.append(Span(start, end, category, canonical))
                claimed.append((start, end))

        # 2c. Fuzzy fund/broker name matching (Layer 2c) — catches
        #     spelling/formatting variants of a KNOWN fund or broker
        #     that step 2's exact literal alternation doesn't cover
        #     (glued words, truncation, reordering, inserted
        #     abbreviations) without needing a new literal entry added
        #     to KNOWN_FUND_NAMES/KNOWN_BROKER_NAMES every time one
        #     appears. See fuzzy_names.py's module docstring for the
        #     design and the real gap (LIPF-ESF variants, 2026-12-06
        #     UC3 run) that motivated it. Runs after step 2 (exact
        #     match always wins first — cheaper and certain whenever it
        #     hits) and before step 2.5 (so a fuzzy-matched fund/broker
        #     name claims its span before the person-name anchor
        #     fallback could otherwise misread it as a person) — same
        #     ordering rationale step 2 itself already documents.
        for start, end, category, canonical in find_fuzzy_name_spans(text):
            if overlaps(start, end):
                continue
            spans.append(Span(start, end, category, canonical))
            claimed.append((start, end))

        # 2.5. Context-anchored person names (Layer 2b) — short/common
        #      Pakistani names (e.g. "Ahmed Muhammad") that Layer 1 (the
        #      model) misses ENTIRELY when they sit right after specific
        #      institutional phrases ("PAY TO THE ORDER OF", "CDC TRUSTEE
        #      ... FUND ACCOUNT", etc.) — see patterns.py's
        #      find_contextual_person_spans() docstring for the full
        #      root-cause writeup from the live UC2 workshop. Runs after
        #      known fund/broker names (steps 2 and 2c) so a legitimate
        #      fund or broker name sitting in one of these same slots is
        #      claimed there first and never reaches here as a false
        #      PERSON tag; runs before the model (step 3) so this
        #      deterministic catch always wins on overlap, same "Layer 2
        #      wins" convention as every other pattern in this file.
        for start, end, candidate in find_contextual_person_spans(text):
            if overlaps(start, end):
                continue
            spans.append(Span(start, end, "PERSON", candidate))
            claimed.append((start, end))

        # 3. Model backend (free-text names/addresses the regex layer
        #    can't reliably catch) — lowest priority, skip overlaps.
        for span in self.model_backend.detect(text):
            if overlaps(span.start, span.end):
                continue
            spans.append(span)
            claimed.append((span.start, span.end))

        spans = _propagate_name_forms(text, _propagate_known_pii_values(text, spans), self.known_names)
        spans.sort(key=lambda s: s.start)
        return spans

    def collect_spans(self, text: str) -> list[Span]:
        """Public entry point for Layer 1 + Layer 2 PII span detection,
        with no ContextMap side effects — used by the Render-hosted
        detection service, which has no business holding real-value
        pseudonym mappings. The caller (the local MCP server, which does
        own a ContextMap) turns these spans into pseudonym substitutions
        itself via its own context_map.pseudonymise()."""
        return self._collect_spans(text)

    def apply_spans(self, text: str, spans: list[Span]) -> str:
        """Substitute pseudonyms for already-detected spans, via this
        filter's own ContextMap. Split out from redact() so spans found
        remotely (e.g. by the Render-hosted detection service, which
        holds no ContextMap of its own) can be applied locally without
        ever sending pseudonym mappings off this machine. Spans must be
        pre-sorted by start (as both _collect_spans() and the remote
        /detect endpoint already return them)."""
        if not spans:
            return text

        out: list[str] = []
        cursor = 0
        for span in spans:
            out.append(text[cursor:span.start])
            pseudo = self.context_map.pseudonymise(span.category, span.text)
            out.append(pseudo)
            cursor = span.end
        out.append(text[cursor:])
        return "".join(out)

    def redact(self, text: str) -> str:
        """Return text with every detected PII span replaced by a stable
        pseudonym token, e.g. [IBAN_001], [NTN_002], [BROKER_003]."""
        return self.apply_spans(text, self._collect_spans(text))

    # -- de-redaction ---------------------------------------------------

    def deredact(self, text: str) -> str:
        """Restore real values for every pseudonym token this filter's
        ContextMap knows about. Unknown tokens (shouldn't happen if the
        same ContextMap produced them) are left untouched."""
        result = text
        for pseudo in self.context_map.all_pseudonyms():
            real = self.context_map.resolve(pseudo)
            if real is not None:
                result = result.replace(pseudo, real)
        return result
