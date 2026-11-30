"""
MCP client for Sarhad — Blockverse's Render-hosted privacy-filter
detection service (render-service/app.py). Used by server.py's
_redact() when RENDER_PRIVACY_FILTER_URL is set, in place of running
Layer 1 + Layer 2 detection in-process.

Sarhad speaks the real MCP protocol (streamable HTTP), not a plain
REST API, so this talks to it the same way any MCP client would.

Design: a small POOL of persistent connections (default size 4, tune via
SARHAD_CLIENT_CONCURRENCY), each held open for the life of this process
and each serviced by its own background thread running its own asyncio
event loop. detect_remote() picks a connection from the pool (round-
robin) and hands work to that connection's background worker via a
thread-safe queue, blocking on a concurrent.futures.Future for the
result. fastmcp.Client's connection context must be entered and exited
on the same asyncio task, so each pooled connection is opened once
inside its own long-running worker coroutine on its own background
thread's loop — never reopened per call.

Why a pool instead of one connection: Sarhad's server side (render-
service) now runs multiple worker processes (one per vCPU, see
gunicorn_conf.py there) specifically so it can detect PII for several
documents at once instead of one at a time. A single persistent
connection here would still cap this *client* at one in-flight
detect_pii call no matter how many workers the server has, because
every call would funnel through the same one queue/connection in
series. Round-robining across a small pool of connections lets this
one client process have several documents' worth of detect_pii calls
in flight concurrently, each landing on whichever server-side worker
accepts that connection — turning "one document at a time" into
"several documents at a time" end to end. Pool size should roughly
match (or modestly exceed) the server's own worker count: more pooled
connections than server workers mostly just queues on the server side
instead of here, and fewer leaves server workers idle.

Why persistent (each pooled connection) instead of connect-per-call: a
fresh MCP connection pays a real TLS + MCP-handshake cost. server.py
often needs many detect_pii calls in a row (one per redactable field
across many records, or one per chunk of a large document) — paying
that handshake every single time turned calls that should individually
take well under a second into minutes of cumulative wall-clock time.
That connect-per-call cost, not the size of any one document or any
one JSON file, was the actual cause of the extended
get_accounts_detail/read_bank_statement delays this pool design
otherwise preserves the fix for.

Auto-recovery: if a pooled connection drops (network blip, Render
restart, DNS hiccup) that connection's own worker loop reconnects on
its own and keeps serving its own queue — a request already enqueued
on it when the drop happened still gets served once that connection
comes back up, instead of silently dying and leaving every future call
routed to it hanging. Other pooled connections are unaffected.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import os
import sys
import threading
from collections import Counter, defaultdict

from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from fastmcp.exceptions import McpError

from cdc_privacy_filter.model_backend import Span
# NOTE: this module must be imported after server.py has already added
# cdc-privacy-filter to sys.path (server.py does that before importing
# anything from cdc_privacy_filter, and imports this module afterwards).

_TIMEOUT_SECONDS = 90  # generous: a cold remote instance may still be loading the model
_SUBMIT_TIMEOUT_SECONDS = _TIMEOUT_SECONDS + 30  # local safety net on top of the MCP call's own timeout
_RECONNECT_DELAY_SECONDS = 2

# How many pooled connections this client keeps open at once. Tune to
# roughly match Sarhad's own WEB_CONCURRENCY (worker count) on the
# server side — see the module docstring above for why.
_DEFAULT_POOL_SIZE = 4
_POOL_SIZE = max(1, int(os.environ.get("SARHAD_CLIENT_CONCURRENCY", _DEFAULT_POOL_SIZE)))

# ---------------------------------------------------------------------------
# Large-document chunking.
#
# detect_pii's inference time scales with how much text is in one call.
# The connection-pool work above fixed *several documents* queuing behind
# each other; it does nothing for *one* document whose own text is big
# enough that a single detect_pii call on it takes longer than
# _SUBMIT_TIMEOUT_SECONDS to finish (the plain "ZTBL" statement being the
# known case — a large statement with far more transaction lines than the
# short "-1/-2/-3" variants). That document was confirmed via Render's own
# CPU/memory metrics to genuinely finish the computation, just ~30-60s
# after this client had already given up and closed the connection.
#
# Fix: split the text into line-aligned chunks before calling detect_pii,
# so no single call's text is large enough to risk the timeout regardless
# of overall document length, then merge the per-chunk spans back with
# their offsets corrected to the original text. Chunks of the same
# document are dispatched concurrently across the connection pool (not
# serially), so a large document also finishes faster end to end instead
# of paying its chunk count in serial latency.
#
# Chunking splits only at line boundaries (never mid-line), because every
# PII item this corpus produces (IBAN, account number, CNIC, name) sits
# within a single line of the pdftotext -layout output — splitting there
# can't cut an entity in half. A document that fits in one chunk takes
# the exact same single-call path as before (no behavior change, no
# concurrency overhead) for the common case.
_DEFAULT_CHUNK_CHARS = 6000  # conservative: keeps a chunk's own detect_pii call
                              # well clear of _SUBMIT_TIMEOUT_SECONDS even on a
                              # cold instance; model throughput isn't formally
                              # benchmarked yet (see architecture-sizing.md), so
                              # this favors safety over fewer, larger chunks.
_MAX_CHUNK_CHARS = max(500, int(os.environ.get("SARHAD_CHUNK_CHARS", _DEFAULT_CHUNK_CHARS)))


def _split_into_chunks(text: str, max_chars: int) -> list[tuple[int, str]]:
    """Split text into (offset, chunk_text) pieces of at most max_chars,
    breaking only at line boundaries. A single line longer than max_chars
    is kept whole as its own (oversized) chunk rather than split mid-line,
    since cutting mid-line risks cutting a PII entity in half."""
    n = len(text)
    if n <= max_chars:
        return [(0, text)]

    chunks: list[tuple[int, str]] = []
    start = 0
    while start < n:
        target = start + max_chars
        if target >= n:
            chunks.append((start, text[start:]))
            break
        split_at = text.rfind("\n", start, target)
        if split_at <= start:
            # No newline between start and target (one very long line) —
            # extend forward to the next newline instead of cutting it.
            split_at = text.find("\n", target)
            if split_at == -1:
                chunks.append((start, text[start:]))
                break
        split_at += 1  # keep the newline with the preceding chunk
        chunks.append((start, text[start:split_at]))
        start = split_at
    return chunks


# ---------------------------------------------------------------------------
# Cross-chunk redaction consistency.
#
# Found live on the first real ZTBL run after chunking shipped: the same
# account-holder header repeats verbatim across many account pages in one
# combined statement PDF. The model-backed Layer 1 half of detect_pii
# isn't guaranteed to classify an identical string the same way every
# single time it's shown it — especially now that chunking means each
# repeat is seen with different (and sometimes less) surrounding context
# than a single whole-document call would have given it. Result: a name
# or address caught and pseudonymised on its first occurrence came back
# as plain, unredacted text on a later repeat of the exact same line in
# the exact same document.
#
# Fix: once ANY chunk's detect_pii call flags a given exact substring as
# PII, treat every other verbatim occurrence of that same substring in
# the full document as PII too, using whichever category was flagged
# most often for it. This is a deterministic consistency pass over
# detect_pii's own output — it cannot invent a PII category neither
# Layer 1 nor Layer 2 ever found at all; it only makes an
# already-made detection decision consistent across repeats of the
# same text. Runs for every document (not only chunked ones): it's a
# no-op when nothing repeats, and it hardens the same latent model
# inconsistency even for a document that happened to fit in one chunk.
_MIN_PROPAGATION_LEN = 6  # shorter than this risks catching ordinary
                           # repeated words; every real PII value in this
                           # corpus (names, IBANs, account/branch numbers,
                           # addresses) comfortably clears it.


def _propagate_known_pii_values(text: str, spans: list[Span]) -> list[Span]:
    if not spans:
        return spans

    # Only propagate values that look like actual PII content, not an
    # ordinary repeated word/label (e.g. "Voucher", "RTGS OUTFLOW"):
    # every real PII span text in this corpus contains a digit or an
    # uppercase letter, so a value that's purely lowercase letters/spaces
    # is excluded. (islower() is False for strings with no cased
    # characters at all, e.g. pure digits — so numeric values like
    # account/branch numbers still qualify.)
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
                new_span = Span(start=idx, end=end, category=category, text=value)
                extra_spans.append(new_span)
                claimed.append((idx, end))
            search_start = idx + 1

    if not extra_spans:
        return spans
    merged = spans + extra_spans
    merged.sort(key=lambda s: s.start)
    return merged


class RemoteDetectionError(RuntimeError):
    """Raised when Sarhad can't be reached or returns an error. Callers
    should decide whether to fall back to local detection or surface
    this to the operator."""


class _PersistentConnection:
    """Owns one long-lived MCP connection to Sarhad, serviced by a
    dedicated background thread + event loop."""

    def __init__(self, base_url: str, api_key: str | None):
        mcp_url = base_url.rstrip("/")
        if not mcp_url.endswith("/mcp"):
            mcp_url = f"{mcp_url}/mcp"
        self._mcp_url = mcp_url
        self._auth = BearerAuth(api_key) if api_key else None

        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: asyncio.Queue | None = None
        self._ready = threading.Event()
        self._start_lock = threading.Lock()
        self._started = False

    def _ensure_started(self) -> None:
        if self._started:
            return
        with self._start_lock:
            if self._started:
                return
            thread = threading.Thread(
                target=self._run_loop, daemon=True, name="sarhad-mcp-worker"
            )
            thread.start()
            self._ready.wait()
            self._started = True

    def _run_loop(self) -> None:
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._queue = asyncio.Queue()
        self._ready.set()
        self._loop.run_until_complete(self._serve_forever())

    async def _serve_forever(self) -> None:
        while True:
            try:
                async with Client(
                    self._mcp_url, auth=self._auth, timeout=_TIMEOUT_SECONDS
                ) as client:
                    print("[remote_detector] connected to Sarhad.", file=sys.stderr)
                    await self._serve_on(client)
            except Exception as exc:  # noqa: BLE001 — connection-level failure
                # _serve_on only raises out of the `async with` block for a
                # connection/transport-level problem (see below) — never
                # for a normal per-call McpError, which it handles and
                # keeps serving past. Whatever request was in flight when
                # this happened already got fut.set_exception() inside
                # _serve_on, so its caller isn't left hanging; anything
                # still sitting in the queue survives the reconnect below
                # and gets served once the new connection is up.
                print(
                    f"[remote_detector] Sarhad connection lost/unavailable "
                    f"({exc!r}); reconnecting in {_RECONNECT_DELAY_SECONDS}s.",
                    file=sys.stderr,
                )
                await asyncio.sleep(_RECONNECT_DELAY_SECONDS)

    async def _serve_on(self, client: Client) -> None:
        while True:
            text, fut = await self._queue.get()
            if fut.cancelled():
                continue
            try:
                result = await client.call_tool("detect_pii", {"text": text})
            except McpError as exc:
                # Application-level error from Sarhad's own detect_pii
                # tool — the connection/transport itself is still fine,
                # so report this to the caller and keep serving the next
                # queued item on the same connection.
                fut.set_exception(exc)
                continue
            except Exception as exc:
                # Transport/connection-level failure (dropped connection,
                # DNS failure, timeout, etc). Unblock this one caller
                # immediately, then propagate so _serve_forever's `async
                # with` exits and reconnects before the next queued item
                # is attempted.
                fut.set_exception(exc)
                raise
            else:
                spans = [
                    Span(start=s["start"], end=s["end"], category=s["category"], text=s["text"])
                    for s in result.data
                ]
                fut.set_result(spans)

    def submit(self, text: str) -> list[Span]:
        self._ensure_started()
        fut: concurrent.futures.Future = concurrent.futures.Future()

        async def _enqueue() -> None:
            await self._queue.put((text, fut))

        asyncio.run_coroutine_threadsafe(_enqueue(), self._loop)
        return fut.result(timeout=_SUBMIT_TIMEOUT_SECONDS)


class _ConnectionPool:
    """A small, fixed-size pool of _PersistentConnection, round-robined
    across calls so this one client process can have several detect_pii
    calls in flight at once — see the module docstring for why.

    Round-robin (not least-busy) is deliberate: it's simple and
    stateless to dispatch, and good enough as a first cut since
    individual detect_pii calls are all roughly the same shape (one
    document chunk). If real traffic shows some chunks taking much
    longer than others (so round-robin leaves a slow connection's queue
    backed up while others sit idle), a least-busy/queue-depth-aware
    dispatch would be the next upgrade — not needed yet.
    """

    def __init__(self, base_url: str, api_key: str | None, size: int):
        self._conns = [_PersistentConnection(base_url, api_key) for _ in range(size)]
        self._counter = itertools.count()

    def submit(self, text: str) -> list[Span]:
        idx = next(self._counter) % len(self._conns)
        return self._conns[idx].submit(text)


_pool: _ConnectionPool | None = None
_pool_lock = threading.Lock()


def _get_pool(base_url: str, api_key: str | None) -> _ConnectionPool:
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = _ConnectionPool(base_url, api_key, _POOL_SIZE)
    return _pool


def detect_remote(text: str, base_url: str, api_key: str | None) -> list[Span]:
    pool = _get_pool(base_url, api_key)
    chunks = _split_into_chunks(text, _MAX_CHUNK_CHARS)
    try:
        if len(chunks) == 1:
            # Common case (most documents): identical to the pre-chunking
            # code path, no thread-pool overhead.
            _, chunk_text = chunks[0]
            spans = pool.submit(chunk_text)
            return _propagate_known_pii_values(text, spans)

        # Large document: dispatch every chunk concurrently across the
        # pool rather than one at a time, so a big document's own chunks
        # don't serialize behind each other (that would just reintroduce
        # a timeout risk at a bigger chunk count, and would waste the
        # multi-connection pool this document could otherwise spread
        # across). max_workers is capped at the pool size — more than
        # that just queues on a connection that's already busy.
        print(
            f"[remote_detector] large document ({len(text)} chars) split into "
            f"{len(chunks)} chunks for detect_pii.",
            file=sys.stderr,
        )
        all_spans: list[Span] = []
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(len(chunks), _POOL_SIZE), thread_name_prefix="sarhad-chunk"
        ) as executor:
            future_to_offset = {
                executor.submit(pool.submit, chunk_text): offset
                for offset, chunk_text in chunks
            }
            for fut in concurrent.futures.as_completed(future_to_offset):
                offset = future_to_offset[fut]
                chunk_spans = fut.result()  # re-raises here if this chunk's call failed
                all_spans.extend(
                    span._replace(start=span.start + offset, end=span.end + offset)
                    for span in chunk_spans
                )
        all_spans.sort(key=lambda s: s.start)
        return _propagate_known_pii_values(text, all_spans)
    except McpError as exc:
        raise RemoteDetectionError(f"Sarhad returned an error: {exc!r}") from exc
    except Exception as exc:  # noqa: BLE001 — network/connection/timeout errors
        raise RemoteDetectionError(f"Sarhad (Render) unreachable: {exc!r}") from exc
