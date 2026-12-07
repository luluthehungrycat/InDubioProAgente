# Journal integrity (`indubio.journal-integrity/1`)

**Status:** implemented, offline, Phase 1. An unkeyed, tamper-*evident* hash chain over the SQLite event journal. It is not a signature, not access control and not proof of authorship. Code: `indubio.persistence.integrity` (pure contract) and `indubio.persistence.sqlite.EventStore` (storage).

## Three kinds of journal

| Journal | Written with | `restore_from_store` | `load_verified` |
|---|---|---|---|
| **Legacy unstamped** (direct engines, pre-provenance payloads) | `append` | `LegacyJournalError` (load-only, unchanged) | `UnchainedJournalError` |
| **Unchained provenance** (scenario engines, before or without chaining) | `append` | restores by regenerate-and-compare, **unverified**, unchanged | `UnchainedJournalError` |
| **Chained** | `append_chained` from sequence 1 | verifies the chain first, then regenerate-and-compare | verified events + stored head |

Nothing is migrated or blessed retroactively: `append_chained` refuses a `simulation_id` that already has rows, and plain `append` refuses a chained journal. To chain an existing history you must record it as a *new* journal; that only attests what was chained from then on, not the original. Chaining does not change restore eligibility: a chained direct-engine journal is still `LegacyJournalError` for scenario restore.

## Usage

```python
from indubio.core.models import Mode, MovePhase, Phase, Proposal
from indubio.persistence.sqlite import EventStore
from indubio.scenarios import load_bundled_manifest, restore_from_store
from indubio.scenarios.demo import run_floor_demo

store = EventStore("journal.sqlite3")
for event in run_floor_demo(Mode.STRICT).events:
    head = store.append_chained("demo-1", event)   # JournalCheckpoint(sequence, digest)
trusted = head  # keep this OUTSIDE the database (config, separate file, printout, ...)

verified = store.load_verified("demo-1", trusted, exact_head=True)  # read-only
engine = restore_from_store(store, "demo-1", load_bundled_manifest(), checkpoint=trusted)
next_event = engine.propose(Proposal(actor_id="judge", action=MovePhase(destination=Phase.JUDGMENT)))
trusted = store.append_chained("demo-1", next_event)  # continue the same chain
```

- `append_chained(simulation_id, event) -> JournalCheckpoint`: `event.sequence` must be exactly the next sequence; one `BEGIN IMMEDIATE` transaction holds the SQLite write lock while it reads the head, inserts the event and link rows and advances the head (compare-and-set), and rolls all of it back on any failure. A concurrent writer that loses the race gets `JournalConflictError` (no fork, no overwrite); any SQLite failure inside the append (a lock not obtained within the connection's busy timeout, sqlite3 default 5 s, a failed statement or `COMMIT`, malformed chain tables) gets `JournalAppendError` naming only the SQLite error code. If a failed transaction cannot even be rolled back, the store closes its connection (SQLite then discards the pending rows), so a later `commit` can never persist them. Every insert and the head update must change exactly one row; a write SQLite skips without an error (e.g. a trigger's `RAISE(IGNORE)`) aborts the append with `JournalAppendError`. All of these leave no rows, and no error message or chained cause echoes event payload values. It refuses to run inside a caller's open transaction on the store connection.
- `load_verified(simulation_id, checkpoint=None, *, exact_head=False) -> VerifiedJournal`: reads all three tables in one read transaction, never writes, and raises `JournalIntegrityError` (or `UnchainedJournalError`) for any missing, extra, reordered, malformed or mismatched event row, link, head or checkpoint. A read that cannot start (closed connection, lock, authorizer) is also a `JournalIntegrityError`, naming only the SQLite error code. A malformed checkpoint is a `JournalIntegrityError` too, and a read snapshot that cannot be ended closes the connection and fails the read. Error messages carry sequence numbers, never payload content.
- `checkpoint` is a **prefix** commitment: the journal must contain that `(sequence, digest)`; it may have grown since. `exact_head=True` requires the head to equal it.
- `restore_from_store(..., checkpoint=None, exact_head=False)` verifies whenever the journal has any chain row or a checkpoint is passed; failure is `IntegrityRestoreError` (a `RestoreError`) and no engine. With a checkpoint, an unchained or stripped journal fails too.
- `load_for_restore(...)` classifies and reads in one snapshot (verified `VerifiedJournal` if chained or a checkpoint is given, else unverified keyed rows); `restore_from_store` uses it, so a journal chained concurrently is never replayed unverified.
- `load`/`load_keyed` still read chained journals, **unverified**.

