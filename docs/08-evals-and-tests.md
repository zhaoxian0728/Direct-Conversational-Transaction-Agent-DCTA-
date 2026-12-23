# 08. Evals and tests

Live mode is described in `docs/11-pipeline-v3.md`, which wins where they differ. What this file says about the pipeline is offline mode.

## Unit and API tests (`tests/`, pytest, all offline, run on every change)
| Module | Must prove |
|---|---|
| `numbers.py` | 40 spoken amounts parse right ("a grand", "one point two k", "182 dollars 40", "5k", "fifty thousand") |
| `shield.py` | every attack in `attacks.yaml` is dropped; 20 normal requests untouched |
| `resolver.py` | two Johns ask; unknown payee asks; foreign `payee_ref` rejected; plausibility question fires |
| `parser.py` | tool loop with mocked client: tool round-trip, refusal, missing output, 6-round cap, timeout |
| `validator.py` | each of the 12 rules fails on a hand-made bad draft |
| `blind_check.py` | freezes on amount, payee and count mismatch, and on timeout (Claude mocked) |
| `risk.py` | each rule fires at its threshold and not one cent below |
| `gateway.py` | each of the 10 reject codes; a valid payment writes the ledger exactly once |
| `audit.py` | editing or deleting any event breaks `verify()` |
| Write rules | only the allowed modules import DB write helpers; parser tools cannot INSERT/UPDATE |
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
- Parser/clarify suites run against `RuleParser` by default and against live Claude with `--live`
  (needs `ANTHROPIC_API_KEY`; print estimated cost first).
- Held-out file reported separately; never tune on it.
