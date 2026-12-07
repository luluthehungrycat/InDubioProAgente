"""Tamper-evident chained SQLite journal (``indubio.journal-integrity/1``).

Synthetic actors and records only; the procedural rules are an unvalidated demonstrator.
"""

import hashlib
import json
import sqlite3
import threading
import warnings

import pytest

from indubio.core.engine import SimulationEngine
from indubio.core.models import (
    Actor,
    Mode,
    MovePhase,
    Phase,
    Proposal,
    RequestFloor,
    Role,
    Speak,
    SubmitEvidence,
    TrialEvent,
)
from indubio.persistence.integrity import (
    CANONICAL_EVENT_FIELDS,
    JOURNAL_INTEGRITY,
    JournalAppendError,
    JournalCheckpoint,
    JournalConflictError,
    JournalIntegrityError,
    UnchainedJournalError,
    canonical_event_bytes,
    chain_heads,
    genesis_digest,
    link_digest,
)
from indubio.persistence.sqlite import EventStore, VerifiedJournal
from indubio.scenarios import (
    IntegrityRestoreError,
    LegacyJournalError,
    RestoreError,
    build_engine,
    load_bundled_manifest,
    restore_from_store,
)
from indubio.scenarios.demo import (
    FLOOR_DEMO_SCRIPT,
    INTERRUPT_DEMO_SCRIPT,
    SCENARIO_DEMO_SCRIPT,
    run_floor_demo,
    run_interrupt_demo,
    run_scenario_demo,
)

VIEWERS = ["judge", "pros", "def", "acc", "wit", "obs"]
SIM = "case-1"
DEMOS = {
    "scenario": (run_scenario_demo, SCENARIO_DEMO_SCRIPT, None),
    "floor": (run_floor_demo, FLOOR_DEMO_SCRIPT, "demo-floor-fifo-unvalidated"),
    "interrupt": (run_interrupt_demo, INTERRUPT_DEMO_SCRIPT, "demo-floor-fifo-unvalidated"),
}
NEXT = Proposal(actor_id="judge", action=MovePhase(destination=Phase.JUDGMENT))


def vector_events() -> list[TrialEvent]:
    """Direct engine (no provenance): one accepted Unicode speech, one rejected move."""
    engine = SimulationEngine([Actor(actor_id="d", role=Role.DEFENDANT, display_name="D")])
    # NFC "café" and NFD "café" stay distinct; astral emoji; German sharp s.
    engine.propose(Proposal(actor_id="d", action=Speak(
        text="Straße café café \U0001F600")))
    engine.propose(Proposal(actor_id="d", action=MovePhase(destination=Phase.EVIDENCE)))
    return engine.events


def chained(path, events, simulation_id=SIM) -> tuple[EventStore, list[JournalCheckpoint]]:
    store = EventStore(path)
    heads = [store.append_chained(simulation_id, event) for event in events]
    return store, heads


def db_state(path) -> tuple:
    """Schema and every row of every table, read through an independent connection."""
    connection = sqlite3.connect(str(path))
    try:
        schema = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
        tables = [row[1] for row in schema if row[0] == "table"]
        data = {t: sorted(connection.execute(f"SELECT * FROM {t}").fetchall(), key=repr) for t in tables}
    finally:
        connection.close()
    return schema, data


def raw(store, sql, *args):
    with store.connection:
        store.connection.execute(sql, args)


# --- contract vectors ------------------------------------------------------------------

VECTOR_CANONICAL = [
    ('{"accepted":true,"actor_id":"d","findings":[],"metadata":{"mode":"strict",'
    '"ruleset":"de-criminal-demo-unvalidated","ruleset_validation":"unvalidated_demonstrator",'
    '"ruleset_version":"0.2.0-demo"},"phase_after":"opening","phase_before":"opening",'
    '"proposal":{"action":{"kind":"speak",'
    '"text":"Stra\\u00dfe caf\\u00e9 cafe\\u0301 \\ud83d\\ude00"},"actor_id":"d"},'
    '"sequence":1}'),
    ('{"accepted":false,"actor_id":"d","findings":[{"description":"Only a judge can direct '
    'phase transitions","rule_id":"AUTH_PHASE","severity":"security","status":"potential"}],'
    '"metadata":{"mode":"strict","ruleset":"de-criminal-demo-unvalidated",'
    '"ruleset_validation":"unvalidated_demonstrator","ruleset_version":"0.2.0-demo"},'
    '"phase_after":"opening","phase_before":"opening","proposal":{"action":'
    '{"destination":"evidence","kind":"move_phase"},"actor_id":"d"},"sequence":2}'),
]
VECTOR_GENESIS = "e19a1f150375a88092bbfe46296b6a8b87c96ec7ca00c8a223889009df79428d"
VECTOR_ENTRIES = [
    "00acd5eb52707e84e5700adfc6379414c10c4858f734239a4fcd302bbe88be2d",
    "45daf3c6f9fa35919fac5d15cb8009bcbfec216e8fd4fcead8fe2f17b9d07a2e",
]


def test_canonical_event_bytes_vector_with_unicode():
    events = vector_events()
    assert [canonical_event_bytes(e).decode("ascii") for e in events] == VECTOR_CANONICAL
    # ASCII-only, round-trips to the identical event, no "scenario" key when absent.
    for event, text in zip(events, VECTOR_CANONICAL, strict=True):
        assert TrialEvent.model_validate_json(text) == event
        assert "scenario" not in json.loads(text)


def test_chain_digest_vectors_and_independent_reimplementation():
    events = vector_events()
    assert genesis_digest("vector-journal") == VECTOR_GENESIS
    assert chain_heads("vector-journal", events) == [
        (VECTOR_GENESIS, VECTOR_ENTRIES[0]), (VECTOR_ENTRIES[0], VECTOR_ENTRIES[1])]

    # Independent implementation of the documented layout (docs/JOURNAL_INTEGRITY.md).
    def lp(data: bytes) -> bytes:
        return len(data).to_bytes(8, "big") + data

    ident = lp(b"vector-journal")
    prev = hashlib.sha256(b"indubio.journal-genesis/1\x00" + ident).digest()
    assert prev.hex() == VECTOR_GENESIS
    for n, text in enumerate(VECTOR_CANONICAL, start=1):
        prev = hashlib.sha256(b"indubio.journal-link/1\x00" + ident + n.to_bytes(8, "big")
                              + prev + lp(text.encode("ascii"))).digest()
        assert prev.hex() == VECTOR_ENTRIES[n - 1]


