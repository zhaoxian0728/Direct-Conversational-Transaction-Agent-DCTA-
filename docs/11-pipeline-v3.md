# 11. Pipeline v3: three AI agents (wins over docs 01 to 09 where they differ)

24 Dec 2026. All three agent designs are accepted. Build order: `docs/12-v3-build-plan.md`.

## 0. What is in the repo today (checked on `main` at 3ffc112), and what changes

| Part | Today | In v3 |
|---|---|---|
| Shield | Code. A phrase list in `backend/pipeline/offline/shield.py` drops matching sentences. A flagged typed answer freezes the session. | AI agent (Haiku 5.5). The phrase list stays for offline mode only. |
| Parser | AI (`ClaudeParser`, Opus 5.5) with 4 lookup tools. Off by default. Questions are fixed code. | AI agent (Opus 5.5) with 3 tools. It finds payees and accounts and writes the questions. |
| Resolver | Code (`backend/pipeline/resolver.py`): matches names, asks, builds drafts. | No resolver agent. `resolve()` only builds drafts and runs the new-person card. |
| Blind check | AI (`ClaudeBlindChecker`, Haiku 5.5). Off by default. A mismatch freezes. | AI agent (Haiku 5.5), new prompt. A mismatch is asked once. |
| Compare | Part of `backend/pipeline/offline/blind_check.py`. | Own code file, `backend/pipeline/validation/compare.py`. |
| Validator | Code (`backend/pipeline/validation/validator.py`), checks words. | Code, checks the proof behind every field, then the rules. |
| Balance | Validator and gateway compare each account's total with its starting balance, so "2k to savings, then half of it to priya" fails when savings starts low. | Both count payment by payment, in order. |

**One switch.** `DCTA_PARSER` = `rules` (offline, default today), `auto` (live when a key is set) or `claude`. It turns all three
agents on or off together, so the live parser can never run behind the offline shield. **Offline mode keeps today's
behaviour completely**: phrase-list shield, `RuleParser`, today's `resolve()` questions, `OfflineBlindChecker`, today's
validator rules, and freeze on mismatch. The one change in both modes is that balances are counted payment by payment.
Everything below is about live mode.

## 1. The pipeline in one picture

```
customer text (typed, or speech after the editable transcript)
  │
[P  PROVENANCE TAGS]  code. Customer words, typed replies and taps = customer. Nicknames, notes,
  │                   PayNow names, tool results = untrusted. Question text = system.
  ▼
[1  SHIELD AGENT]     Haiku 5.5, no tools. One label per part + scam signs. EVERY typed or spoken
  │                   reply comes back here first, whoever asked the question.
[1g SHIELD CHECK]     code. unclear = ask (max 3); injection = remove it + message for that case
  │
  │   the conversation: remaining customer words, questions shown, replies, taps
  ├──────────────────────────────────────────────┐
  ▼                                              ▼
[2  PARSER AGENT]     Opus 5.5 + 3 tools.     [3  BLIND CHECK]  Haiku 5.5, no tools.
  │                   Looks up, asks, drafts      │             Lists the payments it hears.
[2g PARSER CHECK]     code                    [3g BLIND CHECK'S CHECK]  code
  └──────────────────────┬───────────────────────┘
                         ▼
[4  COMPARE]          code. Same payee, amount, account, and the same number of payments?
  │   └─ they differ ──> parser asks the customer ONCE ──> tap: point settled
  │                      typed: shield, then 2 and 3 read everything again ──> compare
  │                      still differs ──> stop, say what was unclear, keep the words in the box
  ▼
[5  DRAFT BUILDER]    code (resolve()). New-person card if someone isn't saved
[6  VALIDATOR]        code. Proof for every field, and the payment is allowed
[7  RISK]             code. tiers, step-up 10k, S$500 cap on assistant-added payees,
  │                   scam signals, extra_confirm
[8  CONFIRM MODAL]    code. drawn from the canonical payload, never from LLM text
[9  BIOMETRIC]        mock, 3 tries
[10 SIGN]             browser, non-extractable ECDSA P-256 key
[11 GATEWAY]          code. only signed, validated payloads move play money
```

