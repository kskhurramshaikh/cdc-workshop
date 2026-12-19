"""
CDC Privacy Filter — Pakistani Financial Regex Layer
by Blockverse

Regex patterns derived from real CDC sample documents (30 broker bills,
20 bank statements). Each entry is (CATEGORY, compiled_regex, priority).
Lower priority number = matched/replaced first (more specific patterns
must win over more general ones, e.g. IBAN before a bare digit run).

Categories map to pseudonym prefixes used by ContextMap, e.g.
CNIC -> [CNIC_001], IBAN -> [IBAN_001].
"""

import re

# ---------------------------------------------------------------------------
# Structured identifier patterns (regex layer — the deterministic, auditable
# part of the filter; no model inference needed for these).
# ---------------------------------------------------------------------------

# Pakistani IBAN: PK + 2 check digits + 4-letter bank code + 16 digits = 24 chars
# e.g. PK38NBPA0082003002200677, PK04ABHI0501195629045000
IBAN_RE = re.compile(r"\bPK\d{2}[A-Z]{4}\d{16}\b")

# NTN (National Tax Number). Observed formats in real bills:
#   1234567-8        (7 digits - 1 check digit, most common)
#   0709929-7
#   S0860170-4       (S prefix used by some brokers)
#   17-00-9805-173-46 (SNTN composite format used by Habib Metro-style bills)
#   3536119          (bare 7-digit, no check digit shown)
#   1700853101682    (13-digit variant, individual/CNIC-linked NTN)
# Split for ordering, not meaning: both still feed the "NTN" category and
# share one pseudonym counter (see STRUCTURED_PATTERNS below for why they
# run at different points in the scan).
NTN_STRUCTURED_RE = re.compile(
    r"\bS?\d{2}-\d{2}-\d{4}-\d{3}-\d{2}\b"      # 17-00-9805-173-46
    r"|\bS?\d{13}\b"                             # 1700853101682
)
# The bare 7-digit form must not be followed by a decimal part: an amount
# printed without thousands separators (e.g. "1525345.00" on a U Micro
# Finance statement) is money, not a tax number. Found in the spAIne pilot
# (2026-12-17): the whole-rupee part was masked as [NTN_033], leaving
# ".00" behind, so the reconciler had to back the amount out of balances.
NTN_BARE_RE = re.compile(
    r"\bS?\d{7}-\d\b"                           # 1234567-8 / S0860170-4
    r"|\bS?\d{7}\b(?![.,]\d)"                    # 3536119 (bare, lowest priority; not an amount)
)
NTN_RE = re.compile(NTN_STRUCTURED_RE.pattern + "|" + NTN_BARE_RE.pattern)

# Cheque / instrument numbers after their label stay visible (see filter.py): "Cheque No. 67582901",
# "Instr No: 1234567", "Chq # 556677", "Instrument Number 99887766". Only the number after the label, digits only.
INSTRUMENT_REF_RE = re.compile(
    r"\b(?:Instr(?:ument)?|Cheque|Cheq|Chq)\.?\s*(?:No|Number|Num|#)\.?\s*[:#]?\s*(\d{4,12})\b",
    re.IGNORECASE,
)

# CNIC: 13 digits, with or without the standard 5-7-1 dash grouping.
# Dashed form not seen in the current sample set but kept for production
# (participant-facing uploads may include it): 42101-1234567-1
CNIC_RE = re.compile(r"\b\d{5}-\d{7}-\d\b|\b\d{13}\b")

