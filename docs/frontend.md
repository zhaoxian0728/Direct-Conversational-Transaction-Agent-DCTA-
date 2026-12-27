# Frontend

One page in three files, `frontend/index.html`, `frontend/styles.css` and `frontend/app.js`: plain HTML, CSS and JavaScript without a build step. It looks like an ordinary online bank, with the
assistant as a panel on the right. The chat never has a Pay button. Money moves only from the confirmation screen.

## Look

| Element | Choice |
|---|---|
| Main colour | Blue `#2A78D6` for the microphone, icons, the active menu bar and borders |
| Dark blue | `#1B5BAE` for text and everything with text on blue: buttons, links, chat bubbles. Hover `#164A8F` |
| Light blue | `#EAF2FC` for the active menu item and highlights |
| Neutral | White page, borders `#E5E7EB`, text `#111827`, second text `#6B7280`, assistant panel `#F7F8FA`, small labels `#5F6E82` |
| Status | Green for a passed check, amber for a warning or an extra check, dark red with an icon and words for a stop |
| Font | Inter from Google Fonts, with a system font if it can't be loaded |
| Money | `S$106.43` everywhere, and whole limits such as `S$10,000` |
| Shape | Borders instead of shadows; spacing in steps of 4, 8, 12, 16, 24 and 32 px |

An amber strip is always visible: "Demo, play money. Not a bank and not affiliated with any bank." No real bank's name, logo or colour is used. The logo files are
described in [frontend/README.md](../frontend/README.md).

## Screen sizes

| Width | Layout |
|---|---|
| 1440 px and more | Full menu, page, assistant |
| 900 to 1439 px | The menu shows only icons |
| Below 900 px | The assistant is a full panel, opened with "Pay with the assistant" |
| Below 600 px | The menu is behind a button, and buttons in windows are stacked |

It works from 360 px and at 200% zoom.

## Pages

| Page | Shows |
|---|---|
| Overview | A greeting, three account cards, recent transactions, quick actions, and a button to hide balances |
| Pay and transfer | Four shortcuts. Like the quick actions, they only fill in the assistant's text box |
| Payees | Saved payees with masked numbers |
| Cards | The credit card and its recent payments |
| Transactions | The latest 20 payments |
| Audit trail | Every step of one request, with **Verify chain** |

Each area has its own loading, empty and error state. An error offers "Try again".

## The assistant

| State | What the customer sees |
|---|---|
| Idle | A greeting and three suggestions, made by code from past payments. They only fill in the text box |
| Listening | A pulsing microphone and live captions. The first use asks for consent |
| Checking | The steps, with a spinner on the running one and a tick when it is really finished. After 8 seconds: "Still working on it...". Send and the microphone are off; Cancel works |
| Question | One message with every open question and its buttons. One question: a tap sends it. Several: they wait for Send. A tap can be changed until then |
| Safety question | The same, with a "Safety check" tag |
| Something removed | An amber card with the removed words and the reason |
| New person | A card for a PayNow number or bank account, then "Save for next time?" |
| Drafts ready | One row per payment, the total, and "Review and confirm" |
| Stopped | The reason, "Nothing was sent", and the customer's words back in the text box |

While a request is open, the header has one button to cancel it, and "Payment in progress" shows what was understood so far.

**New person card.** The customer picks the type: mobile, bank account, NRIC/FIN or UEN. A mobile number has a fixed `+65`. The type never changes while they
type. If a PayNow number belongs to a name that doesn't fit, a warning needs a tick. Saving the person opens a second card with their name and one way to pay them.

## From drafts to paid

1. **Check a new payee**, if there is one: name, masked number and registered name.
2. **Confirmation screen.** Drawn by code from the payload that will be signed, never from AI text. It shows payee, account, amount in digits and words, and the
   total. Account, amount and note can be edited. A warning needs an "I understand" tick.
3. **Simulated fingerprint.** Pass or fail; the third failure cancels the request.
4. **One-time code**, only for riskier payments. It is shown under Risk in "Behind the scenes".
5. **Result.** Paid, with a reference for each payment, or the reason why not.

## Behind the scenes

A side panel for whoever presents the demo: each agent's answer, the comparison, the validator's checks, the risk result and one-time code, the signed payload, the
attack buttons, the customer switch, test numbers and example sentences. "Simulate parser error" works in offline mode only.

## Accessibility

Text has a contrast of at least 4.5 to 1, which a test calculates. Everything works with the keyboard, with a visible focus ring. The chat is a live region, so a
screen reader reads new messages. Animations stop if the system asks for reduced motion.

## Rules for changes

- The confirmation screen and the signature use only the payload.
- The signing key is made with WebCrypto, can't be exported, and stays in the browser's IndexedDB. Signed payloads go straight to `/gateway/payments`.
- Text from an agent or from the bank is always escaped, and never appears on the confirmation screen.
