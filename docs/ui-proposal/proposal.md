# VoicePay demo: making the UI feel like a professional bank (v2, calmer)

18 Dec 2026 · for zhaoxian · scope: `static/index.html` only (plus one small resolver change in P0)

Mock-ups (open the PNGs, or `mockups/after.html?state=idle|unknown|draft` in a browser):

| File | Shows |
|---|---|
| `mockups/01-before-annotated.png` | Your current screen with the 9 problems numbered |
| `mockups/02-after-overview.png` | New shell + Overview, assistant idle with suggestions |
| `mockups/03-after-unknown-payee.png` | The "jayden" loop fixed: unknown payee recovery |
| `mockups/04-after-draft-ready.png` | Two-payment draft, ready for Review and confirm |
| `mockups/05-grid-check.png` | The same Overview with the 12-column grid and shared row lines drawn on top |

v1 (busier) is kept in `mockups/v1/` for comparison.

## v2: calmer and aligned (your feedback, 18 Dec)

**Removed:** search box, bell, the 6-tile quick-action row, the "Regular payments" panel (it repeated the assistant's suggestions), filter pills, the "Limits and alerts" nav item, the 1-2-3 strip and chips in the assistant, the blue gradient hero card, coloured avatars.

**Layout rules (these fix the "up down up down"):**
1. One 12-column grid with 24 px gutters for the whole main area. Account cards span 4 columns each; the lower row is 8 + 4, so the transactions card's right edge lines up exactly with the 2nd account card, and Quick actions lines up with the 3rd.
2. Every account card has the same 4 lines in the same order (name, number, balance, one footer line), fixed height 148 px, so the balances sit on one baseline.
3. The two lower panels are the same height (grid stretch) and use the same 56 px header and 56 px rows, with the same 28 px group labels, so rows on the left and right line up across the page.
4. The greeting row and the assistant header are both 72 px tall, so the first line of the page lines up across all three columns.
5. One spacing scale (4, 8, 12, 16, 24, 32), one card radius (14 px), one border colour, no shadows. Blue is only used for actions and the default account's top line.


## What's wrong today (short)

1. **The assistant loops.** Typing "jayden" to "Who should receive this payment?" asks the same question again, then gives up with "Let's start again", then treats "jayden" as a new non-payment request. A real bank app never repeats a question word for word and never leaves you without a next step.
2. **It looks like a prototype, not a bank.** No logo, a loud dark-blue banner, no icons, static cards, a flat transactions table, a third of the screen empty, the action buttons below the fold.
3. **The chat panel is cluttered and empty at once.** "Answer by clicking, typing or speaking / Cancel request" repeats every turn, there's no send button, and the idle state is one bubble and three chips over a large blank area.

## Proposal, in priority order

### P0. Fix the conversation (about half a day; do this first)
- **Unknown payee recovery.** When a name doesn't match a saved payee (first ask or in an answer), say so by name: *"Jayden" isn't one of your saved payees.* Offer three options: **Pay by PayNow**, **Add Jayden as a new payee** (marked "extra check", step-up), **Pick from saved payees** (with up to 2 closest names by fuzzy match). See mock-up 03.
- **Never repeat a question verbatim.** If the next question would be identical to the last one, rephrase with what was heard and the options above. When the round cap (3) is hit, say what was missing ("I still don't know who to pay") instead of only "Let's start again".
- **"Payment in progress" strip** at the top of the assistant: Amount / To / From, with the missing field in amber. People can see what the agent already understood, so a question never feels random.
- **One Cancel** in the assistant header (replaces the repeated "Answer by… / Cancel request" line).

### P1. Professional shell (about 1 day)
- **Top bar, three things only:** 32 px **logo slot** + "VoicePay" wordmark + small amber **DEMO** tag on the left; "Behind the scenes" as a quiet text link and avatar with name and **last login time** on the right.
- **Play-money notice:** keep it always visible (non-negotiable), but as a thin amber strip with an info icon, not a heavy brand-blue bar. It now reads as a notice, not an error.
- **Side nav with icons:** Overview, Pay and transfer, Payees, Cards, Transactions, then a **Security** group with Audit trail. Footer: Secure session and Log out.
- **Design tokens:** keep #2A78D6 / #1B5BAE / #EAF2FC and Inter; slate neutrals, the layout rules above, tabular numbers, `S$` prefix on all amounts.

### P2. Overview: three cards, two panels (about 1 day)
- **Three equal account cards:** Everyday (Default pill, thin blue top line), Savings, Credit card. Each: name, number, balance, one footer line with a single text action (Transfer or Pay).
- **Recent transactions (8 columns):** grey round icon (bolt for bills, card for card payments, initials for people), name with "type · date" under it, `−S$` amount; grouped This week / Last week / Earlier; "View all". As many rows as fit.
- **Quick actions (4 columns):** a list in the same row style: Transfer, PayNow, Pay a bill, then "Manage: Add a payee". Each one **prefills the assistant** (docs/10: no form pages). One reassurance note at the bottom.
- **Hide balances** as a quiet text button next to the greeting.

### P3. Assistant polish (about half a day)
- Header: icon, "Payments assistant", "Nothing is sent until you confirm" with a small green lock; Cancel or New request on the right only when a request is open.
- Idle: one greeting and three **Suggested** rows from history (SP bill, Mum's usual, card). Nothing else.
- Running checks collapse to **one line** when done ("Understood and checked twice · Details").
- Draft rows use the same row style, with the green "Matches '...'" line, then a **total** and the full-width **Review and confirm** button (still the only way to the confirm modal).
- Composer: one input with the mic button; the placeholder changes with the state.
- **Start again with: <what was heard>** (owner, 18 Dec): after the round limit, the cancelled message offers a button such as "Start again with: Send SGD 50.00 to Jayden", built by fixed code from the last "Payment in progress" rows (no LLM). It only prefills the input; the customer edits and sends.

### P4. Later (nice to have)
Search, notifications and a Limits page if you still want them, accessibility pass (focus rings, `aria-live` on the chat, 4.5:1 contrast), skeleton loaders and empty/error states, Limits and alerts page content, a Transactions page with search, then the logo from the logo thread and a matching favicon.

## Rules the redesign must keep
- Confirmation modal is still drawn only from `payload_canonical`; no Pay button in the chat.
- Quick actions and suggestions only **prefill** or **send text** to the assistant; they never build a payment themselves.
- No bank names or logos; play-money notice always visible; English only.
- All 473 tests and the evals stay green.

## New data the UI needs (all from existing seed, no new tables)
- Last login: kept in `localStorage` on the page (demo).
- Credit card tile and "Regular payments": computed from `/api/customer` transactions and payees (`usual_amount`).
- Fuzzy "closest payees": computed in the resolver (P0) from saved payee names and aliases.