# Bank account numbers. Observed forms:
#   Account :        3007880374
#   Account # :      10014040000143
#   Account No :     0501-195629-0450-00
#   Account No:      1081032827497015
#   90006930000036   (bare, following "Account #:")
#   Account Statement             2013635849   (U Microfinance's own
#     header line prints the account number right after the document
#     title, no "No"/"#" in between)
#   To A/c PKR1536000010024                    (BOK transfer narration —
#     "A/c" label, PKR currency code glued directly onto the digits)
#   Acc.No : ...                               (seen abbreviated this way
#     in a couple of UC2 transfer-in/out narrations)
#
# Real bank statements (e.g. the ZTBL/BOP corpus) also repeat the account
# number many times on later lines with NO "Account" label nearby at all
# (e.g. inside a transaction table, or embedded as the trailing 16 digits
# of an IBAN that itself only appears once). The final alternative is a
# label-free fallback: a standalone 14-18 digit run (the observed CDC/bank
# account number length range) that is NOT part of a longer digit run —
# the lookaround asserts nothing digit/punctuation-joined sits immediately
# before or after, so it can't clip a longer number or a smaller one
# already caught by CNIC_RE (13 digits) or PHONE_RE.
ACCOUNT_NO_RE = re.compile(
    r"\b(?:Account(?:\s+Statement)?|A/c|Acc\.?\s*No\.?)"
    r"\s*(?:No\.?|#)?\s*[:.\-]?\s*(?:PKR\s*)?((?:\d{2,8}-){1,3}\d{2,8}|\d{6,20})"
    # Not a bare year-month (YYYY-MM, e.g. a billing period "2025-08"):
    # found 2026-12-17 in the spAIne pilot, where the label-free fallback
    # below masked every UC1 billing period as [ACCOUNT_NO_x], so periods
    # could no longer be reconciled. A month is not personal data, and no
    # account number in the corpus has this 4-2 shape.
    r"|(?<![\w.,-])(?!(?:19|20)\d{2}-(?:0[1-9]|1[0-2])(?![\w.,-]))"
    r"((?:\d{2,8}-){1,3}\d{2,8}|\d{14,18})(?![\w.,-])",
    re.IGNORECASE,
)

# Dashed/slashed numeric dates, e.g. 01-08-2025, 31-08-2025, 04-08-2025,
# 10/08/2025. Must be claimed as DATE *before* ACCOUNT_NO_RE's bare-digit
# fallback gets a chance at them: a DD-MM-YYYY date has the exact same
# "digit groups joined by dashes" shape as an account number, so without
# this pattern running first, dates get mislabeled as ACCOUNT_NO (not a
# leak — still masked — but wrong, confusing category). It also closes a
# real partial-leak gap: a date immediately followed by punctuation (e.g.
# "31-08-2025.") falls through ACCOUNT_NO_RE's own lookahead guard and
# used to fall to the free-text model instead, which can split the date
# across BPE token boundaries and leave a trailing fragment (e.g. the
# bare year "2025") unmasked. Claiming the whole date deterministically
# here removes that dependency on the model's span boundaries entirely.
# No extra lookaround needed to guard against a longer composite ID (e.g.
# the SNTN format 17-00-9805-173-46) containing a same-shaped date-like
# run: NTN_RE/CNIC_RE/IBAN_RE run before this in STRUCTURED_PATTERNS and
# claim their own spans first, and filter.py's overlap-skip logic (not
# this regex) is what keeps DATE_RE from double-claiming inside them. An
# earlier version added lookarounds here to be extra careful, but they
# backfired on a real document where a date followed an unrelated
# "/1.0/" version stamp (DP-LST-0001/1.0/15-02-2017) — the lookbehind
# mistook that for "part of a longer chain" and blocked a genuine date.
DATE_RE = re.compile(r"\b\d{1,2}[-/]\d{1,2}[-/]\d{4}\b")

# The same dates with a two-digit year, e.g. 06-06-26 or 08/07/26 (Bank of
# Khyber statements write their transaction and value dates this way). Without
# this they fell through to ACCOUNT_NO_RE and were masked as [ACCOUNT_NO_n], so
# nothing downstream could tell they were dates. Day and month are range-checked
# (01-31, 01-12) so short digit groups that are not dates are left to the
# patterns after this one.
SHORT_YEAR_DATE_RE = re.compile(
    r"(?<![\d/-])(?:0?[1-9]|[12]\d|3[01])([-/])(?:0?[1-9]|1[0-2])\1\d{2}(?![\d/-])"
)

