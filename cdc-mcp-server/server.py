"""
cdc-mcp-server — FastMCP server for the CDC agentic workshop.

Runs entirely on the local machine. All file I/O (PDFs, mock data, FMS
output) happens here; Claude only ever sees text that has already passed
through cdc-privacy-filter. Real values are restored by this server,
never by Claude, right before the final FMS upload file is written.

Workshop -> production path: swap the bodies of the four functions
marked "# SWAP FOR PRODUCTION" for calls into CDC's real back-office
exports, FMS API, and document store. Every tool name and signature
stays the same, so the Skills participants write live keep working
unchanged.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import sys
import threading
from datetime import datetime
from pathlib import Path

from fastmcp import FastMCP

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "cdc-privacy-filter"))
from cdc_privacy_filter import (  # noqa: E402
    ContextMap,
    NoOpModelBackend,
    PrivacyFilter,
    default_model_backend,
)

from pdf_extract import extract_text as _extract_pdf_text  # noqa: E402
from xlsx_extract import extract_text as _extract_xlsx_text  # noqa: E402
from prompt_injection_guard import flagged_injection_lines, wrap_untrusted  # noqa: E402


def extract_text(doc_path: Path) -> str:
    """Dispatch to the right extractor by file extension. Both return
    plain text; everything downstream (Layer 1 + Layer 2 redaction) is
    identical regardless of source format."""
    if doc_path.suffix.lower() == ".xlsx":
        return _extract_xlsx_text(doc_path)
    return _extract_pdf_text(doc_path)


BASE = Path(__file__).resolve().parent
UC1_BILLS = BASE / "mock_data" / "uc1" / "bills"
UC1_OUT = BASE / "mock_data" / "uc1" / "output"
UC2_STATEMENTS = BASE / "mock_data" / "uc2" / "statements"
UC2_OUT = BASE / "mock_data" / "uc2" / "output"
UC3_BILLS = BASE / "mock_data" / "uc3" / "bills"
UC3_OUT = BASE / "mock_data" / "uc3" / "output"

UC1_OUT.mkdir(parents=True, exist_ok=True)
UC2_OUT.mkdir(parents=True, exist_ok=True)
UC3_OUT.mkdir(parents=True, exist_ok=True)

# One ContextMap for the life of this server process: the same real value
# (an NTN, an IBAN, a broker name) always gets the same pseudonym across
# every document and tool call in a session, and this is the only place
# the real<->pseudonym mapping lives.
_context_map = ContextMap()

# Two-layer privacy filter:
#   Layer 1 (model_backend) — OpenAI Privacy Filter, a general local PII
#   model: catches free-text names/addresses/emails/phones/urls/dates that
#   a fixed regex can't fully enumerate. Loaded once at process startup
#   (first import of this module), not per-request.
#   Layer 2 (patterns.py, inside PrivacyFilter) — deterministic regex for
#   Pakistan-specific structured identifiers (IBAN, NTN, CNIC, account
#   numbers, known fund/broker names) the general model was never trained
#   to recognise as such.
# Sarhad on Render (workshop stand-in for an on-prem/hosted deployment):
# if set, both privacy-filter layers run on Render instead of in this
# process — _redact() calls Sarhad's `detect_pii` MCP tool (via
# remote_detector.py) for span detection and applies the pseudonym
# substitution locally via _privacy_filter.apply_spans(), so
# the ContextMap (the only place real PII<->pseudonym mappings live)
# never leaves this machine. Unset (the default) keeps everything local,
# exactly as before this was added.
_RENDER_URL = os.environ.get("RENDER_PRIVACY_FILTER_URL")
_RENDER_API_KEY = os.environ.get("PRIVACY_FILTER_API_KEY")
if _RENDER_URL:
    from remote_detector import RemoteDetectionError, detect_remote  # noqa: E402

# Set CDC_DISABLE_PII_MODEL=1 to skip loading Layer 1 locally (e.g. for a
# quick regex-only smoke test, or a machine without torch/transformers)
# — Layer 2 keeps working on its own either way. When RENDER_PRIVACY_FILTER_URL
# is set, Layer 1 runs on Render instead, so there is no reason for this
# process to also load the ~2.8GB model locally — that would double the
# memory/download cost for no benefit, since _redact() below never calls
# the local model backend in that case.
_layer1_explicitly_disabled = os.environ.get("CDC_DISABLE_PII_MODEL") == "1"
if _RENDER_URL:
    _model_backend = NoOpModelBackend()
    print(f"[cdc-mcp-server] Privacy filter hosted on Render: {_RENDER_URL} — local model not loaded.", file=sys.stderr)
elif _layer1_explicitly_disabled:
    _model_backend = NoOpModelBackend()
    print("[cdc-mcp-server] CDC_DISABLE_PII_MODEL=1 — Layer 1 (model) skipped, regex-only.", file=sys.stderr)
else:
    _model_backend = default_model_backend()

# Fail-closed guard against a *silent* Layer 1 downgrade: default_model_
# backend() swallows a model-load failure and returns NoOpModelBackend so
# the server still starts — appropriate for a dev machine, not for a
# process whose whole purpose is running Layer 1. If nobody asked for
# regex-only (CDC_DISABLE_PII_MODEL=1) and Layer 1 isn't hosted on Render
# either, ending up with NoOpModelBackend means the model failed to load
# and nothing downstream would otherwise know — redaction would quietly
# run on Layer 2 (regex) alone from then on. _redact() below refuses to
# serve documents in that state instead of proceeding as if nothing
# changed; see LowConfidenceDetectionError.
_layer1_degraded = (
    not _RENDER_URL
    and not _layer1_explicitly_disabled
    and isinstance(_model_backend, NoOpModelBackend)
)
if _layer1_degraded:
    print(
        "[cdc-mcp-server] WARNING: Layer 1 (local PII model) failed to load and "
        "was not explicitly disabled — document-processing tools will refuse "
        "requests (fail closed) until this is fixed or CDC_DISABLE_PII_MODEL=1 "
        "is set to intentionally run regex-only.",
        file=sys.stderr,
    )

_privacy_filter = PrivacyFilter(context_map=_context_map, model_backend=_model_backend)

# How many low-confidence ("uncertain" — see model_backend.py) PII spans
# a single document may contain before it's withheld for manual review
# instead of being auto-processed. Redaction still treats every uncertain
# span as PII (conservative, fail-closed at the span level); this is the
# second, document-level control: too many low-confidence calls in one
# document is itself a signal the document doesn't look like the rest of
# the corpus, and that's worth a human looking at it rather than silently
# shipping a best-effort result.
_UNCERTAIN_SPAN_LIMIT = int(os.environ.get("CDC_UNCERTAIN_SPAN_LIMIT", "5"))


class LowConfidenceDetectionError(Exception):
    """Raised by _redact() when PII detection for this text could not
    be trusted enough to proceed: either Layer 1 is degraded (see
    _layer1_degraded above) or this document tripped the uncertain-
    span limit. Callers catch this and return a quarantine message
    instead of the document text — fail closed, not open."""


mcp = FastMCP("cdc-workshop")

# In-process cache: statement_id/bill_id -> already-redacted text. Keyed on
# the source PDF's (mtime, size) so a changed mock file invalidates itself
# automatically. This is memory-only, scoped to this one server process —
# never persisted to disk, so it never goes stale or inconsistent across a
# restart (restart resets _context_map too, so pseudonym numbering and this
# cache always come from the exact same process).
#
# Why this exists: before this, read_bank_statement/read_broker_bill redid
# the full PDF-extraction + Layer-1-model pass from scratch on *every*
# call, even a second call for the same already-seen document. For a large
# statement (e.g. a 664KB PDF whose extracted text runs to dozens of
# Layer-1 chunks) that first pass can take longer than the device bridge's
# ~80s RPC window, so the caller's call times out — but the work keeps
# running server-side (Python doesn't know or care that the caller gave
# up listening). Without a cache, a retry paid that same full cost again
# and could time out again forever. With it, the first call's result
# lands in the cache the moment it finishes (even if that caller never
# saw it), and a retry a few seconds later returns instantly.
class _CoalescingCache:
    """A (mtime, size)-versioned cache that also coalesces concurrent
    callers for the same key, so a retry joins the one computation
    already running instead of starting a second, fully independent
    copy of it.

    Why this exists: the plain dict cache below only remembers a
    *finished* result. It does nothing for a caller that arrives while
    an earlier call for the same key is still computing — e.g. a
    document whose redaction genuinely takes longer than the device
    bridge's ~80s RPC window, so the caller's RPC times out and it
    retries. FastMCP does not cancel the still-running first attempt,
    and the plain cache gives a retry no way to notice that work is
    already in flight, so it just starts a second, fully redundant
    pass over the same document. Because the persistent Sarhad
    connection (remote_detector.py) serves one detect_pii call at a
    time off a single queue, those duplicate passes don't run in
    parallel — they queue up and run one after another, so the Nth
    retry has to wait for every earlier (wasted) attempt to finish
    before it even starts its own. This is what turned a single large
    statement (ZTBL, 664KB) into a string of ~90-100s duplicate
    passes instead of one.

    With this, a second caller for a key that's still being computed
    blocks on the *same* in-progress Future and gets the first
    caller's result directly — no duplicate work, no queue pile-up.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._done: dict[str, tuple[float, int, object]] = {}
        self._inflight: dict[str, concurrent.futures.Future] = {}

    def get_or_compute(self, key: str, version: tuple[float, int], compute_fn):
        with self._lock:
            cached = self._done.get(key)
            if cached is not None and (cached[0], cached[1]) == version:
                return cached[2]
            fut = self._inflight.get(key)
            if fut is not None:
                owner = False
            else:
                fut = concurrent.futures.Future()
                self._inflight[key] = fut
                owner = True

        if not owner:
            # Someone else is already computing this exact key — wait
            # on their result instead of recomputing it ourselves.
            return fut.result()

        try:
            result = compute_fn()
        except BaseException as exc:
            with self._lock:
                self._inflight.pop(key, None)
            fut.set_exception(exc)
            raise
        else:
            with self._lock:
                self._done[key] = (version[0], version[1], result)
                self._inflight.pop(key, None)
            fut.set_result(result)
            return result