def test_unicode_identity_vector_and_no_normalization():
    assert genesis_digest("Gerichtsverfahren-äöü") == (
        "1218feef04b8f18553166ed7cddb1edcd7ce8b9e4e9f9ba7509a28a6983e399f")
    # NFC and NFD journal identities are different journals.
    assert genesis_digest("café") != genesis_digest("café")
    nfc, nfd = (vector_events()[0].model_copy(deep=True) for _ in range(2))
    nfc.proposal.action.text = "café"
    nfd.proposal.action.text = "café"
    assert canonical_event_bytes(nfc) != canonical_event_bytes(nfd)
    with pytest.raises(ValueError):
        genesis_digest("lone-\ud800")
    with pytest.raises(ValueError):
        genesis_digest("")


def test_domain_separation_binds_identity_sequence_and_parent():
    canonical = canonical_event_bytes(vector_events()[0])
    base = link_digest("a", 1, VECTOR_GENESIS, canonical)
    assert base != link_digest("b", 1, VECTOR_GENESIS, canonical)
    assert base != link_digest("a", 2, VECTOR_GENESIS, canonical)
    assert base != link_digest("a", 1, VECTOR_ENTRIES[0], canonical)
    assert base != hashlib.sha256(canonical).hexdigest()
    with pytest.raises(ValueError):
        link_digest("a", 0, VECTOR_GENESIS, canonical)
    with pytest.raises(ValueError):
        link_digest("a", 1, VECTOR_GENESIS.upper(), canonical)


def test_canonicalization_is_pinned_to_trial_event_fields():
    # A new TrialEvent field must come with a new, explicit integrity version.
    assert tuple(TrialEvent.model_fields) == CANONICAL_EVENT_FIELDS


def test_store_writes_the_vector_chain(tmp_path):
    store, heads = chained(tmp_path / "v.sqlite", vector_events(), "vector-journal")
    assert [h.digest for h in heads] == VECTOR_ENTRIES
    assert heads[-1] == JournalCheckpoint(
        simulation_id="vector-journal", sequence=2, digest=VECTOR_ENTRIES[1])
    assert store.connection.execute(
        "SELECT payload FROM events ORDER BY sequence").fetchall() == [
        (text,) for text in VECTOR_CANONICAL]
    assert store.connection.execute(
        "SELECT sequence, prev_digest, entry_digest FROM event_links ORDER BY sequence"
    ).fetchall() == [(1, VECTOR_GENESIS, VECTOR_ENTRIES[0]),
                     (2, VECTOR_ENTRIES[0], VECTOR_ENTRIES[1])]
    assert store.connection.execute("SELECT * FROM journal_heads").fetchall() == [
        ("vector-journal", JOURNAL_INTEGRITY, 2, VECTOR_ENTRIES[1])]
    store.close()


# --- complete append / load / replay / restore-then-continue -------------------------


@pytest.mark.parametrize("mode", [Mode.STRICT, Mode.REALISTIC])
@pytest.mark.parametrize("demo", sorted(DEMOS))
def test_chained_round_trip_restore_and_continue(tmp_path, demo, mode):
    run, script, floor = DEMOS[demo]
    original = run(mode)
    events = original.events
    assert any(e.accepted for e in events) and any(not e.accepted for e in events)
    if floor:
        kinds = {e.proposal.action.kind for e in events}
        assert {"request_floor", "advance_floor"} <= kinds
        if demo == "interrupt":
            assert {"request_interrupt", "respond_to_interrupt"} <= kinds

    store, heads = chained(tmp_path / "j.sqlite", events)
    assert [h.sequence for h in heads] == list(range(1, len(events) + 1))
    verified = store.load_verified(SIM, heads[-1], exact_head=True)
    assert isinstance(verified, VerifiedJournal)
    assert list(verified.events) == events and verified.head == heads[-1]
    assert store.load(SIM) == events  # unverified legacy reader still works
    assert store.is_chained(SIM)

    restored = restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=heads[-1])
    assert restored.events == events and restored.phase == original.phase
    assert restored.floor == original.floor
    for viewer in VIEWERS:
        assert restored.perspective(viewer) == original.perspective(viewer)

    # Restore from a verified prefix, continue through the restored engine, keep chaining.
    cut = len(events) // 2
    store2, prefix_heads = chained(tmp_path / "cut.sqlite", events[:cut])
    resumed = restore_from_store(store2, SIM, load_bundled_manifest(), mode=mode,
                                 floor_rules=floor, checkpoint=prefix_heads[-1])
    tail_heads = [store2.append_chained(SIM, resumed.propose(p)) for p in script[cut:]]
    tail_heads.append(store2.append_chained(SIM, resumed.propose(NEXT)))
    reference = run(mode)
    reference.propose(NEXT)
    assert resumed.events == reference.events
    final = store2.load_verified(SIM, prefix_heads[-1])  # still extends the old head
    assert list(final.events) == reference.events and final.head == tail_heads[-1]
    assert chain_heads(SIM, reference.events)[-1][1] == tail_heads[-1].digest
    store.close()
    store2.close()


@pytest.mark.parametrize("name", ["scenario_demo_strict", "scenario_demo_realistic",
                                  "floor_demo_strict", "floor_demo_realistic"])
def test_frozen_base_fixtures_chain_and_restore(tmp_path, name):
    from pathlib import Path

    lines = (Path(__file__).parent / "fixtures" / f"base547bc4b_{name}.jsonl").read_text()
    history = [TrialEvent.model_validate_json(line) for line in lines.splitlines()]
    store, heads = chained(tmp_path / "f.sqlite", history)
    restored = restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=heads[-1],
                                  exact_head=True)
    assert restored.events == history
    store.close()


def test_independent_journals_share_a_database_but_not_a_chain(tmp_path):
    events = run_scenario_demo(Mode.STRICT).events
    store, heads_a = chained(tmp_path / "j.sqlite", events, "journal-a")
    heads_b = [store.append_chained("journal-b", e) for e in events]
    assert all(a.digest != b.digest for a, b in zip(heads_a, heads_b, strict=True))
    raw(store, "UPDATE event_links SET entry_digest = ? WHERE simulation_id = 'journal-a' "
               "AND sequence = 3", "0" * 64)
    with pytest.raises(JournalIntegrityError):
        store.load_verified("journal-a")
    assert list(store.load_verified("journal-b", heads_b[-1]).events) == events
    # A head from one journal is no checkpoint for another.
    with pytest.raises(JournalIntegrityError, match="different journal"):
        store.load_verified("journal-b", heads_a[-1])
    # Copying journal-b's rows under a new identity does not verify.
    raw(store, "INSERT INTO events SELECT 'journal-c', sequence, payload FROM events "
               "WHERE simulation_id = 'journal-b'")
    raw(store, "INSERT INTO event_links SELECT 'journal-c', sequence, prev_digest, "
               "entry_digest FROM event_links WHERE simulation_id = 'journal-b'")
    raw(store, "INSERT INTO journal_heads SELECT 'journal-c', integrity, head_sequence, "
               "head_digest FROM journal_heads WHERE simulation_id = 'journal-b'")
    with pytest.raises(JournalIntegrityError, match="does not follow its parent"):
        store.load_verified("journal-c")
    store.close()


