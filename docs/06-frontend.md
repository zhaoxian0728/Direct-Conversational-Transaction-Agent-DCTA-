# 06. Frontend

One page (`static/index.html`), plain JavaScript, no build step. Layout like a typical online-banking
portal: top bar, left menu, accounts in the middle, **assistant panel docked right (360 px)**.
The chat never shows a Pay button; money moves only from a separate confirmation modal.
The visual reference is `docs/mockups/*.png` (14 states, 01-idle to 14-presenter-drawer); this file describes
them in words. Where mock-up text differs from a decision (banner wording, freeze message wording), the decision wins.

## Look and feel
| Element | Choice |
|---|---|
| Primary colour | Blue `#2A78D6`: wordmark, buttons, links, mic, user chat bubbles, active nav bar |
| Dark / tint | Dark `#1B5BAE`: demo banner, button hover. Tint `#EAF2FC`: active nav background, highlights |
| Neutrals | White page, borders `#E5E7EB`, text `#111827`, secondary text `#6B7280`, assistant panel `#F7F8FA` |
| Status | Green = passed check; amber = step-up; dark red + icon + words = frozen/blocked |
| Type | Inter from Google Fonts with a system sans-serif fallback; bold button labels; tabular figures for amounts |
| Logo | Text wordmark "VoicePay demo" |
| Banner | Always visible: "Demo, play money. Not a bank and not affiliated with any bank." |
| Width | 1280-1440 px desktop, no mobile layout |

## Page at rest (mock-up 01)
Top bar: wordmark "VoicePay demo", "Customer: {name}" (plus "(KYC pending)"), "Demo: behind the scenes" pill,
"Log out" (demo toast: there is no login). Dark-blue banner with the decided wording. Left menu:
Overview, Pay and transfer, Cards, Audit trail (active item: tint background and blue left bar).
- **Overview:** "Good morning/afternoon/evening, {preferred name}" (Singapore time), account cards
  (name, masked number, S$ balance, "Available balance · default account"), recent transactions
  ("15 Dec · SP Group · bill payment · -120.35", "Today" for today), "Pay and transfer" / "Pay a bill"
  buttons that prefill the assistant box.
- **Pay and transfer:** saved payees (name, type, bank, masked account); payments are made in the assistant.
- **Cards:** the VoicePay Credit Card, masked.
- **Audit trail:** pick a request (newest 30), its events with time, type, short summary and hash; Verify chain.
Assistant panel: "Assistant / Pay by voice or text. Nothing is sent until you confirm.", greeting bubble,
"Try saying" chips ("Pay my SP bill", "Send mum 200", "Move 1,000 to my savings"), rounded text box and
round blue mic button.

## Assistant panel states
1. **Speaking (mock-up 02):** first mic click shows the consent text (Allow / Not now). Listening: pulsing mic,
   "Listening...", live caption card, "Live captions. Click the mic again to stop.", box placeholder "Listening...".
   Stop -> "Finishing..." -> the transcript is sent like a typed request (or answers the open question).
   If voice fails, what was heard goes into the text box with "Voice stopped working...". Stops by itself at 30 s.
2. **Typing (03):** "Enter to send" hint inside the box.
3. **Checking (04):** user bubble, then a checklist ticking live from SSE `step` events: Heard you /
   Screened for unsafe instructions / Drafted N payments / Double-checked drafts against your words /
   Limits and account checks (spinner on the running line). Removed once the result shows.
4. **Clarifying (05):** (M8: an unsaved name also offers "Add as new payee" and "Pay by PayNow"; a near-miss
   name offers "Did you mean ...?" first.) Question bubble, one full-width option per choice (name left, bank and masked
   account right). A typed answer goes in the main box (placeholder "Type your answer").
   (UI P0) A question is never shown twice in a row: it is reworded with what was heard. A "Payment in progress"
   strip under the assistant header shows Amount / To / From from the session's `progress` rows, a missing field
   as "Needed" in amber. One "Cancel" button in the assistant header (while clarifying or awaiting confirmation)
   replaces the old per-question hint line and "Cancel request" link.
5. **Ignored (12):** amber card "Part of your request was ignored", why, the quoted dropped text, and
   inside it the drafts and "Review and confirm" (or the question / message that follows).

## Draft, confirmation, biometric, step-up
- **Draft ready (06):** "Here are N payments. Nothing is sent until you confirm." One card per payment:
  "1 · Own-account transfer  S$ 1,000.00", "Everyday ...678-1 to Savings ...345-0 · Internal",
  You said "a grand", green "Matches your words" (rules and blind check passed). Only button:
  "Review and confirm". Step-up needed: an amber line under it.
- **Confirmation modal (07):** dims page; drawn by fixed code from `JSON.parse(payload_canonical)` only:
  "Confirm N payments", numbered rows (destination, amount; type, source, rail; You said "..." (amount
  in words)), Total. Step-up note. Scam-pressure warnings (session's fixed texts) add a required
  "I understand" tick before "Confirm and sign" is enabled. Buttons: Cancel / Confirm and sign
  (disabled after the first click).
- **Mock biometric (08):** fingerprint icon, "Verify it's you", "Signs payload hash 9f2c41...e1a7"
  (SHA-256 computed in the browser), Fail (demo) / Pass (demo), "Demo only: no biometric data is read."
  Pass signs with the device key; Fail says nothing was signed and allows a retry.
- **Step-up token (09), after the biometric:** "Extra check needed" badge, "Enter your token code",
  the risk reasons, six digit boxes (paste fills all), "The code is shown in the presenter drawer.
  It expires in 2 minutes.", Cancel / Verify and send. A wrong code clears the boxes and asks again.

## Result screens
- **Success (10):** green tick, "N payments sent", one row per payment with its reference, "Signed by this
  device's key ...XXXX", "View audit trail"; balances and transactions refresh.
- **Frozen (11):** red "Payment stopped", the reasons in a red box, "Nothing was sent.", "This was logged
  for review. Check: {failed checks}." and "Say it again".
- **Blocked (13):** "I can't make this payment", reasons (KYC pending, scam-flagged number, too many
  payments), "Nothing was sent." (+ "Complete your identity check, then try again." for KYC), "Start again".
- **Not sent:** gateway reject (expired, insufficient funds, ...) in plain words with the code; never resubmitted.
  A double submit that gets `REPLAY` shows the first result instead.
- **Error / nothing drafted / cancelled:** plain bubble; a parser failure adds "Try again".
- **Refresh:** the open request (sessionStorage) is restored from `GET /api/sessions/{id}`; a run still
  `checking` reconnects to its stream.

## Presenter drawer ("Demo: behind the scenes", mock-up 14)
One scrolling panel over a dimmed page: "Presenter view · session {id}"; Parser (model or "offline rules
now") with tool calls and intents; Validation Agent (rules N/N, one tick per rule, blind check mode and
diff); Risk (level, total, step-up and mock token code); Canonical payload (short form, full payload and
SHA-256 on demand); Attacks on the gateway (unsigned / tamper / replay, with the code returned); Controls
(simulate parser error switch, customer switcher); Demo lines (scripts 1-5, one click); Audit chain
(events, valid/broken, Verify). `/api/stats` comes in M6.

## Audit timeline
The Audit trail page: per session, one row per audit event with time (Singapore), type, short summary and
hash; Verify chain button.