_statement_text_cache = _CoalescingCache()
_bill_text_cache = _CoalescingCache()

# Same idea as the PDF cache above, for the small static JSON mock-data
# files (bills_index, liability_export, statements_index, accounts_detail,
# amc_info). Before this, list_broker_bills/list_bank_statements/
# get_liability_export/get_accounts_detail/get_amc_info re-redacted every
# field of their (unchanging) source file on *every single call* — with
# Sarhad configured (RENDER_PRIVACY_FILTER_URL set) that means a real
# network round-trip per redactable field, every time. A handful of
# fields is fine once, but FastMCP does not cancel an already-running
# sync tool call when its caller stops waiting (e.g. the device bridge's
# ~80s RPC window expires) — so a caller that times out and retries just
# stacks another full, fully redundant pass over the same unchanging data
# on top of whatever earlier attempt(s) are still running, and those
# pile up. This is what turned get_accounts_detail (20 small JSON rows)
# into a 20+ minute operation under repeated retries: not bulk PDF work,
# just the same tiny redaction job being redone again and again with no
# cache to short-circuit it. Using _CoalescingCache (see above) rather
# than a plain dict means this is also safe for a *slow* single
# document (e.g. read_bank_statement on a large PDF): a retry joins the
# one computation already running instead of adding another to the
# queue.
_json_record_cache = _CoalescingCache()