# --- legacy, unchained provenance and chained journals stay distinct -----------------


def test_legacy_unstamped_journal_is_unchanged_and_unverifiable(tmp_path):
    events = vector_events()
    store = EventStore(tmp_path / "legacy.sqlite")
    for event in events:
        store.append(SIM, event)
    before = db_state(tmp_path / "legacy.sqlite")
    assert not store.is_chained(SIM) and store.load(SIM) == events
    with pytest.raises(UnchainedJournalError):
        store.load_verified(SIM)
    with pytest.raises(LegacyJournalError):
        restore_from_store(store, SIM, load_bundled_manifest())
    assert db_state(tmp_path / "legacy.sqlite") == before  # no chain tables created
    assert "journal_heads" not in str(before[0])
    store.close()


def test_unchained_provenance_journal_restores_as_before_but_not_as_verified(tmp_path):
    events = run_scenario_demo(Mode.REALISTIC).events
    store = EventStore(tmp_path / "plain.sqlite")
    for event in events:
        store.append(SIM, event)
    before, changes = db_state(tmp_path / "plain.sqlite"), store.connection.total_changes
    assert restore_from_store(store, SIM, load_bundled_manifest()).events == events
    with pytest.raises(UnchainedJournalError):
        store.load_verified(SIM)
    trusted = JournalCheckpoint(simulation_id=SIM, sequence=1, digest="0" * 64)
    with pytest.raises(IntegrityRestoreError):
        restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=trusted)
    assert db_state(tmp_path / "plain.sqlite") == before
    assert store.connection.total_changes == changes
    store.close()


def test_no_retroactive_chaining_of_unchained_rows(tmp_path):
    events = run_scenario_demo(Mode.STRICT).events
    store = EventStore(tmp_path / "plain.sqlite")
    store.append(SIM, events[0])
    before = db_state(tmp_path / "plain.sqlite")
    with pytest.raises(JournalAppendError, match="not chained retroactively"):
        store.append_chained(SIM, events[1])
    with pytest.raises(JournalAppendError, match="not chained retroactively"):
        store.append_chained(SIM, events[0])
    assert db_state(tmp_path / "plain.sqlite") == before
    store.close()


def test_plain_append_is_refused_on_a_chained_journal(tmp_path):
    events = run_scenario_demo(Mode.STRICT).events
    store, _ = chained(tmp_path / "j.sqlite", events[:3])
    before = db_state(tmp_path / "j.sqlite")
    with pytest.raises(JournalAppendError, match="append_chained"):
        store.append(SIM, events[3])
    assert db_state(tmp_path / "j.sqlite") == before
    store.append(SIM + "-other", events[0])  # other journals in the file are unaffected
    store.close()


def test_chained_direct_engine_journal_is_still_not_scenario_restorable(tmp_path):
    store, heads = chained(tmp_path / "d.sqlite", vector_events())
    assert store.load_verified(SIM, heads[-1], exact_head=True).events
    with pytest.raises(LegacyJournalError):
        restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=heads[-1])
    store.close()


# --- boundary failures ---------------------------------------------------------------

def _swap(store):
    a, b = (store.connection.execute(
        "SELECT payload FROM events WHERE simulation_id = ? AND sequence = ?", (SIM, n)
    ).fetchone()[0] for n in (2, 3))
    raw(store, "UPDATE events SET payload = ? WHERE simulation_id = ? AND sequence = 2", b, SIM)
    raw(store, "UPDATE events SET payload = ? WHERE simulation_id = ? AND sequence = 3", a, SIM)


def _edit_payload(store, edit):
    payload = store.connection.execute(
        "SELECT payload FROM events WHERE simulation_id = ? AND sequence = 4", (SIM,)
    ).fetchone()[0]
    raw(store, "UPDATE events SET payload = ? WHERE simulation_id = ? AND sequence = 4",
        edit(payload), SIM)


def _canonical_edit(payload):
    event = TrialEvent.model_validate_json(payload)
    return canonical_event_bytes(event.model_copy(update={"accepted": not event.accepted})
                                 ).decode()


TAMPER = {
    "changed event (canonical)": lambda s: _edit_payload(s, _canonical_edit),
    "non-canonical whitespace": lambda s: _edit_payload(s, lambda p: p.replace(",", ", ", 1)),
    "ignored extra key": lambda s: _edit_payload(s, lambda p: p[:-1] + ',"zz":1}'),
    "unparseable payload": lambda s: _edit_payload(s, lambda p: p[:-1]),
    "payload stored as blob": lambda s: raw(
        s, "UPDATE events SET payload = CAST(payload AS BLOB) WHERE sequence = 4"),
    "reordered rows": _swap,
    "row key renumbered": lambda s: (
        raw(s, "DELETE FROM events WHERE sequence = 4"),
        raw(s, "UPDATE events SET sequence = 4 WHERE sequence = 5")),
    "missing middle event": lambda s: raw(s, "DELETE FROM events WHERE sequence = 4"),
    "missing middle link": lambda s: raw(s, "DELETE FROM event_links WHERE sequence = 4"),
    "missing tail rows, head kept": lambda s: (
        raw(s, "DELETE FROM events WHERE sequence = (SELECT MAX(sequence) FROM events)"),
        raw(s, "DELETE FROM event_links WHERE sequence = "
               "(SELECT MAX(sequence) FROM event_links)")),
    "extra unlinked event": lambda s: raw(
        s, "INSERT INTO events SELECT simulation_id, sequence + 100, payload FROM events "
           "WHERE sequence = 1"),
    "non-integer row key": lambda s: raw(
        s, "UPDATE events SET sequence = 'four' WHERE sequence = 4"),
    "changed prev digest": lambda s: raw(
        s, "UPDATE event_links SET prev_digest = ? WHERE sequence = 4", "1" * 64),
    "changed entry digest": lambda s: raw(
        s, "UPDATE event_links SET entry_digest = ? WHERE sequence = 4", "1" * 64),
    "uppercase entry digest": lambda s: raw(
        s, "UPDATE event_links SET entry_digest = upper(entry_digest) WHERE sequence = 4"),
    "null-ish entry digest": lambda s: raw(
        s, "UPDATE event_links SET entry_digest = '' WHERE sequence = 1"),
    "changed head digest": lambda s: raw(s, "UPDATE journal_heads SET head_digest = ?",
                                         "2" * 64),
    "changed head sequence": lambda s: raw(
        s, "UPDATE journal_heads SET head_sequence = head_sequence - 1"),
    "head sequence as text": lambda s: raw(
        s, "UPDATE journal_heads SET head_sequence = 'x'"),
    "unknown integrity version": lambda s: raw(
        s, "UPDATE journal_heads SET integrity = 'indubio.journal-integrity/2'"),
    "missing head row": lambda s: raw(s, "DELETE FROM journal_heads"),
    "huge head sequence": lambda s: raw(
        s, "UPDATE journal_heads SET head_sequence = ?", 2**62),
    "duplicate head rows": lambda s: (
        raw(s, "CREATE TABLE heads_copy AS SELECT * FROM journal_heads"),
        raw(s, "DROP TABLE journal_heads"),
        raw(s, "ALTER TABLE heads_copy RENAME TO journal_heads"),  # no primary key
        raw(s, "INSERT INTO journal_heads SELECT simulation_id, integrity, 1, "
               "(SELECT entry_digest FROM event_links WHERE sequence = 1) FROM journal_heads")),
    "head table missing column": lambda s: (
        raw(s, "ALTER TABLE journal_heads DROP COLUMN integrity")),
    "link table missing column": lambda s: (
        raw(s, "ALTER TABLE event_links DROP COLUMN prev_digest")),
    "dropped head table": lambda s: raw(s, "DROP TABLE journal_heads"),
    "dropped link table": lambda s: raw(s, "DROP TABLE event_links"),
}


