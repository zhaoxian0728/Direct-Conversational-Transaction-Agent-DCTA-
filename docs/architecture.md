# Architecture

The AI only ever writes a draft. Money moves only when the gateway receives a payload that the customer's own browser has signed,
after the customer approved exactly what was shown. A wrong, unclear or manipulated request stops at a draft.

## Three zones

| Zone | Contains | Can it move money? |
|---|---|---|
| Agent backend (`/api`, `backend/pipeline/`) | Speech, the three agents, their code checks, the orchestrator | No, drafts only |
| Your device (`frontend/`) | The page, the confirmation screen, the simulated fingerprint, the signing key | It signs only what it showed |
| Bank side (`/gateway`, `backend/bank/`) | Gateway, risk rules, signature check | **Yes, the only part that can** |

`backend/shared/` holds what both sides need: settings, database, money, number reading and the audit log. The bank side never
imports anything from the pipeline, and a test checks that.

A draft that fails a check never reaches the device. A request without the device's signature never gets past the gateway.

## Who may write what

SQLite refuses every other write while the app runs, and a test checks the code as well.

| Part | May write |
|---|---|
| `backend/bank/gateway.py` | Payments, balances, used nonces, devices, one-time code approvals. Adds new payees, but never changes or deletes one |
| `backend/pipeline/orchestrator.py` | Sessions, drafts, the list of AI calls |
| `backend/shared/audit.py` | The audit log: adds entries only |
| `backend/seed.py` | Everything, only to rebuild the demo database |
| Everything else, including the agents' tools | Nothing |

## What a request goes through

The orchestrator (`backend/pipeline/orchestrator.py`) moves a session from state to state. The AI decides what a draft says, never
which state comes next.

| State | Meaning | Next |
|---|---|---|
| `checking` | The agents and checks are running | any state below |
| `needs_clarification` | A question is open | `checking` after the answer |
| `awaiting_confirmation` | Drafts passed every check; the payload is ready to approve | `executed` or `cancelled`. An edit, or a refusal by the gateway, leaves it here |
| `executed` | The gateway made the payments | end |
| `blocked` | A risk rule or the identity check does not allow it | end |
| `frozen` | A field had no proof, or something broke. Kept for review | end |
| `cancelled` | The customer cancelled, the request stopped safely, or there was nothing to pay | end |

Each customer has one open request. A new one replaces it.

### Example

"Move a grand to my savings and then pay my SP bill, 182 dollars 40."

1. The browser sends the words, or the sound to Deepgram, which returns the words.
2. The shield agent finds nothing to remove.
3. The parser agent looks up the accounts and payees and drafts two payments: S$1,000.00 to savings and S$182.40 to SP Group. At the same time, the
   validation agent lists the payments it hears.
4. Code compares the two lists, builds the drafts, and checks the proof, the balance and the risk rules.
5. The browser shows the confirmation screen. The customer approves, passes the simulated fingerprint, and the browser signs.
6. The gateway repeats its own checks and makes both payments in one database transaction.

## Why it is built this way

- **Two AI readers.** A second, separate reader is less likely to repeat the first one's mistake. It uses a different model and prompt.
- **Plain Python instead of an agent framework.** The flow is a few steps in a fixed order. Plain functions are easy to test and to follow.
- **Tools are ordinary functions.** Nothing outside the app needs them, so there is no MCP server.
- **One database file.** SQLite is enough for one computer and can do the gateway's checks and writes in one transaction.

More reasons are in [decisions.md](decisions.md).

## Before a public version

The app is made to run on one computer. A public version needs at least:

- [ ] a daily limit on AI spending, and a length limit on new requests (`POST /api/sessions` has none)
- [ ] a login or a rate limit, and separate demo data for each visitor
- [ ] `DCTA_ID_KEY` set as a secret of the host (32 characters or more) and never changed: the S$500 limit for unsaved bank accounts depends on it
- [ ] a rate limit on `POST /gateway/devices`, and the attack buttons hidden
- [ ] a freshly seeded database
- [ ] a test of speech together with the live agents
