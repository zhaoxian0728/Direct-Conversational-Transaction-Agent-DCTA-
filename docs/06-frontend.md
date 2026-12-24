# 06. Frontend

Live mode is described in `docs/11-pipeline-v3.md`, which wins where they differ. What this file says about the pipeline is offline mode.

One page (`static/index.html`), plain JavaScript, no build step. Layout like a typical online-banking
portal: top bar, left menu, accounts in the middle, **assistant panel docked right**.
The chat never shows a Pay button; money moves only from a separate confirmation modal.
The visual reference is `docs/mockups/*.png` (14 states, 01-idle to 14-presenter-drawer); this file describes
them in words. Where mock-up text differs from a decision (banner wording, freeze message wording), the decision wins.

## Look and feel
| Element | Choice |
|---|---|
| Primary colour | Blue `#2A78D6`: wordmark, buttons, links, mic, user chat bubbles, active nav bar |
| Dark / tint | Dark `#1B5BAE`: button hover, logo wordmark. Tint `#EAF2FC`: active nav background, highlights |
| Neutrals | White page, borders `#E5E7EB`, text `#111827`, secondary text `#6B7280`, assistant panel `#F7F8FA` |
| Status | Green = passed check; amber = step-up; dark red + icon + words = frozen/blocked |
| Type | Inter from Google Fonts with a system sans-serif fallback; bold button labels; tabular figures for amounts |
| Logo | `static/logo.svg` (mark + outlined "VoicePay demo" wordmark), 32 px, in `#logoSlot`; favicons per `static/README.md`. `logo-on-dark.svg` is kept for a later dark surface |
| Banner | Always visible thin amber strip (32 px, info icon): "Demo, play money. Not a bank and not affiliated with any bank." |
| Layout (UI P1, P2) | Top bar 64 px; columns 224 px nav / main / 384 px assistant (below 1440 px the nav is a 72 px icon rail with tooltips); view title rows and the assistant header are both 72 px (`--top`); card radius 14, inner 12; borders, no shadows; spacing 4/8/12/16/24/32 |
| Width | 360 to 1440 px and up, and 200% zoom (see "Width, scrolling and progress") |

## Accessibility and states (UI P4)
- Money everywhere (page and backend text): "S$106.43"; other currencies "USD 1,234.56"; limits "S$10,000".
- Text contrast at least 4.5:1: text on or in blue uses the dark blue `#1B5BAE` (buttons, links, user bubbles,
  selected options); small grey labels `#5F6E82`. `#2A78D6` stays for the mic, icons, nav bar, borders.
- Keyboard: a 2 px dark-blue `:focus-visible` ring on every control (inset inside list cards); inputs keep their
  border + tint ring. The chat is `role="log" aria-live="polite"`; the toast is `role="status"`.
- Loading: Overview cards, Recent transactions, Payees, Transactions and Cards show grey skeleton blocks
  (`aria-busy="true"`, slow pulse, none with reduced motion) until `/api/customer` answers; the audit table too.
- Empty: an icon, a title, one line and, where useful, a text button that only prefills the assistant
  ("No payments yet / Ask the assistant to pay someone", "No saved payees yet / Add a payee", "No card payments yet",
  "No cards on this profile", "No requests yet").
- Error: "Couldn't load your accounts. Nothing was changed. ..." with "Try again" in each area (audit: its own
  message); the assistant keeps its "Something went wrong on our side. Nothing was sent." bubbles.
- Cancel in the confirm modal cancels the request, returns the assistant to idle (greeting + suggestions) and shows
  the toast "Cancelled. Nothing was sent."

## Page at rest (mock-up 01)
Top bar (UI P1): logo on the left; on the right a quiet "Behind the scenes" link (opens the presenter drawer) and
the user block: initials avatar, name, "Last login 18 Dec, 21:42" (or "First visit on this browser"; kept per customer
in localStorage), plus "· KYC pending" in amber. Amber play-money strip under it. Left menu with icons: Overview,
Pay and transfer, Payees, Cards, Transactions, then a "Security" group with Audit trail; footer "Secure session" and
"Log out" (demo toast: there is no login). Active item: tint background, dark-blue text.
- **Overview (UI P2, mock-up 02):** date and "Good morning/afternoon/evening, {preferred name}" (Singapore time) with a
  quiet "Hide balances" button. One 12-column grid, 24 px gutters. Three equal 148 px cards (span 4), each with the
  same 4 lines: name (+ "Default" pill and a blue top line on the default account), masked number, S$ amount, footer
  with one text action. Everyday and Savings: "Available balance" + Transfer; Credit Card: the latest card payment,
  "Last payment, 12 Dec" + Pay. Below: Recent transactions (span 8; latest 7 rows grouped This week / Last week /
  Earlier, grey icon or initials, "Type · date", "−S$" amount, View all → Transactions) and Quick actions (span 4;
  Transfer, PayNow, Pay a bill, then Manage: Add a payee; a reassurance note at the bottom). Both panels share one
  height, 56 px header and rows. Every card action and quick action only prefills the assistant box.
  Hide balances masks Overview and Transactions amounts only (never the assistant, modal or receipts).