@pytest.mark.parametrize("tamper", sorted(TAMPER))
def test_tampering_fails_closed_without_engine_or_writes(tmp_path, tamper):
    path = tmp_path / "j.sqlite"
    store, heads = chained(path, run_interrupt_demo(Mode.REALISTIC).events)
    TAMPER[tamper](store)
    before, changes = db_state(path), store.connection.total_changes
    assert store.is_chained(SIM)
    with pytest.raises(JournalIntegrityError) as caught:
        store.load_verified(SIM)
    assert not isinstance(caught.value, UnchainedJournalError)
    for kwargs in ({}, {"checkpoint": heads[-1]}):
        restored = None
        with pytest.raises(IntegrityRestoreError):
            restored = restore_from_store(store, SIM, load_bundled_manifest(), **kwargs)
        assert restored is None
    # Payload contents never appear in the error message.
    assert "Synthetic" not in str(caught.value) and "{" not in str(caught.value)
    assert db_state(path) == before and store.connection.total_changes == changes
    with pytest.raises(JournalAppendError):  # never a raw sqlite3 error
        store.append_chained(SIM, run_interrupt_demo(Mode.REALISTIC).events[0])
    assert db_state(path) == before
    store.close()


# --- what the unkeyed chain cannot prove, and the trusted checkpoint ------------------


def _rewrite_consistently(store, events):
    """An attacker with write access recomputes a fully consistent chain."""
    raw(store, "DELETE FROM events WHERE simulation_id = ?", SIM)
    raw(store, "DELETE FROM event_links WHERE simulation_id = ?", SIM)
    raw(store, "DELETE FROM journal_heads WHERE simulation_id = ?", SIM)
    for event in events:
        store.append_chained(SIM, event)


def test_consistent_tail_truncation_needs_a_checkpoint(tmp_path):
    events = run_floor_demo(Mode.STRICT).events
    store, heads = chained(tmp_path / "j.sqlite", events)
    raw(store, "DELETE FROM events WHERE sequence > 5")
    raw(store, "DELETE FROM event_links WHERE sequence > 5")
    raw(store, "UPDATE journal_heads SET head_sequence = 5, head_digest = ?", heads[4].digest)
    # Limit: without a trusted checkpoint, a consistent truncation verifies.
    assert list(store.load_verified(SIM).events) == events[:5]
    assert restore_from_store(store, SIM, load_bundled_manifest()).events == events[:5]
    with pytest.raises(JournalIntegrityError, match="before trusted checkpoint"):
        store.load_verified(SIM, heads[-1])
    with pytest.raises(IntegrityRestoreError):
        restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=heads[-1])
    # An older checkpoint still inside the remaining prefix passes (prefix semantics).
    assert store.load_verified(SIM, heads[2]).head == heads[4]
    store.close()


def test_recomputed_replacement_needs_a_checkpoint(tmp_path):
    strict, realistic = run_scenario_demo(Mode.STRICT), run_scenario_demo(Mode.REALISTIC)
    assert strict.events != realistic.events
    store, heads = chained(tmp_path / "j.sqlite", strict.events)
    _rewrite_consistently(store, realistic.events)
    # Limit: an unkeyed chain cannot tell a recomputed replacement from the original.
    assert list(store.load_verified(SIM).events) == realistic.events
    with pytest.raises(JournalIntegrityError, match="differs from the trusted checkpoint"):
        store.load_verified(SIM, heads[-1])
    with pytest.raises(IntegrityRestoreError):
        restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=heads[-1])
    store.close()


def test_stripped_chain_is_a_downgrade_only_a_checkpoint_detects(tmp_path):
    events = run_scenario_demo(Mode.STRICT).events
    store, heads = chained(tmp_path / "j.sqlite", events)
    raw(store, "DELETE FROM event_links")
    raw(store, "DELETE FROM journal_heads")
    assert not store.is_chained(SIM)
    # Limit: looks like an unchained provenance journal and restores unverified.
    assert restore_from_store(store, SIM, load_bundled_manifest()).events == events
    with pytest.raises(UnchainedJournalError):
        store.load_verified(SIM)
    with pytest.raises(IntegrityRestoreError):
        restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=heads[-1])
    store.close()


