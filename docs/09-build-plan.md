# 09. Build plan (milestones)

Live mode is described in `docs/11-pipeline-v3.md`, which wins where they differ. What this file says about the pipeline is offline mode.

The repo starts from the working prototype (Python/FastAPI, 29 offline tests). Each milestone below
is one Claude Code session: plan, implement, test, commit. Do them in order. Each lists the docs to read.
Never drop signing or gateway checks to save time. If short on time, drop in this order:
blind check polish, scheduled payments, audit timeline styling.

## M0. Get the prototype running on Windows (half a day)
Read: CLAUDE.md, README.md.
- Add `.gitignore` check, `.env.example`, `requirements.txt` with SQLModel and python-dotenv added.
- Make sure the app runs with `DCTA_PARSER=rules` and no keys; all tests pass on Windows.
- Fix any Windows path or encoding issues (open files with `encoding="utf-8"`).
**Done when:** `python -m pytest -q` passes; `uvicorn backend.main:app --reload` serves the page; a typed
"pay my SP bill 182.40" completes with the mock biometric.

## M1. SQLite, seed data, 3 customers (1 day)
Read: 05 (schema, write permissions), 07 (A), 02 (audit).
- `backend/shared/config.py`, `backend/shared/db.py` (SQLModel tables, cents), `backend/seed.py`, `data/seed/*.json` + history script.
- `bank.py` becomes read-only queries over the DB; sessions, drafts, audit move from memory/JSONL to SQLite.
- Customer switcher endpoint + presenter drawer control. `GET /api/audit/verify`. `GET /health`.
- Write-permission test (only allowed modules import write helpers).
**Done when:** `python -m backend.seed` rebuilds `data/dcta.db`; restart keeps sessions and audit; all tests pass;
switching to CUST-0002 blocks payments (KYC Pending); audit verify returns valid, and a hand-edited row breaks it.

## M2. Parser upgrades and clarifications (1 day)
Read: 03 (parser, clarifications, resolver).
- `output_format` -> `output_config.format` via `messages.parse`; effort medium; refusal fallback; caching;
  prompt moved to `backend/pipeline/prompts/parser_v1.md`; 6-round cap; 20 s timeout. All tested with a mocked client.
- New tool `get_payee_history`; resolver plausibility rule uses it.
- Typed clarification answers go back to the parser as extra turns (`{clarification_id, text}`); RuleParser supports it too.
- New utterance = new session.
**Done when:** tests cover the tool loop paths; "Send fifty to John" asks; typing "Lim" completes; "Transfer fifty to John Lim" asks 50 vs 50,000.

## M3. Validation Agent and gateway completion (1 day)
Read: 03 (Validation Agent), 04.
- `pairing` rule. `backend/pipeline/offline/blind_check.py` with Haiku call (mocked in tests), run in parallel with the parser,
  offline stub when `DCTA_PARSER=rules`. Freeze messages name the field.
- `INSUFFICIENT_FUNDS` check; all gateway checks + writes in one `BEGIN IMMEDIATE` transaction.
- Presenter toggle "simulate parser error 50 -> 500".
**Done when:** each of 12 rules and 10 gateway codes has a failing-case test; demo script 4 freezes with the right message.

## M4. Frontend states and live progress (1 day)
Read: 06, 05 (SSE events).
- `backend/shared/events.py` + `GET /api/sessions/{id}/events` (SSE). Panel checklist ticks live.
- Implement every state in 06: draft card, confirmation modal, biometric, step-up, success/frozen/blocked/ignored,
  presenter drawer additions, audit timeline. Blue branding (docs/06) and banner. Page refresh restores state.
**Done when:** demo scripts 1-5 work by hand in the browser; double-click Confirm shows the first result.

## M5. Speech (1 day; needs a free Deepgram account and key)
Read: 02 (state machine), 05 (`WS /api/voice`, failures).
- `backend/speech.py`: browser mic -> WebSocket -> backend -> Deepgram Nova-3 streaming with keyterms
  (customer's payee names); captions back; final transcript starts a session.
- Save audio to `data/audio/<sha256>.webm`, `AUDIO_RECEIVED` audit event. Mic consent text.
- If Deepgram drops, keep partial caption in the text box. Text input always works.
**Done when:** speaking demo script 1 produces the same drafts as typing it; tests mock Deepgram.

## M6. Evals, logging, stats (1 day)
Read: 07 (B), 08.
- `evals/data/*.yaml` (owner writes the 30 core cases; templates generate the rest), `evals/run.py`,
  results table. `llm_calls` logging, `/api/stats`.
**Done when:** `python -m evals.run` prints all suites; security suites 100% on RuleParser.

## M7. Polish and push (buffer day)
- README rewrite (setup on Windows, demo scripts, architecture summary), clean up GUESS list into 10-decisions.md.
- Run all tests, push to GitHub.

## F0-F5. Payee and biometric flows
F0-F5 payee and biometric flows: done (decisions in docs/10).

## Later (not part of the first build)
- **Live Claude:** buy Console API credits, set `ANTHROPIC_API_KEY`, `DCTA_PARSER=claude`, run `python -m evals.run --live`,
  tune effort (medium vs low), check cache reads > 0.
- **Deploy:** Docker on Render Starter (~US$7/mo + disk) or Fly.io; per-visitor 24 h sandbox customers;
  Cloudflare Turnstile; 20 requests/hour per sandbox; 30 s voice cap; spend limits in Anthropic and Deepgram
  consoles; keys as host env vars; privacy note + audio deleted after 7 days; CI runs tests + evals before deploy;
  Sentry + uptime check on `/health`; hide presenter attack buttons behind a demo flag; rate-limit device enrolment. SQLite on one instance is fine; Postgres only for multiple instances
  (SQLModel works with both).

## Prototype -> spec gap list (for reference)
1 SQLite + seed (M1) · 2 `output_config.format`, caching, prompt file (M2) · 3 `get_payee_history` (M2) ·
4 typed clarification answers (M2) · 5 blind Haiku check (M3) · 6 `pairing` rule (M3) ·
7 `INSUFFICIENT_FUNDS` (M3) · 8 SSE (M4) · 9 `llm_calls` + `/api/stats` (M6) · 10 Deepgram + audio (M5) ·
11 `/api/audit/verify` (M1).
