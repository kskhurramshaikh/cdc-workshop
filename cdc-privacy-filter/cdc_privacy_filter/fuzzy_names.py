"""
Fuzzy fund/broker name matching — Layer 2c of the privacy filter.

Layer 2 (patterns.py's NAME_PATTERNS) matches KNOWN_FUND_NAMES/
KNOWN_BROKER_NAMES as an exact, case-insensitive literal alternation. That
works perfectly for a name spelled exactly the way it's listed, but every
real-world spelling/formatting variant of the SAME entity has needed its
own separate literal entry added by hand as it was discovered leaking —
see patterns.py's own comment history: "Askari Sovereign Yield Enhancer"
+ "Askari Sovereign Yield" (truncation), "Pension Fund Equity IndexSub
Fund" (glued), "TRUSTEEMCB ALHAMRA..." (glued), "NIT ASSET ALLOCA"
(hard truncation), and — the gap that motivated this module — the UC3
Lucky Islamic Pension Fund - Equity Sub Fund (LIPF-ESF) bills, where
~10 of 12 real bills use glued/truncated/reordered phrasings of the one
literal entry in KNOWN_FUND_NAMES (found during the 2026-12-06 UC3
end-to-end run; patterns.py had only the one spelled-out form).

This module adds a second, fuzzy pass over the SAME known-name lists:
extract broad "capitalised phrase" candidates from the text, then score
each candidate against the known names with rapidfuzz and accept it only
above a conservative threshold. It does not replace Layer 2's exact
matching (which still runs first, is cheaper, and is certain whenever it
hits) and it does not touch any structured-identifier category (IBAN,
NTN, CNIC, account numbers, dates) — those stay exact regex, unchanged,
because they're rigid machine-generated formats with no real spelling
variance to absorb and no reason to trade determinism for fuzziness.

Short abbreviations (DSF, LIEF, LISF, LIDYF, LIPF-ESF, NITKPIPF, AWTIIF,
etc.) are deliberately excluded from the fuzzy choice lists (see
_MIN_FUZZY_NAME_LEN below) — a short string has far too high a chance of
scoring high against an unrelated capitalised phrase by coincidence, and
abbreviations don't suffer from the spelling-variance problem this module
exists to solve (they either appear verbatim or they don't).
"""

from __future__ import annotations

import re

from rapidfuzz import fuzz, process, utils

from .patterns import KNOWN_BROKER_NAMES, KNOWN_FUND_NAMES

# Only fuzzy-match against spelled-out, multi-word names. Short literal
# abbreviations stay exact-match-only (see module docstring).
_MIN_FUZZY_NAME_LEN = 12

FUZZY_FUND_CHOICES = [n for n in KNOWN_FUND_NAMES if len(n) >= _MIN_FUZZY_NAME_LEN]
FUZZY_BROKER_CHOICES = [n for n in KNOWN_BROKER_NAMES if len(n) >= _MIN_FUZZY_NAME_LEN]

# Conservative on purpose: this is a privacy filter, so a missed fuzzy
# match (handled by exact-match or a future literal addition, same as
# today) is a far smaller problem than a false-positive redaction of
# ordinary document text. WRatio is rapidfuzz's general-purpose scorer —
# it blends character-level (ratio/partial_ratio) and token-level
# (token_sort/token_set) comparison depending on the relative lengths of
# the two strings, which suits this task better than committing to one
# scorer up front: some real misses are token-level noise (reordering, an
# inserted abbreviation, a missing word) and some are character-level
# noise (two words glued with no space at all).
FUZZY_SCORE_THRESHOLD = 88

# Broad candidate-phrase extraction: 2-10 consecutive capitalised-word
# tokens, each optionally wrapped in parentheses (e.g. "(Private)",
# "(Pvt)") and optionally ending in a period (e.g. "Ltd."), joined by a
# space, tab or hyphen — deliberately NOT a newline. A document's real
# fund/broker name never spans a line break, and letting the separator
# match "\s" (which includes "\n") let one greedy candidate swallow the
# tail of one line and the head of the next line as a single phrase
# (confirmed while building this: "CDC TRUSTEE NIT SOCIAL IMPACT\nCDC
# TRUSTEE AWT ISLAMIC INCOME" came back as ONE candidate spanning two
# different real fund names on adjacent lines). Excluding "\n" is the
# same fix find_contextual_person_spans() already applies to its own
# candidate match in patterns.py (truncating at the first newline) —
# same failure mode, same fix, just expressed in the regex itself here.
#
# Deliberately broad otherwise — this will also match plenty of ordinary
# document phrases ("Trade Settlement Brokerage") that aren't fund/
# broker names at all, but that's fine: the scoring step below is the
# precise filter, not this regex. Keeping candidate extraction cheap and
# over-inclusive, then filtering by score, is the standard shape for
# this kind of fuzzy entity-matching pass.
_WORD = r"\(?[A-Z][A-Za-z.]*\)?"
_FUZZY_CANDIDATE_RE = re.compile(rf"{_WORD}(?:[ \t-]+{_WORD}){{1,9}}")


def find_fuzzy_name_spans(text: str) -> list[tuple[int, int, str, str]]:
    """Find fund/broker name candidates that fuzzy-match a KNOWN name
    above FUZZY_SCORE_THRESHOLD but weren't caught by exact matching.
    Returns (start, end, category, canonical_name) tuples — filter.py
    wraps these as Spans with the given category, the same way
    find_contextual_person_spans()'s results are wrapped as PERSON
    spans. Candidates already claimed by an earlier (exact-match) span
    are the caller's concern, same convention as every other span
    source in filter.py's _collect_spans()."""
    results: list[tuple[int, int, str, str]] = []
    if not FUZZY_FUND_CHOICES and not FUZZY_BROKER_CHOICES:
        return results

    for m in _FUZZY_CANDIDATE_RE.finditer(text):
        candidate = m.group(0)
        # Single-word candidates are far too noisy to fuzzy-match safely
        # (e.g. "Karachi", "September") — require at least two words.
        if len(candidate) < _MIN_FUZZY_NAME_LEN or not re.search(r"[ \t-]", candidate):
            continue

        best_category: str | None = None
        best_canonical: str | None = None
        best_score = 0.0
        for category, choices in (("FUND", FUZZY_FUND_CHOICES), ("BROKER", FUZZY_BROKER_CHOICES)):
            if not choices:
                continue
            # processor=utils.default_process lowercases and strips
            # punctuation before scoring. Without it, rapidfuzz's scorers
            # are case-SENSITIVE, and this corpus's real documents print
            # the same fund/broker name in Title Case in some places and
            # ALL CAPS in others (same casing inconsistency NAME_CANON
            # exists to paper over for exact matches) — confirmed while
            # building this: the exact same candidate scored 88 in Title
            # Case but only 28 in ALL CAPS against an identical known
            # name before this was added.
            match = process.extractOne(
                candidate,
                choices,
                scorer=fuzz.WRatio,
                processor=utils.default_process,
                score_cutoff=FUZZY_SCORE_THRESHOLD,
            )
            if match is not None and match[1] > best_score:
                best_canonical, best_score, _ = match
                best_category = category

        if best_category is not None:
            results.append((m.start(), m.end(), best_category, best_canonical))

    return results