def test_checkpoint_matching_and_mismatching_head_and_sequence(tmp_path):
    events = run_interrupt_demo(Mode.STRICT).events
    store, heads = chained(tmp_path / "j.sqlite", events)
    n = len(events)
    assert store.load_verified(SIM, heads[-1], exact_head=True).head == heads[-1]
    assert store.load_verified(SIM, heads[3]).head == heads[-1]
    with pytest.raises(JournalIntegrityError, match="not the trusted head"):
        store.load_verified(SIM, heads[3], exact_head=True)
    wrong_seq = heads[-1].model_copy(update={"sequence": n - 1})
    with pytest.raises(JournalIntegrityError, match="differs from the trusted checkpoint"):
        store.load_verified(SIM, wrong_seq)
    ahead = heads[-1].model_copy(update={"sequence": n + 1})
    with pytest.raises(JournalIntegrityError, match="before trusted checkpoint"):
        store.load_verified(SIM, ahead)
    wrong_digest = JournalCheckpoint(simulation_id=SIM, sequence=n, digest="a" * 64)
    with pytest.raises(JournalIntegrityError, match="differs"):
        store.load_verified(SIM, wrong_digest)
    with pytest.raises(IntegrityRestoreError):
        restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=heads[3],
                           exact_head=True)
    with pytest.raises(ValueError, match="exact_head requires a checkpoint"):
        store.load_verified(SIM, exact_head=True)
    with pytest.raises(ValueError, match="exact_head requires a checkpoint"):
        restore_from_store(store, SIM, load_bundled_manifest(), exact_head=True)
    with pytest.raises(TypeError):
        store.load_verified(SIM, heads[-1].model_dump())
    forged = JournalCheckpoint.model_construct(simulation_id=SIM, sequence=0, digest="x",
                                               integrity=JOURNAL_INTEGRITY)
    with pytest.raises(ValueError):
        store.load_verified(SIM, forged)
    store.close()


@pytest.mark.parametrize("fields", [
    {"sequence": 0}, {"digest": "A" * 64}, {"digest": "a" * 63}, {"simulation_id": ""},
    {"integrity": "indubio.journal-integrity/2"}, {"extra": 1},
])
def test_checkpoint_model_is_strict(fields):
    base = {"simulation_id": SIM, "sequence": 1, "digest": "a" * 64}
    with pytest.raises(ValueError):
        JournalCheckpoint(**{**base, **fields})
    checkpoint = JournalCheckpoint(**base)
    with pytest.raises(ValueError):
        checkpoint.sequence = 2  # frozen


# --- append refusal, atomicity and rollback ------------------------------------------


def test_out_of_order_and_duplicate_appends_are_refused_without_writes(tmp_path):
    events = run_scenario_demo(Mode.STRICT).events
    path = tmp_path / "j.sqlite"
    store = EventStore(path)
    empty = db_state(path)
    with pytest.raises(JournalConflictError, match="next sequence 1"):
        store.append_chained(SIM, events[1])
    assert db_state(path) == empty  # not even the chain tables were created
    for event in events[:3]:
        store.append_chained(SIM, event)
    before = db_state(path)
    for event in (events[0], events[2], events[4]):
        with pytest.raises(JournalConflictError):
            store.append_chained(SIM, event)
    assert db_state(path) == before
    assert not store.connection.in_transaction
    store.close()


def test_events_that_do_not_survive_the_encoding_are_refused(tmp_path):
    path = tmp_path / "j.sqlite"
    store = EventStore(path)
    before = db_state(path)
    event = vector_events()[0]
    bogus = TrialEvent.model_construct(**{**dict(event), "sequence": "1"})
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with pytest.raises(JournalAppendError, match="journal encoding"):
            store.append_chained(SIM, bogus)
    with pytest.raises(TypeError):
        store.append_chained(SIM, event.model_dump())
    with pytest.raises(ValueError):
        store.append_chained("", event)
    assert db_state(path) == before
    store.close()


def test_failure_inside_the_transaction_rolls_back_every_row(tmp_path):
    events = run_floor_demo(Mode.REALISTIC).events
    path = tmp_path / "j.sqlite"
    store, _ = chained(path, events[:4])
    raw(store, "CREATE TRIGGER fail_head BEFORE UPDATE ON journal_heads "
               "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    raw(store, "CREATE TRIGGER fail_new BEFORE INSERT ON journal_heads "
               "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    before = db_state(path)
    # Head advance fails after the event and link rows were inserted: all rolled back.
    with pytest.raises(JournalAppendError, match="SQLITE_CONSTRAINT"):
        store.append_chained(SIM, events[4])
    # A new journal's head insert fails: its event and link rows are rolled back too.
    with pytest.raises(JournalAppendError, match="SQLITE_CONSTRAINT"):
        store.append_chained("fresh", events[0])
    assert db_state(path) == before and not store.connection.in_transaction
    raw(store, "DROP TRIGGER fail_head")
    raw(store, "DROP TRIGGER fail_new")
    assert store.append_chained(SIM, events[4]).sequence == 5
    assert list(store.load_verified(SIM).events) == events[:5]
    store.close()


def test_chained_append_refuses_a_foreign_open_transaction(tmp_path):
    store, _ = chained(tmp_path / "j.sqlite", vector_events()[:1])
    store.connection.execute("INSERT INTO events VALUES ('other', 1, 'x')")  # implicit txn
    assert store.connection.in_transaction
    with pytest.raises(JournalAppendError, match="open transaction"):
        store.append_chained(SIM, vector_events()[1])
    store.connection.rollback()
    assert store.append_chained(SIM, vector_events()[1]).sequence == 2
    store.close()


def test_inconsistent_head_is_not_extended(tmp_path):
    events = run_scenario_demo(Mode.STRICT).events
    store, _ = chained(tmp_path / "j.sqlite", events[:3])
    raw(store, "UPDATE journal_heads SET head_digest = ?", "3" * 64)
    with pytest.raises(JournalAppendError, match="inconsistent"):
        store.append_chained(SIM, events[3])
    store.close()


# --- concurrency in the real SQLite store --------------------------------------------


def test_concurrent_writers_racing_for_one_sequence_cannot_fork(tmp_path):
    path = tmp_path / "race.sqlite"
    prefix = SCENARIO_DEMO_SCRIPT[:3]
    branches = {
        "a": Proposal(actor_id="def", action=Speak(text="Synthetic branch A")),
        "b": Proposal(actor_id="obs", action=Speak(text="Synthetic branch B")),  # rejected
    }
    contenders = {}
    for name, proposal in branches.items():
        engine = build_engine(load_bundled_manifest(), Mode.STRICT)
        for step in prefix:
            engine.propose(step)
        contenders[name] = engine.propose(proposal)
        base = engine.events[:3]
    assert contenders["a"].sequence == contenders["b"].sequence == 4
    assert contenders["a"].accepted and not contenders["b"].accepted
    store, _ = chained(path, base)
    store.close()
    first = 3
    barrier = threading.Barrier(len(contenders))
    outcomes: dict[str, object] = {}

    def writer(name):
        local = EventStore(path)
        try:
            barrier.wait()
            outcomes[name] = local.append_chained(SIM, contenders[name])
        except Exception as error:  # noqa: BLE001 - recorded for the assertion
            outcomes[name] = error
        finally:
            local.close()

    threads = [threading.Thread(target=writer, args=(n,)) for n in contenders]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    winners = [n for n, o in outcomes.items() if isinstance(o, JournalCheckpoint)]
    losers = [n for n, o in outcomes.items() if isinstance(o, JournalConflictError)]
    assert len(winners) == 1 and len(losers) == 1, outcomes
    reader = EventStore(path)
    verified = reader.load_verified(SIM, outcomes[winners[0]], exact_head=True)
    assert verified.events[-1] == contenders[winners[0]]
    assert len(verified.events) == first + 1
    reader.close()


def test_many_concurrent_writers_produce_one_verified_chain(tmp_path):
    path = tmp_path / "many.sqlite"
    events = run_interrupt_demo(Mode.REALISTIC).events
    EventStore(path).close()
    successes: list[int] = []
    errors: list[BaseException] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def writer():
        local = EventStore(path)
        try:
            barrier.wait()
            for event in events:
                try:
                    head = local.append_chained(SIM, event)
                except JournalConflictError:
                    continue
                with lock:
                    successes.append(head.sequence)
        except BaseException as error:  # noqa: BLE001
            errors.append(error)
        finally:
            local.close()

    def reader():
        local = EventStore(path)
        try:
            barrier.wait()
            last = 0
            for _ in range(50):
                try:
                    verified = local.load_verified(SIM)
                except UnchainedJournalError:
                    continue  # nothing committed yet
                assert list(verified.events) == events[:len(verified.events)]
                assert verified.head.sequence >= last
                last = verified.head.sequence
        except BaseException as error:  # noqa: BLE001
            errors.append(error)
        finally:
            local.close()

    threads = [threading.Thread(target=writer) for _ in range(3)]
    threads.append(threading.Thread(target=reader))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not errors, errors
    assert sorted(successes) == list(range(1, len(events) + 1))  # each exactly once
    store = EventStore(path)
    verified = store.load_verified(SIM)
    assert list(verified.events) == events
    assert verified.head.digest == chain_heads(SIM, events)[-1][1]
    store.close()


# --- read-only verification and projection separation --------------------------------


def test_verification_and_restore_never_write(tmp_path):
    path = tmp_path / "j.sqlite"
    store, heads = chained(path, run_floor_demo(Mode.STRICT).events)
    before, changes = db_state(path), store.connection.total_changes
    file_bytes = path.read_bytes()
    store.load_verified(SIM, heads[-1], exact_head=True)
    restored = restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=heads[-1])
    restored.propose(NEXT)  # continuing does not persist anything by itself
    assert db_state(path) == before and store.connection.total_changes == changes
    assert path.read_bytes() == file_bytes
    assert not store.connection.in_transaction
    store.close()


