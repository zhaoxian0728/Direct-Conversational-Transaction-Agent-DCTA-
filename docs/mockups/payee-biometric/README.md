# Payee and biometric flows: mock-ups (owner approved 20 Dec 2026)

Visual reference for phases F1 to F4 in `docs/payee-biometric/PROMPTS.md`.
Open `flows.html?state=a1` (any id below) in a browser to see a state live; the PNGs are the same states
at 1440 x 900 (1.5x). Where a mock-up colour or wording differs from `.claude/rules/frontend.md` or
`docs/10-decisions.md` (for example, button text colour #1B5BAE for contrast, banner wording), the rule or decision wins.

## Flow A: saved payee ("Send mum 200 for dinner")
| id | State |
|---|---|
| a1 | Draft ready in the assistant, "Review and confirm" |
| a2 | Payment details confirmation (To, From, Amount, Note, When; Edit, Cancel payment, Confirm and sign) |
| a3 | Edit state: From, Amount, Note editable (each text field has a mic); "Saving changes makes a fresh draft, so you get 3 new verification tries" |
| a4 | Biometric, try 1 of 3 (3-segment bar) |
| a5 | Failed once: "That didn't match", 2 tries left, Try again |
| a6 | Failed twice: amber "One try left" warning: if the next try fails the payment is cancelled and must be said or typed again |
| a7 | Failed 3 times: "Payment cancelled", nothing sent, Close / Start again (opens the mic) |
| a8 | Verified: payment sent, reference |

## Flow B: unsaved payee ("Send jayden 50")
| id | State |
|---|---|
| b1 | "Jayden isn't one of your saved payees." + card "How should we pay Jayden?" with one field (PayNow number or bank account; Paste + mic), near-miss chips |
| b1b | Number spoken: field filled, amber "Heard 'nine one two three...'. Edit any digit that's wrong.", detected type, "Use this number" |
| b2 | PayNow name found (masked) + "Save Jayden for next time?" Yes / No + S$500 / 24 h note |
| b3 | No: payment confirmation for a one-time recipient ("This time only"), masked registered name, all fields editable; then biometric a4 to a8 |
| b3e | No: edit state; changing the number re-runs the PayNow name lookup and warns if it does not look like the payee |
| b4 | Yes: Save payee card, PayNow + Mobile; only name + one way to pay required; other methods' fields hidden |
| b4b | Save payee, Bank: bank + account number (heard value flagged) |
| b4c | Save payee, Bill: biller (from a biller directory) + account or reference number |
| b4e | Save payee, Card: card issuer + card number |
| b4d | Save payee edit state with inline errors (missing name, short mobile); Continue disabled |
| b5 | Payee details confirmation: name, masked PayNow mobile, masked PayNow registered name, S$500 / 24 h box |
| b6 | Full payment confirmation; amount editable; "One verification saves Jayden and sends the payment" |
| b6b | Edit amount above the new-payee cap: S$800 refused with the reason and when the cap ends |
| b7 | Biometric for save + pay (same 3-try rule as a4 to a7). The existing one-time-code step-up still follows for a new payee (docs/10, M8) |
| b8 | Sent and saved, remaining cap and when it ends |