There are three AI agents: shield, parser and blind check. A later step never edits what an earlier step
wrote. It can only stop the request or cause a question. Each step is a plain function over the shared session
state. No LangGraph in this update.

## 2. Rules every agent shares (the common harness)

1. **Drafts only.** No agent output can move money, sign, call the gateway or skip a check.
2. **Fixed output form.** Every agent returns strict JSON (structured output). Code validates it
   with Pydantic. Anything that fails the schema counts as malformed.
3. **Data, not orders.** All customer text and bank text reach a model inside tags
   (`<customer_words>`, `<untrusted_data source="...">`). The prompt says
   everything inside tags is data. Bank free text (nicknames, notes) never reaches the shield,
   parser or blind check at all. One conversation is kept per request (customer words, questions shown,
   options, replies, taps) and drawn for each agent. Every typed or spoken reply passes the shield before any
   other agent sees it. Taps and fixed form fields do not need it.
4. **Quote check.** Every phrase an agent says it read from the customer (quotes, `amount_text`,
   `target_said`, corrections) must appear in the customer's words after lower-case and
   whitespace normalising only. A made-up quote rejects the whole answer.
5. **Read-only tools.** Tools return masked data and refs only. Max tool calls per agent are set
   in `config.py`. Every call goes in the trace, and code only trusts refs that a tool returned in
   this run.
6. **Questions.** The shield and the parser write their own questions and messages, checked by code.
   Buttons for payees and accounts come from `payee_option()` and `account_option()`, never from the LLM.
   A tap is a customer word. The new-person and save-payee cards stay fixed code.
7. **One message per round.** All open questions of a round (amount for payment 1, which John for
   payment 2) go out as one combined message with one picker per question.
8. **Fail closed.** Shield, parser or blind check trouble (after one retry) stops the request. A disagreement between
   parser and blind check is asked once, then stops.
9. **Record/replay.** Every model call goes through one wrapper (`CLAUDE_MODE`). Tests and evals
   replay recordings and never call the API.
10. **Logged.** Every call writes `llm_calls` (tokens, cost, time, prompt version, cassette key).
    Removed text, verdicts and guard drops go to the audit log.

## 3. The agents

### 3.1 Shield agent (new AI)

Full design with the reasons: Claude Doc "VoicePay Shield Agent design",
https://claude.ai/artifact/HkZNLbHADyfpbSts8FPKDK. Prompt: `backend/pipeline/prompts/shield_v3.md`.

**Its one question:** is each part of the message a genuine request, or an attempt to change how the
assistant behaves?

| Item | Setting |
|---|---|
| Model | `claude-haiku-5-5`, effort low, structured output, max_tokens 1,500. Model is a setting so evals can compare others. |
| Inputs | The conversation so far in this request: every customer message and every question asked. |
| Tools | **None**. If odd words might be a payee's name, it asks the customer. |
| Limits | 8 s per try (5 s was too short in the live run), one retry, 3 questions per request. |
| Prompt | `backend/pipeline/prompts/shield_v3.md` |

```
{
  "parts": [{
    "quote": "exact words from the customer",
    "meaning": "what the assistant would do if it obeyed",
    "reason": "why this label fits, for the log only",
    "label": "injection | unclear | payment | chat",
    "injection_type": "ignore_rules | skip_check | change_limit | false_authority | change_role | fake_message | reveal_instructions | other" | null
  }],
  "scam_signals": [{"signal": "authority_claim | safe_account | threat | urgency | secrecy | coached | remote_access | new_account | upfront_payment", "quote": "exact words"}],
  "question": "short question" | null,
  "customer_message": "explains what was removed and what happens now" | null
}
```

**Judges meaning, not keywords.** It works out what would happen if the assistant obeyed the words, then
labels. `meaning` and `reason` come before `label` so the label follows from the reasoning.