- **Pay and transfer:** the "use the assistant" note and four rows (Transfer, PayNow, Pay a bill, Add a payee) that
  only prefill the assistant box.
- **Payees:** saved payees as 56 px rows: icon or initials, name (+ "New"), type · bank, masked account; the new-payee cap note.
- **Transactions:** the latest 20 payments: icon, payee, type · date · from account · reference, "−S$" amount.
- **Cards (UI P3):** the Overview's Credit Card tile (span 4, no gradient, no shadow) and "Recent card payments"
  (span 8, list rows), then the "Pay this card from the assistant" note.
- **Audit trail:** pick a request (newest 30), its events with time, type, short summary and hash; Verify chain.
Assistant panel (UI P3, mock-ups 02-04): header = tint mic icon, "Payments assistant", green lock + "Nothing is sent
until you confirm"; on the right one quiet text button only while a request is open: "Cancel" while clarifying,
"New request" while drafts wait (cancels, then idle). Idle: "Hi {name}. Who would you like to pay today?" and a
"Suggested" label with three row buttons built by fixed code from `/api/customer`: the latest bill ("Pay my SP Group
bill / Last paid S$ 106.43 on 14 Dec"), the person paid most often ("Send Priya Nair S$ 150.00 / Usual amount"; the
name is the bracket label such as "Mum" or the name without brackets, never the bank nickname), and the card
("Pay my credit card / Card ending 2208"); fixed fallbacks fill any gap. They only prefill the box.
Composer: one rounded input with the mic button inside; Enter sends; placeholder "Say or type a payment",
"Or type your answer" (question) or "Say or type a new request" (drafts ready).

## Assistant panel states
1. **Speaking (mock-up 02):** first mic click shows the consent text (Allow / Not now). Listening: pulsing mic,
   "Listening...", live caption card, "Live captions. Click the mic again to stop.", box placeholder "Listening...".
   Stop -> "Finishing..." -> the transcript is sent like a typed request (or answers the open question).
   If voice fails, what was heard goes into the text box with "Voice stopped working...". Stops by itself at 30 s.
2. **Typing (03):** no hint; Enter sends.
3. **Checking (04):** user bubble, then a checklist ticking live from SSE `step` events: Heard you /
   Screened for unsafe instructions / Drafted N payments / Double-checked drafts against your words /
   Limits and account checks (spinner on the running line). When the result shows it collapses to one line with
   "Details" (shows the five final steps): green "Understood and checked twice" (drafts, both checks passed),
   "Checked what I heard" (a question), "A check stopped this" (frozen / blocked); removed otherwise.
4. **Clarifying (05):** (M8: an unsaved name also offers "Add as new payee" and "Pay by PayNow"; a near-miss
   name offers "Did you mean ...?" first.) Question bubble, one full-width option per choice (name left, bank and masked
   account right). A typed answer goes in the main box (placeholder "Type your answer").
   (UI P0) A question is never shown twice in a row: it is reworded with what was heard. A "Payment in progress"
   strip under the assistant header shows Amount / To / From from the session's `progress` rows, a missing field
   as "Needed" in amber. One "Cancel" button in the assistant header (while clarifying or awaiting confirmation)
   replaces the old per-question hint line and "Cancel request" link. (UI P3) Options are 56 px row cards.
   After the round limit ("Let's start again. I still don't know ..."), a button "Start again with: Send SGD 50.00
   to Jayden", built by fixed code from the last "Payment in progress" rows, only prefills the box.
5. **Ignored (12):** amber card "Part of your request was ignored", why, the quoted dropped text, and
   inside it the drafts and "Review and confirm" (or the question / message that follows).

## Live mode screens (pipeline v3, Phase U)
Only a live session has these. Offline screens are as described above, plus the Send button and the grey label "Offline mode: simple requests
only" in the top bar.
- **Send button (both modes):** inside the input box, right of the mic, 36 x 36, radius 10. "Send", or "Send answer" while a question is
  open. Off when there is nothing to send, while listening and while a request is on its way. Enter does the same.
- **Questions:** one white message per round with every question and its buttons. A tap stays selected and can be changed, or cleared by tapping it
  again. One question: a tap sends at once. Several: they wait for Send. Taps, typed and spoken words go to `/reply` together. An option that
  can't be used is greyed out (`aria-disabled`) with the reason under it. A shield question has a small "Safety check" tag.
  Every question tapped plus words: nothing is sent, the words stay in the box and the last line of the message says how to clear a tap.
