---
paths:
  - "backend/**/*.py"
---
# Backend rules
- Respect the write rules in CLAUDE.md. Database write helpers may only be imported by
  `orchestrator.py` (sessions, drafts, llm_calls), `gateway.py` (ledger, nonces, devices, step-up approval
  tokens), `audit.py` (and `seed.py`, which rebuilds the DB offline).
- Agent-side code gets a read-only DB session/connection.
- Every session state change writes exactly one audit event (see docs/02-architecture.md).
- Pipeline v3 agents: settings, limits and failure rules are in docs/11 section 3.
- Log one `llm_calls` row per Claude call (model, purpose, tokens incl. cache reads, ms, stop_reason).
- Prompts are versioned files in `backend/pipeline/prompts/`; log the prompt version with each draft.
- Money: integer cents internally; `Decimal` when parsing; never float.
- Gateway: all checks + ledger writes inside one SQLite `BEGIN IMMEDIATE` transaction.
- Config (model ids, limits, timeouts, env vars) lives in `backend/shared/config.py`, not scattered.
