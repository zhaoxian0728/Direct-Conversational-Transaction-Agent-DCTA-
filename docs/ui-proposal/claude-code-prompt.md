# Claude Code prompt: VoicePay UI redesign

Before you paste: copy the `ui-proposal` folder into the repo as `docs/ui-proposal/` (proposal.md, claude-code-prompt.md, and the mockups folder), so Claude Code can open the PNGs and `after.html`.

Run it in plan mode first (Shift+Tab twice), review the plan, then let it build phase by phase and commit after each phase.

---

```text
We're redesigning the VoicePay demo front end so it looks and behaves like a professional online-banking page.
Read docs/ui-proposal/proposal.md first, then look at the mock-ups:
- docs/ui-proposal/mockups/01-before-annotated.png (current problems, numbered)
- docs/ui-proposal/mockups/02-after-overview.png, 03-after-unknown-payee.png, 04-after-draft-ready.png (v2, the calm version; ignore mockups/v1/)
- docs/ui-proposal/mockups/05-grid-check.png shows the grid every edge must sit on
- docs/ui-proposal/mockups/after.html is the static source of those mock-ups (open with ?state=idle|unknown|draft).
  Reuse its CSS and inline SVG icons, but wire everything to the real data and existing JS; don't paste the hard-coded demo data.

Also re-read CLAUDE.md, .claude/rules/frontend.md, docs/06-frontend.md and docs/10-decisions.md. docs/10 wins on conflicts.

Layout rules (the owner's main complaint was cards that don't line up and a busy page):
- Main area = one CSS grid, repeat(12, 1fr), 24px gap. Account cards span 4 each; lower row is transactions span 8 + quick actions span 4. Don't use separate flex rows with their own widths.
- Account cards: identical 4-line structure (name, number, balance, footer line with one text action), fixed height, so balances share a baseline.
- Lower panels: equal height, 56px header, 56px rows, 28px group labels on both sides so rows line up across.
- Greeting row and assistant header share one height variable (72px).
- Spacing only from 4/8/12/16/24/32; one radius (14px cards, 12px inner items); borders, no shadows; blue only for actions and the default account's top line.
- Do NOT add: search box, bell, 6-tile action row, regular-payments panel, filter pills, chips under the chat, gradient cards. Calm beats feature-rich here.
- Check it: add a temporary ?grid=1 overlay like the mock-up's and compare screenshots at 1440x900 before finishing each phase.

Hard rules (do not break):
- The confirmation modal is still built only from JSON.parse(payload_canonical). The chat never gets a Pay button; "Review and confirm" is the only way into the modal.
- Quick actions, suggestion cards and "Regular payments" buttons only prefill the input or send text to the assistant. No form-based payment pages.
- No real bank names or logos. The play-money notice stays visible on every page.
- Keep plain HTML/CSS/JS in static/index.html (no framework, no build step). Inter font, primary #2A78D6, dark #1B5BAE, tint #EAF2FC.
- Leave a 32px logo slot (id="logoSlot") left of the wordmark; another thread is designing the logo.
- All existing tests and evals must still pass. Add tests for every backend change.

Work in these phases. Stop after each phase, show me a summary and a screenshot if you can run the app, and wait for me to commit.

P0 – Conversation fix (backend + chat):
1. Reproduce the loop: "send jayden 50", and also answering "jayden" to "Who should receive this payment?". Explain why the same question repeats and then ends in "Let's start again".
2. Unknown payee: when a heard name matches no saved payee (in the first request or in a clarification answer), the question names it ("'Jayden' isn't one of your saved payees. How would you like to pay S$50.00?") and offers: Pay by PayNow, Add <name> as a new payee (needs step-up, reuse the add-payee intent), Pick from saved payees (up to 2 closest names by fuzzy match on display names and aliases). Pick the option values so the resolver handles them deterministically; never call the LLM to decide which option was chosen.
3. Never ask the exact same question twice in a row: rephrase using what was heard. When MAX_CLARIFY_ROUNDS is reached, say what was still missing, not only "Let's start again".
4. Add a "Payment in progress" strip at the top of the assistant (Amount / To / From, missing field in amber), drawn from the session's current partial draft. Replace the repeated "Answer by clicking, typing or speaking / Cancel request" line with one Cancel button in the assistant header.
5. Add eval cases for the unknown-payee path (mark them DRAFT: owner to review) and unit tests for the no-repeat rule.

P1 – Shell: top bar with only logo slot + wordmark + DEMO tag (left) and "Behind the scenes" text link + avatar, name, last login from localStorage (right); thin amber play-money strip; side nav with icons (Overview, Pay and transfer, Payees, Cards, Transactions; Security group: Audit trail) and a footer (Secure session, Log out). Add the Payees and Transactions views by reusing existing data. Apply the layout rules and tokens.

P2 – Overview, as in 02-after-overview.png: three equal account cards (Everyday with Default pill and blue top line, Savings, Credit card from the card payee + last card payment), Recent transactions (span 8) with grey round icons / initials, "type · date" sub-line, −S$ amounts, grouped This week / Last week / Earlier, as many rows as fit; Quick actions (span 4) as rows: Transfer, PayNow, Pay a bill, Manage: Add a payee, each prefilling the assistant; one reassurance note at the bottom; Hide balances text button.

P3 – Assistant, as in 02/03/04: header with icon and lock line, Cancel / New request only when a request is open; idle = greeting + three Suggested rows from history; finished checklist collapses to one line with Details; draft rows + Matches line + total + full-width Review and confirm; one input with mic, placeholder changes with state.

P4 – Accessibility and states: visible focus rings, aria-live="polite" on the chat, 4.5:1 contrast check, skeleton loaders, empty and error states.

Update docs/06-frontend.md and docs/10-decisions.md (mark your own choices GUESS) as you go.
Start by giving me the plan for P0 only.
```
