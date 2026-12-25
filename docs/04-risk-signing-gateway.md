# 04. Risk engine, signing and the mock gateway

## Risk engine (`backend/bank/risk.py`)
Same function runs twice: before the modal (so the customer sees block/step-up early) and inside the
gateway (the one that counts). Rules read the ledger, so a conversation cannot talk past them.
The LLM is never told the thresholds.
| Rule | Result |
|---|---|
| KYC status not Verified | Block |
| PayNow proxy on scam list (any type; also a saved PayNow payee, or a new payee by proxy) | Block + scam warning |
| Adding a new payee (add_payee) | Step-up, always |
| Payee added through the assistant, first 24 h: already paid + this payload > S$500 | Block (M8 owner decision) |
| One-time payment to a typed bank account (`account_transfer`): paid to that account number in the last 24 h (rolling) + this payload > S$500 | Block (F3 owner decision; S$500.00 passes, S$500.01 blocks). One-time PayNow has no cap |
| More than 5 payments in 10 minutes (each draft counts as one payment) | Block, "try again later" |
| Customer risk rating High | Step-up on every payment |
| Single payment > S$10,000 | Step-up |
| Today's total (Asia/Singapore day) incl. this request > S$10,000 | Step-up |
| First payment > S$1,000 to a seeded payee added in last 24 h | Step-up |
Blocks win over step-ups. Thresholds live in `backend/shared/config.py`. "> 10,000" means 10,000.00 passes, 10,000.01 steps up.

**Step-up:** 6-digit code from a mock hardware token screen. Correct code returns an approval token
bound to the payload hash, valid 2 minutes, sent with the signed payload.

## Device key
On first visit the browser creates an ECDSA P-256 key pair (WebCrypto, `extractable: false`,
IndexedDB) and enrols only the public key with `POST /gateway/devices`. Local build: enrolment is open
(GUESS acceptable for demo; a live product would enrol only after a strong login).

## Canonical payload
Built by the backend; keys sorted, no spaces, amounts as strings with 2 decimals; expires
**120 seconds** after build; one-time nonce.
```json
{"customer_id":"CUST-0001","drafts":[{"action":"own_transfer","amount":"1000.00","currency":"SGD","payee_id":"A-SAVE","rail":"Internal","reference":null,"source_account_id":"A-MULTI"}],"expires_at":"2026-12-17T10:02:00Z","nonce":"b7f1c2...","session_id":"ses_8Q...","step_up":false}
```
The modal renders from this same object. Signature is over `SHA-256(canonical bytes)`.
Each draft also carries `edited`: the fields the customer changed in the confirmation edit form (`[]`, or any of
`source_account`, `amount`, `reference`). After an edit the payload is rebuilt (new nonce and expiry), the old one is
refused by the gateway as `NOT_VALIDATED`, any step-up approval token for it is dropped and the biometric count is 0.

## Signing flow
1. Backend canonicalises the validated drafts, adds nonce + expiry.
2. Browser shows the modal from that payload (payee, masked account, source, amount in digits and words,
   the words the customer used, step-up/scam warnings; multi-step shows numbered steps signed together).
3. Confirm -> mock biometric dialog (Pass / Fail buttons for the demo).
4. On pass, browser signs; result logged via `POST /api/sessions/{id}/biometric` (audit only).
5. Browser sends `{payload, signature, device_id, approval_token?}` **straight to** `POST /gateway/payments`.

## Gateway checks, in order (`backend/bank/gateway.py`)
| # | Check | Reject code |
|---|---|---|
| 1 | Payload present, valid JSON, canonical form | `MALFORMED` |
| 2 | Signature present | `UNSIGNED` (HTTP 401) |
| 3 | Device enrolled | `UNKNOWN_DEVICE` |
| 4 | Signature verifies over payload bytes | `BAD_SIGNATURE` |
| 5 | Not past `expires_at` | `EXPIRED` |
| 6 | Nonce never seen | `REPLAY` |
| 7 | Payload equals a draft set that passed validation in that session | `NOT_VALIDATED` |
| 8 | Risk engine: not blocked | `BLOCKED` |
| 9 | Step-up approval token present and bound to this payload, if needed | `STEP_UP_REQUIRED` |
| 10 | New payee well formed, new id `P-N-...`, name not already saved, shown details match | `BAD_PAYEE` (M8) |
| 10b | One-time recipient (`one_time`): PayNow `recipient.proxy` is registered and matches `PN-<proxy>`; or a demo bank + 8-14 digit account whose id `AC-<bank code>-<keyed hash>-<last 4>`, masked text and rail follow from it. No `payees` row is written | `BAD_RECIPIENT` (F3) |
| 10c | Every PayNow number is in `paynow_directory` at this moment: direct, one-time, a saved payee paid by PayNow | `BAD_RECIPIENT`; for a new payee `BAD_PAYEE` |
| 11 | Balance still sufficient at execution | `INSUFFICIENT_FUNDS` (new) |
An add_payee draft carries amount `"0.00"` (any other draft must be above zero, else `MALFORMED`); on success the
gateway inserts the payee (`added_by = assistant`) in the same transaction and returns a `PAYEE_ADDED` receipt.
All run inside one SQLite `BEGIN IMMEDIATE` transaction with the ledger writes. On success: write every
draft to `transactions`, update balances, mark nonce used, return one reference per draft. Every
accept/reject writes an audit event. Codes 1-9 exist in the prototype.

## Presenter attack buttons
`POST /api/demo/attack {kind}` fires unsigned, tampered and replayed requests at the gateway and shows
the reject code. Presenter-only.

## F4: save and pay in one payload
A new payee can be saved and paid in one signed payload: `drafts = [add_payee, payment]`, the payment's `payee_id` being the
add draft's new `P-N-` id. The gateway accepts such a payment only when the add draft comes first in the same payload, the payee
is well formed for its method (PayNow, bank, card or bill: only that method's keys), and the payment's action, rail, name and
masked text follow from the add draft (`BAD_PAYEE` otherwise). The add always needs step-up. The payee counts as having 0 paid, so the
S$500 / 24 h cap applies to the payment (S$500.00 passes, S$500.01 is `BLOCKED`). The insert and the payment run in the same
`BEGIN IMMEDIATE` transaction, so any failure rolls both back. A card number is in the signed bytes (Luhn is re-checked) but is
never stored: the payee row keeps `Card ****1111`.