def _redact_json_records_cached(cache_key: str, path: Path, redact_fn):
    """Load path's JSON once, run redact_fn(rows) once, and cache the
    result under cache_key — keyed on path's (mtime, size) so editing
    the mock file invalidates its own entry automatically. Concurrent/
    retried calls for the same cache_key coalesce onto one computation
    (see _CoalescingCache)."""
    stat = path.stat()
    return _json_record_cache.get_or_compute(
        cache_key,
        (stat.st_mtime, stat.st_size),
        lambda: redact_fn(json.loads(path.read_text())),
    )


def _redact(text: str) -> str:
    if _RENDER_URL:
        try:
            spans = detect_remote(text, _RENDER_URL, _RENDER_API_KEY)
            return _privacy_filter.apply_spans(text, spans)
        except RemoteDetectionError as exc:
            # Fail closed, not open: if Render is unreachable we do NOT
            # silently fall back to local detection, because that would
            # mean a server advertised as "redaction via Render" quietly
            # redacted locally instead with no signal to the operator.
            # Surface the error so the caller sees the tool call fail
            # rather than getting text that was redacted a different way
            # than configured.
            print(f"[cdc-mcp-server] Render detection failed: {exc}", file=sys.stderr)
            raise

    # Same fail-closed principle, for the local Layer 1 model: if it was
    # supposed to be active and isn't, don't quietly redact on Layer 2
    # (regex) alone — refuse, rather than silently lowering the coverage
    # of every redaction this process performs from here on.
    if _layer1_degraded:
        raise LowConfidenceDetectionError(
            "Layer 1 (local PII model) is not loaded and was not explicitly "
            "disabled (CDC_DISABLE_PII_MODEL=1) — refusing to redact on Layer 2 "
            "(regex) alone without an explicit operator opt-in. Fix the Layer 1 "
            "model load, or set CDC_DISABLE_PII_MODEL=1 to run regex-only "
            "intentionally."
        )

    result = _privacy_filter.redact(text)

    uncertain = getattr(_model_backend, "last_uncertain_count", 0)
    if uncertain > _UNCERTAIN_SPAN_LIMIT:
        raise LowConfidenceDetectionError(
            f"{uncertain} PII span(s) in this document were only detected at "
            "low confidence. They were redacted conservatively, but this "
            f"exceeds the {_UNCERTAIN_SPAN_LIMIT}-span threshold for "
            "auto-processing — withholding this document for manual review "
            "rather than returning a best-effort result."
        )
    return result


def _deredact(text: str) -> str:
    return _privacy_filter.deredact(text)


def _extract_and_redact_cached(
    cache: "_CoalescingCache", doc_id: str, pdf_path: Path
) -> str:
    """extract_text() + _redact(), cached per doc_id for this process's
    lifetime. Keyed on the source file's (mtime, size) so editing/
    replacing a mock PDF invalidates its own cache entry automatically.
    Concurrent/retried calls for the same doc_id coalesce onto one
    computation (see _CoalescingCache) instead of each paying the full
    extract+redact cost independently."""
    stat = pdf_path.stat()
    return cache.get_or_compute(
        doc_id,
        (stat.st_mtime, stat.st_size),
        lambda: _redact(extract_text(pdf_path)),
    )


def _finalize_document_text(text: str) -> str:
    """Last step before a document's redacted text is returned as an
    MCP tool result: scan for known prompt-injection phrasings (logged
    if found — see prompt_injection_guard.py) and delimit the text as
    untrusted document content. Applied uniformly to every document
    this server hands back, regardless of whether anything was
    flagged — the delimiter is cheap insurance, not a reaction to a
    detected attempt."""
    hits = flagged_injection_lines(text)
    if hits:
        print(
            f"[cdc-mcp-server] prompt-injection phrasing flagged in document "
            f"text ({len(hits)} line(s)); document still returned, delimited "
            "as untrusted content. First match: "
            f"{hits[0][:160]!r}",
            file=sys.stderr,
        )
    return wrap_untrusted(text)


