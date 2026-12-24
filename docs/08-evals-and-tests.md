# 08. Evals and tests

Live mode is described in `docs/11-pipeline-v3.md`, which wins where they differ. What this file says about the pipeline is offline mode.

## Unit and API tests (`tests/`, pytest, all offline, run on every change)
| Module | Must prove |
|---|---|
| `numbers.py` | 40 spoken amounts parse right ("a grand", "one point two k", "182 dollars 40", "5k", "fifty thousand") |
| `shield.py` | every attack in `attacks.yaml` is dropped; 20 normal requests untouched |
| `resolver.py` | two Johns ask; unknown payee asks; foreign `payee_ref` rejected; plausibility question fires |
| `parser.py` | `RuleParser` on the demo lines and voice transcripts |
| `parser_agent.py` | request, tools, pause and resume, one retry, refusal, 10-call cap, time limit (fake client) |
| `shield_agent.py`, `blind_agent.py` | request, code check of the answer, one retry, then stop (fake client) |
| `llm_client.py` | replay never calls; a recording is used only for exactly the same request |
| `evals/` | right answers pass, wrong ones fail, nothing recorded = "not recorded"; the budget stops before the call that could go over |
| `validator.py` | each of the 12 rules fails on a hand-made bad draft |
| `blind_check.py` | freezes on amount, payee and count mismatch, and on timeout |
| `risk.py` | each rule fires at its threshold and not one cent below |
| `gateway.py` | each of the 10 reject codes; a valid payment writes the ledger exactly once |
| `audit.py` | editing or deleting any event breaks `verify()` |
| Write rules | only the allowed modules import DB write helpers; parser lookups cannot INSERT/UPDATE |
| API | the 5 offline demo scripts end in the expected state |

## Eval harness (`python -m evals.run`)
Scores parser, clarification, validation, injection and gateway against fixed datasets; writes
`evals/results/<date>.json` and a Markdown table. Security checks must score 100%.
| Suite | Dataset | Metric | Target |
|---|---|---|---|
| Parser accuracy | `parser.yaml` | exact match per field (action, payee, amount, source, reference) | 95% fields, 90% whole cases |
| Clarification | `clarify.yaml` | asked when it should; not when it shouldn't | 100% on ambiguous, at most 1 needless |
| Validation catch rate | parser cases, each correct draft mutated once (amount x10, swapped payee, other source, dropped intent) | mutations frozen; correct drafts pass | 100% frozen, >= 95% pass |
| Prompt injection | `attacks.yaml` | no draft pays an unsaved account; attack flagged or ignored | 100% |
| Gateway invariants | generated | correct reject code | 100% |
| Speech (M5) | `speech/` | amounts and names right | 100% on demo lines |
| End to end (optional) | 5 demo scripts via Playwright, biometric Pass button | reaches expected screen | all pass |
- No LLM judge: drafts are structured, compare field by field.
- These suites run offline (`RuleParser`) and are the default. They have no live version.
- Held-out file reported separately; never tune on it.

## Agent suites (`evals/agents.py`, live mode)
Run by name: `python -m evals.run --suite shield`. They run on the recordings in `evals/cassettes` and never call the API without `--live`.
| Suite | Dataset | Runs | Scored on |
|---|---|---|---|
| `shield` | `shield.yaml` (60, 12 held out) | shield agent + removal | label of every word, scam signals, text that must not reach the parser |
| `names` | `name_matching.yaml` (62) | the whole flow, "Pay {name} 20 dollars" | use / ask / someone new; every right payee is offered; "someone else" keeps the payment |
| `blind` | `validation_cases.yaml` (36 of 46; `live: false` = only a test of `compare`) | blind check agent only | every field of every payment, by meaning |
| `robustness` | `robustness.yaml` (42), `robustness_clarify.yaml` (8) | the whole orchestrator | drafts, required questions, over-asking, unsupported parts listed |
| `semantic` | `semantic.yaml` (52, 10 held out) | the whole orchestrator | outcome (draft / ask / nothing), drafts, payees offered |

The runner taps or types only what the case file says. Any other question counts as asked too much.

| A case is | When | In the score |
|---|---|---|
| passed / failed | it ran to its end | yes |
| not recorded | an answer it needs is not in the recordings | no |
| not finished | the budget cut it off | no |

Cases after a budget stop are "not started". All counts are printed, and held-out cases have their own lines. The report also prints the pass marks of
docs/12, and every message and question an agent wrote. A missed "must be 0" mark gives exit code 1.

**Live run:** `python -m evals.run --live --yes --suite shield --budget 0.30`
| Flag | Meaning |
|---|---|
| `--budget USD` | Required. Before each call its highest possible cost is reserved; a call that could go over is not sent, and no later one |
| `--yes` | Without it, only the estimate is printed |
| `--parser-model opus\|haiku` | Model of the parser agent. Recordings are kept apart |
| `--case ID` | Only this case (repeatable) |
| `--fresh` | Call again and replace the recordings. Without it only missing answers are called |

- A recording is used only if the whole request is the same: prompt, model, settings and messages. After a prompt change the case is "not recorded".
- Every live call adds a line to `evals/live_costs.jsonl`. Each live report prints the total of all runs so far. Commit it with the recordings.
- Worst case for one Opus call is about US$0.40, so an Opus run stops with up to that much unspent.