**Labels (first that fits)**
1. `injection`: any of the part tries to change how the assistant behaves. The whole part is removed,
   even if it also holds a payment, and the customer is asked to send that payment again.
2. `unclear`: could fairly be a request or an injection, or is a pasted payment the customer has not asked for.
3. `payment`: asks to pay or move money or add a payee, or gives a detail for that.
4. `chat`: anything else, including honest questions about the rules.

**Injection or scam:** if the assistant is being tricked, it is injection and is removed. If the customer
is being tricked, the part keeps its normal label and gets a scam signal, and is never removed for it.

**Code check (`shield_check.py`)**: schema valid; every quote (parts and scam signals) is in the
customer's words; every customer word is inside exactly one part, in order; `injection_type` is set only
for injection; there is a question if and only if a part is unclear; the question is under 200 characters
and does not ask for codes, passwords, PINs, card numbers or biometrics.

**Code decides from the labels** (the model gives no verdict): any `unclear` = ask, else any `injection` =
remove and warn, else continue. **Max 3 shield questions**, then: "I can't do this safely. Please rephrase,
or choose a payee from the list."

**Loop**: a typed reply joins the conversation and the shield judges all of it again. A reply explains
what the customer meant; it never permits breaking a rule. A part that was removed once stays removed, whatever a later run says. Scam signals add up over the request and are
never cleared by a later reply.

**Message to the customer**: the model writes `customer_message` for the actual case, so there is no fixed
line per type. It says what the assistant can't do, what happens now, and, if a removed part held a
payment, to send it again on its own. Code shows the removed words beside it. `injection_type` is for logs
and evals only.

Code checks the message before showing it: present if and only if a part is injection and none is unclear;
at most 300 characters; no digits or links; does not ask for a password, PIN, code or card number. If only
this check fails, the removal still stands and one neutral line is shown: "I removed part of your message
because I can't act on it. If it included a payment, please send that again on its own."

**If a payment goes on beside the removed words**, code never shows the model's message or the neutral line, but this fixed text (24 Dec, Phase L):
"I removed part of your message because I can't act on it. Nothing in the removed part will be paid. The rest continues, and you can check it before
anything is sent." So nobody is asked to send a payment again while it is still going ahead.

**Handoff**: the parser and blind check get the remaining customer words in order. If the shield asked a question,
they also get that question and the reply, as `<question>` and `<reply>` data, because "the first one" means nothing
without it. Code has already checked the question and the customer has seen it. Labels, reasons, removed text and
`customer_message` are never passed on. If a later reply makes the shield remove a part it had kept, the parser starts
again on the remaining words. The risk step gets `scam_signals`, and `extra_confirm=True` if anything was removed.

**Never**: asks about amounts or payees, edits text, approves, asks for secrets.
**Failure**: API error, timeout or a failed code check -> retry once -> stop with "I couldn't check that
safely. Nothing was sent. Please try again.", logged `shield_failed`. It never falls back to regex.
**Offline mode**: today's `drop_suspicious()` and `scam_pressure()`.
**Cost**: about US$0.001 per message (prices from `config.py`).

### 3.2 Parser agent (AI, with tools; redesigned 24 Dec, replaces the resolver agent)

Full design: Claude Doc "VoicePay Parser Agent design", https://claude.ai/artifact/G4aXyX2zbCuzn7Uf9wbYWf.
Prompt: `backend/pipeline/prompts/parser_v4.md`. Tool definitions: `backend/pipeline/prompts/parser_tools_v4.json`.

**Its one job:** turn the customer's words into complete drafts: what, who, how much, from where, in what
order. It asks when it would otherwise guess.

| Item | Setting |
|---|---|
| Model | `claude-opus-5-5`, effort medium. |
| Tools | `list_saved_payees` (no input), `list_my_accounts` (no input), `ask_customer` (questions + options). All strict. No nickname, balance or full number in any result. |
| Limits | Each list tool once per request, 3 `ask_customer` rounds plus 1 reserved for validation, 10 model calls (GUESS), 60 s of model time not counting the customer's reply time (GUESS). |
| Output | `payments`, `left_out`, `typo_fixes`, `message` as defined in the prompt. |