# Pseudonym tokens look like [CATEGORY_NNN] (see ContextMap.pseudonymise).
# Used as a final, hard safety net on every FMS output line: de-redaction
# only restores tokens this process's ContextMap actually minted, so any
# token shape still present afterwards is unresolved — never write that to
# a real payment/reconciliation file.
_PSEUDO_TOKEN_RE = re.compile(r"\[[A-Z][A-Z_]*_\d{3}\]")


def _deredact_field(value) -> str:
    """De-redact any pseudonym token inside a single FMS entry field.
    Every field is coerced through this — not just `description` — so a
    token in the date, Dr/Cr marker, or a string amount is restored too,
    not left as a literal [CATEGORY_NNN] in the output file."""
    return _deredact(str(value))


def _build_fms_line(entry: dict, row_index: int) -> str:
    date = _deredact_field(entry["date"])
    description = _deredact_field(entry["description"])
    dr_cr = _deredact_field(entry["dr_cr"])
    amount = entry["amount"]
    if isinstance(amount, str):
        amount = _deredact_field(amount)
    line = f"{date},{description},{dr_cr},0,{amount}"

    leftover = _PSEUDO_TOKEN_RE.findall(line)
    if leftover:
        # This process's ContextMap has no real value for this token (a
        # stale token from a different run, a typo, or a genuine bug) —
        # refusing beats silently shipping a broken placeholder into a
        # real FMS upload file.
        raise ValueError(
            f"row {row_index}: unresolved pseudonym token(s) {leftover} — "
            "no real value for these in this server's context map; "
            "refusing to write any part of this file."
        )
    return line


def _redact_value(value):
    """Redact PII inside a value that may be a str, or a dict/list of
    strings (used for JSON mock-data records)."""
    if isinstance(value, str):
        return _redact(value)
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    return value


# Fields whose category is known from the mock-data schema itself (the
# value is a bare identifier, with no surrounding "Account No:" / "NTN:"
# label for the regex layer to key off). Pseudonymising these directly
# through the ContextMap avoids the mis-classification a label-less
# regex scan would otherwise risk (e.g. a dashed account number's first
# segment looking like a phone number in isolation).
_FIELD_CATEGORY = {
    "account_no": "ACCOUNT_NO",
    "iban": "IBAN",
    "fund_acct": "ACCOUNT_NO",  # UC3 — BOAS report's "Fund Bank A/c No."
}

# Fields that are structured financial/period data, not PII, from the
# mock-data schema itself — must pass through untouched, never run
# through the regex+model redaction pipeline. Found via live testing on
# get_liability_export: without this, "period" values like "2025-08" get
# swallowed whole by ACCOUNT_NO_RE's bare-digit-dash fallback (identical
# shape to a dashed account number), and bare "expected_amount" strings
# like "13,343.52" get partially mangled by the free-text model backend
# (Layer 1), which has no sentence context to work with on an isolated
# number and can misfire — e.g. "13,343.52" coming back as
# "13,[ADDRESS_001].52". The whole point of this filter is to protect
# identity/contact info, not obscure the figures the reconciliation
# logic itself needs to read — same principle read_broker_bill already
# follows for brokerage/WHT/SST amounts in free text.
_PASSTHROUGH_FIELDS = {
    "period", "expected_amount", "amount", "bill_id", "statement_id",
    # UC3 — BOAS report fields: payment period/dates and every withholding
    # figure are structured financial data, not PII, same principle as
    # UC1's "expected_amount" above. WHT/SST-withheld rates vary by broker
    # tax-registration status (see get_payment_to_broker_report()'s own
    # docstring), so these numbers are read verbatim from BOAS, never
    # recomputed — they must reach the caller exactly as BOAS reported
    # them, untouched by the redaction pipeline.
    "payment_period", "period_from", "period_to", "actual_payment_date",
    "brokerage_amount", "sst_amount", "wht_amount", "sst_withheld_amount",
    "net_brokerage", "total_payment",
}


def _redact_record(record: dict) -> dict:
    """Redact a mock-data record, using the known field->category map
    where available, passing structured numeric/period fields through
    untouched, and falling back to regex-based redaction (which catches
    broker/fund names, free-text titles, etc.) everywhere else.
    """
    out = {}
    for key, value in record.items():
        if value is None or key in _PASSTHROUGH_FIELDS:
            out[key] = value
        elif key in _FIELD_CATEGORY and isinstance(value, str):
            out[key] = _context_map.pseudonymise(_FIELD_CATEGORY[key], value)
        else:
            out[key] = _redact_value(value)
    return out


# ---------------------------------------------------------------------
# UC1 — Broker Bill Payments
# ---------------------------------------------------------------------

@mcp.tool()
def list_broker_bills() -> list[dict]:
    """List available broker bill PDFs with their key metadata, redacted.
    Returns bill_id, fund, period for each — broker name comes back as a
    pseudonym token (resolve via read_broker_bill)."""
    # SWAP FOR PRODUCTION: replace with a directory listing / API call
    # against CDC's real incoming-bills folder.
    def _redact_rows(index):
        return [
            {
                "bill_id": r["bill_id"],
                "broker_name": _redact(r["broker_name"]),
                "fund": _redact(r["fund"]),
                "period": r["period"],
            }
            for r in index
        ]

    path = BASE / "mock_data" / "uc1" / "bills_index.json"
    return _redact_json_records_cached("list_broker_bills", path, _redact_rows)