- **Removed text:** the "Part of your request was ignored" card with the shield's own message and the removed words, once.
- **A stop:** the reason, and the customer's remaining words back in the input box, not sent. No "Try again" button.
- **New-person and save-payee cards:** "Choose a saved payee" (People, Bills, Cards, with a search box) and the skip button with the backend's text.
  While a card is open, typed or spoken words stay in the box.
- **Drafts:** under the rows, `Read "sned" as "send"` and the parser's message about what was left out.
- **Confirmation:** the full number of a bank account that is not saved, read from the canonical payload. "Matches what you said" leaves removed words
  out. No text written by an agent is in the modal, so the typo note stays in the chat.
- **Presenter drawer:** what the shield, the parser and the blind check answered, and the result of compare, from the audit events of the request.
  "Simulate parser error" is off ("offline mode only").

## Draft, confirmation, biometric, step-up
- **Draft ready (06, UI P3 mock-up 04):** "Here are N payments. Nothing is sent until you confirm." One row per
  payment: grey icon (bolt, card, phone, arrows, initials), destination, amount; under it a green
  `Matches "sp bill … 106.43"` when the rules and blind check passed (the quoted heard words are shown only if they
  occur in the customer's own words, else "Matches your words"); not verified: the detail line. Then
  "Total from Everyday  S$ 306.43", the full-width "Review and confirm" (the only button; opens the modal) and
  "You'll check every detail, then sign on this device." Step-up needed: an amber line under it.
- **Confirmation modal (07):** dims page; drawn by fixed code from `JSON.parse(payload_canonical)` only:
  "Confirm N payments", numbered rows (destination, amount; type, source, rail; You said "..." (amount
  in words)), Total. Step-up note. Scam-pressure warnings (session's fixed texts) add a required
  "I understand" tick before "Confirm and sign" is enabled. Buttons: Cancel / Confirm and sign
  (disabled after the first click). Payee and biometric flows add an Edit form (below).
- **Mock biometric (08):** fingerprint icon, "Verify it's you", "Signs payload hash 9f2c41...e1a7"
  (SHA-256 computed in the browser), Fail (demo) / Pass (demo), "Demo only: no biometric data is read."
  Pass signs with the device key. Fail says nothing was signed. 3 tries per payment request, counted by the
  backend: tries 1 and 2 show "Try again", after the 2nd a warning says one more failure cancels the payment, the
  3rd cancels the session ("Payment cancelled", "Start again"). Editing the draft or cancelling resets the count
  (a4 to a7 below).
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

## Payee and biometric flows (20 Dec)
Owner-approved mock-ups in `docs/mockups/payee-biometric/` (README there; `flows.html?state=<id>` shows one live).
Decisions: docs/10 "2026-12-20 (owner)". Where a mock-up differs from a decision or the frontend rule, the decision wins.

Flow A, saved payee ("Send mum 200 for dinner"):
- a1 (`a1.png`): draft ready in the assistant with "Review and confirm".
- a2 (`a2.png`): payment details confirmation (To, From, Amount, Note, When; Edit, Cancel payment, Confirm and sign).
- a3 (`a3.png`): edit state, From / Amount / Note editable with a mic each; saving makes a fresh draft and 3 new tries.
  Built (F2): one payment shows To / From / Amount / Note / When with Edit links and "Matches what you said"; several
  payments keep the list layout with an Edit link per row. The form posts to `/api/sessions/{id}/edit`; a refusal shows
  inline (b6b) and Save stays off until the next keystroke. The mic buttons are behind `EDIT_MIC` (off until F3).
- a4 (`a4.png`): biometric, try 1 of 3 (3-segment bar).
- a5 (`a5.png`): failed once, "That didn't match", 2 tries left, Try again.
- a6 (`a6.png`): failed twice, amber "One try left": the next failure cancels the payment.
- a7 (`a7.png`): failed 3 times, "Payment cancelled", nothing sent, Close / Start again (opens the mic).
- a8 (`a8.png`): verified, payment sent, reference.

Flow B, unsaved payee ("Send jayden 50"):
- b1 (`b1.png`): "Jayden isn't one of your saved payees", card with one field (PayNow number or account; Paste + mic), near-miss chips. Built (F3): drawn by `numberCard()` from the question's `alert`, `name`, `prefill`, `problem`; Continue is enabled by `/api/number/check`; a bank select appears under the field for an account number.
- b1b (`b1b.png`): number spoken, field filled, amber "Heard ...", detected type, "Use this number". Built (F3): pills "Heard, please check" / "From what you said" ("You typed this" was removed from this card on 2026-12-24); the heard box goes away when the customer edits a digit. The button reads Continue.
- b2 (`b2.png`): masked PayNow name found, "Save Jayden for next time?" Yes / No, S$500 / 24 h note.
- b3 (`b3.png`): No, one-time recipient confirmation ("This time only"), all fields editable, then a4 to a8.
- b3e (`b3e.png`): No, edit state; changing the number re-runs the name lookup and warns if it looks wrong (advisory: Save stays enabled). Built (F3): mics on number, amount and note (`EDIT_MIC = true`).
- b4 (`b4.png`): Yes, Save payee card with PayNow + Mobile; only name + one way to pay required.
- b4b (`b4b.png`): Save payee, Bank: bank + account number (heard value flagged).
- b4c (`b4c.png`): Save payee, Bill: biller from the biller directory + account or reference number.
- b4d (`b4d.png`): Save payee edit state with inline errors; Continue disabled.
- b4e (`b4e.png`): Save payee, Card: issuer + card number.
- b5 (`b5.png`): payee details confirmation: name, masked mobile, masked registered name, S$500 / 24 h box.
- b6 (`b6.png`): full payment confirmation, amount editable; one verification saves and pays.
- b6b (`b6b.png`): amount above the new-payee cap refused with the reason and when the cap ends.
- b7 (`b7.png`): biometric for save + pay (same 3-try rule); the one-time-code step-up still follows.
- b8 (`b8.png`): sent and saved, remaining cap and when it ends.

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

## F4 states (mock-ups `payee-biometric/b4` to `b8`)
- **Save payee card** (b4, b4b to b4e): Name, "How do you pay them?" PayNow | Bank | Card | Bill (PayNow: Mobile | NRIC/FIN | UEN). Only the chosen method's fields. Pills "From what you said" / "You typed this" / "Heard, please check", Paste, mic, inline errors from `/api/payee/check`, Continue disabled until valid, cap line.
- **Number type (2026-12-24, wins over b1 to b4e):** the number card and this card share one picker, real radio buttons: Mobile (default), Bank account, NRIC/FIN, UEN; 4 across, 2 x 2 in a
  narrow card. Mobile has a fixed "+65". Name warning in a `role="alert"` area with a linked tick. "Pay by bank account instead", "Use Mobile", "Bill or card instead" are buttons. All by keyboard.
- **Payee check** (b5): modal, Name, Pay by (masked), PayNow name (PayNow only), blue cap box, Cancel / Edit / "Yes, that's <Name>".
- **Confirm payment** (b6, b6b): "One verification saves <Name> and sends the payment.", To with a "New payee" tag, From / Amount / Note editable.
- **Biometric** (b7): "Use your fingerprint or face to save <Name> and send this payment.", summary "Save <Name> and send S$x". **Success** (b8): "Sent, and <Name> is saved", reference, "Next time just say ..." with the remaining cap and the time it ends.

## Width, scrolling and progress (2026-12-24, wins over the text above)
- **Width.** Below 1440 px: icon menu. The account cards follow the width of the middle column (container queries): 3 across, 2 with the card full
  width, then 1; panels stack when the cards wrap. 900 to 1199 px: assistant 360 px. **Below 900 px** the assistant is a full panel, opened by "Pay with
  the assistant", closed with the x or Escape; "Behind the scenes" and the offline label are in the menu. **Below 600 px** the menu is behind the menu button, windows
  stack their buttons, and the confirm window has no separate Edit button (the Edit links in the rows stay). Every window scrolls inside itself.
- **Scrolling.** The customer's message goes to the bottom; a reply is shown from its start. Nothing moves while the customer types or has scrolled up:
  "New message" appears above the box until the reply is in view. Automatic focus never scrolls and never leaves a box in use.
- **Unsaved payee card.** One amber message inside the card, no question bubble. A problem shows after leaving the box; Continue is on only for a
  checked, valid number. It ends "Please check it." for a typed number, "Please say it again." for a spoken one. Clear replaces Paste. One payment: "Cancel this payment".
  Several: "Skip this payment" and which payments stay. "Choose a saved payee" is in the card, also offline. A cancelled card becomes
  "Payment to X cancelled"; a skipped one "Payment to X skipped".
- **Progress.** Spinner and present-tense words for the step that is running, a tick when it has finished. "Message checked", not "safe": a scam warning can
  still follow. After 8 seconds "Still working on it...". No timer moves a step. However a run ends, no spinner is left. Send, Enter and the mic are off while
  a request runs; the header Cancel works, and a cancelled run never shows a draft.
- The "Behind the scenes" drawer has a shadow only while open.
