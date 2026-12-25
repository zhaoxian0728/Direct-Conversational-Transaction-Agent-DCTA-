# Security: risk rules, signing and the gateway

What stops a manipulated or mistaken request, in order: the shield agent, the separate reading by the validation agent, the
validator's proof for every field, the risk rules, the confirmation screen drawn by fixed code, the signature, and the gateway. The first
two use AI and can be wrong. The rest is code. The pipeline part is in [pipeline.md](pipeline.md); this document starts at the risk rules.

## Risk rules

`backend/bank/risk.py`. The same rules run twice: before the confirmation screen, so the customer hears early, and again inside the gateway, which is
the run that counts. They read the payment history in the database, so nothing said in the conversation can change them. The AI is never told the limits.

| Situation | Result |
|---|---|
| Identity check (KYC) not `Verified` | Blocked |
| PayNow number reported for scams, also as a saved or new payee | Blocked |
| More than 5 payments in 10 minutes. Each payment counts, also several in one request | Blocked |
| More than S$500 within 24 hours to a payee added through the assistant | Blocked |
| More than S$500 within 24 hours to one bank account that isn't saved | Blocked |
| Adding a payee | One-time code |
| One payment above S$10,000 | One-time code |
| Today's total above S$10,000 (Singapore day, including this request) | One-time code |
| First payment above S$1,000 to a payee that the demo data added in the last 24 hours | One-time code |
| Customer with a `High` risk rating | One-time code for every payment |
| The shield agent removed something or found a sign of a scam (live mode) | One-time code, a warning and an "I understand" tick |

"Above" is exact: S$10,000.00 passes and S$10,000.01 needs a code. Blocked wins over a one-time code. The numbers are in `LIMITS_CENTS` in
`backend/shared/config.py`. A single payment to a PayNow number that isn't saved has no S$500 limit.

## One-time code

A 6-digit code, shown under **Risk** in "Behind the scenes" in place of a security token. A correct code gives an approval that belongs to one payload,
works once and expires after 2 minutes. The database stores only its hash. Codes that were not used yet are lost when the app restarts, so the customer
starts again.

## Signing

1. The backend turns the checked drafts into one text with sorted keys and no spaces: the payload. It expires after 120 seconds.
2. The browser draws the confirmation screen from that payload only.
3. The customer confirms and passes the simulated fingerprint. After three failures the request is cancelled; the backend counts them.
4. The browser signs the exact bytes with ECDSA P-256 and SHA-256.
5. The browser sends the payload and the signature straight to `/gateway/payments`.

The key pair is made by the browser on the first visit. The private key can't be exported and never leaves the browser. The gateway gets only the public
key. Any browser may register one, which is fine for a demo; a real product would require a login first.

A shortened example of a payload:

```json
{"customer_id":"CUST-0001",
 "drafts":[{"action":"own_transfer","amount":"1000.00","currency":"SGD","payee_id":"A-SAVE","rail":"Internal","source_account_id":"A-MULTI"}],
 "expires_at":1798000920,"issued_at":1798000800,"nonce":"b7f1c2...","session_id":"...","step_up_required":false}
```

**Editing on the confirmation screen** (account, amount, note, or the number of someone who isn't saved) makes a new payload. All checks run again, the
old payload and its approval stop working, and the customer gets three new fingerprint tries. At most 5 edits per request.

## Gateway checks

`backend/bank/gateway.py`, in this order. The first failure rejects the whole request.

| # | Check | Code |
|---|---|---|
| 1 | The payload is there, is valid and has the exact form, with amounts such as `"50.00"` | `MALFORMED` |
| 2 | There is a signature | `UNSIGNED` |
| 3 | The device is registered | `UNKNOWN_DEVICE` |
| 4 | The signature fits these exact bytes | `BAD_SIGNATURE` |
| 5 | The payload has not expired | `EXPIRED` |
| 6 | It was not used before | `REPLAY` |
| 7 | It is exactly what passed the checks in that session | `NOT_VALIDATED` |
| 8 | A payment to a payee that isn't saved follows the step in the same payload that saves them | `BAD_PAYEE` |
| 9 | The risk rules do not block it | `BLOCKED` |
| 10 | The one-time code approval is there, if it is needed | `STEP_UP_REQUIRED` |
| 11 | A new payee is complete, has a new name, and is shown as it will be saved | `BAD_PAYEE` |
| 12 | Someone paid once is described correctly, and every PayNow number is in the directory | `BAD_RECIPIENT` |
| 13 | The balance covers every payment, counted in order | `INSUFFICIENT_FUNDS` |

Checks 1 and 2 look only at the request. The rest, and all writes, run in one `BEGIN IMMEDIATE` transaction, so nothing can change between a check and the
payment, and two copies of the same request can't both pass. If one check fails, nothing is written except the audit entry.

**Saving and paying together.** One signed payload can save a new payee and pay them. The payee must come first in it. If the payment fails, the payee
isn't saved either.

## What is masked

| Data | Shown and stored as |
|---|---|
| Saved account numbers | `****1182` everywhere |
| Card numbers | `****1111` for the agents, the audit log and the database. A card saved as a payee keeps only the last four digits |
| NRIC/FIN numbers | `S****567D` on the page, in the audit log and in saved conversations |
| Unsaved bank account numbers | Masked in everything that is stored. The confirmation screen shows the full number, so that the customer can spot a mistake |
| Registered PayNow names | `JA**** NG`, and never passed to an agent |

The signed payload itself needs the full numbers and holds them. After a restart, an open request with such a number ends, because only the masked number was
saved.

## Audit log

Every step adds an entry. Each entry holds the hash of the one before it, and the newest hash is stored separately, so a changed or deleted entry breaks the
chain. **Audit trail** in the menu shows the entries, and **Verify chain** recalculates it.

## Try to break in

After one payment, "Behind the scenes" has three buttons that send bad requests to the gateway: without a signature (`UNSIGNED`), with a changed
amount (`BAD_SIGNATURE`) and the same request twice (`REPLAY`).
