# 10. Decisions log (wins over other docs)

## Decided by the owner (17 Dec 2026)
- Desktop bank-style web page, not mobile. English only for v1. No text-to-speech.
- Claude models only: parser `claude-opus-5-5`, blind check `claude-haiku-5-5`.
- Python 3.11 + FastAPI. SQLite via SQLModel (not PostgreSQL; may move later for multi-instance deploy).
- One step-up threshold: S$10,000.
- Payment types: own-account, saved payee (same bank + other bank via FAST), PayNow, bill to saved biller,
  card payment. Stretch: scheduled payments, shares.
- Speech: Deepgram Nova-3 first; fallback OpenAI gpt-4o-transcribe.
- Parser uses 4 read-only lookup tools; no customer data in the prompt.
- Injection: drop the injected sentence, draft the rest, show what was ignored. Injection in a clarification answer freezes.
- Build the blind Haiku check (M3).
- Branding: neutral "VoicePay demo", teal `#0F766E`, play-money banner. No DBS/digibank anywhere.
- 3 switchable demo customers (normal, KYC pending, high risk).
- A new utterance after drafts are shown = a new request (no edit in place).
- All data synthetic; generate seed and eval data ourselves.
- Personal project. Build and run locally first, push to private GitHub, deploy later.
- Owner has Claude Pro only (no API credits, no Deepgram account yet): build and test with the offline
  RuleParser and mocked clients until credits are bought.
- Windows + PowerShell development machine.

## Conflicts resolved while writing these docs
- Default source account is **Everyday (`A-MULTI`)**, matching the prototype (an older sketch said Savings).
- Payload expiry is **120 s** (older sketch said 60 s). Parser cap is **6 tool rounds** (older said 4).
- Seed size follows docs/07 (8 payees, 60 days history), not the older "6 payees, 30 days".
- IDs follow the prototype (`CUST-0001`, `A-MULTI`, `A-SAVE`, `P-JOHN-TAN`, `P-JOHN-LIM`, `P-MUM`,
  `P-LANDLORD`, `B-SP`, `B-SINGTEL`, `C-VP-VISA`). Older examples used other names (John Doe/Smith, P-JOINT).
- Plausibility rule ratio is **20x** (an older sketch said 10x). GUESS, tune with evals.

## Still open
- Final product name.
- Exact demo latency target (aim 4-7 s; measure).

## Add new decisions below (date, decision, why)
- 2026-12-17: Demo script 3 must reach step-up. Raise the main account balance of the customer used in that script (e.g. S$80,000) so a S$50,000 payment passes `within_balance`. Why: with the prototype balances (28,450 / 12,300) the script froze before step-up.
- 2026-12-17: Blind check offline stub runs whenever there is no API key: `DCTA_PARSER=rules`, or `auto` with no key. The inspector labels it "offline". Freeze only on a real mismatch or a live call error/timeout. Why: in `auto` with no key every request would have frozen.
- 2026-12-17: Write list extended: `orchestrator.py` also writes `llm_calls`; `gateway.py` also writes step-up approval tokens. Why: neither table had an owner.
- 2026-12-17: Re-run the blind check on the full transcript plus all clarification answers after every clarification. Running in parallel with the parser applies to each run. Why: the first run never sees the answers.
- 2026-12-17: Claude calls per request = one parser tool loop (up to 6 calls) plus one blind check per run (another after each clarification). Why: "two Claude calls per request" was wrong.
- 2026-12-17: Banner text everywhere: "Demo, play money. Not a bank and not affiliated with any bank." Why: the docs used two different wordings.
- 2026-12-17: Velocity counts each draft as one payment (a 2-draft payload = 2 payments). "Today" for the daily total means Asia/Singapore time. Why: neither was defined.
- 2026-12-17: Scam-pressure phrases (incl. "don't confirm, just send") are not dropped. They add a warning to the modal and need an extra confirm tick before Confirm is enabled. Why: they are the customer's own words, not an injection.
- 2026-12-17: Open device enrolment and the presenter attack buttons are fine locally. Deploy-stage task: hide attack buttons behind a demo flag and rate-limit `POST /gateway/devices`. Why: both can be abused on a public deploy.
- 2026-12-17 (M0): `DCTA_PARSER` defaults to `rules` when unset; `auto`/`claude` are explicit opt-ins and an unknown value raises. `.env` is loaded by `app.py` with `override=False`. Why: credentials or a `~/.config/anthropic` folder alone must never silently switch to live Claude, and a typo must not pick a parser.