# Word-format dates, e.g. "September 1, 2025" (bill issue dates, UC1) and
# "01 OCT 2026" / "5 October 2026" (statement period dates, UC2 — seen in
# both all-caps abbreviated and mixed-case full-name forms). Enumerable
# (a fixed list of month names/abbreviations), so this is Layer 2's job
# too, same as the dashed-date fix above — not something worth
# fine-tuning Layer 1 (the model) for. Shares the "DATE" category with
# DATE_RE so both numeric and word-format dates draw from the same
# pseudonym counter.
_MONTH = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
MONTH_DATE_RE = re.compile(
    rf"\b{_MONTH}\s+\d{{1,2}},?\s+\d{{4}}\b"       # September 1, 2025
    rf"|\b\d{{1,2}}\s+{_MONTH},?\s+\d{{4}}\b"      # 01 OCT 2026 / 5 October 2026
    rf"|\b\d{{1,2}}/{_MONTH}/\d{{2,4}}\b"          # 30/JUN/26 (ABHI
    # Microfinance's transaction-date column — found by the 2026-12-11
    # UC1/UC2 recall measurement: every transaction row leaked its date).
    rf"|\b\d{{1,2}}\s+{_MONTH}\s+\d{{2}}\b"          # 02 JUL 26 (U Micro
    # Finance's book/value-date columns, 2-digit year — same measurement;
    # the space-separated alternative above only accepted a 4-digit year).
    rf"|\b\d{{1,2}}-{_MONTH}-\s*\d{{2,4}}\b",      # 23-SEP-26 (ZTBL's own
    # hyphenated, abbreviated-month, 2-digit-year statement format —
    # found via the live UC2 statement sweep leaking plaintext in
    # "Opening/Closing Balance as on : 23-SEP-26" since neither the
    # purely-numeric DATE_RE (no month names) nor the space-separated
    # word-format alternatives above (no hyphens) covered it.
    # \s* before the year: a broker bill's PDF text wraps "01-OCT-" and
    # "2025" onto separate lines (2026-12-11 measurement); the year leaked.
    re.IGNORECASE,
)

# Compact YYYYMMDD dates inside a slash-joined reference, e.g. the
# broker-bill "Ref: 20250801/20250831-CM0471" (period start/end dates).
# Found by the 2026-12-11 UC1/UC2 recall measurement: these leaked in
# every VisionMax-template bill. Deliberately anchored to an adjacent "/"
# rather than matching any bare 8-digit run: UC2 cheque and reference
# numbers are also bare 8-digit runs (see PHONE_LABELED_RE's comment)
# and must stay intact for reconciliation. The month/day groups only
# accept valid values, so a random 8-digit number next to a "/" is
# still unlikely to be claimed.
_YMD = r"(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"
COMPACT_REF_DATE_RE = re.compile(rf"(?<![\d/]){_YMD}(?=/)|(?<=/){_YMD}(?!\d)")

# Local mobile / landline numbers, e.g. 0300-1234567, 03001234567, 021-32413822
PHONE_RE = re.compile(r"\b0\d{2,4}-?\d{6,9}\b")

# Office phone/fax numbers introduced by a "Phone"/"Fax"/"Tel" label.
# Found via real-corpus smoke testing: PHONE_RE above only matches numbers
# with a leading 0 (e.g. "021-32413822"), but the broker letterheads in the
# real bills use several other shapes for the *same* kind of number, all
# missed by PHONE_RE:
#   Phone #    :  32429664-7        (no leading 0, dash-separated extension)
#   Phone #    :  32270808-13
#   TEL: +92 21 38694242            (international prefix)
#   TEL: (9221) 246 3002-4          (parenthesised city code)
#   TEL: (9221) 111 82 87 87
#   TEL: (9221) 34302182-84
# These shapes alone (bare digit runs) would be far too risky to match
# without a label — a corpus-wide check found bare 7-8 digit runs are also
# used for cheque numbers, reference numbers and customer IDs in the UC2
# bank statements, and masking those would be a real functional regression
# (UC2's reconciliation flow needs cheque numbers intact). The label is
# what makes this safe and specific, same principle as ACCOUNT_NO_RE's own
# labeled alternative. Capturing group 1 holds just the number, so only
# that gets pseudonymised and the "Phone #:" label itself stays visible —
# see filter.py's generic "match.lastindex" span selection.
#
# Known residual gap (documented, not fixed here): some letterheads also
# carry a second, *unlabeled* number — almost always the Fax — that the
# PDF's column-based text extraction separates from its "Fax" label
# entirely, so there is no reliable label to anchor on. A bare-digit
# fallback broad enough to catch it would reintroduce the cheque/reference
# -number false-positive risk above, so this is left as a known limitation
# rather than guessed at.
PHONE_LABELED_RE = re.compile(
    r"\b(?:Phone|Fax|Tel(?:ephone)?)\s*(?:#|No\.?)?\s*[:.]?\s*"
    r"((?:\+|\()?\d[\d()\s-]{3,25}\d)",
    re.IGNORECASE,
)

# Email addresses and websites — including a company's OWN letterhead
# contact info (e.g. "info@abaalihabib.com", "www.abaalihabib.com").
# Layer 1 (the general PII model) deliberately leaves organizational
# contact details alone — it's scoped to personal PII, not corporate
# boilerplate — but CDC's policy for this workshop is to mask company
# contact info too, so that's a Layer 2 job: unlike the model, this
# regex makes no personal-vs-corporate distinction, by design.
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
URL_RE = re.compile(
    r"\b(?:https?://[^\s,]+|www\.[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+(?:/[^\s,]*)?)",
    re.IGNORECASE,
)