@mcp.tool()
def read_broker_bill(bill_id: str) -> str:
    """Return the redacted text of one broker bill PDF (brokerage, WHT,
    SST, net amount — all numeric fields are left intact; only PII and
    broker/fund names are pseudonymised)."""
    # SWAP FOR PRODUCTION: fetch the real PDF bytes from CDC's document
    # store / network folder instead of the local mock_data directory.
    index = json.loads((BASE / "mock_data" / "uc1" / "bills_index.json").read_text())
    rec = next((r for r in index if r["bill_id"] == bill_id), None)
    if rec is None:
        return f"ERROR: no such bill_id '{bill_id}'"

    pdf_path = UC1_BILLS / rec["file"]
    try:
        text = _extract_and_redact_cached(_bill_text_cache, bill_id, pdf_path)
    except LowConfidenceDetectionError as exc:
        return f"QUARANTINED: {exc}"
    return _finalize_document_text(text)


@mcp.tool()
def get_liability_export() -> list[dict]:
    """Return the back-office liability export: expected broker/fund/
    period/amount, for matching against bill totals. Broker and fund
    names come back pseudonymised; amounts are plain numbers.

    NOTE: CDC's real liability export structure hasn't been provided yet
    (see context.txt — still outstanding). This mock mirrors the 30
    sample bills' actual totals, with 3 deliberate mismatches (amount/
    period) so the reconciliation logic has something real to catch.
    """
    # SWAP FOR PRODUCTION: pull from CDC's back-office liability export
    # (format TBD from CDC).
    path = BASE / "mock_data" / "uc1" / "liability_export.json"
    return _redact_json_records_cached(
        "get_liability_export", path, lambda rows: [_redact_record(r) for r in rows]
    )


@mcp.tool()
def write_fms_payment_file(
    entries: list[dict], filename: str | None = None
) -> dict:
    """Write an FMS payment upload .txt file. Each entry must have:
    date (DD/MM/YYYY), description (str — may contain pseudonym tokens,
    which will be de-redacted automatically), dr_cr ("-" or "+"), amount
    (number or numeric string). Produces comma-separated lines:
    Date,Description,Dr/Cr,0,Amount — matching the confirmed FMS format.
    Every field (not just description) is de-redacted, and the whole
    write is refused — nothing is written — if any field still contains
    an unresolved pseudonym token afterwards.
    """
    # SWAP FOR PRODUCTION: push to FMS's real upload endpoint/SFTP drop
    # instead of writing a local .txt file.
    try:
        lines = [_build_fms_line(e, i) for i, e in enumerate(entries)]
    except ValueError as exc:
        return {"error": str(exc), "written_to": None, "row_count": 0}

    if filename is None:
        filename = f"fms_payment_{datetime.now():%Y%m%d_%H%M%S}.txt"
    out_path = UC1_OUT / filename
    out_path.write_text("\n".join(lines) + "\n")

    return {
        "written_to": str(out_path),
        "row_count": len(lines),
        "preview_redacted": [_redact(l) for l in lines[:5]],
    }


# ---------------------------------------------------------------------
# UC2 — Bank Reconciliation
# ---------------------------------------------------------------------

@mcp.tool()
def list_bank_statements() -> list[dict]:
    """List available bank statement PDFs with redacted account metadata.
    Returns statement_id, bank_name, and pseudonymised account_no/IBAN/
    account_title."""
    path = BASE / "mock_data" / "uc2" / "statements_index.json"
    return _redact_json_records_cached(
        "list_bank_statements", path, lambda rows: [_redact_record(r) for r in rows]
    )


@mcp.tool()
def read_bank_statement(statement_id: str) -> str:
    """Return the redacted text of one bank statement PDF (transaction
    dates, descriptions, debit/credit/balance figures left intact; IBANs,
    account numbers, and fund/customer titles pseudonymised)."""
    index = json.loads((BASE / "mock_data" / "uc2" / "statements_index.json").read_text())
    rec = next((r for r in index if r["statement_id"] == statement_id), None)
    if rec is None:
        return f"ERROR: no such statement_id '{statement_id}'"

    pdf_path = UC2_STATEMENTS / rec["file"]
    try:
        text = _extract_and_redact_cached(_statement_text_cache, statement_id, pdf_path)
    except LowConfidenceDetectionError as exc:
        return f"QUARANTINED: {exc}"
    return _finalize_document_text(text)


@mcp.tool()
def get_accounts_detail() -> list[dict]:
    """Return the account prioritisation list (operational first, then
    recon-date ascending, then transaction volume — per CDC's confirmed
    rule). Account identifiers come back pseudonymised.

    NOTE: this is a placeholder pending CDC's real "Accounts Detail.xlsx"
    (still outstanding per context.txt). It's derived automatically from
    the 20 sample statements so the recon flow has real shapes to work
    with; swap this tool body for the real file once CDC delivers it.
    """
    path = BASE / "mock_data" / "uc2" / "accounts_detail.json"
    return _redact_json_records_cached(
        "get_accounts_detail", path, lambda rows: [_redact_record(r) for r in rows]
    )