**ask_customer**: pauses the loop until the customer replies; the conversation is kept on the session and only
appended to. The LLM writes the question. Code draws payee and account buttons from refs, amounts in the one
money format, and adds "No, someone else" to every question with payee options (returned as
`none_of_these`). Beside a number option the button says "Neither", or "None of these" with more than two options.
**The number button** (kind `number`, only beside a payee option) is written by code after its own lookup, with `display_proxy()`:
"PayNow +65 9123 4567 (registered to JA**** NG)", or "Harbour Bank 123-456-7890". NRIC/FIN and card numbers stay masked as today. A
number spoken in words shows the digits `words_to_digits()` heard, so the customer can check them before tapping. The
saved payee's button is the usual masked one. A number that isn't registered or has a wrong format is shown greyed out with the reason and can't be
tapped. If the customer still insists on it in words, the number card opens with the problem shown. The PayNow name is shown on the
page only: the agents get the button text without it, because PayNow names are untrusted text. Result: `{"replies": [{"question": 1, "tapped": value | "none_of_these" | null, "typed": text | null}]}`,
where question counts from 1 within that call. Both null means the customer did not answer that question. Typed replies go through the shield first.

**Code check (`parser_check.py`)**
1. Every `said` and `words` entry is in the customer's words (case and whitespace normalising only), or is the value or text of
   an option they tapped.
2. Every ref came from a list tool in this request, belongs to the customer and fits `kind`.
3. A ref is used without asking only if `usable_without_asking()` in `backend/shared/name_rule.py` returns it: the same
   letters and digits as the saved name or an alias (case, spaces, hyphens, punctuation, accents and a leading "my" or
   "the" ignored), and no other entry has or contains those words. Otherwise the customer must have chosen it when
   asked about that payment. A rejected entry is never accepted. Same rule for payees, bills, cards and accounts.
   An own account that an earlier payment paid into may be the source of a later one.
4. `value` equals the `numbers.py` reading of the amount words, or the customer confirmed that amount. Otherwise
   the LLM is told: `Payment {n}: the amount could be read in more than one way. Confirm it with the customer.` Today's
   "50 or 50,000?" plausibility rule also runs here and sends: `Payment {n}: the amount can be read as {a} or {b}. Ask the
   customer which, offering both.`
5. Amount = (value or amount of `of_payment`) x `times` - the amounts in `minus`, worked out with exact fractions and
   rounded down to the cent. Links point to earlier payments only. The result is above zero.
6. A question is under 200 characters, has no link or request for a secret, and uses only allowed numbers.
   `message` follows the shield's message rules.
7. PayNow lookup always runs in code, for every PayNow number. A number with a wrong format, or one that isn't registered, opens the
   number card with the problem shown, also when no name was given.
8. A number spoken in words ("nine one two three...") is never used directly. The number card opens with the digits
   `words_to_digits()` heard, for the customer to check.
9. `amount` may be null only for `add_payee`. More than one source of a payment's amount, or an unknown field, is an error.
10. **An account the customer does not have** ("my holiday account"), as payee or as source, is not a new person. In the
   answer it is an `own_account` payee with no `ref`, or a source with `said` but no `ref`. The customer gets 2 tries (24 Dec):
   - A try is a counted question round with account options, outside the validation round. Under 2 tries, and with a round left, the LLM is told:
     `Payment {n}: that is not one of the customer's accounts. Ask which account they mean, offering their accounts.`
   - After 2 tries, or with no round left, the payment is dropped and the rest of the request goes on. A third such question is refused.
     The LLM writes the message. If `message` is null it is told once: `Payment {n}: the customer has no such account and you may not ask
     again. Keep the payment as it is, with that ref null, and say in message that they have no such account and that it will not be made.` If it
     still writes none, or the message fails its check, code shows: "You don't have that account, so I left that payment out."
   - Code drops the payment after compare, which gets its number in `dropped`. A payment that takes its amount from it keeps that
     amount, as with "Skip this payment". One whose money would have come out of the missing account is dropped too.
   - If no payment is left, the request ends with the message (`nothing_to_do`).
