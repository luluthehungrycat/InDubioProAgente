"""Versioned, unkeyed integrity contract for chained SQLite event journals.

Contract ``indubio.journal-integrity/1`` (pure functions; storage is
``indubio.persistence.sqlite.EventStore``). Exact byte layouts and test vectors are in
``docs/JOURNAL_INTEGRITY.md`` and pinned by ``tests/test_journal_integrity.py``.

Canonical event encoding (``indubio.event-canonical/1``): ``TrialEvent.model_dump(
mode="json")`` serialized with ``json.dumps`` using sorted keys, ``(",", ":")``
separators, ASCII-only escapes (non-ASCII as ``\\uXXXX``, astral characters as surrogate
pairs) and NaN rejected, then UTF-8. Serialization is strict: a value outside the
schema (e.g. from ``model_construct``) is refused, never encoded loosely. Strings are encoded exactly as stored (no Unicode
normalization or trimming). Omitted-``None`` fields (``scenario``) stay omitted, so
direct-engine events have no ``scenario`` key. A chained journal stores exactly these
bytes (as text) as the row payload, and verification requires the stored payload to be
byte-identical to the re-canonicalized parsed event, so unknown keys, alternative
spellings or whitespace are refused rather than silently ignored. The encoding is pinned
to the current ``TrialEvent`` field set; a schema change requires a new, explicit
canonicalization/integrity version (no silent migration).

Digest chain (SHA-256, domain-separated, length-prefixed, bound to the journal
identity ``simulation_id`` and the event sequence)::

    lp(x)       = uint64_be(len(x)) || x
    genesis     = SHA256(b"indubio.journal-genesis/1\\x00" || lp(utf8(simulation_id)))
    entry_n     = SHA256(b"indubio.journal-link/1\\x00" || lp(utf8(simulation_id))
                         || uint64_be(n) || prev_n || lp(canonical_event_bytes(event_n)))
    prev_1      = genesis,  prev_n = entry_{n-1}

``prev_n`` and ``entry_n`` are the raw 32-byte digests; they are stored and exchanged as
64 lowercase hex characters. The head of a journal with ``n`` events is ``(n, entry_n)``.

What verification proves: the stored rows form one unbroken chain from this journal's
genesis to its stored head; every event's canonical bytes, sequence position and
journal identity are bound into that chain; and, given a ``JournalCheckpoint`` obtained
independently of the database, the verified journal extends (or, with ``exact_head``,
equals) that trusted head. What it does **not** prove: the chain is unkeyed (no MAC,
signature or secret), so anyone able to write the database can recompute a fully
consistent replacement or truncate the tail and rewrite the head; without an
independently stored checkpoint that is undetectable. Deleting all chain rows makes a
journal look unchained (a downgrade); only a caller that demands verification (a
checkpoint or ``load_verified``) notices. It says nothing about who wrote the events or
whether they are legally or procedurally correct.
"""

import hashlib
import json
import re

from pydantic import BaseModel, ConfigDict, Field

from indubio.core.models import TrialEvent

JOURNAL_INTEGRITY = "indubio.journal-integrity/1"
EVENT_CANONICALIZATION = "indubio.event-canonical/1"
CHAIN_DIGEST_ALGORITHM = "sha256"
GENESIS_DOMAIN = b"indubio.journal-genesis/1\x00"
LINK_DOMAIN = b"indubio.journal-link/1\x00"
# The TrialEvent fields the canonicalization was defined against; pinned by a test so a
# model change forces a deliberate new version.
CANONICAL_EVENT_FIELDS = (
    "sequence", "actor_id", "phase_before", "phase_after", "proposal", "accepted",
    "findings", "metadata", "scenario",
)
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
_MAX_U64 = 2**64 - 1


class JournalIntegrityError(ValueError):
    """A journal failed integrity verification; nothing was returned or written."""


class UnchainedJournalError(JournalIntegrityError):
    """The journal has no integrity chain (legacy, unchained provenance, unknown or
    stripped); it cannot be verified. Unverified ``EventStore.load`` still works."""


