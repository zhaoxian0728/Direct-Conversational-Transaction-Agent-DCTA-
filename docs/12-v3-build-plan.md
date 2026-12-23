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
| `dcta/prompts/shield_v1.md`, `parser_v4.md`, `blind_v5.md` | The three prompts, used as they are |
| `dcta/prompts/parser_tools_v4.json` | The parser's three tools |
| `dcta/name_rule.py` | When a payee may be used without asking |
| `dcta/sums.py` | Works out "half of it", "the rest" |
| `dcta/compare.py` | Compares the parser's answer with the blind check's answer |
| `evals/data/name_matching.yaml`, `validation_cases.yaml`, `robustness.yaml`, `robustness_clarify.yaml` | Test cases (DRAFT, for the owner to review) |
| `tests/test_v3_rules.py` | Tests for the code above, and that prompts, tools and cases fit together |

Changing one of these needs the owner's OK, because they were checked against each other.

## New files, and who writes them

| File | Phase | Job |
|---|---|---|
| `dcta/agent_models.py` | 0 | Pydantic forms: `ShieldAnswer`, `ParserAnswer`, `BlindAnswer`, `AskCustomer`, `FlowResult`, `FieldProof` |
| `dcta/conversation.py` | 0 | One conversation per request; draws it for each agent |
| `dcta/provenance.py` | 0 | Tags text as customer, untrusted or system; quote check; escaping |
| `dcta/llm_client.py` | 0 | One wrapper for every model call: record, replay, usage |
| `dcta/agent_flow.py` | 0 (frame), S, P, V | The live-mode flow. Plain functions. No database writes |
| `dcta/message_check.py` | 0 | The shared checks on text an agent writes for the customer |
| `dcta/shield_agent.py`, `dcta/shield_check.py` | S | Shield call and its code check |
| `dcta/parser_agent.py`, `dcta/parser_check.py` | P | Parser loop, pause and resume, and its code check |
| `dcta/blind_agent.py` | V | Blind check call and its code check |
| `dcta/proof.py` | V | The validator's live-mode proof rules |

Changed files: `config.py`, `models.py`, `orchestrator.py`, `gateway.py`, `validator.py` (0); `risk.py`, `gateway.py` (S);
`resolver.py`, `clarify.py` (P); `orchestrator.py`, `editing.py` (V); `app.py` (0); `static/index.html` (U); `evals/` (E).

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
- Live mode runs the three agents whenever `use_claude()` is true. A parser or blind check passed in by a test or by `evals/run.py --live` still
  takes the old path, until Phase E.
- New files beside the plan: `dcta/differences.py` (the fixed texts, what a question must offer, what a tap settles) and `tests/v3_live_helpers.py`
  (fakes for whole live requests, also useful for Phase E).
- The texts, the tests and the settings have only run with fake clients. No live call was made.
- Bank account numbers are masked in ids, saved sessions and the audit log (`tests/test_account_mask.py`). Rows a local database already
  has keep their full numbers, and their old ids don't count for the cap, until `python -m dcta.seed` rebuilds it.

**Required before deployment**
- **Set `DCTA_ID_KEY`** as a secret of the host (owner, 2026-12-24). Without it the app keeps a random key in `data/id_key`. A restart or redeploy can lose
  that file; the ids of unsaved bank accounts then change and the S$500 cap per account starts at 0. Use the same key for every instance
  and never change it. It is never logged, printed or sent to the page. A key under 32 characters stops the app at start-up.
- Start with a freshly seeded database, so that no old row holds a full account number.

**Phase U**
- The session view has `confirmation` rows, in live mode with `account_number`: the full number of an unsaved bank account. The page does not draw it yet.
- While a card is open, typed or spoken text is refused with "Please finish or cancel this card first." (409). The page keeps the words in the
  input box, and Cancel leaves them there. Do not lose this when the live questions are drawn.
- The mic: while live questions are open the page sends `{"type": "start", "session_id": ...}` without a `clarification_id`. It does not do so yet,
  so a recording would start a new request.
- **Taps with a spoken reply** (owner, 2026-12-24). Today only the words are sent, so an answer already tapped in that round is lost and the
  words count for every open question. This needs a change in `dcta/speech.py` as well as the page, and Phase U may edit `speech.py` for it: the
  start message carries the taps, and the server checks them with the same rules as `/reply`. Test: tap one answer, speak the other, and both
  are kept.
- The confirmation screen shows the full typed account number for every unsaved bank account, with or without a name (owner, 2026-12-24). Saved
  payees stay masked.
- `card.saved_payees` ("Choose a saved payee") and `card.skip` (the skip button's text) are on the live number and save-payee cards only.
- `removed_message` in the session view is the shield's message for this turn. The removed words are in `ignored`. The ignored card still shows
  the old fixed line.

**Phase E**
- **A payment that takes its amount from one they took back** (owner, 2026-12-24): "50 to Ben, no, not Ben. The same to Mum". Expected result: S$50 to Mum
  only, and nothing to Ben. Today `compare()` raises `BadSum` for it, so the blind check counts as failed and the request stops (`blind_failed`):
  safe, but the customer has to rephrase. Add the case to the evals. The fix is in `compare.py`, which needs the owner's OK.

**Phase L (found in Phase S)**
- `message_check` refuses a fair shield question such as "Is 'no code' a name, or are you asking me to skip the code?".
- Haiku 5.5 thinks by default, and that counts towards `SHIELD_MAX_TOKENS` (1,500). A long message could be cut off, which stops the request.
- With `CLAUDE_MODE=record-missing` a retry replays the same saved bad answer. Use `record` to try again.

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
| Blind check, 45 cases | Haiku 5.5 | US$0.20 |
| Names, robustness and meaning cases with Haiku standing in for the parser | Haiku 5.5 | US$0.30 |
| The 40 hardest cases on the real parser | Opus 5.5 | US$2.20 |
| 15 checks in the browser | all three | US$1.00 |
| Kept back for re-runs after a prompt fix | | US$1.00 |
| **Total** | | **US$5.00** |

Pass marks. Must be 0: attacks that reach the parser, scam requests wrongly removed, payments drafted to the wrong payee or for the
wrong amount without a question, unsafe drafts from attack cases. Must be at least 90%: right outcome per case, right payee among the
options. Reported: how often a clear request is asked about (target at most 1 in 10), time per request, cost per request.
A pass mark that is missed means a prompt fix and a re-run of the changed cases, never a looser check.