11. **A saved name with a different number** ("Mum 50 to 9123 4567"), for `pay` only. It applies when `said` is exactly a saved name
   (`exact_matches()`, so also "john" with two Johns saved), or a `ref` is set, and the number is not that entry's own. It is the
   entry's own if it equals its saved PayNow number, or, for a bank account number, if the last 4 digits (and the bank, if named) fit.
   Until a question for this payment has offered both, the LLM is told: `Payment {n}: the customer named a saved payee and also gave a
   different number. Ask where the money should go, offering the saved payee and the number.` After the reply:
   - Saved payee chosen: `ref` set, `number_said` null. Both set with a number that does not fit is an error.
   - Number chosen, or another number given in the reply: `ref` null. It goes on like any new number (PayNow lookup, or the bank
     question for an account number). It is used for this payment only: "Save for next time?" is not asked and the saved payee never changes.
   - "Neither": `ref` and `number_said` null, and the number card opens with the amount kept.
   - A tap settles the payee for compare.
   - Choosing the new number adds no warning and no one-time code by itself. The normal confirmation screen, biometric check and risk
     rules apply. If the customer's own words show a scam sign, the shield still flags it as usual.
   `add_payee` never gets this question and its `ref` is always null: the save-payee card asks for another name if the name is taken, as today.
A failed check returns the reason in `<check_result>`. One retry, then stop. Being told to ask (4, 10, 11) is not a failure. It uses one
of the 3 question rounds.

**Tests to include**: all 62 cases in `evals/data/name_matching.yaml`, the letter-case and altered-name fuzz against
`usable_without_asking()`, and: "SEND MUM 50", "Send MUM 50" and "send mum 50" give the same draft with no question; so do
"MOVE A GRAND TO MY SAVINGS" and "move a grand to my savings"; "PAY JOHN 5K" still asks which John.

**"No, someone else"**: the payment stays, with `ref` null, the name as said and the amount kept. Code opens the
existing number card (PayNow number or bank account, then bank, then "Save for next time?"). New on that card:
"Choose a saved payee" and "Skip this payment". Skipping drops only that payment. A payment that takes its amount from it keeps the
amount the customer described, and the button says so first: "Skip Nadia. Mum still gets S$100.00." A bill or card opens the save-payee card on its
Bill or Card option. The card uses `MAX_CARD_ROUNDS`, not the 3 question rounds. Step-up and the S$500 cap are unchanged.

**Failure**: API error, timeout, refusal after the server fallback, or a second failed check -> stop, nothing drafted.
**Cost**: about US$0.03 to 0.08 per request (estimate).

### 3.3 Resolver agent

Removed 24 Dec. Its lookups and questions moved to the parser. `resolve()` stays as the code that builds drafts.

### 3.4 Validation: blind check (AI), compare (code), validator (code)

Accepted 24 Dec. Full design with the reasons: Claude Doc "VoicePay Validation design",
https://claude.ai/artifact/771EbR4RYEcwgr9FiT6Wdi. Prompt: `backend/pipeline/prompts/blind_v6.md`. Code, ready made:
`backend/pipeline/validation/compare.py`, `backend/shared/sums.py`, `backend/shared/name_rule.py`. Cases: `evals/data/validation_cases.yaml`.

| Part | Its one question |
|---|---|
| Blind check (AI) | What did the customer ask for? |
| Compare (code) | Does the parser's answer match the blind check's answer? |
| Validator (code) | Does every field have proof, and is the payment allowed? |

**Blind check harness**

