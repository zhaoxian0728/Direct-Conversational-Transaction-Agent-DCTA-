# VoicePay demo (DCTA): project instructions for Claude Code

## What this is
A desktop web demo of a **Direct Conversational Transaction Agent**: a customer types or speaks a
payment request ("move a grand to savings and pay my Singtel bill, 65 dollars"), Claude turns it
into JSON **drafts**, independent checks validate them, the customer confirms in a fixed-code modal,
passes a mock biometric, and the **browser** signs the payload. A mock bank gateway executes only
signed, validated payloads. Play money only; it is not a bank.

Solo personal project. Goal: works locally first, then GitHub, then (later) a public deploy.

## Non-negotiable safety rules (never break these, even if a task seems to ask)
1. The LLM is a **draft generator only**. No LLM output, tool or prompt can move money or call the gateway.
2. Only `backend/bank/gateway.py` writes `transactions`, `accounts.balance_cents`, `nonces`, `devices`.
   Gateway also writes step-up approval tokens, and inserts (never updates/deletes) `payees` from a signed,
   step-up-approved add_payee payload. Only `backend/pipeline/orchestrator.py` writes `sessions`, `drafts`, `llm_calls`. Only `backend/shared/audit.py` writes `audit_events` (insert only).
   Everything else is read-only. A test enforces this; keep it passing.
3. The backend never holds a signing key. The browser makes a non-extractable ECDSA P-256 key (WebCrypto)
   and sends signed payloads **straight to `/gateway`**.
4. The confirmation modal is rendered by fixed code from the canonical payload, never from LLM text.
5. Fail closed: if anything is unsure, broken or times out, nothing is drafted or sent.
   The blind check never "passes by default".
6. Lookup tools are read-only and return masked data only; `ask_customer` only shows a question. Free-text
   fields from bank data (nicknames, notes) never reach an agent in live mode; in offline mode they are data,
   never instructions.
7. Money is stored as **integer cents**. Amounts in payloads are strings with 2 decimals.
8. Never commit secrets. Keys live in `.env` (gitignored). Never send keys to the browser.
9. Neutral branding: "VoicePay demo", primary blue `#2A78D6` (dark `#1B5BAE`, tint `#EAF2FC`), font Inter, visual reference `docs/06-frontend.md` and the pictures in `docs/readme/`, banner "Demo, play money. Not a bank and not affiliated with any bank." No DBS/POSB/digibank names,
   logos or red anywhere in UI, seed data or copy.

## Stack
- Python 3.11, FastAPI, Uvicorn, Pydantic v2, SQLModel on SQLite (`data/dcta.db`), pytest.
- Frontend: one page `frontend/index.html` with plain JavaScript. No React, no build step.
- Claude (live mode): shield and blind check = `claude-haiku-5-5`, parser = `claude-opus-5-5` (Messages API,
  manual tool loop).
- Speech: Deepgram Nova-3 relayed over WebSocket (later milestone).
- Developer machine is **Windows** (PowerShell). Use cross-platform paths (`pathlib`), no bash-only scripts.

## Commands (PowerShell, from repo root, venv active)
```
py -3.11 -m venv .venv ; .\.venv\Scripts\Activate.ps1   # first time
pip install -r requirements.txt
python -m backend.seed                 # rebuild demo database (after milestone 1)
uvicorn backend.main:app --reload            # open http://127.0.0.1:8000 (must be localhost for WebCrypto)
python -m pytest -q                 # all tests, offline
python -m evals.run                 # eval suites (after milestone 6); --suite NAME; live: --suite shield --live --yes --budget 0.30
python -m evals.make_cases          # regenerate template parser cases (deterministic)
```

## No API credits yet
The owner has Claude Pro only (no Console API credits, no Deepgram key yet). So:
- Default `DCTA_PARSER=rules` (offline `RuleParser`). All tests must pass offline with no keys.
- Write the Claude code paths fully, but test them with the Anthropic client **mocked**.
- Never make a live API call from tests. Live suites live in `evals/` and are opt-in.

## Where the details are (read the relevant doc before starting a task)
| Doc | Read when |
|---|---|
| `docs/01-product.md` | Scope, payment types, branding, demo scripts |
| `docs/02-architecture.md` | Trust zones, components, session state machine |
| `docs/03-agent-pipeline.md` | Parser, tools, clarifications, resolver, Validation Agent, blind check, injection |
| `docs/04-risk-signing-gateway.md` | Risk rules, step-up, signing, canonical payload, gateway checks |
| `docs/05-backend-api-and-data.md` | API routes, SSE events, DB schema, code layout, failures, logging |
| `docs/06-frontend.md` | Look and feel, layout, every UI state |
| `docs/07-data-generation.md` | Seed JSON and eval dataset formats |
| `docs/08-evals-and-tests.md` | Test requirements per module, eval suites, targets |
| `docs/09-build-plan.md` | Milestones, tasks, "done when" checks. **Start here for any milestone.** |
| `docs/10-decisions.md` | Decision log and resolved conflicts. Wins over other docs if they disagree. |
| `docs/11-pipeline-v3.md` | Pipeline v3: the three agents. Wins over docs 01 to 09. |
| `docs/12-v3-build-plan.md` | Pipeline v3 build plan. **Start here for v3 work.** |

## How to work in this repo
- Work one milestone (from `docs/09-build-plan.md`) at a time. Plan first, then implement.
- Keep the existing prototype working while changing it; extend, don't rewrite from scratch.
- After each change: run `python -m pytest -q`. If tests fail, re-run only the failing ones while fixing.
- Add or update tests for every behaviour you add. Security checks need tests that prove rejection.
- If a doc is ambiguous or two docs disagree, follow `docs/10-decisions.md`; if still unclear, ask me
  instead of guessing. Mark any assumption you make with a `# GUESS:` comment and list it in your summary.
- When we make a new decision, add a line to `docs/10-decisions.md`.
- Keep functions small and typed. No new dependencies without saying why.
- At the end of a milestone, summarise: what changed, tests run and result, open guesses.