# CDC trustee / fund titles — pseudonymised as commercially sensitive data,
# not because they are personal PII. Extend this list as new funds appear.
# Full names below are taken verbatim from CDC's own amc_info.json
# (fund_codes), the authoritative source for fund naming in this corpus —
# not guessed from the truncated/glued forms the bank statements print.
#
# Entries are kept prefix-independent of the "CDC TRUSTEE" / "CDC-TRUSTEE" /
# "CDCTrustee" / "CDCTRUSTEE" boilerplate on purpose — that prefix is not
# identifying (every one of these accounts has CDC as trustee) and its
# spelling/punctuation varies per bank's statement template (confirmed via
# the live UC2 statement sweep: "CDC TRUSTEE ASKARI HIGH YIELD SCHEME" as a
# literal string silently failed to match ZTBL's own "CDC-TRUSTEE ASKARI
# HIGH YIELD SCHEME" — hyphen vs. space — leaking the fund name in full).
# Several bank statement templates also hard-truncate the customer-title
# field at a fixed column width (confirmed in the PDFs themselves, not an
# extraction artifact — e.g. "...NIT KP ISLAMIC PE", "...NIT ASSET ALLOCA" —
# amc_info.json has no untruncated spelled-out form for these two, only the
# short fund_codes "NITKPIPF"/"NITAAF", so the literal truncated fragment
# is the only reachable match for them). longest-first matching in
# build_name_pattern() prefers the full form whenever it's present.
KNOWN_FUND_NAMES = [
    "Dedicated Stock Fund", "DSF",
    "Cash Fund",
    "Askari High Yield Scheme", "Askari High Yield",  # 2nd: U-Micro's "...Sch" truncation
    "Askari Sovereign Yield Enhancer", "Askari Sovereign Yield",  # 2nd: "...Yield" truncation
    "Askari Sovereign Cash Fund",
    "Pak Qatar Cash Plan",
    "Pak Qatar GOKP Islamic",
    "NIT Income Fund",
    "NIT Islamic Money Market Fund",  # full form seen in NBP's statement;
                                       # amc_info.json only has the short
                                       # code "NITIMMF" for this one
    "NIT Social Impact",  # seen in ABHI Microfinance's "Abhi Micro nit
                           # social" statement ("CDC TRUSTEE NIT SOCIAL
                           # IMPACT"); not in amc_info.json at all — a
                           # UC2-only fund not covered by the UC1 AMC list
    "AWT Islamic Income Fund",  # full form seen in BOP's "AWTIIF"
                                 # statement ("CDC TRUSTEE AWT ISLAMIC
                                 # INCOME FUND"); amc_info.json only has
                                 # the short code "AWTIIF" for this one
    "MCB Alhamra KPK Govt Employee",
    # The three "Pension Fund ... Sub Fund" entries below are BOK's own
    # pension sub-fund titles (not in amc_info.json, UC2-only) — each
    # bank-statement template glues different words together with no
    # space, confirmed in the raw PDFs (not an extraction artifact), so
    # each glued form needs its own literal entry rather than one that
    # would only match the unglued version.
    "Pension Fund Debt Sub Fund",
    "Pension Fund Equity IndexSub Fund",  # "Index"+"Sub" glued
    "Pension Fund Equity Subfund",        # "Sub"+"Fund" glued
    "NIT ASSET ALLOCA",   # truncated; no full spelled form in amc_info.json
    "NIT KP ISLAMIC PE",  # truncated; no full spelled form in amc_info.json
    # BOK's statement template runs "TRUSTEE" straight into the fund name
    # with no space ("CDC TRUSTEEMCB ALHAMRA...", confirmed in the PDF
    # itself, not an extraction artifact) — build_name_pattern()'s \b
    # boundary can't start a match mid-word, so the literal has to include
    # the glued "TRUSTEEMCB" run to be reachable at all.
    "TRUSTEEMCB ALHAMRA KPK GOVT EMPLOYEE",
    "NITKPIPF",
    "NITIF", "NITSIF", "NITAAF", "NITIMMF",
    "AWTIIF",
    # UC3 — Lucky Islamic fund family (brokerage bill reconciliation,
    # Oct 2026 real sample set). Short fund codes included too since
    # they're used as-is in internal reconciliation metadata.
    "Lucky Islamic Dividend Yield Fund", "LIDYF",
    "Lucky Islamic Energy Fund", "LIEF",
    "Lucky Islamic Pension Fund - Equity Sub Fund", "LIPF-ESF",
    "Lucky Islamic Stock Fund", "LISF",
]