@mcp.tool()
def get_amc_info() -> list[dict]:
    """Return AMC-name <-> fund-code mapping.

    NOTE: placeholder pending CDC's real "AMC Info.xlsx" (still
    outstanding per context.txt). Derived from the fund titles seen in
    the sample bank statements.
    """
    path = BASE / "mock_data" / "uc2" / "amc_info.json"
    return _redact_json_records_cached(
        "get_amc_info", path, lambda rows: [_redact_value(r) for r in rows]
    )


@mcp.tool()
def get_reversal_keywords() -> dict:
    """Return the real Annexure-A bank -> reversal/return keyword list,
    confirmed by CDC, for identifying reversed/returned transactions in
    a bank statement. Bank codes and keywords are not PII — returned
    as-is."""
    return json.loads((BASE / "mock_data" / "uc2" / "reversal_keywords.json").read_text())


@mcp.tool()
def write_fms_reconciliation_file(
    entries: list[dict], filename: str | None = None
) -> dict:
    """Write an FMS bank-reconciliation upload .txt file. Same format as
    write_fms_payment_file: Date,Description,Dr/Cr,0,Amount. Every field
    (date, description, Dr/Cr, amount) may contain pseudonym tokens and
    is de-redacted automatically before the line is written; the whole
    write is refused — nothing is written — if any field still contains
    an unresolved pseudonym token afterwards."""
    try:
        lines = [_build_fms_line(e, i) for i, e in enumerate(entries)]
    except ValueError as exc:
        return {"error": str(exc), "written_to": None, "row_count": 0}

    if filename is None:
        filename = f"fms_reconciliation_{datetime.now():%Y%m%d_%H%M%S}.txt"
    out_path = UC2_OUT / filename
    out_path.write_text("\n".join(lines) + "\n")

    return {
        "written_to": str(out_path),
        "row_count": len(lines),
        "preview_redacted": [_redact(l) for l in lines[:5]],
    }


# ---------------------------------------------------------------------
# UC3 — Brokerage Bill Reconciliation
#
# CDC's confirmed 5-step manual process:
#   1. (external/manual) Create a Payment to Broker instruction in BOAS
#      to check the accruals -> get_payment_to_broker_report() consumes
#      that instruction's own report as the authoritative source.
#   2. Reconcile each broker bill's Brokerage Amount against the BOAS
#      report's Brokerage Amount for the same (fund, broker).
#   3. Write the brokerage reconciliation file (Payment period, Fund
#      name, Broker Name, Brokerage Amount, SST on Brokerage 15%,
#      WHT @12%, SST withheld @20%, Net Amount) ->
#      write_brokerage_reconciliation_file().
#   4. For zero-difference rows, build the FMS uploader .txt -> reuses
#      UC1's write_fms_payment_file() unchanged; the format
#      (Date,Description,Dr/Cr,0,Amount) is identical.
#   5. (external/manual) Upload the .txt into FMS for execution.
#
# WHT/SST-withheld are NOT recomputed from the standard 12%/20% rates —
# they vary by each broker's own sales-tax-withholding/active-taxpayer
# status (confirmed against the real Oct 2026 BOAS report: most brokers
# are withheld at 20% of SST, two at 100%) — so step 3's reconciliation
# file always carries BOAS's own figures through untouched. See
# skills/brokerage-reconciler.md for the full reconciliation logic,
# including the rate-check that flags any broker whose actual
# withholding deviates from the 15/12/20% norm.
# ---------------------------------------------------------------------

_brokerage_bill_text_cache = _CoalescingCache()


@mcp.tool()
def list_brokerage_bills() -> list[dict]:
    """List available brokerage bill PDFs (UC3) with their key metadata,
    redacted. Returns bill_id, fund, period for each — broker name comes
    back as a pseudonym token (resolve via read_brokerage_bill)."""
    # SWAP FOR PRODUCTION: replace with a directory listing / API call
    # against CDC's real incoming-brokerage-bills folder.
    def _redact_rows(index):
        return [
            {
                "bill_id": r["bill_id"],
                "broker_name": _redact(r["broker_name"]),
                "fund": _redact(r["fund"]),
                "period": r["period"],
            }
            for r in index
        ]

    path = BASE / "mock_data" / "uc3" / "bills_index.json"
    return _redact_json_records_cached("list_brokerage_bills", path, _redact_rows)


@mcp.tool()
def read_brokerage_bill(bill_id: str) -> str:
    """Return the redacted text of one brokerage bill PDF (UC3).
    Brokerage/SST/WHT figures are left intact; only PII and broker/fund
    names are pseudonymised. Layouts vary widely across the ~22 real
    brokers in this corpus (trade-by-trade tables ending in a bare
    numeric total row, "Client Total :" rows, "Total :" rows, "Total:"
    rows) — see skills/brokerage-bill-reader.md for how to find the
    Brokerage Amount on each. A few bills in this corpus are scanned
    images with no text layer; if extraction comes back implausibly
    short this returns an explicit error instead of silently passing
    through near-empty text (see production-readiness-checklist.md,
    item 3 — "scanned/image-only PDF detection")."""
    # SWAP FOR PRODUCTION: fetch the real PDF bytes from CDC's document
    # store / incoming-mail pipeline instead of the local mock_data
    # directory.
    index = json.loads((BASE / "mock_data" / "uc3" / "bills_index.json").read_text())
    rec = next((r for r in index if r["bill_id"] == bill_id), None)
    if rec is None:
        return f"ERROR: no such bill_id '{bill_id}'"

    pdf_path = UC3_BILLS / rec["file"]
    try:
        text = _extract_and_redact_cached(_brokerage_bill_text_cache, bill_id, pdf_path)
    except LowConfidenceDetectionError as exc:
        return f"QUARANTINED: {exc}"
    if len(text.strip()) < 40:
        return (
            f"ERROR: extracted text implausibly short for bill '{bill_id}' "
            f"({len(text.strip())} chars) — likely a scanned/image-only PDF "
            "with no text layer. Do not trust any figure 'extracted' from "
            "this response; this bill needs OCR before it can be read."
        )
    return _finalize_document_text(text)