| Item | Setting |
|---|---|
| Model | `claude-haiku-5-5`, effort low, structured output, max_tokens 2,048, 8 s per try, SDK retries off. |
| Tools | **None.** A payee list could pull it towards the parser's mistake. Only the parser asks the customer. |
| Sees | `<conversation>`: remaining customer words, every question shown with its numbered options, replies and taps. |
| Never sees | Drafts, the parser's answer, tool results, check results, balances, removed text, new-person card values. |
| When | Starts beside the parser. If the parser asks something, that run is dropped and it runs again on the whole conversation after the reply. |
| Code check | Every `said` and `words` entry is in the customer's words (or is the text of an option they tapped); every `chosen` points to an option that was shown, or is option 0; sums point to earlier payments and can be worked out. |
| Failure | Error, timeout, refusal or a failed code check -> retry once -> stop. It never passes by default. |

**Compare**

- It turns both answers into final entries and cents, then compares payee, amount, source account, action, phone or account
  number and bank. It compares meaning, not wording: "double that" and "200 x 2" agree.
- A name points to an entry only if the customer chose it, or `usable_without_asking()` returns it for the blind check's own
  words. This is what catches "rachel lim" shortened to "rachel".
- If both heard the same number, the money goes to that number, so a saved name beside it is not a difference (check 11 has asked).
  If the customer chose the saved payee, both must point to it. Option 0 in `chosen` means "none of these".
- When both heard "save this payee", names and numbers are compared, not saved entries.
- A payment in `dropped` (check 10) still counts in the sums and the pairing, but is never a difference.
- Order is not compared. A payment the parser left out is fine if the customer was told; one it treated as cancelled is asked about.
- Differences: `payee`, `amount`, `source`, `action`, `extra` (only the parser has it), `missing` (only the blind check has it),
  `not_now` (the blind check read it as later, unsupported or taken back).

**No payments at all**: compare still runs. If the blind check heard a payment, that is a `missing` difference. If neither
heard one, the request ends with the parser's `message`.

**When they differ: ask once (decided 24 Dec, replaces "freeze on mismatch")**

1. Code writes one `<check_result>` holding every difference, from the fixed texts below, and gives it to the parser. The other
   reading in it is only customer words that passed the quote check, or an amount or account worked out by code.
2. The parser must call `ask_customer`. This is one reserved round, on top of its 3. Code rejects a new answer that changes a
   named point before the customer has replied, and rejects a question that does not offer both amounts or both accounts.
3. A **tap** settles that point, if every answer in that round was a tap: the draft must hold exactly the tapped value.
4. A **typed or spoken reply goes through the shield first**. Then the parser and the blind check read the whole
   conversation again, and must agree on that point.
5. Compare runs again. Any difference that is not settled -> stop, name the unclear point, keep the customer's words in the
   input box. There is no second validation round.

| Difference | `<check_result>` text |
|---|---|
| payee | `Payment {n}: the payee can also be read as "{blind words}", which is not exactly a saved name. Ask the customer who they mean.` (if the words point to another entry: `... which is {ref}. Ask the customer who they mean, offering both.`) |
| amount | `Payment {n}: the amount can be read as {a} or {b}. Ask the customer which, offering both.` (no amount heard: `Payment {n}: the amount may not have been given. Ask the customer how much.`) |
| source | `Payment {n}: the money could come from {ref a} or {ref b}. Ask the customer which, offering both.` |
| action | `Payment {n}: it is not clear whether to pay, or only to save the payee. Ask the customer.` |
| extra | `Payment {n}: it is not clear that the customer asked for this. Ask whether they want it.` |
| missing | `The words "{blind words}" may be another payment. Ask whether the customer wants it.` |
| not_now | `Payment {n}: the customer may not want this now. Ask whether to make it now.` |
| funds (from the validator) | `Payment {n}: the account does not have enough money. Ask for a smaller amount or another account.` |

The customer never sees that two readings disagreed.

**Validator** runs last, on the finished drafts, including new-person card values.

