"""Append-only SQLite event journal. Replay is deliberately explicit.

Scenario restoration lives in ``indubio.scenarios.restore``; this module only stores and
loads payloads and never interprets them.

Two kinds of journal share the ``events`` table, keyed by ``simulation_id``:

* **Unchained** (``append``/``load``/``load_keyed``): the original contract, unchanged.
  No tamper evidence. This covers both legacy unstamped journals and scenario journals
  with provenance.
* **Chained** (``append_chained``/``load_verified``, contract
  ``indubio.persistence.integrity``): a journal started with ``append_chained`` at
  sequence 1 additionally has one ``event_links`` row per event and one
  ``journal_heads`` row. Those two tables are created lazily, inside the first chained
  append's transaction, so opening, loading or restoring an existing database never
  changes its schema. An unchained journal is never chained retroactively.

``load``/``load_keyed`` also read chained journals but do **not** verify them.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from indubio.core.models import TrialEvent
from indubio.persistence.integrity import (
    JOURNAL_INTEGRITY,
    JournalAppendError,
    JournalCheckpoint,
    JournalConflictError,
    JournalIntegrityError,
    UnchainedJournalError,
    canonical_event_bytes,
    genesis_digest,
    is_hex_digest,
    link_digest,
)

_CHAIN_TABLES = frozenset({"journal_heads", "event_links"})


@dataclass(frozen=True)
class VerifiedJournal:
    """Events of a chained journal that passed ``EventStore.load_verified``.

    ``head`` is the stored head that verified; it is *not* independently trusted
    unless it equals a checkpoint the caller obtained outside the database.
    """

    simulation_id: str
    events: tuple[TrialEvent, ...]
    head: JournalCheckpoint


class EventStore:
    def __init__(self, path: str | Path) -> None:
        self.connection = sqlite3.connect(str(path))
        self.connection.execute(
            """CREATE TABLE IF NOT EXISTS events (
                simulation_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                payload TEXT NOT NULL,
                PRIMARY KEY(simulation_id, sequence)
            )"""
        )
        self.connection.commit()

    # --- unchained (original) contract ---------------------------------------------------

    def append(self, simulation_id: str, event: TrialEvent) -> None:
        """Insert one row (unchained). Refused for a chained journal (use
        ``append_chained``), so a chained journal never gains an unlinked row."""
        if not self.connection.in_transaction:
            # Take the write lock before the chained-journal check (no check-then-act race).
            self.connection.execute("BEGIN IMMEDIATE")
        with self.connection:
            if self._has_chain_rows(simulation_id):
                raise JournalAppendError(
                    "Journal is chained; use append_chained (an unlinked row would break it)"
                )
            self.connection.execute(
                "INSERT INTO events (simulation_id, sequence, payload) VALUES (?, ?, ?)",
                (simulation_id, event.sequence, event.model_dump_json()),
            )

    def load(self, simulation_id: str) -> list[TrialEvent]:
        rows = self.connection.execute(
            "SELECT payload FROM events WHERE simulation_id = ? ORDER BY sequence",
            (simulation_id,),
        ).fetchall()
        return [TrialEvent.model_validate_json(row[0]) for row in rows]

    def load_keyed(self, simulation_id: str) -> list[tuple[int, TrialEvent]]:
        """Like ``load``, but pairs each event with its stored ``sequence`` key (read-only).

        Used by restoration to check the row key against the payload's own sequence.
        """
        rows = self.connection.execute(
            "SELECT sequence, payload FROM events WHERE simulation_id = ? ORDER BY sequence",
            (simulation_id,),
        ).fetchall()
        return [(row[0], TrialEvent.model_validate_json(row[1])) for row in rows]

    # --- chained contract ----------------------------------------------------------------

    def append_chained(self, simulation_id: str, event: TrialEvent) -> JournalCheckpoint:
        """Append ``event`` to a chained journal and return the new head.

        One ``BEGIN IMMEDIATE`` transaction holds the database write lock while it reads
        the head, inserts the event and link rows and advances the head (compare-and-set
        on the old head); any failure rolls all of it back. ``event.sequence`` must be
        exactly the next sequence (``1`` starts a new chained journal, and only if the
        ``simulation_id`` has no rows at all): a concurrent writer that loses the race
        gets ``JournalConflictError`` instead of a fork or overwrite. Store the returned
        checkpoint outside this database if you want truncation/replacement detection.
        """
        if type(event) is not TrialEvent:
            raise TypeError("append_chained requires a TrialEvent")
        genesis = genesis_digest(simulation_id)  # validates the journal identity
        try:
            canonical = canonical_event_bytes(event)
            payload = canonical.decode("ascii")
            reparsed = TrialEvent.model_validate_json(payload)
            survives = canonical_event_bytes(reparsed) == canonical and reparsed == event
        except (ValidationError, ValueError, TypeError):
            # ``from None``: a serialization or validation error would echo event values.
            survives = False
        if not survives:
            raise JournalAppendError("Event does not survive the journal encoding")
        with self._write_transaction():
            self._create_chain_tables()
            try:
                heads = self.connection.execute(
                    "SELECT integrity, head_sequence, head_digest FROM journal_heads "
                    "WHERE simulation_id = ?",
                    (simulation_id,),
                ).fetchall()
                self.connection.execute(
                    "SELECT simulation_id, sequence, prev_digest, entry_digest "
                    "FROM event_links LIMIT 0"
                ).fetchall()
            except sqlite3.DatabaseError:
                raise JournalAppendError(
                    "Chain tables are malformed; refusing to extend them"
                ) from None
            if len(heads) > 1:
                raise JournalAppendError(
                    "Chained journal has more than one head; refusing to extend it"
                )
            head = heads[0] if heads else None
            last_event = self.connection.execute(
                "SELECT MAX(sequence) FROM events WHERE simulation_id = ?", (simulation_id,)
            ).fetchone()[0]
            if head is None:
                if last_event is not None or self._has_chain_rows(simulation_id):
                    raise JournalAppendError(
                        "Journal already has unchained rows; it is not chained retroactively"
                    )
                expected, prev = 1, genesis
            else:
                integrity, head_sequence, head_digest = head
                last_link = self.connection.execute(
                    "SELECT entry_digest FROM event_links "
                    "WHERE simulation_id = ? AND sequence = ?",
                    (simulation_id, head_sequence),
                ).fetchone()
                if (
                    integrity != JOURNAL_INTEGRITY
                    or type(head_sequence) is not int
                    or not is_hex_digest(head_digest)
                    or last_link is None
                    or last_link[0] != head_digest
                    or last_event != head_sequence
                ):
                    raise JournalAppendError(
                        "Chained journal head is inconsistent; refusing to extend it "
                        "(run load_verified)"
                    )
                expected, prev = head_sequence + 1, head_digest
            if event.sequence != expected:
                raise JournalConflictError(
                    f"Event sequence {event.sequence} is not the journal's next sequence "
                    f"{expected}"
                )
            entry = link_digest(simulation_id, expected, prev, canonical)
            # Every write must change exactly one row: a statement SQLite skips without
            # an error (e.g. a trigger's RAISE(IGNORE)) aborts the whole append.
            self._write_one_row(
                "INSERT INTO events (simulation_id, sequence, payload) VALUES (?, ?, ?)",
                (simulation_id, expected, payload),
            )
            self._write_one_row(
                "INSERT INTO event_links (simulation_id, sequence, prev_digest, entry_digest) "
                "VALUES (?, ?, ?, ?)",
                (simulation_id, expected, prev, entry),
            )
            if head is None:
                self._write_one_row(
                    "INSERT INTO journal_heads "
                    "(simulation_id, integrity, head_sequence, head_digest) VALUES (?, ?, ?, ?)",
                    (simulation_id, JOURNAL_INTEGRITY, expected, entry),
                )
            else:
                # Compare-and-set on the old head; under the write lock the head cannot
                # move, so zero rows can only mean a skipped write.
                self._write_one_row(
                    "UPDATE journal_heads SET head_sequence = ?, head_digest = ? "
                    "WHERE simulation_id = ? AND head_sequence = ? AND head_digest = ?",
                    (expected, entry, simulation_id, head[1], head[2]),
                )
            # Read back before committing: a trigger may have undone or rewritten a row
            # even though every statement reported one changed row.
            self._confirm_append(simulation_id, expected, payload, prev, entry)
        return JournalCheckpoint(simulation_id=simulation_id, sequence=expected, digest=entry)

    def is_chained(self, simulation_id: str) -> bool:
        """Whether any chain row (head or link) exists for ``simulation_id`` (read-only).

        ``False`` for legacy, unchained, unknown and fully stripped journals alike. A
        point-in-time answer: to classify *and* read consistently, use
        ``load_for_restore``.
        """
        try:
            return self._has_chain_rows(simulation_id)
        except sqlite3.DatabaseError:
            raise JournalIntegrityError("Chain tables are malformed") from None

    def load_verified(
        self,
        simulation_id: str,
        checkpoint: JournalCheckpoint | None = None,
        *,
        exact_head: bool = False,
    ) -> VerifiedJournal:
        """Read and verify a chained journal from one read snapshot; never writes.

        Raises ``UnchainedJournalError`` if the journal has no chain and
        ``JournalIntegrityError`` for any missing, malformed or mismatched row, chain
        field, head, chain table or checkpoint. With ``checkpoint`` the journal must
        contain it (same digest at that sequence); with ``exact_head`` its head must
        equal it.
        """
        genesis_digest(simulation_id)  # validates the journal identity
        checkpoint = _checked_checkpoint(simulation_id, checkpoint, exact_head)
        chained, heads, links, rows = self._read_journal(simulation_id, unchained_rows=False)
        if not chained:
            raise UnchainedJournalError("Journal has no integrity chain")
        return _verify(simulation_id, heads, links, rows, checkpoint, exact_head)

    def load_for_restore(
        self,
        simulation_id: str,
        checkpoint: JournalCheckpoint | None = None,
        *,
        exact_head: bool = False,
    ) -> VerifiedJournal | list[tuple[int, TrialEvent]]:
        """Classify and read a journal from **one** read snapshot (read-only).

        A chained journal, or any journal when ``checkpoint`` is given, is verified as in
        ``load_verified`` and returned as a ``VerifiedJournal``; an unchained one is
        returned unverified as ``load_keyed`` would. Doing both in one snapshot means a
        journal another connection chains concurrently is never read unverified.
        """
        checkpoint = _checked_checkpoint(simulation_id, checkpoint, exact_head)
        chained, heads, links, rows = self._read_journal(
            simulation_id, unchained_rows=checkpoint is None
        )
        if chained or checkpoint is not None:
            if not chained:
                raise UnchainedJournalError("Journal has no integrity chain")
            return _verify(simulation_id, heads, links, rows, checkpoint, exact_head)
        return [(row[0], TrialEvent.model_validate_json(row[1])) for row in rows]

    def close(self) -> None:
        self.connection.close()

    # --- internals -------------------------------------------------------------------------

    @contextmanager
    def _write_transaction(self) -> Iterator[None]:
        """Chained-append transaction. Any SQLite error (lock timeout at ``BEGIN``, a
        failed statement, a failed ``COMMIT``) rolls everything back and surfaces as
        ``JournalAppendError`` naming only the SQLite error code, never driver text."""
        try:
            busy = self.connection.in_transaction  # raises on a closed connection
            if not busy:
                self.connection.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as error:
            raise _write_failure(error) from None
        if busy:
            raise JournalAppendError(
                "EventStore connection has an open transaction; chained appends own theirs"
            )
        try:
            # A BEGIN that SQLite skipped (e.g. an authorizer returning SQLITE_IGNORE)
            # would let every write autocommit on its own: refuse before any write.
            if not self.connection.in_transaction:
                raise JournalAppendError("Journal transaction did not start; nothing was appended")
            yield
            # Inside the handler: a failed COMMIT (e.g. SQLITE_BUSY while a reader holds
            # its lock) must not leave the writes pending for a later commit.
            self.connection.commit()
            if self.connection.in_transaction:  # COMMIT skipped: never return a checkpoint
                raise JournalAppendError("Journal transaction did not commit; nothing was appended")
        except sqlite3.Error as error:
            self._end_transaction()
            raise _write_failure(error) from None
        except BaseException:
            self._end_transaction()
            raise

    def _confirm_append(
        self, simulation_id: str, sequence: int, payload: str, prev: str, entry: str
    ) -> None:
        connection = self.connection
        stored = (
            connection.execute(
                "SELECT payload FROM events WHERE simulation_id = ? AND sequence = ?",
                (simulation_id, sequence),
            ).fetchall(),
            connection.execute(
                "SELECT MAX(sequence) FROM events WHERE simulation_id = ?", (simulation_id,)
            ).fetchall(),
            connection.execute(
                "SELECT prev_digest, entry_digest FROM event_links "
                "WHERE simulation_id = ? AND sequence = ?",
                (simulation_id, sequence),
            ).fetchall(),
            connection.execute(
                "SELECT MAX(sequence) FROM event_links WHERE simulation_id = ?",
                (simulation_id,),
            ).fetchall(),
            connection.execute(
                "SELECT integrity, head_sequence, head_digest FROM journal_heads "
                "WHERE simulation_id = ?",
                (simulation_id,),
            ).fetchall(),
        )
        expected = (
            [(payload,)], [(sequence,)], [(prev, entry)], [(sequence,)],
            [(JOURNAL_INTEGRITY, sequence, entry)],
        )
        if stored != expected:
            raise JournalAppendError(
                "Journal rows changed during the append (e.g. by a trigger); nothing was "
                "appended"
            )

    def _write_one_row(self, sql: str, parameters: tuple) -> None:
        if self.connection.execute(sql, parameters).rowcount != 1:
            raise JournalAppendError("Journal write was skipped; nothing was appended")

    def _end_transaction(self) -> bool:
        """Roll back. If the transaction cannot be ended (e.g. ``ROLLBACK`` itself fails),
        close the connection, which discards the uncommitted transaction, so a later
        ``commit`` can never persist it or reuse a stale snapshot. Returns whether the
        connection is still open and outside a transaction."""
        try:
            self.connection.rollback()
            if not self.connection.in_transaction:
                return True
        except sqlite3.Error:
            pass
        try:
            self.connection.close()
        except sqlite3.Error:  # pragma: no cover - nothing more can be done
            pass
        return False

    @contextmanager
    def _read_snapshot(self) -> Iterator[None]:
        """One consistent read view across tables; reuses a caller's open transaction.

        A failure to open the snapshot (closed connection, lock, authorizer) is a
        ``JournalIntegrityError`` naming only the SQLite error code: nothing was read.
        """
        try:
            reuse = self.connection.in_transaction  # raises on a closed connection
            if not reuse:
                self.connection.execute("BEGIN")
        except sqlite3.Error as error:
            raise _read_failure(error) from None
        if reuse:
            yield
            return
        completed = False
        try:
            yield
            completed = True
        finally:
            # Read-only: nothing to keep. A body failure is reported as is; a snapshot
            # that could not be ended fails an otherwise successful read.
            if not self._end_transaction() and completed:
                raise JournalIntegrityError(
                    "Journal read snapshot could not be ended; the store connection was "
                    "closed"
                )

    def _read_journal(
        self, simulation_id: str, *, unchained_rows: bool
    ) -> tuple[bool, list, list, list]:
        """``(chained, heads, links, rows)`` from one read snapshot.

        Event rows of an unchained journal are read only if ``unchained_rows`` (and then
        exactly as ``load_keyed`` reads them); a chained journal's rows always are, and
        any SQLite error reading them is a ``JournalIntegrityError``.
        """
        with self._read_snapshot():
            try:
                chained = self._has_chain_rows(simulation_id)
                if chained and self._chain_tables() != _CHAIN_TABLES:
                    raise JournalIntegrityError("Chained journal is missing a chain table")
                heads = links = []
                if chained:
                    heads = self.connection.execute(
                        "SELECT integrity, head_sequence, head_digest FROM journal_heads "
                        "WHERE simulation_id = ?",
                        (simulation_id,),
                    ).fetchall()
                    links = self.connection.execute(
                        "SELECT sequence, prev_digest, entry_digest FROM event_links "
                        "WHERE simulation_id = ? ORDER BY sequence",
                        (simulation_id,),
                    ).fetchall()
            except sqlite3.DatabaseError:
                raise JournalIntegrityError("Chain tables are malformed") from None
            if not chained and not unchained_rows:
                return False, [], [], []
            query = (
                "SELECT sequence, payload FROM events WHERE simulation_id = ? ORDER BY sequence"
            )
            if not chained:
                return False, [], [], self.connection.execute(query, (simulation_id,)).fetchall()
            try:
                rows = self.connection.execute(query, (simulation_id,)).fetchall()
            except sqlite3.DatabaseError:
                # e.g. undecodable TEXT; the driver message may echo payload bytes.
                raise JournalIntegrityError("Event rows are unreadable") from None
        return chained, heads, links, rows

    def _chain_tables(self) -> frozenset[str]:
        return frozenset(
            row[0]
            for row in self.connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('journal_heads', 'event_links')"
            )
        )

    def _has_chain_rows(self, simulation_id: str) -> bool:
        # Each table independently: a journal that lost one chain table is still chained.
        return any(
            self.connection.execute(
                f"SELECT 1 FROM {table} WHERE simulation_id = ? LIMIT 1", (simulation_id,)
            ).fetchone() is not None
            for table in sorted(self._chain_tables())
        )

    def _create_chain_tables(self) -> None:
        self.connection.execute(
            """CREATE TABLE IF NOT EXISTS journal_heads (
                simulation_id TEXT NOT NULL PRIMARY KEY,
                integrity TEXT NOT NULL,
                head_sequence INTEGER NOT NULL,
                head_digest TEXT NOT NULL
            )"""
        )
        self.connection.execute(
            """CREATE TABLE IF NOT EXISTS event_links (
                simulation_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                prev_digest TEXT NOT NULL,
                entry_digest TEXT NOT NULL,
                PRIMARY KEY(simulation_id, sequence)
            )"""
        )


def _sqlite_code(error: sqlite3.Error) -> str:
    return getattr(error, "sqlite_errorname", None) or type(error).__name__


def _write_failure(error: sqlite3.Error) -> JournalAppendError:
    return JournalAppendError(
        f"Journal write failed ({_sqlite_code(error)}); nothing was appended"
    )


def _read_failure(error: sqlite3.Error) -> JournalIntegrityError:
    return JournalIntegrityError(
        f"Journal could not be read ({_sqlite_code(error)}); nothing was verified"
    )


def _checked_checkpoint(
    simulation_id: str, checkpoint: JournalCheckpoint | None, exact_head: bool
) -> JournalCheckpoint | None:
    if checkpoint is None:
        if exact_head:
            raise ValueError("exact_head requires a checkpoint")
        return None
    if type(checkpoint) is not JournalCheckpoint:
        raise TypeError("checkpoint must be a JournalCheckpoint")
    try:
        checkpoint = JournalCheckpoint.model_validate(checkpoint.model_dump(warnings=False))
    except (ValidationError, ValueError, TypeError):
        # ``from None``: the validation error would echo the rejected values.
        raise JournalIntegrityError("Checkpoint is malformed") from None
    if checkpoint.simulation_id != simulation_id:
        raise JournalIntegrityError("Checkpoint belongs to a different journal")
    return checkpoint


def _verify(
    simulation_id: str,
    heads: list,
    links: list,
    rows: list,
    checkpoint: JournalCheckpoint | None,
    exact_head: bool,
) -> VerifiedJournal:
    """Verify rows read by ``EventStore._read_journal``. Error messages and their
    tracebacks carry sequence numbers only, never payload content."""
    genesis = genesis_digest(simulation_id)
    if len(heads) != 1:
        raise JournalIntegrityError(
            "Chained journal head is missing" if not heads
            else "Chained journal has more than one head"
        )
    integrity, head_sequence, head_digest = heads[0]
    if integrity != JOURNAL_INTEGRITY:
        raise JournalIntegrityError("Journal head has an unsupported integrity version")
    if type(head_sequence) is not int or head_sequence < 1 or not is_hex_digest(head_digest):
        raise JournalIntegrityError("Journal head is malformed")
    # Counts first: the stored head is untrusted and must not size any allocation.
    if len(rows) != head_sequence:
        raise JournalIntegrityError(
            "Event rows are not exactly the sequences 1..head (missing, extra or "
            "non-integer rows)"
        )
    if len(links) != head_sequence:
        raise JournalIntegrityError("Chain links are not exactly the sequences 1..head")
    for expected, (row, link) in enumerate(zip(rows, links, strict=True), start=1):
        if type(row[0]) is not int or row[0] != expected:
            raise JournalIntegrityError(
                "Event rows are not exactly the sequences 1..head (missing, extra or "
                "non-integer rows)"
            )
        if type(link[0]) is not int or link[0] != expected:
            raise JournalIntegrityError("Chain links are not exactly the sequences 1..head")
    events: list[TrialEvent] = []
    prev = genesis
    for (sequence, payload), (_, stored_prev, stored_entry) in zip(rows, links, strict=True):
        if not is_hex_digest(stored_prev) or not is_hex_digest(stored_entry):
            raise JournalIntegrityError(f"Chain link {sequence} is malformed")
        if stored_prev != prev:
            raise JournalIntegrityError(f"Chain link {sequence} does not follow its parent")
        if not isinstance(payload, str):
            raise JournalIntegrityError(f"Event {sequence} payload is not text")
        try:
            event = TrialEvent.model_validate_json(payload)
            canonical = canonical_event_bytes(event)
        except (ValidationError, ValueError, TypeError):
            # ``from None``: the validation error would echo the rejected payload.
            raise JournalIntegrityError(f"Event {sequence} payload is malformed") from None
        if canonical != payload.encode("utf-8"):
            raise JournalIntegrityError(f"Event {sequence} payload is not canonical")
        if event.sequence != sequence:
            raise JournalIntegrityError(
                f"Event row {sequence} holds payload sequence {event.sequence}"
            )
        entry = link_digest(simulation_id, sequence, prev, canonical)
        if entry != stored_entry:
            raise JournalIntegrityError(f"Chain link {sequence} digest does not match")
        events.append(event)
        prev = entry
    if prev != head_digest:
        raise JournalIntegrityError("Journal head digest does not match the chain")
    stored_head = JournalCheckpoint(
        simulation_id=simulation_id, sequence=head_sequence, digest=head_digest
    )
    if checkpoint is not None:
        if checkpoint.sequence > head_sequence:
            raise JournalIntegrityError(
                f"Journal ends at {head_sequence}, before trusted checkpoint "
                f"{checkpoint.sequence} (truncated or rolled back)"
            )
        if links[checkpoint.sequence - 1][2] != checkpoint.digest:
            raise JournalIntegrityError(
                f"Journal digest at sequence {checkpoint.sequence} differs from the "
                "trusted checkpoint (rewritten or replaced)"
            )
        if exact_head and checkpoint.sequence != head_sequence:
            raise JournalIntegrityError(
                f"Journal head {head_sequence} is not the trusted head {checkpoint.sequence}"
            )
    return VerifiedJournal(simulation_id=simulation_id, events=tuple(events), head=stored_head)


__all__ = ["EventStore", "VerifiedJournal"]