def test_failed_regeneration_after_valid_chain_is_a_restore_error(tmp_path):
    # Integrity is necessary, not sufficient: a validly chained journal of events the
    # manifest cannot regenerate still yields no engine.
    events = run_scenario_demo(Mode.STRICT).events
    forged = events[3].model_copy(update={"accepted": not events[3].accepted})
    store, heads = chained(tmp_path / "j.sqlite", [*events[:3], forged])
    assert store.load_verified(SIM, heads[-1], exact_head=True)
    with pytest.raises(RestoreError) as caught:
        restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=heads[-1])
    assert not isinstance(caught.value, IntegrityRestoreError)
    store.close()


def test_integrity_metadata_never_reaches_actor_projections(tmp_path):
    engine = run_interrupt_demo(Mode.REALISTIC)
    store, heads = chained(tmp_path / "j.sqlite", engine.events)
    links = store.connection.execute("SELECT prev_digest, entry_digest FROM event_links"
                                     ).fetchall()
    secrets = {d for row in links for d in row} | {heads[-1].digest}
    restored = restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=heads[-1])
    assert "integrity" not in TrialEvent.model_fields
    for viewer in VIEWERS:
        text = restored.perspective(viewer).model_dump_json()
        assert not any(secret in text for secret in secrets)
        assert "journal" not in text and "event-canonical" not in text
        assert "setup_digest" not in text
    audit = json.dumps([e.model_dump(mode="json") for e in restored.events])
    assert not any(secret in audit for secret in secrets)
    store.close()


def test_restored_engine_continues_with_new_proposals_into_the_chain(tmp_path):
    engine = build_engine(load_bundled_manifest(), Mode.STRICT,
                          floor_rules="demo-floor-fifo-unvalidated")
    store = EventStore(tmp_path / "live.sqlite")
    head = None
    for proposal in (Proposal(actor_id="pros", action=RequestFloor()),
                     Proposal(actor_id="obs", action=RequestFloor()),  # rejected
                     Proposal(actor_id="pros", action=SubmitEvidence(evidence_id="x"))):
        head = store.append_chained("live", engine.propose(proposal))
    resumed = restore_from_store(store, "live", load_bundled_manifest(), checkpoint=head,
                                 exact_head=True)
    head = store.append_chained("live", resumed.propose(
        Proposal(actor_id="judge", action=MovePhase(destination=Phase.EVIDENCE))))
    assert head.sequence == 4
    assert list(store.load_verified("live", head, exact_head=True).events) == resumed.events
    store.close()


# --- review regressions ----------------------------------------------------------------


@pytest.mark.parametrize("chained_append", [True, False])
def test_failed_commit_leaves_nothing_pending(tmp_path, chained_append):
    path = tmp_path / "busy.sqlite"
    events = run_scenario_demo(Mode.STRICT).events
    store = EventStore(path)
    if chained_append:
        store.append_chained(SIM, events[0])
    else:
        store.append(SIM, events[0])
    store.connection.execute("PRAGMA busy_timeout = 50")
    reader = sqlite3.connect(str(path), timeout=0.05)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM events").fetchone()  # holds a SHARED lock
    before = db_state(path)
    append = store.append_chained if chained_append else store.append
    # Chained appends are typed; the unchained legacy append keeps the raw driver error.
    with pytest.raises(JournalAppendError if chained_append else sqlite3.OperationalError):
        append(SIM, events[1])  # COMMIT cannot get the exclusive lock
    assert not store.connection.in_transaction
    reader.rollback()
    reader.close()
    store.connection.commit()  # a later commit must not persist the failed append
    assert db_state(path) == before
    append(SIM, events[1])
    assert store.load(SIM) == events[:2]
    store.close()