class JournalAppendError(ValueError):
    """A chained append was refused before anything was written."""


class JournalConflictError(JournalAppendError):
    """The event's sequence is not the journal's next sequence (e.g. another writer won)."""


class JournalCheckpoint(BaseModel):
    """A trusted ``(sequence, digest)`` head commitment for one journal.

    Its value comes from storing a head *outside* the journal database (e.g. the value
    ``EventStore.append_chained`` returned), never from reading the database itself.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    integrity: str = Field(default=JOURNAL_INTEGRITY, pattern=r"^indubio\.journal-integrity/1$")
    simulation_id: str = Field(min_length=1)
    sequence: int = Field(ge=1, le=_MAX_U64)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def is_hex_digest(value: object) -> bool:
    return isinstance(value, str) and _HEX_DIGEST.fullmatch(value) is not None


def _lp(data: bytes) -> bytes:
    return len(data).to_bytes(8, "big") + data


def _identity_bytes(simulation_id: str) -> bytes:
    if not isinstance(simulation_id, str) or not simulation_id:
        raise ValueError("simulation_id must be a non-empty string")
    try:
        return simulation_id.encode("utf-8")
    except UnicodeEncodeError as error:  # lone surrogates
        raise ValueError("simulation_id is not encodable as UTF-8") from error


def canonical_event_bytes(event: TrialEvent) -> bytes:
    """``indubio.event-canonical/1`` bytes of a committed event (see module docstring)."""
    if type(event) is not TrialEvent:
        raise TypeError("canonical_event_bytes requires a TrialEvent")
    # ``warnings="error"``: an out-of-schema value (e.g. from ``model_construct``) is
    # refused instead of being encoded loosely or echoed in a serializer warning.
    document = event.model_dump(mode="json", warnings="error")
    return json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("utf-8")


def genesis_digest(simulation_id: str) -> str:
    return hashlib.sha256(GENESIS_DOMAIN + _lp(_identity_bytes(simulation_id))).hexdigest()


def link_digest(simulation_id: str, sequence: int, prev_digest: str, canonical: bytes) -> str:
    """``entry_n`` for canonical event bytes at ``sequence`` after ``prev_digest``."""
    if type(sequence) is not int or not 1 <= sequence <= _MAX_U64:
        raise ValueError("sequence must be an int in 1..2**64-1")
    if not is_hex_digest(prev_digest):
        raise ValueError("prev_digest must be 64 lowercase hex characters")
    if not isinstance(canonical, bytes):
        raise TypeError("canonical must be bytes")
    material = (
        LINK_DOMAIN
        + _lp(_identity_bytes(simulation_id))
        + sequence.to_bytes(8, "big")
        + bytes.fromhex(prev_digest)
        + _lp(canonical)
    )
    return hashlib.sha256(material).hexdigest()


def chain_heads(simulation_id: str, events: list[TrialEvent]) -> list[tuple[str, str]]:
    """``[(prev_n, entry_n), ...]`` for an in-memory history numbered ``1..n``."""
    links: list[tuple[str, str]] = []
    prev = genesis_digest(simulation_id)
    for expected, event in enumerate(events, start=1):
        if type(event) is not TrialEvent or event.sequence != expected:
            raise ValueError(f"History position {expected} is not TrialEvent sequence {expected}")
        entry = link_digest(simulation_id, expected, prev, canonical_event_bytes(event))
        links.append((prev, entry))
        prev = entry
    return links


__all__ = [
    "CANONICAL_EVENT_FIELDS",
    "CHAIN_DIGEST_ALGORITHM",
    "EVENT_CANONICALIZATION",
    "GENESIS_DOMAIN",
    "JOURNAL_INTEGRITY",
    "LINK_DOMAIN",
    "JournalAppendError",
    "JournalCheckpoint",
    "JournalConflictError",
    "JournalIntegrityError",
    "UnchainedJournalError",
    "canonical_event_bytes",
    "chain_heads",
    "genesis_digest",
    "is_hex_digest",
    "link_digest",
]
