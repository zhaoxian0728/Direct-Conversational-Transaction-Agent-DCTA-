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
