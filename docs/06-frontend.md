# 06. Frontend

One page (`static/index.html`), plain JavaScript, no build step. Layout like a typical online-banking
portal: top bar, left menu, accounts in the middle, **assistant panel docked right (360 px)**.
The chat never shows a Pay button; money moves only from a separate confirmation modal.
The owner was happy with the mock-ups in the design doc; this file describes them in words.

## Look and feel
| Element | Choice |
|---|---|
| Primary colour | Teal `#0F766E` (buttons, mic, active states). Prototype uses `#E4002B`: switch to teal |
| Neutrals | White page, `#F5F5F5` panels, `#1A1A1A` text, `#6B6B6B` secondary |
| Status | Green = passed check; amber = step-up; dark red + icon + words = frozen/blocked |
| Type | Inter or Open Sans (system fallback ok), tabular figures for amounts |
| Logo | Text wordmark "VoicePay demo" |
| Banner | Always visible: "Demo, play money. Not a bank and not affiliated with any bank." |
| Width | 1280-1440 px desktop, no mobile layout |

## Page at rest
Top bar (wordmark, customer name, "Demo: behind the scenes" button), left menu (Accounts, Pay & Transfer,
Cards, Audit), centre: account cards with masked numbers and balances + recent transactions.
Assistant panel: greeting, suggestion chips ("Pay my SP bill", "Send mum 200", "Move 1,000 to savings"),
text box and teal mic button.

## Assistant panel states
1. **Speaking:** mic pulses, live captions appear in the text box (M5).
2. **Typing:** same panel, Enter sends.
3. **Checking:** checklist that ticks live from SSE `step` events: Heard you -> Screened -> Drafted ->
   Double-checked -> Risk checked. A 4-8 s wait reads as care, not lag.
4. **Clarifying:** question bubble with one button per option (e.g. "John Tan ...4521", "John Lim ...8892")
   plus a text field for a typed answer.
5. **Ignored banner:** "Part of your request was ignored" quoting the dropped sentence and why.

## Draft, confirmation, biometric, step-up
- **Draft card** in the panel: one row per payment (payee, masked account, amount, rail) with the words
  used ("a grand") and a green "matches your words" tick per check. Its only button: "Review and confirm".
- **Confirmation modal:** dims page; drawn by fixed code from the canonical payload; numbered steps,
  amount in digits and words, source account, total, warnings (step-up, scam). A scam warning adds a
  required "I understand" tick before Confirm is enabled. Buttons: Confirm / Cancel.
- **Mock biometric:** dialog styled like a passkey/fingerprint prompt with "Pass" and "Fail" demo buttons.
- **Step-up token screen:** only when a rule fires: explains why ("over S$10,000"), 6-digit code input,
  the mock token's code shown in the presenter drawer.

## Result screens
- **Success:** references per payment, updated balances, link to audit timeline.
- **Frozen:** plain-words mismatch ("Amount in draft (500) doesn't match what you said (fifty)"),
  "Nothing was sent", Start again.
- **Blocked:** reason (KYC pending, scam-flagged number, too many payments).
- **Partly ignored:** success/draft plus the quoted dropped text.

## Presenter drawer ("Demo: behind the scenes")
Parser output and tool calls, validation results (rules + blind), risk, canonical payload and signature,
audit chain with Verify, attack buttons (unsigned / tampered / replayed), "simulate parser error 50->500"
toggle, customer switcher (3 customers), mock token code, `/api/stats`.

## Audit timeline
Per session, one row per audit event with time, type, short summary and hash; Verify button.
