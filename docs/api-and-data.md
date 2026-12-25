# API and data

`/api` is the agent backend and can only draft. `/gateway` is the mock bank and the only route that moves money. While the app runs, FastAPI also lists every
route at `/docs`.

## Routes

| Route | What it does |
|---|---|
| `GET /` | The page |
| `GET /health` | `ok` if the database can be read |
| `GET /api/info` | Which parser and which speech service are in use |
| `GET /api/customer` | Accounts, saved payees and recent payments of the active customer, masked |
| `GET /api/customers`, `POST /api/customer/switch` | The three demo customers |
| `POST /api/sessions` | Starts a request with `{text, wait?}`. With `wait: false` it answers at once, and the page follows the events |
| `GET /api/sessions` | The newest requests of the active customer |
| `GET /api/sessions/{id}` | The whole state of one request |
| `GET /api/sessions/{id}/events` | Live progress, see below |
| `POST /api/sessions/{id}/reply` | Live mode: answers to the open questions, taps and text together |
| `POST /api/sessions/{id}/answer` | Offline questions, and the fixed cards for a new payee in both modes |
| `POST /api/sessions/{id}/edit` | Changes the account, amount, note or one-time number on the confirmation screen |
| `POST /api/sessions/{id}/edit-payee` | Changes the details of a new payee before confirming |
| `POST /api/sessions/{id}/biometric` | Result of the simulated fingerprint; the backend counts the tries |
| `POST /api/sessions/{id}/step-up` | Checks the one-time code and returns an approval |
| `POST /api/sessions/{id}/cancel` | Cancels, also while the agents are running |
| `POST /api/number/check`, `POST /api/payee/check` | Check what was typed on a card. They change nothing |
| `WS /api/voice` | Speech: sound in, captions out |
| `GET /api/audit`, `GET /api/audit/verify` | The audit log, and a check of its chain |
| `GET /api/stats` | Waiting time and AI cost of today |
| `GET /api/demo/paynow`, `POST /api/demo/parser-error`, `POST /api/demo/attack` | For "Behind the scenes" |
| `POST /gateway/devices` | Registers the browser's public key |
| `POST /gateway/payments` | Takes the signed payload |

A request that doesn't fit gets 422, an unknown one 404, and one in the wrong state 409; nothing changes. The gateway answers 401 or 403 with one of the codes in
[security.md](security.md#gateway-checks). A reply is at most 500 characters.

**Speech.** The browser opens `/api/voice`, sends `{"type": "start"}`, then the sound, then `{"type": "stop"}`. The backend passes the sound to Deepgram with the
payees' names as hints. The final words start a request or answer the open questions. With `"mode": "field"` the words only fill one form field: no request starts and
the sound is not saved. A recording stops after 30 seconds.

## Live events

`GET /api/sessions/{id}/events` is a stream of server-sent events. After a lost connection, `?after=<last id>` continues where it stopped.

| Event | Meaning |
|---|---|
| `step` | A step started, finished, waits or failed: `heard`, `screened`, `drafted`, `checked`, `risk` |
| `ignored` | Part of the message was removed |
| `question` | There are questions |
| `drafts_ready` | The drafts are ready to review |
| `frozen`, `blocked`, `error` | The request stopped |
| `done` | Every other end |

Except for `step` and `ignored`, each event closes the stream.

## Database

SQLite, in `data/dcta.db`. Money is stored in whole cents. The tables are defined in `backend/shared/db.py`; who may write to them is in
[architecture.md](architecture.md#who-may-write-what).

| Table | Holds |
|---|---|
| `customers`, `accounts`, `payees` | The demo customers, their accounts and saved payees |
| `paynow_directory`, `billers` | Made-up PayNow numbers, and companies that can be paid |
| `transactions` | Payments |
| `sessions`, `drafts` | Requests and their drafts |
| `llm_calls` | One row per AI call: tokens, time, prompt version |
| `devices`, `nonces`, `approvals` | Registered public keys, used payloads, one-time code approvals |
| `audit_events`, `audit_head` | The audit log and its newest hash |

Everything in `data/` stays on your computer, except the demo data in `data/seed/`:

| Path | What it is |
|---|---|
| `data/dcta.db` | The database. Made on the first start; `python -m backend.seed` rebuilds it |
| `data/audio/` | Recordings of spoken requests |
| `data/id_key` | A random secret behind the ids of unsaved bank accounts, used if `DCTA_ID_KEY` is empty |
| `data/seed/*.json` | The demo data, in Git |

## Demo data

All of it is made up. The ids are the same on every rebuild, because tests and evals use them. Times such as "added 12 hours ago" count from the rebuild.

| Customer | Special |
|---|---|
| Wei Ming (`CUST-0001`) | The default |
| Aisyah (`CUST-0002`) | Identity check pending, so every payment is blocked |
| Daniel (`CUST-0003`) | High risk, so every payment needs a one-time code. S$80,000 in the everyday account |

Each has an everyday and a savings account, 12 saved payees including companies and a credit card, and about 40 payments in the last 60 days. Some are there on purpose: two
people called John, a landlord added 12 hours ago, and a nickname that contains an attack. The PayNow directory has 33 numbers, some reported for scams. "Behind the
scenes" lists the mobile numbers to try.

`data/seed/make_history.py` writes the payment history again, always the same.

## When something goes wrong

| Problem | What happens |
|---|---|
| An agent fails | One more try, then the request stops |
| Deepgram stops | The words heard so far go into the text box |
| The gateway refuses | The reason in plain words. The page never sends it again by itself |
| Double click on Confirm | The second one is refused as `REPLAY`; the page shows the first result |
| The page is reloaded | The open request comes back |
| The app restarts | Requests with an open live question, or with an unsaved bank account number, end. Nothing is sent |