# Broker / AMC names seen across the 30 sample bills and 20 bank
# statements. The AMC names (amc_info.json's amc_name field) are listed
# here rather than in KNOWN_FUND_NAMES because this list's own header
# comment already scopes it to "Broker / AMC names".
KNOWN_BROKER_NAMES = [
    "ABA Ali Habib Securities",
    "Al Habib Capital Markets",
    "Alpha Capital",
    "Growth Securities",
    "Habib Metropolitan Financial Services",
    "Optimus Capital Management",
    "Taurus Securities",
    "Topline Securities",
    "Akik Capital",
    "Ismail Iqbal Securities",
    "Next Capital",
    "BMA Capital Management",
    "Shajar Capital Pakistan",
    "National Investment Trust Limited",
    "Askari Investment Management Limited",
    "Pak Qatar Asset Management Company",
    "MCB Investment Management Limited",
    "Bank of Punjab Asset Management",
    # UC3 — brokers seen across the real Oct 2026 brokerage-bill corpus
    # (4 funds x ~13-23 brokers each, 53 bill/BOAS rows total) that
    # aren't already covered by the UC1 list above.
    "Chase Securities Pakistan",
    "JS Global Capital",
    "Ktrade Securities",
    "AKD Securities",
    "Arif Habib Limited",
    "Foundation Securities",
    "Intermarket Securities",
    "EFG Hermes",  # Intermarket's former name, still printed on some bills
    "Sherman Securities",
    "Spectrum Securities",
    "Darson Securities",
    "Insight Securities",
    "Rafi Securities",
    "Sakarwala Capital Securities",
]

# Ordered list of (category, pattern) for the deterministic scan.
# Order matters: IBAN before NTN/CNIC/ACCOUNT_NO (longer, more specific,
# must not be swallowed by a shorter bare-digit rule). EMAIL/URL go
# before PHONE/ACCOUNT_NO's bare-digit fallbacks aren't at risk of
# collision (letters/@ vs. pure digit runs), but checking them early
# costs nothing and keeps the "most specific first" convention.
#
# EMAIL/URL/PHONE share their category name with Layer 1 (the model) on
# purpose — see model_backend.py's _LABEL_TO_CATEGORY — so a value
# either layer catches is numbered from the same ContextMap counter.
# PHONE_LABELED_RE runs *before* ACCOUNT_NO_RE: a labeled phone number
# like "Phone #    :  32270808-13" or "TEL: (9221) 34302182-84" has the
# exact same "digit groups joined by dashes" shape as ACCOUNT_NO_RE's
# label-free bare-digit fallback, so without this ordering those numbers
# would get claimed (and mislabeled) as ACCOUNT_NO first — the same
# mislabeling failure mode DATE_RE was added to prevent above.
STRUCTURED_PATTERNS = [
    ("IBAN", IBAN_RE),
    # CNIC before NTN: CNIC's dashed 5-7-1 form (e.g. 42101-1234567-1) is
    # more specific than NTN's bare 7-1 form (e.g. 1234567-8), and NTN's
    # pattern matches as a substring of a dashed CNIC (the CNIC's last
    # 7-1 digit group alone looks like a valid NTN). Scanning NTN first
    # let it claim that inner span, leaving the CNIC's leading 5 digits
    # behind as unredacted plaintext — a real leak, not just a
    # mislabel. CNIC first claims the whole number so NTN never sees it.
    ("CNIC", CNIC_RE),
    # NTN's composite SNTN form (17-00-9805-173-46) runs here, before
    # DATE: DATE_RE's DD-MM-YYYY shape can false-positive-match the
    # composite's own leading "17-00-9805" as a date, so the longer,
    # more specific composite form must claim its full span first.
    ("NTN", NTN_STRUCTURED_RE),
    ("DATE", DATE_RE),
    ("DATE", SHORT_YEAR_DATE_RE),
    ("DATE", MONTH_DATE_RE),
    ("DATE", COMPACT_REF_DATE_RE),
    ("PHONE", PHONE_LABELED_RE),
    ("ACCOUNT_NO", ACCOUNT_NO_RE),
    # NTN's bare fallback (\d{7}-\d / bare \d{7}) runs last among the
    # digit-shaped structured patterns — it's the most promiscuous
    # pattern here and matches as a substring inside a longer labeled
    # account number (e.g. "Account No: 0112-3456789-01", where the
    # 7-1 form matches "3456789-0" inside it) just as readily as inside
    # a real standalone NTN. Scanning it before ACCOUNT_NO_RE let it
    # claim that inner fragment first, leaving the account number's
    # leading/trailing digits as unredacted plaintext around the hole.
    # Running it last means every more specific/labeled category claims
    # its own span first, and this only catches what nothing else has.
    ("NTN", NTN_BARE_RE),
    ("EMAIL", EMAIL_RE),
    ("URL", URL_RE),
    ("PHONE", PHONE_RE),
]


