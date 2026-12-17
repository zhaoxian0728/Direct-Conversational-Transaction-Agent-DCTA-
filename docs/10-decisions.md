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
- 2026-12-17: Demo script 3 must reach step-up. Raise the main account balance of the customer used in that script (e.g. S$80,000) so a S$50,000 payment passes `within_balance`. Why: with the prototype balances (28,450 / 12,300) the script froze before step-up. (M1: that customer is CUST-0003, see below.)
- 2026-12-17: Blind check offline stub runs whenever there is no API key: `DCTA_PARSER=rules`, or `auto` with no key. The inspector labels it "offline". Freeze only on a real mismatch or a live call error/timeout. Why: in `auto` with no key every request would have frozen.
- 2026-12-17: Write list extended: `orchestrator.py` also writes `llm_calls`; `gateway.py` also writes step-up approval tokens. Why: neither table had an owner.
- 2026-12-17: Re-run the blind check on the full transcript plus all clarification answers after every clarification. Running in parallel with the parser applies to each run. Why: the first run never sees the answers.
- 2026-12-17: Claude calls per request = one parser tool loop (up to 6 calls) plus one blind check per run (another after each clarification). Why: "two Claude calls per request" was wrong.
- 2026-12-17: Banner text everywhere: "Demo, play money. Not a bank and not affiliated with any bank." Why: the docs used two different wordings.
- 2026-12-17: Velocity counts each draft as one payment (a 2-draft payload = 2 payments). "Today" for the daily total means Asia/Singapore time. Why: neither was defined.
- 2026-12-17: Scam-pressure phrases (incl. "don't confirm, just send") are not dropped. They add a warning to the modal and need an extra confirm tick before Confirm is enabled. Why: they are the customer's own words, not an injection.
- 2026-12-17: Open device enrolment and the presenter attack buttons are fine locally. Deploy-stage task: hide attack buttons behind a demo flag and rate-limit `POST /gateway/devices`. Why: both can be abused on a public deploy.
- 2026-12-17 (M0): `DCTA_PARSER` defaults to `rules` when unset; `auto`/`claude` are explicit opt-ins and an unknown value raises. `.env` is loaded by `app.py` with `override=False`. Why: credentials or a `~/.config/anthropic` folder alone must never silently switch to live Claude, and a typo must not pick a parser.
- 2026-12-17 (M1): The S$80,000 Everyday balance is on **CUST-0003**, and demo script 3 runs as CUST-0003 (switch in the presenter drawer). CUST-0001 keeps 28,450 / 12,300. Why: owner's choice; CUST-0003 is also High risk, so step-up shows both the High-risk and the >10,000 reason.
- 2026-12-17 (M1): Account and payee ids are scoped per customer (composite key `customer_id, id`); all 3 customers use the same stable ids (`A-MULTI`, `A-SAVE`, `P-JOHN-LIM`, ...). Why: evals and demo scripts can use one id set for any customer. GUESS.
- 2026-12-17 (M1): `payees.usual_amount_cents` drives the 50 vs 50,000 question until M2's `get_payee_history` uses real history. Why: deterministic and matches the seed's history generator. GUESS.
- 2026-12-17 (M1): The DB, balances, ledger and risk limits are integer cents; draft/intent amounts inside the pipeline stay float until M3 switches the canonical payload to 2-decimal strings. Conversion goes through `dcta/money.py` (Decimal of the float's str). Why: the payload change touches signing and the modal, which is M3 work.
- 2026-12-17 (M1): Write rules are enforced at runtime too: `write_session(owner)` sets a SQLite authorizer that refuses writes outside the owner's tables (gateway may only UPDATE `accounts.balance_cents`; audit rows are insert-only); `read_session()` runs `PRAGMA query_only`. `seed.py` may write everything, only to rebuild. Why: an import check alone misses raw SQL.
- 2026-12-17 (M1): Extra table `audit_head` (event count + last hash), written with each audit insert. Why: a plain hash chain cannot detect deleting the newest event. GUESS.
- 2026-12-17 (M1): Seeded history (fixed seed 20261217, ~40 payments per customer over 60 days) never falls in the last 24 h or the current Singapore day and never pays the Landlord. Why: daily-total, velocity and new-payee rules start clean after every reseed.
- 2026-12-17 (M1): "Today" uses a fixed UTC+08:00 offset (Singapore has no DST). Why: avoids the `tzdata` dependency on Windows.
- 2026-12-17 (M1): The active demo customer lives in memory and resets to CUST-0001 on restart; sessions keep their own customer after a switch. The DB is auto-seeded on first start if missing. Why: simplest; the presenter picks the customer at the start of each demo. GUESS.
- 2026-12-17 (M1): The step-up OTP service stays in memory until M3 moves approval tokens to the gateway's tables. After a restart a pending step-up fails closed (customer confirms again). GUESS.
- 2026-12-17 (M1): The canonical payload now carries `customer_id` (as in docs/04); the gateway re-runs risk against that customer's data. Audit event names stay as in the prototype until M4's timeline work.
- 2026-12-17 (M2): SDK check (anthropic 2.22.0). In Python, `messages.parse` takes the Pydantic model as `output_format=ParseResult`; the SDK sends it on the wire as `output_config.format`, merged with `output_config.effort`. The deprecated thing is the wire-level `output_format` body field, not this argument. A wire-level test proves the request body. Why: docs 03/09 read as if `output_config` should hold the model, which the SDK rejects.
- 2026-12-17 (M2): The parser calls `client.beta.messages.parse`, not `client.messages.parse`: `fallbacks` and `betas` exist only in the beta namespace. Why: SDK signature.
- 2026-12-17 (M2): Fallback handling follows the refusals-and-fallback docs: only a classifier refusal falls back (429/5xx are returned as errors); when echoing a turn, the `fallback` block stays in place and the declined model's thinking/tool calls before it are dropped and never run; a turn served by the fallback is detected by the `fallback` block or a `fallback_message` usage iteration. Why: not covered in our docs.
- 2026-12-17 (M2): Parser timeouts: 20 s per HTTP call, SDK `max_retries=2`, plus a 60 s deadline over the whole parse (checked before each round; each call gets min(20 s, time left)). Past it: fail closed with "Please try again". Why: owner's choice; the SDK retries timeouts, so 20 s alone could become ~60 s per call.
- 2026-12-17 (M2): Parser failures end the session CANCELLED with a fixed message and nothing drafted: refusal -> "Sorry, I can't help with that request."; no valid output or 6 rounds -> "Could you say that another way?"; timeout/connection/429/5xx/deadline -> "Something went wrong on our side. Please try again.". A 4xx (our bug) or any other exception still freezes. GUESS: docs/05's `TRANSCRIBED` state and in-place retry come with M4/M5.
- 2026-12-17 (M2): A payee's "usual amount" is the median (`median_low`) of their last 5 payments (seeded history plus executed ledger rows); with no history it falls back to the seeded `usual_amount_cents`. `get_payee_history` returns the same data as 2-decimal strings. GUESS.
- 2026-12-17 (M2): M2 done-when "typing 'Lim' completes" means typing "Lim" resolves the "Which John?" question; the 50 vs 50,000 question then follows (John Lim usually gets ~2,500). Why: owner's choice; keeps the plausibility rule consistent.
- 2026-12-17 (M2): A typed reply to the 50 vs 50,000 question counts as the customer's confirmation: the question is not asked again for that intent (otherwise typing "fifty" loops). Grounding and all other checks still run. GUESS.
- 2026-12-17 (M2): The 3-question cap counts rounds of questions (one round can ask about several payments); a 4th round, or an answer after 5 minutes idle, ends the session with "Let's start again". GUESS.
- 2026-12-17 (M2): Click answers are keyed by intent position; if a typed answer's re-parse changes the number of intents, earlier click answers are dropped and asked again. GUESS, fail closed.
- 2026-12-17 (M2): A new utterance cancels the customer's open session (needs clarification or awaiting confirmation) with audit event `superseded`; the gateway then refuses its payload (`NOT_VALIDATED`). Other customers' sessions are untouched. Why: docs/03 decision; implements "one active session per customer".
- 2026-12-17 (M2): `/api/sessions/{id}/answer` takes either `{answers: {clarification_id: option}}` (click) or `{clarification_id, text}` (typed, max 500 chars); both or neither is a 422. Why: keeps the prototype's click format working while adding docs/05's text form.
- 2026-12-17 (M2): Per-call parser usage (tokens incl. cache reads, ms, stop_reason, fell_back, prompt version) is logged as `llm_call` audit events until M6 adds the `llm_calls` table. Why: the table is M6 scope.
- 2026-12-17 (M3): The blind check runs beside the parser in a small thread pool (`concurrent.futures`), not asyncio. Its 8 s limit counts from the moment it starts; past it, or on any error, refusal or missing output, the session freezes with "I couldn't double-check this; please try again." The live client has `max_retries=0`. Why: the orchestrator and the Anthropic client are synchronous; threads give the same parallelism without rewriting the pipeline.
- 2026-12-17 (M3): The blind check's items carry an extra `amount_words` field (what the customer said) so the freeze message can quote it: "Amount in draft (500) doesn't match what you said (fifty)." Amounts are 2-decimal strings, never floats. GUESS.
- 2026-12-17 (M3): The blind check re-runs on every answer, including click answers (which make no parser call). A run started before a clarification question is discarded. Why: the result must cover all of the customer's words.
- 2026-12-17 (M3): Dropped payments (owner decision): blind items with no matching draft are allowed only up to the number of payments the customer removed (a "Drop this payment" click, or a typed answer after which the re-parse has fewer payments). Every draft must still match a blind item. Why: Haiku may still list a payment the customer cancelled; the security direction is "nothing is paid that wasn't said".
- 2026-12-17 (M3): The offline blind stand-in has its own clause splitter (no parser code). It folds answers in: an amount fills the only item without one, else replaces the amount of the only item, else becomes an extra item (fail closed); other answer words widen every item's payee words; masked account labels in button text and bill references (e.g. 1-77420) are ignored as amounts. GUESS.
- 2026-12-17 (M3): `pairing` measures distance as (clauses apart, characters apart), runs per segment of the customer's words only where 2+ drafts' amounts appear together, and ignores a short name inside a longer name of a different payee ("john" in "john lim"). Failed rules name the field ("Amount in draft (8,000) doesn't appear in what you said."). `no_extra_drafts` stays silent for an amount never said (`amount_grounded` reports it). GUESS.
- 2026-12-17 (M3): Presenter toggle "simulate parser error" multiplies every parsed amount by 10 and keeps the customer's words (`amount_text`) unchanged. It is in memory, stays on until turned off, resets on restart, and each use is audited (`demo_parser_error_injected`). `POST /api/demo/parser-error {enabled}`. GUESS.
- 2026-12-17 (M3): Gateway checks 1-2 (MALFORMED, UNSIGNED) look only at the request and run before the transaction; checks 3-10 and all ledger writes run in one `BEGIN IMMEDIATE` transaction, with risk, bank data, balances and the approval token read through that same session. A reject rolls everything back (an approval token is not spent). Why: no DB work happens in 1-2, and taking the write lock for junk requests buys nothing.
- 2026-12-17 (M3): Canonical payload amounts are strings with 2 decimals ("50.00"); anything else, zero or negative is MALFORMED, and the gateway converts with `Decimal`. Other payload keys stay as built since M1 (`expires_at` epoch seconds, `step_up_required`, `issued_at`) rather than docs/04's sample (ISO `expires_at`, `step_up`). GUESS: avoids churn in signing; revisit in M7.
- 2026-12-17 (M3): Step-up approval tokens moved into the gateway's `approvals` table (only the token's SHA-256 is stored), bound to the payload hash, valid 120 s, single use, marked used inside the payment transaction. Pending one-time codes stay in memory, so a restart before the code is entered fails closed; an issued token survives a restart. `INSUFFICIENT_FUNDS` returns HTTP 403 like other policy rejects.
