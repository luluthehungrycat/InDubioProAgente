# ADR-0003: Append-only historical record

**Status:** Accepted (architecture, 2026-11-24)

Events are appended, never overwritten. A legal correction, annulment, reversal or remittal appends a new event referencing prior judgment and record. Store source versions, agent/version metadata and visibility classification in future schemas. Starter SQLite persistence is append-only at application API level, not tamper-evident.

Scenario-built engines stamp `ScenarioProvenance` (identity plus a deterministic setup digest, see `indubio.core.provenance`) on every event. The field is optional and omitted when absent, so pre-provenance journals still load unchanged.

Restoration (`indubio.scenarios.restore`) never trusts recorded state: it rebuilds the engine from the matching manifest and re-proposes each recorded proposal, refusing the journal unless every regenerated event (rejected events included) equals the recorded one. Unstamped journals stay load-only (`LegacyJournalError`). This checks consistency, not authenticity; it is not tamper evidence.

Chained journals (`indubio.journal-integrity/1`, see [JOURNAL_INTEGRITY.md](../JOURNAL_INTEGRITY.md)) add tamper *evidence* without changing the event model or existing journals: `EventStore.append_chained` binds each event's canonical bytes, sequence and journal ID into an unkeyed SHA-256 chain in separate `event_links`/`journal_heads` tables, created lazily and advanced in one write transaction. Integrity metadata is persistence-only and never enters `TrialEvent`, the engine or projections. Verification is read-only and fail closed; restoration verifies any chained journal before regeneration. An unkeyed chain cannot prove authenticity: only a head checkpoint kept outside the database detects recomputation, tail truncation or a stripped chain. Unchained journals keep their exact previous behavior and are never blessed retroactively.

Opt-in floor control (`indubio.core.floor`) is a run parameter fixed at engine construction and recorded in each event's `metadata` (`floor_semantics`, `floor_rules`, `floor_rules_version`, `floor_rules_validation`), never in the setup digest. Unscheduled events keep the original metadata keys, so existing journals restore unchanged; floor state is never stored, only regenerated from accepted events. Interrupt requests and responses are additional floor action kinds under the same `indubio.floor/1` semantics (additive: histories without them transition exactly as before); a pending request's identity is its request event's sequence, so no new identifier or metadata key is journaled.