def test_restore_classifies_and_reads_in_one_snapshot(tmp_path, monkeypatch):
    events = run_scenario_demo(Mode.STRICT).events
    chained_store, heads = chained(tmp_path / "c.sqlite", events)
    plain = EventStore(tmp_path / "p.sqlite")
    for event in events:
        plain.append(SIM, event)

    def separate_read(*_args, **_kwargs):
        raise AssertionError("restore must not classify and read in separate snapshots")

    monkeypatch.setattr(EventStore, "is_chained", separate_read)
    monkeypatch.setattr(EventStore, "load_keyed", separate_read)
    monkeypatch.setattr(EventStore, "load_verified", separate_read)
    assert restore_from_store(chained_store, SIM, load_bundled_manifest()).events == events
    assert restore_from_store(plain, SIM, load_bundled_manifest()).events == events
    loaded = chained_store.load_for_restore(SIM, heads[-1], exact_head=True)
    assert isinstance(loaded, VerifiedJournal) and loaded.head == heads[-1]
    assert [key for key, _ in plain.load_for_restore(SIM)] == list(range(1, len(events) + 1))
    with pytest.raises(UnchainedJournalError):
        plain.load_for_restore(SIM, heads[-1])
    chained_store.close()
    plain.close()


def test_integrity_tracebacks_do_not_echo_payloads(tmp_path):
    import traceback

    store, _ = chained(tmp_path / "j.sqlite", run_scenario_demo(Mode.STRICT).events)
    raw(store, "UPDATE events SET payload = ? WHERE sequence = 2",
        '{"actor_id":"PAYLOAD-MARKER","sequence":"two"}')
    for call in (lambda: store.load_verified(SIM),
                 lambda: restore_from_store(store, SIM, load_bundled_manifest())):
        with pytest.raises((JournalIntegrityError, IntegrityRestoreError)) as caught:
            call()
        formatted = "".join(traceback.format_exception(caught.value))
        assert "PAYLOAD-MARKER" not in formatted
    store.close()


def test_undecodable_payloads_fail_typed_without_echo(tmp_path):
    import traceback

    events = run_scenario_demo(Mode.STRICT).events
    plain = EventStore(tmp_path / "p.sqlite")
    for event in events[:2]:
        plain.append(SIM, event)
    raw(plain, "UPDATE events SET payload = CAST(X'50415931ff' AS TEXT) WHERE sequence = 2")
    trusted = JournalCheckpoint(simulation_id=SIM, sequence=1, digest="0" * 64)
    with pytest.raises(UnchainedJournalError):
        plain.load_verified(SIM)
    with pytest.raises(IntegrityRestoreError):
        restore_from_store(plain, SIM, load_bundled_manifest(), checkpoint=trusted)
    chained_store, _ = chained(tmp_path / "c.sqlite", events[:2])
    raw(chained_store,
        "UPDATE events SET payload = CAST(X'50415931ff' AS TEXT) WHERE sequence = 2")
    for call in (lambda: chained_store.load_verified(SIM),
                 lambda: restore_from_store(chained_store, SIM, load_bundled_manifest())):
        with pytest.raises((JournalIntegrityError, IntegrityRestoreError)) as caught:
            call()
        assert "PAY1" not in "".join(traceback.format_exception(caught.value))
    plain.close()
    chained_store.close()


@pytest.mark.parametrize("table,column", [
    ("event_links", "simulation_id"), ("event_links", "entry_digest"),
    ("journal_heads", "simulation_id"), ("journal_heads", "head_digest"),
])
def test_append_on_chain_table_missing_any_column_is_typed(tmp_path, table, column):
    path = tmp_path / "j.sqlite"
    events = run_scenario_demo(Mode.STRICT).events
    store, _ = chained(path, events[:2])
    raw(store, f"CREATE TABLE copy AS SELECT * FROM {table}")
    raw(store, f"DROP TABLE {table}")
    raw(store, f"ALTER TABLE copy DROP COLUMN {column}")
    raw(store, f"ALTER TABLE copy RENAME TO {table}")
    before = db_state(path)
    for simulation_id, event in ((SIM, events[2]), ("fresh", events[0])):
        with pytest.raises(JournalAppendError):  # never a raw sqlite3 error
            store.append_chained(simulation_id, event)
    assert db_state(path) == before and not store.connection.in_transaction
    store.close()


def test_append_lock_timeout_is_typed_and_writes_nothing(tmp_path):
    path = tmp_path / "busy.sqlite"
    events = run_scenario_demo(Mode.STRICT).events
    store, _ = chained(path, events[:1])
    store.connection.execute("PRAGMA busy_timeout = 50")
    writer = sqlite3.connect(str(path), timeout=0.05)
    writer.execute("BEGIN IMMEDIATE")  # holds the write lock: BEGIN IMMEDIATE times out
    try:
        with pytest.raises(JournalAppendError, match="SQLITE_BUSY"):
            store.append_chained(SIM, events[1])
        assert not store.connection.in_transaction
    finally:
        writer.rollback()
        writer.close()
    assert store.load(SIM) == events[:1]
    assert store.append_chained(SIM, events[1]).sequence == 2
    store.close()


def test_append_and_restore_errors_do_not_echo_event_values(tmp_path):
    import traceback

    events = run_scenario_demo(Mode.STRICT).events
    store = EventStore(tmp_path / "a.sqlite")
    # Out-of-schema metadata value built without validation: refused, value not echoed.
    bad = events[0].model_construct(
        **{**dict(events[0]), "metadata": {"mode": ["VALUE-MARKER"]}})
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # no serializer warning carries the value either
        with pytest.raises(JournalAppendError) as caught:
            store.append_chained(SIM, bad)
    assert "VALUE-MARKER" not in "".join(traceback.format_exception(caught.value))
    store.close()

    # A valid chain whose events record an unsupported mode: verified, then refused by
    # restore without echoing the recorded value.
    marked = [event.model_copy(update={"metadata": {**event.metadata, "mode": "MODE-MARKER"}})
              for event in events]
    store, heads = chained(tmp_path / "r.sqlite", marked)
    assert list(store.load_verified(SIM, heads[-1], exact_head=True).events) == marked
    with pytest.raises(RestoreError) as caught:
        restore_from_store(store, SIM, load_bundled_manifest(),
                           checkpoint=heads[-1], exact_head=True)
    assert "unsupported mode" in str(caught.value)
    assert "MODE-MARKER" not in "".join(traceback.format_exception(caught.value))
    store.close()


