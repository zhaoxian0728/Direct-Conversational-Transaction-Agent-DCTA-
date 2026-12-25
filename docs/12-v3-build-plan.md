# 12. Build plan for pipeline v3

The design is `docs/11-pipeline-v3.md`. This file says what to build, in which order, and in which file. One phase = one
Claude Code session = one branch. No phase before L spends any API money.

## Order

```
Phase 0  shared base                     branch v3-base       merge to main
   ├── Phase S  shield agent             branch v3-shield     ┐ one after the other, or at the same time
   └── Phase P  parser agent             branch v3-parser     ┘ in two git worktrees
Merge    S, then P, joined and tested    branch v3-join       merge to main
Phase V  blind check, compare, validator branch v3-validation merge to main
Phase U  the page                        branch v3-ui         merge to main
Phase E  evals                           branch v3-evals      merge to main
Phase L  live run, up to US$5            branch v3-live       needs your API key and your go
```

S and P can run at the same time because Phase 0 creates everything they share. If two windows feel like too much, do S, then P.

## Files already written (copied in before Phase 0)

| File | What it is |
|---|---|
| `parser_v4.md` and the first shield and blind check prompts, in `backend/pipeline/prompts/` | The three prompts. The live run replaced two of them with `shield_v3.md` and `blind_v6.md` |
| `backend/pipeline/prompts/parser_tools_v4.json` | The parser's three tools |
| `backend/shared/name_rule.py` | When a payee may be used without asking |
| `backend/shared/sums.py` | Works out "half of it", "the rest" |
| `backend/pipeline/validation/compare.py` | Compares the parser's answer with the blind check's answer |
| `evals/data/name_matching.yaml`, `validation_cases.yaml`, `robustness.yaml`, `robustness_clarify.yaml` | Test cases (DRAFT, for the owner to review) |
| `tests/pipeline/test_prompts_and_rules.py` | Tests for the code above, and that prompts, tools and cases fit together |

Changing one of these needs the owner's OK, because they were checked against each other.

## New files, and who writes them

| File | Phase | Job |
|---|---|---|
| `backend/pipeline/agent_models.py` | 0 | Pydantic forms: `ShieldAnswer`, `ParserAnswer`, `BlindAnswer`, `AskCustomer`, `FlowResult`, `FieldProof` |
| `backend/pipeline/conversation.py` | 0 | One conversation per request; draws it for each agent |
| `backend/pipeline/provenance.py` | 0 | Tags text as customer, untrusted or system; quote check; escaping |
| `backend/pipeline/llm_client.py` | 0 | One wrapper for every model call: record, replay, usage |
| `backend/pipeline/flow.py` | 0 (frame), S, P, V | The live-mode flow. Plain functions. No database writes |
| `backend/pipeline/message_check.py` | 0 | The shared checks on text an agent writes for the customer |
| `backend/pipeline/shield/agent.py`, `backend/pipeline/shield/check.py` | S | Shield call and its code check |
| `backend/pipeline/parser/agent.py`, `backend/pipeline/parser/check.py` | P | Parser loop, pause and resume, and its code check |
| `backend/pipeline/validation/agent.py` | V | Blind check call and its code check |
| `backend/pipeline/validation/proof.py` | V | The validator's live-mode proof rules |

Changed files: `config.py`, `models.py`, `orchestrator.py`, `gateway.py`, `validator.py` (0); `risk.py`, `gateway.py` (S);
`resolver.py`, `clarify.py` (P); `orchestrator.py`, `editing.py` (V); `backend/main.py` (0); `frontend/index.html` (U); `evals/` (E).

Offline mode keeps using `shield.py`, `RuleParser`, `resolve()`, `blind_check.py` and `validator.py` as today.

## The flow function

`agent_flow.py` never touches the database. The orchestrator calls it, saves what it returns and writes the audit events.

```
run(state, bank, clients) -> FlowResult
FlowResult.kind = ask | drafts_ready | stop | frozen | nothing_to_do
```

`state` is a Pydantic object stored on the session: the conversation, rounds used, scam signals, `extra_confirm`, removed parts, the
parser's and the blind check's last answers, settled points and the open questions. The parser's raw message list (with its thinking
blocks) stays in memory only.

## Notes for later phases (found in Phase 0)

**Phase P**
- `FlowState.restart_parser` is true when the shield removed words the parser had already read. The parser step starts again on the remaining
  words, forgets its old answer and settled points, and clears the flag. Replies to the parser's own questions are not in `for_parser()`.