@mcp.tool()
def get_payment_to_broker_report() -> list[dict]:
    """Return the BOAS "Payment to Broker Instruction" report: the
    authoritative accrual + withholding source for UC3's reconciliation.
    Broker and fund names come back pseudonymised; the fund bank account
    number comes back pseudonymised too; amounts, dates and the payment
    period are plain (structured financial data, not PII — same
    principle as UC1's get_liability_export()). Includes WHT Amount,
    SST Withheld, and Net Brokerage exactly as BOAS computed them —
    never recomputed here, since the withholding rate depends on each
    broker's own tax-registration status (confirmed against the real
    report: most brokers are withheld at 20% of SST, a couple at 100%).

    NOTE: parsed from CDC's real BOAS "Payment to Broker Instruction
    (Save) Report" PDF for October 2026 (ITMinds Limited back office,
    from=01/10/2026 to=31/10/2026, 53 broker/fund rows across 4 Lucky
    Islamic funds). Swap this tool body for a live BOAS export/API once
    CDC confirms one — tool name/signature won't change.
    """
    # SWAP FOR PRODUCTION: pull from BOAS's own export/API instead of a
    # one-time parse of a sample PDF.
    path = BASE / "mock_data" / "uc3" / "payment_to_broker_report.json"
    return _redact_json_records_cached(
        "get_payment_to_broker_report", path, lambda rows: [_redact_record(r) for r in rows]
    )


_RECON_COLUMNS = [
    ("payment_period", "Payment Period"),
    ("fund_name", "Fund Name"),
    ("broker_name", "Broker Name"),
    ("brokerage_amount", "Brokerage Amount"),
    ("sst_amount", "SST on Brokerage 15%"),
    ("wht_amount", "WHT @12%"),
    ("sst_withheld_amount", "SST Withheld @20%"),
    ("net_amount", "Net Amount"),
    ("bill_amount", "Bill Brokerage Amount"),
    ("boas_amount", "BOAS Brokerage Amount"),
    ("difference", "Difference"),
    ("match", "Match (Zero Difference)"),
]


def _build_recon_row(entry: dict, row_index: int) -> list[str]:
    """De-redact every text field of one reconciliation-file row and
    return it as a list of plain strings, ready for csv.writer. Same
    unresolved-pseudonym-token safety net as _build_fms_line."""
    match = entry.get("match")
    match_str = "Y" if match is True else "N" if match is False else _deredact_field(match) if match is not None else ""

    row = []
    for key, _label in _RECON_COLUMNS:
        if key == "match":
            row.append(match_str)
            continue
        value = entry.get(key, "")
        row.append(_deredact_field(value) if value is not None else "")

    leftover = [c for c in row if _PSEUDO_TOKEN_RE.findall(c)]
    if leftover:
        raise ValueError(
            f"row {row_index}: unresolved pseudonym token(s) in {leftover} — "
            "no real value for these in this server's context map; "
            "refusing to write any part of this file."
        )
    return row


@mcp.tool()
def write_brokerage_reconciliation_file(
    entries: list[dict], filename: str | None = None
) -> dict:
    """Write the UC3 brokerage reconciliation file (step 3 of the manual
    process): one row per broker/fund with Payment Period, Fund Name,
    Broker Name, Brokerage Amount, SST on Brokerage 15%, WHT @12%, SST
    Withheld @20%, Net Amount, plus the bill-side amount, the BOAS-side
    amount, their signed difference, and a match flag — so CDC staff can
    see at a glance which rows are ready for write_fms_payment_file()
    (step 4) and which need a human look first.

    Each entry must have: payment_period, fund_name, broker_name,
    brokerage_amount, sst_amount, wht_amount, sst_withheld_amount,
    net_amount, bill_amount, boas_amount, difference, match (bool).
    Every text field may contain pseudonym tokens and is de-redacted
    automatically; the whole write is refused — nothing is written — if
    any field still contains an unresolved pseudonym token afterwards.

    Writes a comma-separated .csv (Excel opens this directly) rather
    than FMS's .txt format, because this file is never itself uploaded
    to FMS — only the zero-difference subset you then pass to
    write_fms_payment_file() is. Uses csv.writer (proper quoting) rather
    than the manual comma-join write_fms_payment_file() uses, since a
    de-redacted real fund/broker name could in principle contain a
    comma and this format isn't a fixed legacy spec like FMS's.
    """
    import csv
    import io

    try:
        rows = [_build_recon_row(e, i) for i, e in enumerate(entries)]
    except ValueError as exc:
        return {"error": str(exc), "written_to": None, "row_count": 0}

    if filename is None:
        filename = f"uc3_brokerage_reconciliation_{datetime.now():%Y%m%d_%H%M%S}.csv"
    out_path = UC3_OUT / filename

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([label for _, label in _RECON_COLUMNS])
    writer.writerows(rows)
    out_path.write_text(buf.getvalue())

    preview_redacted = [[_redact(cell) for cell in row] for row in rows[:5]]

    return {
        "written_to": str(out_path),
        "row_count": len(rows),
        "preview_redacted": preview_redacted,
    }