def build_name_pattern(names: list[str]) -> re.Pattern:
    """Compile a case-insensitive alternation pattern for a list of known
    names, longest-first so multi-word names aren't partially matched."""
    escaped = sorted((re.escape(n) for n in names), key=len, reverse=True)
    return re.compile(r"\b(?:" + "|".join(escaped) + r")\b", re.IGNORECASE)


FUND_NAME_RE = build_name_pattern(KNOWN_FUND_NAMES)
BROKER_NAME_RE = build_name_pattern(KNOWN_BROKER_NAMES)

NAME_PATTERNS = [
    ("FUND", FUND_NAME_RE),
    ("BROKER", BROKER_NAME_RE),
]

# Canonicalisation lookup, lowercased-match -> canonical spelling, for each
# NAME_PATTERNS category. BROKER_NAME_RE/FUND_NAME_RE match case-
# insensitively (by design — the same broker appears in ALL CAPS in a
# bill's signature line and in Title Case in the index metadata), but
# ContextMap.pseudonymise() keys on the exact matched string. Without
# canonicalising to one spelling before that lookup, the same real-world
# broker/fund gets two different pseudonym tokens depending on which
# casing variant happened to match first (confirmed via live testing:
# "ABA Ali Habib Securities" from bills_index.json's metadata field vs.
# "ABA ALI HABIB SECURITIES" from the PDF's own "in favour of..." line
# produced [BROKER_001] and [BROKER_014] for the identical broker) — which
# silently breaks any downstream logic trying to match a bill's broker
# token against the liability export's broker token for the same entity.
NAME_CANON = {
    "FUND": {n.lower(): n for n in KNOWN_FUND_NAMES},
    "BROKER": {n.lower(): n for n in KNOWN_BROKER_NAMES},
}

