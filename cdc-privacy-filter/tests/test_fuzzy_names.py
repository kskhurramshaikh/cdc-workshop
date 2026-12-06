import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from cdc_privacy_filter import ContextMap, PrivacyFilter


def _fresh_filter():
    return PrivacyFilter(context_map=ContextMap())


# The real gap found during the 2026-12-06 UC3 end-to-end run: ~10 of 12
# LIPF-ESF bills use a glued/truncated/reordered phrasing of "Lucky
# Islamic Pension Fund - Equity Sub Fund" that the exact literal entry in
# KNOWN_FUND_NAMES doesn't match. This is the exact shape seen in the
# real bill text.
LIPF_ESF_VARIANT_EXCERPT = "Invoice for Lucky Islamic Pension Fund LIPF Equity- October 2026"
LIPF_ESF_ALLCAPS_VARIANT_EXCERPT = (
    "LUCKY ISLAMIC PENSION FUND LIPF EQUITY SUB-FUND NTN # 1234567-8"
)


def test_lipf_esf_glued_variant_is_redacted():
    pf = _fresh_filter()
    redacted = pf.redact(LIPF_ESF_VARIANT_EXCERPT)
    assert "Lucky Islamic Pension Fund" not in redacted
    assert "[FUND_" in redacted


def test_lipf_esf_allcaps_variant_is_redacted():
    """Case matters here: rapidfuzz's scorers are case-sensitive by
    default, and this corpus's real bills mix Title Case and ALL CAPS
    for the same fund — without processor=utils.default_process in
    fuzzy_names.py, this exact variant scored 28 instead of 95 and
    was silently missed."""
    pf = _fresh_filter()
    redacted = pf.redact(LIPF_ESF_ALLCAPS_VARIANT_EXCERPT)
    assert "LUCKY ISLAMIC PENSION FUND" not in redacted
    assert "[FUND_" in redacted


def test_fuzzy_match_does_not_cross_a_line_break():
    """A document's real fund/broker name never spans a line break.
    Before the separator regex excluded '\\n', one greedy candidate
    could swallow the tail of one line and the head of the next as a
    single phrase (confirmed while building this feature) — here, two
    different real fund names sit on adjacent lines and must each be
    redacted as their own, correctly-bounded span, not merged into one."""
    text = "CDC TRUSTEE NIT SOCIAL IMPACT\nCDC TRUSTEE AWT ISLAMIC INCOME FUND\n"
    pf = _fresh_filter()
    redacted = pf.redact(text)
    assert redacted.count("[FUND_") == 2
    assert "NIT SOCIAL IMPACT" not in redacted
    assert "AWT ISLAMIC INCOME FUND" not in redacted


def test_short_abbreviations_are_not_fuzzy_matched():
    """DSF/LIEF/LISF/etc. are excluded from the fuzzy choice lists
    (too short to fuzzy-match safely) — an unrelated short capitalised
    phrase must not get redacted just because it happens to resemble
    one of these abbreviations."""
    pf = _fresh_filter()
    redacted = pf.redact("Please See Life Insurance Form for details")
    assert "[FUND_" not in redacted
    assert "[BROKER_" not in redacted


def test_ordinary_document_phrases_are_not_false_positives():
    """Broad candidate extraction is intentional (the regex over-
    matches), so the scoring threshold is what must do the real work
    of rejecting non-entity phrases."""
    pf = _fresh_filter()
    text = (
        "Trade Settlement Brokerage WHT and SST\n"
        "Karachi Stock Exchange Building\n"
        "Head Office Operations Settlement Department\n"
    )
    redacted = pf.redact(text)
    assert "[FUND_" not in redacted
    assert "[BROKER_" not in redacted


def test_exact_match_still_wins_over_fuzzy_for_an_exact_name():
    """When a name matches exactly, step 2 (exact match) claims the
    span first; step 2c should never double-claim or alter that."""
    pf = _fresh_filter()
    redacted = pf.redact("Dedicated Stock Fund")
    assert redacted.count("[FUND_") == 1


def test_fuzzy_broker_variant_is_redacted():
    pf = _fresh_filter()
    redacted = pf.redact("Cheque issued in favour of JS Global Capital Limited")
    assert "JS Global Capital" not in redacted
    assert "[BROKER_" in redacted