def test_snapshot_setup_failures_are_typed(tmp_path):
    events = run_scenario_demo(Mode.STRICT).events
    store, heads = chained(tmp_path / "j.sqlite", events[:2])

    def deny_transactions(action, *_):
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_TRANSACTION else sqlite3.SQLITE_OK

    store.connection.set_authorizer(deny_transactions)
    with pytest.raises(JournalIntegrityError, match="could not be read"):
        store.load_verified(SIM)
    for kwargs in ({}, {"checkpoint": heads[-1]}):
        with pytest.raises(IntegrityRestoreError):
            restore_from_store(store, SIM, load_bundled_manifest(), **kwargs)
    with pytest.raises(JournalAppendError, match="nothing was appended"):
        store.append_chained(SIM, events[2])
    store.connection.set_authorizer(None)
    assert list(store.load_verified(SIM).events) == events[:2]

    store.close()
    with pytest.raises(JournalIntegrityError):
        store.load_verified(SIM)
    with pytest.raises(IntegrityRestoreError):
        restore_from_store(store, SIM, load_bundled_manifest())
    with pytest.raises(JournalAppendError):
        store.append_chained(SIM, events[2])


def _deny(*actions):
    def authorizer(action, arg1, *_):
        denied = action == sqlite3.SQLITE_TRANSACTION and (arg1 or "").upper() in actions
        return sqlite3.SQLITE_DENY if denied else sqlite3.SQLITE_OK
    return authorizer


def test_uncloseable_append_transaction_never_persists(tmp_path):
    path = tmp_path / "j.sqlite"
    events = run_scenario_demo(Mode.STRICT).events
    store, heads = chained(path, events[:1])
    before = db_state(path)
    store.connection.set_authorizer(_deny("COMMIT", "ROLLBACK"))
    with pytest.raises(JournalAppendError, match="nothing was appended"):
        store.append_chained(SIM, events[1])
    # The pending transaction could not be rolled back, so the connection was closed,
    # which discards it; nothing can commit it later.
    with pytest.raises(sqlite3.ProgrammingError):
        store.connection.commit()
    assert db_state(path) == before
    reopened = EventStore(path)
    assert reopened.load_verified(SIM, heads[-1], exact_head=True).head == heads[-1]
    reopened.close()


def test_uncloseable_read_snapshot_fails_closed(tmp_path):
    path = tmp_path / "j.sqlite"
    events = run_scenario_demo(Mode.STRICT).events
    store, _ = chained(path, events[:2])
    store.connection.set_authorizer(_deny("ROLLBACK"))
    with pytest.raises(JournalIntegrityError, match="could not be ended"):
        store.load_verified(SIM)
    with pytest.raises(JournalIntegrityError):  # closed: no stale snapshot is reused
        store.load_verified(SIM)
    with pytest.raises(IntegrityRestoreError):
        restore_from_store(store, SIM, load_bundled_manifest())


@pytest.mark.parametrize("update", [
    {"sequence": 0}, {"digest": "MARKER-DIGEST"}, {"integrity": "other/1"},
    {"simulation_id": ""},
])
def test_malformed_checkpoint_is_an_integrity_error_without_echo(tmp_path, update):
    import traceback

    store, heads = chained(tmp_path / "j.sqlite", run_scenario_demo(Mode.STRICT).events)
    bad = heads[-1].model_copy(update=update)
    with pytest.raises(JournalIntegrityError, match="Checkpoint is malformed") as caught:
        store.load_verified(SIM, bad)
    assert "MARKER" not in "".join(traceback.format_exception(caught.value))
    with pytest.raises(IntegrityRestoreError):
        restore_from_store(store, SIM, load_bundled_manifest(), checkpoint=bad)
    store.close()


@pytest.mark.parametrize("table,operation", [
    ("events", "INSERT"), ("event_links", "INSERT"), ("journal_heads", "INSERT"),
    ("journal_heads", "UPDATE"),
])
def test_silently_skipped_write_aborts_the_append(tmp_path, table, operation):
    path = tmp_path / "j.sqlite"
    events = run_scenario_demo(Mode.STRICT).events
    store, heads = chained(path, events[:1])
    raw(store, f"CREATE TRIGGER skip BEFORE {operation} ON {table} "
               "BEGIN SELECT RAISE(IGNORE); END")
    before = db_state(path)
    target = (SIM, events[1]) if operation == "UPDATE" else ("fresh", events[0])
    with pytest.raises(JournalAppendError):
        store.append_chained(*target)
    if table != "journal_heads":  # appending to the existing journal skips them too
        with pytest.raises(JournalAppendError):
            store.append_chained(SIM, events[1])
    assert db_state(path) == before and not store.connection.in_transaction
    raw(store, "DROP TRIGGER skip")
    assert store.load_verified(SIM, heads[-1], exact_head=True).head == heads[-1]
    store.close()


@pytest.mark.parametrize("statement", ["BEGIN", "COMMIT"])
def test_skipped_transaction_statement_aborts_the_append(tmp_path, statement):
    path = tmp_path / "j.sqlite"
    events = run_scenario_demo(Mode.STRICT).events
    store, heads = chained(path, events[:1])
    before = db_state(path)

    def ignore(action, arg1, *_):
        skipped = action == sqlite3.SQLITE_TRANSACTION and (arg1 or "").upper() == statement
        return sqlite3.SQLITE_IGNORE if skipped else sqlite3.SQLITE_OK

    store.connection.set_authorizer(ignore)
    with pytest.raises(JournalAppendError, match="did not"):
        store.append_chained(SIM, events[1])
    assert db_state(path) == before
    reopened = EventStore(path)
    assert reopened.load_verified(SIM, heads[-1], exact_head=True).head == heads[-1]
    reopened.close()
    store.connection.close()


@pytest.mark.parametrize("trigger", [
    "AFTER INSERT ON events BEGIN DELETE FROM events WHERE rowid = NEW.rowid; END",
    ("AFTER INSERT ON event_links BEGIN UPDATE event_links SET entry_digest = "
     "'0000000000000000000000000000000000000000000000000000000000000000' "
     "WHERE rowid = NEW.rowid; END"),
    "AFTER UPDATE ON journal_heads BEGIN UPDATE journal_heads SET head_sequence = 1; END",
])
def test_trigger_undoing_the_append_aborts_it(tmp_path, trigger):
    path = tmp_path / "j.sqlite"
    events = run_scenario_demo(Mode.STRICT).events
    store, _ = chained(path, events[:1])
    raw(store, f"CREATE TRIGGER undo {trigger}")
    before = db_state(path)
    with pytest.raises(JournalAppendError, match="changed during the append"):
        store.append_chained(SIM, events[1])
    assert db_state(path) == before and not store.connection.in_transaction
    raw(store, "DROP TRIGGER undo")
    assert store.append_chained(SIM, events[1]).sequence == 2
    assert list(store.load_verified(SIM).events) == events[:2]
    store.close()