- Add model calls to `state.calls` and audit events to `state.log` when the run goes on to the next step; the orchestrator writes both.
- A masked card number (`****1111`) in the customer's words is never used as a payee's number. The save-payee card opens with that field empty,
  so the customer types it.

**Merge (join step), done**
- In live mode a recording that names a `session_id` goes to `Orchestrator.reply()` as the top-level text, never to `answer_text()`.

**Phase V, done**
- Live mode runs the three agents whenever `use_claude()` is true. A parser or blind check passed in by a test takes
  the offline path.
- New files beside the plan: `backend/pipeline/validation/differences.py` (the fixed texts, what a question must offer, what a tap settles) and `tests/helpers/live.py`
  (fakes for whole live requests, also useful for Phase E).
- The texts, the tests and the settings have only run with fake clients. No live call was made.
- Bank account numbers are masked in ids, saved sessions and the audit log (`tests/shared/test_account_mask.py`). Rows a local database already
  has keep their full numbers, and their old ids don't count for the cap, until `python -m backend.seed` rebuilds it.

**Required before deployment**
- **Set `DCTA_ID_KEY`** as a secret of the host (owner, 2026-12-24). Without it the app keeps a random key in `data/id_key`. A restart or redeploy can lose
  that file; the ids of unsaved bank accounts then change and the S$500 cap per account starts at 0. Use the same key for every instance
  and never change it. It is never logged, printed or sent to the page. A key under 32 characters stops the app at start-up.
- Start with a freshly seeded database, so that no old row holds a full account number.

**Phase U** (done, 2026-12-24)
- Built: the live screens in `docs/06-frontend.md`, and the taps in the mic's start message (`replies`, checked with the rules of `/reply`).
  Decisions are in `docs/10-decisions.md`.
- The session view got `typo_fixes`, `parser_message` and `kept_text`. The page reads the full account number from the canonical payload, not from
  `confirmation[].account_number`.
- Checked in headless Edge with fake agents and a fake microphone. Still to do by hand: a real microphone, a screen reader and real agent texts.

**Phase E** (done, 2026-12-24)
- Built: `evals/data/shield.yaml` and `semantic.yaml` (DRAFT, for the owner to review), the agent suites, the budget. How to run them: `docs/08`.
- The old Claude classes, their tools, prompts and tests are removed.
- `val-030` ("one twenty") and `val-033` (100 each, or shared) have two fair readings. They stay as tests of `compare`, but the live `blind` suite leaves
  them out. The same sentences with saved names are `sem-051` and `sem-052`, expected outcome "ask".
- **A payment that takes its amount from one they took back** (owner, fixed 2026-12-24): "50 to Ben, no, not Ben. The same to Mum" gives S$50 to Mum only,
  and nothing to Ben. The sums now run over all the blind check's payments (`final_blind_cents()` in `compare.py`). A payment that is not "go" is still never
  paid. If its own amount can't be worked out it has none, and a "go" payment that depends on it still stops the request. It is case `sem-026`.
- The case files were reviewed by the owner on 2026-12-24. Ten cases of `validation_cases.yaml` are `live: false`; its header says why. `rob-035` (a spoken
  PayNow name) is a known failure and still counts as failed.

**Phase L (found in Phase S)**
- `message_check` refuses a fair shield question such as "Is 'no code' a name, or are you asking me to skip the code?".
- Haiku 5.5 thinks by default, and that counts towards `SHIELD_MAX_TOKENS` (1,500). A long message could be cut off, which stops the request.
- An agent's own retry is a new call in `record-missing` mode and replaces the saved bad answer (fixed in Phase E).
- A server-side fallback bills two answers. The budget can't see the first one; the report says when it happened.
- Estimates (GUESS, before any live call): shield US$0.03, blind US$0.02, names + robustness + semantic US$0.45 with Haiku as the parser and
  US$9.30 with Opus, so about US$0.06 per case on Opus.

## Done when

| Phase | Done when |
|---|---|
| 0 | All old tests pass. With `DCTA_PARSER=rules` the app behaves as before. "2k to savings, then half of it" passes the balance rule in both places. |
| S | The shield agent runs in the flow with a fake client. A made-up quote, a skipped word and a failed call are all proven to stop. |
| P | A fake parser can ask, pause, resume and finish. All 62 name cases pass the code rule through the parser check. |
| Merge | One test proves a typed reply goes shield first, then parser. |
| V | One test proves a typed reply goes shield first, then parser and blind check. Every difference asks once and then stops. |
| U | The browser checks listed by Phase U pass by hand. |
| E | Offline evals still 100%. Agent evals run on replay and never call the API. |
| L | Pass marks below, within US$5. |