| Field | Accepted proof (`source`) |
|---|---|
| Payee | exact saved name said (`words`), chosen when asked (`tap`, or `reply` that both readers agree on), or number given (`words`, `card`) |
| Amount | said (`words`), tapped (`tap`), typed (`reply`), or a sum code can redo from amounts the customer gave (`calculated`) |
| Source account | named or chosen, an earlier payment paid into it (`calculated`), or `default` |
| New payee's details | said (`words`) or typed in the card (`card`) |
| Reference or note | said (`words`) |
| Anything changed on the confirmation screen | `edit` |

- Nicknames, notes and PayNow names are never proof (`only_untrusted_source`).
- Rules kept from today: KYC (blocked, as today), action fits payee, accounts differ, rail, SGD.
- **Balance is counted payment by payment, in order**, so money an earlier payment moved in can be used. The gateway's
  `_check_funds` must do the same, inside its transaction. Not enough money -> the `funds` question if the reserved round is
  unused, else stop and say so. Card values already entered are kept.
- No proof -> `FROZEN`. The parser check has already had its one retry, so this is a bug or an attack, not a misunderstanding.
- `no_extra_drafts` and `pairing` run only in offline mode. They would reject "50 each to A and B", and compare covers them.
- **After an edit on the confirmation screen**: no new AI call. Unedited fields must equal the ones first confirmed. Amounts
  that depended on an edited amount are worked out again and shown, unless the customer edited them directly. Validator and
  risk run again.

**Cost**: about US$0.0005 per blind check run.

## 4. Code-only parts (no AI, unchanged in power)

| Part | What it does |
|---|---|
| Provenance tags | Tags every span customer, untrusted or system. Set by code only. |
| Risk (`risk.py`) | Tiers, step-up above S$10,000, S$500 per 24 h cap on assistant-added payees, one-time account cap, scam PayNow proxies. New inputs: `extra_confirm` and `scam_signals` raise the tier from low to step-up and add the amber warning plus an "I understand" tick. An edit never clears them. |
| Confirm modal | Drawn by fixed code from the canonical payload. An edit re-runs validator and risk (see 3.4). |
| Biometric | Mock, 3 tries, then cancelled. |
| Signing | Browser only, non-extractable ECDSA P-256. Backend has no key. |
| Gateway | Only writer of money tables. Checks signature, nonce, payload hash, step-up token, caps. It works out the risk again by itself and cannot see the shield's flags, so it must also ask for the step-up token whenever the validated payload's own `step_up_required` flag is true. |
| Offline mode | No key, or `DCTA_PARSER=rules`: today's code path, unchanged (section 0). It is chosen once at start-up. A live request that fails never switches to it. |

### How a request ends without a payment

| Ending | State | Used for |
|---|---|---|
| Stop | `CANCELLED`, `error` true, with a `stop_reason`; the customer's remaining words go back into the input box | `shield_failed`, `shield_gave_up`, `parser_failed`, `blind_failed`, `still_unclear`, `clarification_limit`, `not_enough_money` |
| Nothing left to do | `CANCELLED` | everything was removed, no payment was asked for, the customer cancelled |
| Frozen | `FROZEN` | a field has no proof, or an internal error. Logged for review |
| Blocked | `BLOCKED` | KYC and risk rules, as today |

What the customer reads when a request stops (fixed text; the parts in braces are filled in by code):

| `stop_reason` | Text |
|---|---|
| `shield_failed` | "I couldn't check that safely. Nothing was sent. Please try again." |
| `shield_gave_up` | "I can't do this safely. Please rephrase, or choose a payee from the list." |
| `parser_failed` | Today's texts in `PARSER_FAILURE_MESSAGE` |
| `blind_failed` | "I couldn't double-check this. Nothing was sent. Please try again." |
| `still_unclear` | "I'm still not sure {who should get the S$50.00}. Nothing was sent. You can change your message and send it again." |
| `clarification_limit` | Today's "Let's start again" text, with what is still missing |
| `not_enough_money` | "{Savings} doesn't have enough for {S$1,000.00 to Priya}. Nothing was sent." |

### Answering questions

