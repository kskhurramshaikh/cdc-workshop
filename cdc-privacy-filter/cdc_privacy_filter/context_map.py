"""
ContextMap — holds the real-value <-> pseudonym mapping for one redaction
session (one document, one tool call, or one whole workshop run — caller's
choice). This is the only place real PII values live in memory; it is never
sent to Claude. The MCP server keeps it server-side and uses it to
de-redact Claude's output before writing the final FMS file.
"""

import threading
from dataclasses import dataclass, field

# Categories whose real-world values can appear in the source documents
# with more than one textual formatting for the exact same underlying
# identifier — e.g. a bank account number printed as
# "0501-195629-0450-00" in one place and as bare digits elsewhere in the
# same document. Found live on a real ABHI Microfinance statement during
# the 2026-12-03 Faysal Bank demo: the same account number in two
# formats got two different pseudonyms ([ACCOUNT_NO_001] and
# [ACCOUNT_NO_018]) within the same document — violating this class's
# own "same real value -> same pseudonym" guarantee below. Normalizing
# to an alnum-only dedupe key for these categories (see
# _normalize_identifier) before the ContextMap lookup fixes that,
# without touching FUND/BROKER's own separate casing canonicalisation,
# which filter.py already handles before a fund/broker match ever
# reaches here.
_NORMALIZE_KEY_CATEGORIES = {"ACCOUNT_NO", "IBAN", "NTN", "CNIC", "PHONE"}


def _normalize_identifier(value: str) -> str:
    """Strip spaces/dashes/punctuation so two textual formats of the
    same digits (dashed vs. bare) collapse onto one dedupe key.
    Letters are kept as-is (an IBAN's bank-code letters, NTN's optional
    "S" prefix) — only separator punctuation and whitespace are
    dropped, never the identifying characters themselves."""
    return "".join(ch for ch in value if ch.isalnum())


@dataclass
class ContextMap:
    """Bidirectional map between real values and stable pseudonyms.

    Pseudonyms are deterministic within a single ContextMap instance: the
    same real value always gets the same pseudonym, so Claude can reason
    about relationships (e.g. "this bill's NTN matches that liability
    export row") without ever seeing the real number.

    Thread safety: one ContextMap instance is shared for the life of the
    MCP server process (see server.py), and FastMCP serves sync tool
    calls on a thread pool — so redacting two different documents at
    the same time (two different tool calls, two threads) already meant
    two threads could call pseudonymise() concurrently even before any
    client-side concurrency work. Without a lock, two threads racing on
    a *new* key could both read the same counter value before either
    writes it back, handing out the same pseudonym number twice (or
    worse, leaving the counter one behind). The lock below makes
    pseudonymise() (the only mutating method) atomic; resolve()/
    all_pseudonyms()/as_dict() take it too so a reader never observes a
    half-written entry.
    """

    _real_to_pseudo: dict[str, str] = field(default_factory=dict)
    _pseudo_to_real: dict[str, str] = field(default_factory=dict)
    _counters: dict[str, int] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def pseudonymise(self, category: str, real_value: str) -> str:
        """Return the pseudonym for real_value under category, creating a
        new one (incrementing that category's counter) on first sight.

        The dedupe key normalizes identifier-shaped categories (see
        _NORMALIZE_KEY_CATEGORIES) so formatting-only variants of the
        same real value (dashed vs. bare digits) always resolve to the
        same pseudonym; the literal first-seen text is still what gets
        stored for de-redaction."""
        stripped = real_value.strip()
        dedupe_value = (
            _normalize_identifier(stripped)
            if category in _NORMALIZE_KEY_CATEGORIES
            else stripped
        )
        key = f"{category}:{dedupe_value}"
        with self._lock:
            existing = self._real_to_pseudo.get(key)
            if existing is not None:
                return existing

            n = self._counters.get(category, 0) + 1
            self._counters[category] = n
            pseudo = f"[{category}_{n:03d}]"

            self._real_to_pseudo[key] = pseudo
            self._pseudo_to_real[pseudo] = stripped
            return pseudo

    def resolve(self, pseudonym: str) -> str | None:
        """Real value for a pseudonym token, or None if unknown."""
        with self._lock:
            return self._pseudo_to_real.get(pseudonym)

    def all_pseudonyms(self) -> list[str]:
        with self._lock:
            return list(self._pseudo_to_real.keys())

    def as_dict(self) -> dict[str, str]:
        """pseudonym -> real_value, for de-redaction / audit export."""
        with self._lock:
            return dict(self._pseudo_to_real)

    def __len__(self) -> int:
        with self._lock:
            return len(self._pseudo_to_real)