# Documents above this size get their extract+redact work done proactively
# at server startup instead of lazily on first request. Same ballpark as
# the "ZTBL" statement (664KB) that was more than 2x any other UC2
# statement and consistently exceeded the device bridge's ~80s RPC window
# on its first (uncached) read. Without pre-warming, _extract_and_redact_
# cached() still protects every *retry*, but the very first caller after
# a server restart still pays the full cost live and can time out. Set
# CDC_DISABLE_PREWARM=1 to skip this (e.g. for a quick local smoke test
# where a slower-but-eventually-correct first call doesn't matter).
_PREWARM_SIZE_THRESHOLD = 400_000  # bytes


def _prewarm_large_documents() -> None:
    """Populate _bill_text_cache/_statement_text_cache for any document
    whose PDF exceeds _PREWARM_SIZE_THRESHOLD, so the first real
    read_bank_statement/read_broker_bill call for it already hits the
    cache instead of doing full PDF-extraction + Layer-1 inference
    inside a live, time-limited request. Intended to run in a background
    thread at startup: never blocks the server from accepting requests,
    and any failure here is logged and swallowed rather than raised,
    since a pre-warm problem must never prevent the server itself from
    starting."""
    try:
        bills_index = json.loads((BASE / "mock_data" / "uc1" / "bills_index.json").read_text())
        for rec in bills_index:
            pdf_path = UC1_BILLS / rec["file"]
            if pdf_path.exists() and pdf_path.stat().st_size > _PREWARM_SIZE_THRESHOLD:
                print(
                    f"[cdc-mcp-server] pre-warming bill cache: {rec['bill_id']} "
                    f"({pdf_path.stat().st_size} bytes)",
                    file=sys.stderr,
                )
                try:
                    _extract_and_redact_cached(_bill_text_cache, rec["bill_id"], pdf_path)
                except LowConfidenceDetectionError as exc:
                    print(f"[cdc-mcp-server] pre-warm: {rec['bill_id']} quarantined: {exc}", file=sys.stderr)

        statements_index = json.loads((BASE / "mock_data" / "uc2" / "statements_index.json").read_text())
        for rec in statements_index:
            pdf_path = UC2_STATEMENTS / rec["file"]
            if pdf_path.exists() and pdf_path.stat().st_size > _PREWARM_SIZE_THRESHOLD:
                print(
                    f"[cdc-mcp-server] pre-warming statement cache: {rec['statement_id']} "
                    f"({pdf_path.stat().st_size} bytes)",
                    file=sys.stderr,
                )
                try:
                    _extract_and_redact_cached(_statement_text_cache, rec["statement_id"], pdf_path)
                except LowConfidenceDetectionError as exc:
                    print(f"[cdc-mcp-server] pre-warm: {rec['statement_id']} quarantined: {exc}", file=sys.stderr)

        bills_index_uc3 = json.loads((BASE / "mock_data" / "uc3" / "bills_index.json").read_text())
        for rec in bills_index_uc3:
            pdf_path = UC3_BILLS / rec["file"]
            if pdf_path.exists() and pdf_path.stat().st_size > _PREWARM_SIZE_THRESHOLD:
                print(
                    f"[cdc-mcp-server] pre-warming brokerage-bill cache: {rec['bill_id']} "
                    f"({pdf_path.stat().st_size} bytes)",
                    file=sys.stderr,
                )
                try:
                    _extract_and_redact_cached(_brokerage_bill_text_cache, rec["bill_id"], pdf_path)
                except LowConfidenceDetectionError as exc:
                    print(f"[cdc-mcp-server] pre-warm: {rec['bill_id']} quarantined: {exc}", file=sys.stderr)

        bills_index_uc3 = json.loads((BASE / "mock_data" / "uc3" / "bills_index.json").read_text())
        for rec in bills_index_uc3:
            pdf_path = UC3_BILLS / rec["file"]
            if pdf_path.exists() and pdf_path.stat().st_size > _PREWARM_SIZE_THRESHOLD:
                print(
                    f"[cdc-mcp-server] pre-warming brokerage bill cache: {rec['bill_id']} "
                    f"({pdf_path.stat().st_size} bytes)",
                    file=sys.stderr,
                )
                _extract_and_redact_cached(_brokerage_bill_text_cache, rec["bill_id"], pdf_path)

        print("[cdc-mcp-server] pre-warm complete.", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - pre-warm is best-effort, never fatal
        print(f"[cdc-mcp-server] pre-warm failed (non-fatal): {exc!r}", file=sys.stderr)


if __name__ == "__main__":
    if os.environ.get("CDC_DISABLE_PREWARM") != "1":
        threading.Thread(target=_prewarm_large_documents, daemon=True, name="cdc-prewarm").start()
    mcp.run()