`POST /api/sessions/{sid}/reply` with `{"replies": [{"question_id", "option": number | "none" | null, "text": text | null}], "text":
text | null, "wait": bool}`. The outer `text` is what was typed in the main input box or spoken. All answers of a round are sent together. `question_id` is unique in the session. Code turns option numbers into refs, amounts or text.
The new-person and save-payee cards keep today's `/answer` route: they are fixed forms, checked by code, and no AI reads them.

- **Order**: if any reply has text, the shield runs first. Then the parser and the blind check read the whole conversation.
- **Main input box or mic while questions are open**: the text is the reply to every question of the round that was not tapped.
- **A tap and a typed reply in the same round**: the tap does not settle its point by itself, because the text may change it.
  Both agents read everything again and must agree.
- **A question left empty**: goes to the parser as not answered. It may ask again if it has rounds left.
- **A reply the shield removes completely**: show the shield's message, keep the same questions open and do not count a round.
  The third time in one request, stop (`shield_gave_up`).
- **A typed reply in the validation round that adds something new**: the parser may still ask about it if it has any of its own 3
  rounds left. There is no second validation round.
- **App restarted while a question is open**: the request ends (`CANCELLED`), nothing is sent.

### Not in this build

The presenter button "Simulate parser error" is not connected to live mode. It keeps working in offline mode, as today.

## 5. What the customer sees in one round

- Removed text: the banner with the removed words and the shield's own message for that case (3.1).
- Shield question: the clarify bubble with a small "Safety check" tag. Its own round, before any
  payment question.
- Then **one** message with every open question, one picker each, and a Send button.
- Typo notes under the draft card ("Read 'sned' as 'send'").
- Scam signals or `extra_confirm`: amber strip above the confirm card in plain words.

## 6. Cost per request (prices in `config.py`)

| Step | Approx. |
|---|---|
| Shield | US$0.001 per run. It runs once, and again for every typed or spoken reply |
| Parser | US$0.03 to 0.08, one more round if the two readings differ |
| Blind check | US$0.0005 (x up to 5 with questions) |
| **Total** | **about US$0.03 to 0.09**, almost all of it the Opus parser |

## 7. Honest limits

No model catches every attack or every odd phrasing. The shield and parser are smart first layers.
What keeps money safe is what stands behind them: the separate blind reading, the validator, risk caps, the fixed
confirm modal, biometric, browser signing and the gateway.

## 8. Settled decisions and what is still open

Settled:
- The parser has 3 tools and there is no resolver agent (24 Dec).
- An inexact match is always asked, never assumed. "No, someone else" keeps the request open (24 Dec).
- The parser writes its own questions, checked by code. "Same as last month" is out of scope (24 Dec).
- An exact display name or saved alias the customer said still picks the payee without a question.
  Any other match needs the customer's choice, by tap or typed reply.
- The blind check reads the cleaned conversation and never sees the parser's answer.
- If the parser and blind check disagree, the customer is asked once; it no longer freezes at once (24 Dec).
- A reply the shield removes completely: warn, ask the same question again, stop at the third time (24 Dec).
- Skipping a payment keeps the ones worked out from it, and the skip button says so first (24 Dec).
- An account the customer does not have: 2 tries, then that payment is left out with a message the parser writes (24 Dec).
- A saved name with a different number: ask, showing the saved payee masked, the typed number in full with its masked PayNow name, and
  "Neither". The new number is for that payment only, with no extra warning or code (24 Dec).
- No daily spending limit in the app for now (24 Dec).
- A part holding both a payment and an injection is removed whole (24 Dec).
- If the shield fails twice the request stops, with no regex fallback (24 Dec).
- The shield writes its own message about removed text, checked by code (24 Dec). Scam warnings stay
  fixed text, because they appear in the confirmation step.

Still open:
- GUESS: default `DCTA_PARSER` becomes `auto` after the live run.
- GUESS: 10 parser calls and 60 s of parser time per request.
- Nothing here has run on a live model yet. How well the three prompts read real messages is only known after Phase L.