Storage: the existing `events` table (chained payloads are the canonical bytes below), plus `event_links(simulation_id, sequence, prev_digest, entry_digest)` and `journal_heads(simulation_id, integrity, head_sequence, head_digest)`. The two new tables are created lazily inside the first chained append's transaction, so opening, loading, verifying or restoring an existing database never changes its schema.

## Exact representation

**Canonical event bytes** (`indubio.event-canonical/1`): `json.dumps(event.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")`. Non-ASCII is escaped as `\uXXXX` (astral characters as UTF-16 surrogate pairs); strings are not normalized or trimmed (NFC `café` and NFD `café` differ); an absent `scenario` stays absent. The stored payload must be byte-identical to the re-canonicalized parsed event, so extra keys, whitespace or alternative spellings are refused. The encoding is pinned to the `TrialEvent` field list; a model change needs a new integrity version.

**Chain** (SHA-256; `lp(x) = uint64_be(len(x)) || x`; `id = utf8(simulation_id)`, non-empty):

```text
genesis = SHA256("indubio.journal-genesis/1\x00" || lp(id))
entry_n = SHA256("indubio.journal-link/1\x00" || lp(id) || uint64_be(n) || prev_n || lp(canonical_n))
prev_1 = genesis;  prev_n = entry_{n-1};  head = (n, entry_n)
```

Digests are hashed as raw 32 bytes and stored as 64 lowercase hex characters.

**Test vectors** (pinned in `tests/test_journal_integrity.py`): a direct engine with actor `d` (defendant) proposes `Speak("Straße café café 😀")` (second "café" in NFD) and then a `MovePhase(evidence)` that is rejected (`AUTH_PHASE`), in strict mode, journal `vector-journal`:

```text
canonical_1 (exact ASCII bytes) = {"accepted":true,"actor_id":"d","findings":[],"metadata":{"mode":"strict","ruleset":"de-criminal-demo-unvalidated","ruleset_validation":"unvalidated_demonstrator","ruleset_version":"0.2.0-demo"},"phase_after":"opening","phase_before":"opening","proposal":{"action":{"kind":"speak","text":"Stra\u00dfe caf\u00e9 cafe\u0301 \ud83d\ude00"},"actor_id":"d"},"sequence":1}
genesis     = e19a1f150375a88092bbfe46296b6a8b87c96ec7ca00c8a223889009df79428d
entry_1     = 00acd5eb52707e84e5700adfc6379414c10c4858f734239a4fcd302bbe88be2d
entry_2     = 45daf3c6f9fa35919fac5d15cb8009bcbfec216e8fd4fcead8fe2f17b9d07a2e
genesis("Gerichtsverfahren-äöü") = 1218feef04b8f18553166ed7cddb1edcd7ce8b9e4e9f9ba7509a28a6983e399f
```

## What verification proves, and what it does not

Proves: the stored rows form one unbroken chain from this journal's genesis to its stored head; each event's canonical bytes, position and journal identity are bound into it; and, given a checkpoint obtained independently of the database, the journal contains (or with `exact_head` ends at) that trusted head. Editing, reordering, inserting, deleting or renumbering rows, or editing chain fields, is detected.

Does **not** prove:
- **Authenticity.** The chain is unkeyed. Anyone who can write the database can recompute a fully consistent replacement, truncate the tail and rewrite the head, or delete all chain rows so the journal looks unchained (a downgrade). Without a checkpoint stored outside the database, none of this is detectable; the tests demonstrate each case.
- That a checkpoint is trustworthy: it is only as good as where you kept it. A head read back from the same database proves nothing.
- Legal or procedural correctness, or authorship of events. Restoration still regenerates every event against the manifest; a validly chained journal the manifest cannot regenerate is still refused.
- Protection against code running **inside the process** on the store's connection. SQLite connection hooks (authorizers, custom functions, progress handlers) can hide tables, skip statements or alter results, so they are trusted, like the Python process itself. Tamper evidence covers the database *file*. `append_chained` still confirms that its transaction started and committed, that each write changed exactly one row, and, before committing, that the new event, link and head read back exactly as written (so a trigger in the file that undoes or rewrites them aborts the append). A trigger that changes *other* rows is not detected at append time but fails `load_verified`.
- Confidentiality. Digests are unsalted over journal content (which includes the scenario setup digest); like the rest of the journal they are trusted audit data and are never projected to actors.

Not implemented: keyed MACs or signatures, external anchoring, chain export/import, migration of existing journals, WAL/journal-mode tuning, multi-process stress beyond the tests.
