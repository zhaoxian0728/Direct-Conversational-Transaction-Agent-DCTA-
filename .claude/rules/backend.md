---
paths:
  - "app.py"
  - "dcta/**/*.py"
---
# Backend rules
- Respect the write rules in CLAUDE.md. Database write helpers may only be imported by
  `orchestrator.py` (sessions, drafts, llm_calls), `gateway.py` (ledger, nonces, devices, step-up approval
  tokens), `audit.py` (and `seed.py`, which rebuilds the DB offline).
- Agent-side code gets a read-only DB session/connection.
- Every session state change writes exactly one audit event (see docs/02-architecture.md).
- Pipeline v3 agents: settings, limits and failure rules are in docs/11 section 3.
- Old Claude classes, removed in Phase E: Claude calls: use the Anthropic Python SDK. Parser: `claude-opus-5-5`, effort `medium`,
  `client.messages.parse(...)` with `output_config` format (NOT the deprecated `output_format`),
  tools `strict: true`, `tool_choice` auto (forced tool choice returns 400 on Opus 5.5),
  `fallbacks: "default"` with beta `server-side-fallback-2026-07-01`, check `stop_reason == "refusal"`,
  `cache_control` on system prompt + tools, max 6 tool rounds, 20 s timeout, SDK max_retries=2.
  Do not send `temperature`/`top_p`/`top_k` or `budget_tokens` (rejected).
- Old Claude classes, removed in Phase E: Blind check: `claude-haiku-5-5`, effort `low`, no tools, transcript only, 8 s timeout, freeze on failure.
- Log one `llm_calls` row per Claude call (model, purpose, tokens incl. cache reads, ms, stop_reason).
- Prompts are versioned files in `dcta/prompts/`; log the prompt version with each draft.
- Money: integer cents internally; `Decimal` when parsing; never float.
- Gateway: all checks + ledger writes inside one SQLite `BEGIN IMMEDIATE` transaction.
- Config (model ids, limits, timeouts, env vars) lives in `dcta/config.py`, not scattered.