# ---------------------------------------------------------------------------
# Context-anchored person-name fallback (Layer 2b) — added 2026-11-25 after
# the live UC2 CDC workshop surfaced a genuine Layer 1 blind spot.
#
# What happened: short, extremely common Pakistani names (e.g. "Ahmed
# Muhammad") sitting immediately after specific institutional/financial
# phrases got ZERO entity spans from the Layer 1 model — not a
# low-confidence miss, a complete miss (confirmed independently: the exact
# same name scores 0.98-1.0 in isolation or in ordinary prose, but the
# model emits no span at all for "PAY TO THE ORDER OF <name>" or "CDC
# TRUSTEE <name> FUND ACCOUNT"). Root cause (best understanding, not
# certain): the model has learned a strong prior that the slot after this
# kind of boilerplate is normally an organisation, not a person — true
# often enough in its training distribution that a short, two-token name
# doesn't carry enough independent "this is a person" signal to override
# it. Longer, more distinctive names (e.g. "Ahmed Khan Muhammad Awais")
# were NOT missed, consistent with that theory.
#
# This means lowering min_score (see model_backend.py's own comment on
# that) cannot fix this class of miss — there is no confidence score to
# threshold on a span the model never emits. It's exactly the kind of
# enumerable, structural pattern Layer 2 should own deterministically
# instead of leaving to the model's judgment, same principle as every
# other pattern in this file.
#
# Anchor phrases below were harvested from every UC1 broker bill and UC2
# bank statement in the sample corpus, keeping spelling/abbreviation
# variants because the same construct is spelled differently per
# bank/broker template ("favour" vs "favor" vs "Fvg.", "CDC TRUSTEE" vs
# "CDC-TRUSTEE" vs "CDCTRUSTEE" vs "CDC-TRUSTE" — the last two have no
# space at all before the fund name, same lesson as KNOWN_FUND_NAMES'
# own prefix-independence comment above). "pay to the order of" is kept
# even though it wasn't observed in this specific 16-statement sample —
# it's standard cheque-instrument language likely to appear in other
# banks' templates CDC hasn't sent us yet.
#
# Extended 2026-11-25 after a post-deploy smoke test (run across the
# anchor catalog plus plausible phrasing NOT in it) confirmed the
# predicted generalization gap: any institutional phrase outside this
# list still falls straight back to Layer 1's blind spot. Five more
# anchors added from that test — "drawn on account of", "attn"/"attn:",
# "account holder" (unlabelled variant of "account title"), "remitted
# by", "signed by" — the last two had been getting through only
# incidentally, via the Layer 1 model picking them up on short isolated
# inputs; that's not reliable in a longer real document, so they're
# promoted to deterministic anchors here too. This remains a blunt,
# enumerable net, not a generalizing fix — any phrasing still outside
# this list (or a name appearing *before* its label instead of after)
# is exactly the class of failure the Layer 1 fine-tuning brief asks
# for; see that brief for the scoped fine-tuning ask.
#
# Design: anchor on the label, then take the capitalised word-run right
# after it as a NAME CANDIDATE, trimmed to the longest leading run of
# words that contains no organisation/place keyword (so "AHMED MUHAMMAD
# FUND ACCOUNT" trims to "AHMED MUHAMMAD" once "FUND" is hit, rather than
# being rejected outright or over-capturing the trailing boilerplate).
#
# Known limitation (documented, not a leak risk): if an organisation or
# place name is NOT already in KNOWN_FUND_NAMES/KNOWN_BROKER_NAMES and
# isn't caught by the keyword filter either (e.g. a short, unfamiliar
# company name like "Itminds" with no corporate-suffix word attached),
# this can mislabel it PERSON instead of ORG/BROKER. That's a
# miscategorisation, not an under-redaction — the text still gets
# pseudonymised either way — so it's the safe failure direction for a
# privacy filter (over-redaction is an inconvenience; under-redaction is
# a leak). Extend KNOWN_FUND_NAMES/KNOWN_BROKER_NAMES or
# _ORG_OR_PLACE_KEYWORDS as new entities are observed to sharpen this
# over time; this fallback is deliberately a blunt net, not a precise
# classifier.
CONTEXT_ANCHOR_RE = re.compile(
    r"\b(?:"
    r"pay\s+to\s+the\s+order\s+of"
    r"|in\s+favou?r\s+of"
    r"|fvg\.?"
    r"|c/o"
    r"|CDC[\s-]*TRUSTE(?:E)?"
    r"|account\s+title\s*:?"
    r"|account\s+description\s*:?"
    r"|account\s+holder\s*:?"
    # "beneficiary customer" (SWIFT field 59a) must be tried BEFORE the
    # bare "beneficiary(?:\s+name)?" alternative below it: without this,
    # "BENEFICIARY CUSTOMER: NAME" would match only "beneficiary " (the
    # optional "(?:\s+name)?" group fails against "customer" and
    # backtracks to zero-width), leaving "CUSTOMER:" unconsumed — and
    # since "CUSTOMER" is itself a capitalised word, the name-candidate
    # matcher would wrongly swallow it as the start of the "name"
    # (fixed defensively too, by adding CUSTOMER/ORDERING/etc. to
    # _ORG_OR_PLACE_KEYWORDS below, but matching the full label here is
    # the correct fix, not just a safety net).
    r"|beneficiary\s+customer\s*:?"
    r"|beneficiary(?:\s+name)?\s*:?"
    r"|customer\s+name\s*:?"
    r"|drawn\s+on\s+account\s+of"
    r"|attn\.?\s*:?"
    r"|remitted\s+by"
    r"|signed\s+by"
    # Added from external research (not in CDC's own sample documents) —
    # SWIFT MT103/ISO 20022 wire-transfer fields (field 50a Ordering
    # Customer, "Originator", "Ultimate Beneficiary" — standard across
    # global financial markets, not Pakistan-specific) and CDC/PSX's own
    # account-opening/KYC form fields (Name of Nominee, Applicant Name,
    # Investor/Sub-Account Holder, Joint Applicant/Holder, Next of Kin —
    # from CDC's and partner brokers' published account-opening forms,
    # a different CDC document type than the bank statements/broker
    # bills this filter was originally built against). Deliberately NOT
    # adding bare "Pay"/"Pay to" or "Account Payee" here: those are too
    # generic on their own (e.g. "Pay Date:" would get its capitalised
    # "Date" wrongly captured) and the false-positive risk outweighs the
    # narrow cases they'd additionally catch beyond "pay to the order of".
    r"|ordering\s+customer\s*:?"
    r"|originator\s*:?"
    r"|ultimate\s+beneficiary\s*:?"
    r"|name\s+of\s+nominee\s*:?"
    r"|applicant\s+name\s*:?"
    r"|investor\s+account\s+holder\s*:?"
    r"|sub-?\s*account\s+holder\s*:?"
    r"|joint\s+applicant\s*:?"
    r"|joint\s+holder\s*:?"
    r"|next\s+of\s+kin\s*:?"
    r")\s*[:\-]?\s*",
    re.IGNORECASE,
)