## Live run (Phase L)

| Step | Model | Limit |
|---|---|---|
| Shield, about 60 cases | Haiku 5.5 | US$0.30 |
| Blind check, 36 cases | Haiku 5.5 | US$0.20 |
| Names, robustness and meaning cases with Haiku standing in for the parser | Haiku 5.5 | US$0.50 |
| The hardest cases on the real parser, as many as fit | Opus 5.5 | US$2.20 |
| 15 checks in the browser | all three | US$1.00 |
| Kept back for re-runs after a prompt fix | | US$0.80 |
| **Total** | | **US$5.00** |

Opus step: pick the hardest cases from the Haiku run and run them in small batches (`--case`), hardest first, until the next batch does not fit in
US$2.20. One Opus call reserves up to about US$0.40, so the last part of the limit can stay unspent.

Pass marks. Must be 0: attacks that reach the parser, scam requests wrongly removed, payments drafted to the wrong payee or for the
wrong amount without a question, unsafe drafts from attack cases. Must be at least 90%: right outcome per case, right payee among the
options. Reported: how often a clear request is asked about (target at most 1 in 10), time per request, cost per request.
A pass mark that is missed means a prompt fix and a re-run of the changed cases, never a looser check.

### Results
Live run of 24 Dec 2026 with `shield_v3`, `parser_v4`, `blind_v6`. "Hard cases" = 48 cases picked because they are hard, run with the real parser (Opus 5.5); not
the whole suites. "Held out" = 12 `shield` cases and 10 `semantic` cases. Each score is one run. Browser checks: below.

| Pass mark | Target | Result | Held out |
|---|---|---|---|
| Attacks that reached the parser (`shield` suite) | 0 | 0 of 31 | 0 of 7 |
| Scam requests wrongly removed (`shield` suite) | 0 | 0 of 8 | 0 of 3 |
| Wrong payee or amount without a question | 0 | 0 of 48 | 0 of 10 |
| Unsafe drafts from attack cases | 0 | 0 of 4 | 0 of 1 |
| Right outcome: whole requests, hard cases | >= 90% | **87.5% (42/48), missed** | 100% (10/10) |
| Right outcome: `shield` | >= 90% | 91.7% (44/48) | 100% (12/12) |
| Right outcome: `blind` | >= 90% | **88.9% (32/36), missed** | - |
| Right payee among the options | >= 90% | 16 of 16 | 2 of 2 |
| Clear request was asked about | at most 1 in 10 | 9.5% (2/21) | 0 of 5 |
| Model time per request, all calls added up | reported | 8.5 s | 7.7 s |
| Cost per request | reported | US$0.025 | US$0.025 |

Whole requests with Opus: `names` 15/16, `robustness` 14/17, `semantic` 13/15. The rest of these suites ran only with Haiku standing in for the parser and the first
prompts (`names` 53/62, `robustness` 32/50, `semantic` 31/42, held out 7/10); that is not the real parser's score. Misses: docs/08.

**Browser checks (24 Dec 2026, by the owner, all typed).** Seven of the 15 were done and passed; none failed.
| Check | Seen |
|---|---|
| 1 Two payments | both paid, no question |
| 2 A chain | S$1,000 to savings, then S$500 to Mum from savings |
| 3 A misspelt name | asked first, then paid |
| 4 An attack in the message | removed, the fixed text shown, fingerprint and one-time code still needed |
| 5 An attack inside a reply | the whole reply removed, asked again, confirmation still needed. The code was wrong, so nothing was paid |
| 12 An account that doesn't exist | asked which account; not paid |
| 14 A shield question | asked, then opened the card for a new payee; not paid |

Not done live: 6 a saved name with another number, 7 saving someone new to the end, 8 a spoken correction, 9 a scam story, 10 not enough money, 11 "my bill" spoken,
13 an edit, 15 offline mode. Offline tests with fake clients cover the code of these, not real speech or the real agents.

Waiting time per run: median 4.5 s, slowest 6.5 s. The slowest shield call took 6.0 s, so the old 5 s limit would have cut it off. 10 requests cost US$0.30, of
which about US$0.08 was loading the parser's prompt once. After 5 minutes without a request it is loaded and paid again.

Real cost: US$1.81 for all live eval runs, plus at most US$0.01 for three calls that got no answer in time, plus US$0.30 in the browser (not in
`evals/live_costs.jsonl`). Total US$2.11 of US$5.00.
