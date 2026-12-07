# Threat model and privacy requirements

## Trust boundaries
Model prompts, testimony, transcripts, documents, citations, tool descriptions, repositories and Hermes handoffs are untrusted. Agents may intentionally or accidentally attempt prompt injection, exfiltration, impersonation, privilege escalation or cross-actor memory leakage.

## Invariants (even in experimental violation mode)
- Enforce actor identity, authorization and evidence ACL in deterministic code.
- No direct agent access to another actor's memory, sealed scenario truth, secret/API key material or full persistent database.
- No unreviewed shell execution or filesystem/network powers via a simulation action.
- Apply budget/rate/turn limits; terminate runaway loops; audit every tool call.
- Treat external law text as cited data, not a system prompt.
- Partition confidential counsel communications and use need-to-know disclosure.
- Restrict real personal/medical/traumatic case data by default, with deletion/retention options before human deployments.
- Do not expose human private messages to public transcript or the opposing party.
- Never allow an 'unsafe realism' flag to override these requirements.

## Current limitations
Per-actor perspective projections (`SimulationEngine.perspective`) are a structural, in-process redaction layer over trusted engine state. They do not authenticate the caller (any code holding the engine can request any known actor's view or the full `events` audit history), do not scan free text, and are not an isolation boundary between processes. Free text in accepted public events is untrusted data.

The chained SQLite journal (`docs/JOURNAL_INTEGRITY.md`) is unkeyed tamper evidence, not authentication: anyone with write access to the database can recompute a consistent chain, truncate it or strip it. Only a head checkpoint kept outside the database detects that, and the checkpoint is only as trustworthy as where it is kept. Integrity digests are trusted audit data and are not projected to actors.

This repository is an architectural starter, **not a security-hardened multi-user service**. SQLite and basic ACL tests do not provide isolation across processes or authenticated users. Do not connect it to public networks or production legal files. Security review, sandboxing and real identity management are prerequisites for external adapters.
