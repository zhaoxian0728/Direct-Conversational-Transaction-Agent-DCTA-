# 05. Backend API, events, data schema, code layout, failures, logging

Live mode is described in `docs/11-pipeline-v3.md`, which wins where they differ. What this file says about the pipeline is offline mode.

## Routes
`/api` = agent backend (drafts only). `/gateway` = mock bank (only route that moves money).
| Method and path | Body | Returns | Status |
|---|---|---|---|
| `GET /api/customer` | none | name, greeting name, masked accounts, masked saved payees, recent transactions | exists |
| `POST /api/customer/switch` | `{customer_id}` | switches demo customer (presenter) | new |
| `WS /api/voice` | `{type:start, session_id?, clarification_id?}` (live mode with questions open: `session_id` and `replies`, the taps in the form of `/reply`, no `clarification_id`), binary webm/opus chunks, `{type:stop}` | `ready`, `caption {text, final}`, `stopping {reason}`, `final {transcript, session}`, `empty`, `error {message, partial}` | M5 |
| `WS /api/voice` (field mode, F3) | `{type:start, mode:"field", field:"number"\|"name"\|"amount"\|"note", session_id?}` (no `clarification_id`), audio, `{type:stop}` | as above, but the result is `field {field, words, value}`. Starts no session, answers no question, **saves no audio**; audit `field_dictated {field, words}` (NRIC masked) | F3 |
| `POST /api/number/check` | `{value, name?, kind?}` (`kind` = the type picked) | `{type, ok, problem, display, registered, registered_name, name_warning, fits, banks}` (`fits` = another type this number is). Read-only, masked; drives the number card's Continue and the edit form's warning | F3 |
| `POST /api/sessions` | `{text, wait?}` | `session_id` + snapshot. `wait: false` returns at once in state `checking` and runs in the background | exists; `wait` M4 |
| `GET /api/sessions/{id}/events?after=N` | none (`Last-Event-ID` header honoured) | SSE stream: replays events after N, follows the run, closes on a pause event | M4 |
| `GET /api/sessions/{id}` | none | full snapshot (state, drafts, checks, questions) | exists |
| `POST /api/sessions/{id}/answer` | `{answers: {clarification_id: option}}` or `{clarification_id, text}`, plus `wait?` | new snapshot | exists |
| `POST /api/sessions/{id}/reply` | `{replies: [{question_id, option? or text?}], text?, wait?}`: taps, one typed text per question, and top-level text (typed or spoken). Each text at most 500 characters | new snapshot. 422 and no change if a reply doesn't fit the open questions; 404 unknown session; 409 if it isn't waiting | live mode |
| `POST /api/sessions/{id}/biometric` | `{passed}` | logged | exists |
| `POST /api/sessions/{id}/edit` | `{draft_index, source_account?, amount? (string), note?, recipient?, recipient_bank?, name_ok?}` (F3: `recipient` = a one-time recipient's new number) | new snapshot (new payload, `tries_left` 3). 422 `{field, message}` and no change if any check refuses it; 409 unless `awaiting_confirmation`. Audit: `draft_edited {draft_index, field, before, after}` per field, or `draft_edit_rejected`. At most `MAX_EDITS_PER_SESSION` (5) | F2 |
| `POST /api/sessions/{id}/step-up` | `{code}` | approval token | exists |
| `POST /api/sessions/{id}/cancel` | none | final snapshot. Also works while a request is being checked: it answers at once, and whatever the agents still return is thrown away | exists |
| `POST /gateway/devices` | `{device_id, public_key}` | enrolled | exists |
| `POST /gateway/payments` | `{payload, signature, device_id, approval_token?}` | references or reject code | exists |
| `GET /api/audit?session_id=` | none | hash-chained events | exists |
| `GET /api/audit/verify` | none | chain valid, or first broken event | new |
| `GET /api/demo/paynow` | - | `{numbers: [{number, name, scam, saved}], not_registered}` | presenter |
| `POST /api/demo/attack` | `{kind}` | gateway reply | exists, presenter |
| `GET /api/stats` | none | median/slowest latency, cost today | new, presenter |
| `GET /health` | none | ok | new |

## SSE session events
| Event | Data | Panel shows |
|---|---|---|
| `step` | `{name, status, detail?}` for heard, screened, drafted, checked, risk; status running/done/waiting/failed. Sent when an agent really starts and ends: screened = shield, drafted = parser, checked = blind check and the comparison, risk = limits. `waiting`: the step stopped for a question | spinner, tick, empty ring or ! per line |
| `ignored` | dropped text + reason | "Part of request ignored" banner |
| `question` | question + options | clarify bubble with buttons |
| `drafts_ready` | drafts, checks, risk level, canonical payload | draft cards + "Review and confirm" |
| `frozen` | failed check + message | stopped screen |
| `blocked` | risk reasons | blocked message |
| `error` | friendly message | "Please try again" |
| `done` | `{state, message}` for every other end (nothing drafted, cancelled, superseded, timed out) | plain message |

Every frame has `id:` = the session's event sequence number. The stream closes after `question`,
`drafts_ready`, `frozen`, `blocked`, `error` or `done` (the session then waits for the customer); a client
reconnects with `?after=<last id>`. Events are kept in memory only (`dcta/events.py`, 200 per session,
500 sessions); after a restart the page restores from `GET /api/sessions/{id}`.

## Data schema (SQLModel, `data/dcta.db`; money in integer cents)
| Table | Key columns |
|---|---|
| `customers` | `id`, `name`, `preferred_name` (greeting), `kyc_status` (Verified/Pending/Expired), `risk_rating` (Low/High) |
| `accounts` | `id`, `customer_id`, `name`, `aliases` JSON, `number_masked`, `balance_cents`, `is_default` |
| `payees` | `id`, `customer_id`, `kind` (person/biller/card), `display_name`, `aliases` JSON, `bank`, `account_masked`, `bill_ref`, `added_at`, `added_by` (seed/assistant), `paynow_proxy` (M8). Gateway inserts only |
| `paynow_directory` | `proxy`, `masked_name`, `scam_flag`, `name` (full, made up; for the presenter's list only) |
| `transactions` | `id`, `customer_id`, `source_account_id`, `payee_id`, `amount_cents`, `currency`, `rail`, `reference`, `session_id`, `created_at` |
| `sessions` | `id`, `customer_id`, `state`, `transcript`, `answers` JSON, `ignored` JSON, `created_at`, `updated_at` |
| `drafts` | `id`, `session_id`, `seq`, `draft` JSON, `parser_output` JSON, `validation` JSON, `risk` JSON |
| `devices` | `device_id`, `customer_id`, `public_key`, `enrolled_at` |
| `nonces` | `nonce`, `session_id`, `expires_at`, `used_at` |
| `audit_events` | `seq`, `session_id`, `type`, `data` JSON, `prev_hash`, `hash`, `created_at` |
| `llm_calls` | `id`, `session_id`, `model`, `purpose` (shield/parser/blind), `input_tokens`, `output_tokens`, `cache_read_tokens`, `ms`, `stop_reason` |
Audio: `data/audio/<sha256>.webm`. `data/` is gitignored. `python -m dcta.seed` rebuilds the DB from `seed/*.json`.

## Code layout
```
app.py                  FastAPI routes for /api and /gateway
dcta/
  config.py             model ids, limits, timeouts, env vars
  models.py             Pydantic models: intents, drafts, session states
  db.py                 SQLModel tables, engine, read-only session helper
  seed.py               rebuild DB from seed/*.json
  bank.py               read-only queries over bank tables
  orchestrator.py       session state machine, offline and live
  events.py             per-session SSE queue
  speech.py             Deepgram relay
  audit.py              hash-chained audit log
  stats.py              latency and cost for the drawer
  -- live mode (docs/11) --
  agent_flow.py         shield -> parser + blind check -> compare -> drafts. No database writes
  agent_models.py       forms of the agents' answers, FlowState, FlowResult
  conversation.py       one conversation per request; draws it for each agent
  llm_client.py         one wrapper for every model call: record, replay, usage
  shield_agent.py       shield call          shield_check.py    its code check
  parser_agent.py       parser loop, tools   parser_check.py, parser_questions.py    its code checks, its questions
  blind_agent.py        blind check call and its code check
  compare.py, differences.py    the two answers compared; what to ask about a difference
  name_rule.py, sums.py         when a name may be used without asking; "half of it", "the rest"
  message_check.py, provenance.py, proof.py    text an agent wrote; who said what; proof rules of the validator
  prompts/              shield_v3.md, parser_v4.md, parser_tools_v4.json, blind_v6.md (older versions stay)
  -- offline mode --
  shield.py             injection screen, drop-and-show (scam phrases too)
  parser.py             RuleParser, parser errors, fallback helpers that the parser agent uses
  lookup.py             the 3 read-only lookups of RuleParser
  blind_check.py        OfflineBlindChecker + its comparison
  -- both --
  resolver.py, clarify.py    intents -> drafts or questions; how a question is worded
  numbers.py, money.py       spoken amounts -> numbers; cents
  newpayee.py, paynow.py     new payees; PayNow formats and masking
  validator.py          rule checks
  editing.py            the edit form of the confirmation
  risk.py               KYC, limits, velocity, scam list
  signing.py            canonical JSON, payload, OTP service
  gateway.py            gateway checks + ledger writes
seed/                   customers, accounts, payees, billers, paynow JSON; history script
static/index.html       the page
evals/                  run.py, suites.py (offline), agents.py (live agents), budget.py, cases.py, harness.py, make_cases.py
                        data/*.yaml, cassettes/ (recordings), live_costs.jsonl (cost of every live eval call), results/ (gitignored)
tests/                  unit + API tests (offline)
```
**Write permissions:** `orchestrator.py` -> sessions, drafts, llm_calls. `gateway.py` -> transactions,
accounts.balance_cents, nonces, devices, step-up approval tokens. `audit.py` -> audit_events (insert only). `seed.py` -> rebuild only.
Everything else: no writes. A test checks imports of write helpers.

## Failures (everything fails closed)
| Failure | Behaviour |
|---|---|
| Agent call fails (timeout, HTTP error, unusable answer) | Tried once more, then the request stops. Nothing is drafted and live mode never goes on offline (docs/11) |
| Refusal | Parser: the server-side fallback answers. If that refuses too, or another agent refuses, the request stops |
| Offline blind check fails / 8 s timeout | Freeze |
| Deepgram drops | Keep partial caption in text box to finish by typing |
| Gateway reject | Code-specific message (e.g. `EXPIRED` -> "This took too long; please confirm again"); no auto-resubmit |
| Double-click Confirm | Second hits `REPLAY`; page shows first result |
| Page refresh | `GET /api/sessions/{id}` restores the panel |
**Concurrency:** one active session per customer (new utterance cancels the old); per-session asyncio lock;
gateway in one `BEGIN IMMEDIATE` transaction.

## Logging, cost, latency
- Target 4-7 s end of speech -> draft cards; ~US$0.05 per request (almost all parser). Measure via `llm_calls`.
- One JSON log line per step: session_id, step, ms, outcome. No personal data in app logs
  (transcripts/drafts go to the audit log only).
- Cache-read tokens of zero on repeat calls = cached prefix broke.
- Prices for reference: Opus 5.5 US$4 in / $20 out per M tokens, cache reads $0.20; Haiku 5.5 $0.10 / $0.50.

## F4 additions
- Table `billers` (id, name, aliases, `ref_format`, `ref_hint`, example): seeded from `seed/billers.json`, read-only for everyone else.
- `POST /api/payee/check` `{values}` -> `{ok, problems{field: text}, display, registered_name, name_warning, fits}` (read-only; the card number is never echoed).
- `POST /api/sessions/{sid}/edit-payee` `{values}` -> the session (422 `{field, message}` on a refusal; nothing changes).
- `GET /api/customer` also returns `banks` and `billers` for the Save payee card.
- Clarification `kind: "save_card"` (`field: "save_card"`, id `c<i>-savecard`) with `card {values, origins, problems, with_payment}`.
- Audit: `payee_edited`; the card number is masked (`****1111`) in every event and in persisted session data.
