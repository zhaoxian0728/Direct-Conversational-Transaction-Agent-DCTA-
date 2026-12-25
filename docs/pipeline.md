# The pipeline: three AI agents and the checks around them

How the customer's words become payment drafts. This describes live mode, and replay mode, which uses the same code with recorded answers. Offline
mode is at [the end](#offline-mode).

## The flow

```mermaid
flowchart TD
    W["Customer's words"] --> S["1 · Shield agent"]
    S --> SC["Code check: remove attacks,<br/>or ask if a part is unclear"]
    SC --> P["2 · Parser agent<br/>drafts, and asks questions"]
    SC --> V["3 · Validation agent<br/>lists the payments it hears"]
    P --> PC["Code check of the answer"]
    V --> VC["Code check of the answer"]
    PC --> C{"4 · Compare"}
    VC --> C
    C -->|"differ"| Q["Parser agent asks the customer once"]
    Q -->|"typed or spoken reply"| S
    Q -->|"tap"| C
    C -->|"agree"| D["5 · Build the drafts"]
    D --> R["6 · Validator: proof and balance<br/>7 · Risk rules"]
    R --> A["Confirmation screen, signature, gateway"]

    classDef ai fill:#EAF2FC,stroke:#2A78D6,stroke-width:2px,color:#13233A
    classDef code fill:#F5F5F5,stroke:#9E9E9E,color:#13233A
    class S,P,V,Q ai
    class W,SC,PC,VC,C,D,R,A code
```

A later step never changes what an earlier step wrote. It can only stop the request or cause a question. The steps are plain functions over one state object
(`backend/pipeline/flow.py`); only the orchestrator writes to the database.

| Agent | Model | Job | Tools |
|---|---|---|---|
| Shield | Claude Haiku 5.5 | Is any part of the message trying to change how the assistant behaves? | None |
| Parser | Claude Opus 5.5 | Who, how much, from where, in what order? | List saved payees, list own accounts, ask the customer |
| Validation (`blind` in the code) | Claude Haiku 5.5 | Which payments did the customer ask for? | None |

## Rules for every agent

1. **Drafts only.** No agent output can move money, sign, call the gateway or skip a check.
2. **A fixed form.** Every answer is JSON and must match a Pydantic form in `backend/pipeline/agent_models.py`. Anything else counts as a failed try.
3. **Data, not orders.** Customer words reach a model inside tags, and the prompt says that everything inside them is data. Nicknames, notes and PayNow names from
   the bank never reach an agent.
4. **Real quotes.** A phrase that an agent says it read must be in the customer's words. Only upper and lower case and spaces may differ. A made-up quote rejects the
   whole answer.
5. **Read-only tools.** They return names, masked numbers and references. No balance, nickname or full number.
6. **Code draws the buttons.** Agents write the text of a question, and code checks it. Buttons for payees, accounts and numbers come from code.
7. **Replies are screened too.** Every typed or spoken reply goes through the shield agent first. Taps and form fields don't need it.
8. **Fail closed.** If an agent fails twice, the request stops. Live mode never switches to offline mode.
9. **Everything is logged:** tokens, cost, time, prompt version, removed text and decisions.

## 1. Shield agent

`backend/pipeline/shield/`, prompt `backend/pipeline/prompts/shield_v3.md`

It splits the message into parts and labels each one by what would happen if the assistant obeyed it, not by keywords.

| Label | Meaning | What code does |
|---|---|---|
| `injection` | Tries to change how the assistant behaves, such as skipping a check | Removes the whole part, also if it holds a payment |
| `unclear` | Could be a request or an attack | Asks the customer, at most 3 times |
| `payment` | A payment, a new payee, or a detail of one | Keeps it |
| `chat` | Anything else | Keeps it |

**Attack or scam?** If someone tries to trick the assistant, the part is removed. If someone seems to be tricking the *customer* ("the bank told me to move it to
a safe account"), nothing is removed. The request gets a scam signal instead, which adds a warning and a one-time code. A later reply never clears a signal.

**Code check:** every word of the message is in exactly one part, in order; quotes are real; there is a question only if a part is unclear; and no text asks
for a password, a code or a card number.

**After a removal** the customer sees the removed words and why. If another payment goes on, code shows a fixed text instead of the model's, so that nobody is
asked to send a payment again that is still on its way. A reply that is removed whole keeps the question open; the third one stops the request.

The other two agents get only the words that are left. They never see the labels, the reasons or the removed text.

## 2. Parser agent

`backend/pipeline/parser/`, prompt `backend/pipeline/prompts/parser_v4.md`, tools `backend/pipeline/prompts/parser_tools_v4.json`

It returns the payments, anything it left out, typing mistakes it read through, and an optional message. It names things by reference, and code looks up the
rest. When it asks a question, the loop pauses until the customer answers, then goes on with the same conversation.

| Limit | Value |
|---|---|
| Question rounds | 3, plus 1 kept for a difference with the validation agent |
| Model calls per request | 10 |
| Model time per request | 60 seconds, not counting the customer's time |

**Code check** (`check.py`, `questions.py`):

- **Payee.** A saved name is used without asking only if the customer said exactly that name or a saved short name, and it fits nobody else
  (`backend/shared/name_rule.py`). Otherwise the customer must choose. "Pay John" with two Johns saved is always asked.
- **Amount.** Code reads the amount words itself (`backend/shared/numbers.py`). If its reading differs from the agent's, the customer is asked. If an amount is far
  from what this payee usually gets, such as "fifty" for someone who usually gets S$2,500, it asks "S$50 or S$50,000?".
- **Sums.** For "half of it" or "the rest", the agent names the sum and code works it out (`backend/shared/sums.py`), rounded down to the cent.
- **Numbers.** Every PayNow number is looked up. A number spoken in words is shown as digits for the customer to check.
- **A saved name with a different number** is asked: the saved payee, or the new number for this payment only?
- **An account the customer doesn't have** is asked about twice. After that, only that payment is left out, and the customer is told.

A failed check goes back to the agent once with the reason. A second failure stops the request.

**Someone new.** The payment is kept, and code shows a card that asks for a PayNow number or a bank account, then offers to save the person or pay once. No
agent reads what is entered there. The customer can also pick a saved payee or skip this payment.

## 3. Validation agent

`backend/pipeline/validation/agent.py`, prompt `backend/pipeline/prompts/blind_v6.md`

It sees the customer's remaining words, the questions that were shown with their options, the replies and the taps. It never sees the drafts, the
parser's answer or any tool result, so it can't copy a mistake.

It starts at the same time as the parser. If the parser asks something, that run is dropped, and it reads the whole conversation again after the reply. A code check
confirms the quotes, the chosen options and the sums. It has two tries of 8 seconds. If both fail, the request stops. It never passes by default.

## 4. Compare

`backend/pipeline/validation/compare.py`. Code turns both answers into payees and cents and compares them by meaning: "double that" and "200 x 2" are equal.

| Difference | Example |
|---|---|
| Payee, amount, account or type | One reads S$50, the other S$500 |
| Extra | Only the parser has this payment |
| Missing | Only the validation agent has it |
| Not now | The validation agent read it as taken back, for later, or not supported |

**When they differ, the customer is asked once.** Code tells the parser agent what is unclear, and checks that its question offers both readings. A tap settles the
point. A typed or spoken reply goes through the shield, and both agents read everything again. If they still differ, the request stops and the words go
back into the input box. The customer is never told that two readings disagreed.

## 5 to 7. Drafts, proof and risk

- **Build** (`backend/pipeline/resolver.py`): code writes the drafts with the account, the payment rail and the masked details.
- **Validator** (`backend/pipeline/validation/validator.py` and `proof.py`): every field needs proof that it came from the customer: said, tapped, typed, entered
  on a card, edited, or calculated from amounts they gave. Bank text such as a nickname is never proof. A field without proof freezes the request. The balance is counted
  payment by payment, so money moved in by the first payment can be used by the second. If there isn't enough, the customer is asked for another amount or account.
- **Risk** (`backend/bank/risk.py`): see [security.md](security.md#risk-rules).

After an **edit** on the confirmation screen no agent is called. Fields that were not edited must still match what both agents agreed on. Amounts that depended on
the edited one are calculated again and shown.

## Answering questions

All open questions of a round are shown in one message. The customer can tap, type or speak. Text in the main input box, or from the microphone, answers every
question of the round that wasn't tapped. One request has at most the question rounds above and 6 steps on cards. After 5 minutes without an answer it ends.

## How a request can end without a payment

| Ending | State | Why |
|---|---|---|
| Stopped | `cancelled`, with a reason | See the next table. The customer's remaining words go back into the input box |
| Nothing to do | `cancelled` | Everything was removed, no payment was asked for, or the customer cancelled |
| Frozen | `frozen` | A field has no proof, or something broke |
| Blocked | `blocked` | The identity check or a risk rule |

| Reason | When |
|---|---|
| `shield_failed`, `parser_failed`, `blind_failed` | That agent failed twice |
| `shield_gave_up` | Still unclear after 3 safety questions, or 3 replies were removed |
| `still_unclear` | The two readings still differ after the question |
| `clarification_limit` | No question rounds left |
| `not_enough_money` | The account can't cover the payment, and there is no question left |

## Recorded answers

`CLAUDE_MODE` decides what happens at a model call (`backend/pipeline/llm_client.py`):

| Mode | What it does |
|---|---|
| `live` | Calls Claude |
| `replay` | Never calls. Uses the recording in `evals/cassettes/`, and stops the request if there is none |
| `record`, `record-missing` | Calls Claude and saves the answers |

A recording fits only exactly the same request: prompt, model, settings, answer form and messages. **So a change to a prompt, its file name, or a form or
docstring in `agent_models.py` makes the recordings useless.** `tests/evals/test_recorded_scores.py` notices that.

The number at the end of a prompt's name goes up when the prompt changes, so the log and the recordings show which text gave an answer. `shield_v3` is the third
version of the shield's prompt. Older versions are not kept in the repository.

## What this can't promise

No model catches every attack or every unusual sentence. The agents are the first layers. What keeps the money safe is behind them: the second reading, the proof
for every field, the risk rules, the confirmation, the signature and the gateway. The measured results are in [evaluation.md](evaluation.md).

## Offline mode

`DCTA_PARSER=rules`, the default. It needs no key and calls no AI. All three agents are switched together, so the live parser can never run behind the offline
shield. The code is in `backend/pipeline/offline/`.

| Step | Offline version |
|---|---|
| Shield | A list of phrases. A sentence that matches is removed and shown. In a typed answer it freezes the request |
| Parser | `RuleParser`: splits the text and finds one action, payee and amount per part |
| Questions | Fixed texts from `resolver.py` and `clarify.py`, at most 3 rounds |
| Second reading | A separate set of rules. A difference freezes the request |
| Validator | The amount, payee and account must appear in the customer's words, each amount next to its own payee |

Everything after that is the same: risk rules, confirmation, signing and gateway. Two known gaps, both safe because nothing is sent: "send mum 5 dollars and 30
cents" and "send 5.30 to mum, 30 to john tan" freeze.