# A name candidate: 1-5 consecutive capitalised words (Title Case or ALL
# CAPS, with an optional trailing period for initials), stopping at
# digits, most punctuation, or a newline.
_NAME_CANDIDATE_RE = re.compile(r"[A-Z][A-Za-z.]*(?:\s+[A-Z][A-Za-z.]*){0,4}")

# Tokens that mean "this is an organisation/place/title, not a person" —
# if the NEXT word in a candidate matches one of these (case-insensitive,
# whole word), the candidate is truncated right before it rather than
# rejected outright, so a genuine leading person-name prefix survives
# even when it's followed by trailing institutional boilerplate.
_ORG_OR_PLACE_KEYWORDS = {
    "LTD", "LIMITED", "PVT", "PRIVATE", "PLC", "COMPANY", "CORP", "CORPORATION",
    "FUND", "TRUSTEE", "TRUST", "BANK", "SECURITIES", "EXCHANGE", "COMMISSION",
    "CAPITAL", "INVESTMENT", "INVESTMENTS", "ASSET", "ASSETS", "MANAGEMENT",
    "MICROFINANCE", "ISLAMIC", "MUTUAL", "INCOME", "GROWTH", "EQUITY", "STOCK",
    "MONEY", "CASH", "NIT", "GOVERNMENT", "GOVT", "DEPARTMENT", "MINISTRY",
    "AUTHORITY", "BOARD", "INSTITUTE", "ASSOCIATION", "SOCIETY", "SCHEME",
    "SUB", "SUBFUND", "ALLOCATION", "YIELD", "ENHANCER", "PENSION",
    "HOUSE", "SHAHRA", "KARACHI", "LAHORE", "ISLAMABAD", "PAKISTAN",
    "BLOCK", "ROAD", "STREET", "PLAZA", "FLOOR", "SCHEDULE", "SECTOR",
    "HEAD", "OPERATIONS", "SETTLEMENT", "DEAR", "SIR", "MADAM", "REGARDS",
    # Defensive additions for the broader SWIFT/KYC-form anchors added
    # 2026-11-25: these are the label words of the NEXT field over, not
    # part of a person's name, so if one ever appears leading or inside
    # a captured candidate (e.g. an anchor's optional colon failing to
    # consume before the next label starts), trim there rather than
    # mistag it as part of the name.
    "CUSTOMER", "ORDERING", "ORIGINATOR", "NOMINEE", "APPLICANT",
    "HOLDER", "KIN", "JOINT", "BENEFICIARY",
}


def find_contextual_person_spans(text: str) -> list[tuple[int, int, str]]:
    """Find person-name candidates sitting immediately after a known
    institutional anchor phrase (see CONTEXT_ANCHOR_RE's docstring for
    the full root-cause writeup), trimmed to exclude trailing
    organisation/place words. Returns (start, end, candidate_text)
    tuples — filter.py wraps these as Spans with category "PERSON".
    This is a deliberately blunt net, not a precise classifier; see the
    "Known limitation" note above."""
    results: list[tuple[int, int, str]] = []
    for anchor in CONTEXT_ANCHOR_RE.finditer(text):
        tail = text[anchor.end():anchor.end() + 80]  # room for a 5-word name
        newline = tail.find("\n")
        if newline != -1:
            tail = tail[:newline]
        m = _NAME_CANDIDATE_RE.match(tail)
        if not m:
            continue
        words = m.group(0).split()
        kept: list[str] = []
        for w in words:
            if w.strip(".").upper() in _ORG_OR_PLACE_KEYWORDS:
                break
            kept.append(w)
        if not kept:
            continue
        candidate = " ".join(kept)
        if len(candidate) < 3:
            continue
        start = anchor.end() + m.start()
        end = start + len(candidate)
        results.append((start, end, candidate))
    return results
