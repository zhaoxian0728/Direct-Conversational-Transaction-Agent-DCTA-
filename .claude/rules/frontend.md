---
paths:
  - "static/**"
---
# Frontend rules
- One page, plain JavaScript, no framework, no build step, no CDN that is required to run.
- Brand: "VoicePay demo". Primary `#2A78D6` (mic, icons, active nav bar, borders, focus borders, Default card line),
  dark `#1B5BAE` (UI P4, owner: everything that is text on or in blue, for 4.5:1 contrast: buttons, links, text
  buttons, user chat bubbles, selected options; logo wordmark), hover `#164A8F`, tint `#EAF2FC` (active nav
  background, highlights). Small grey labels `#5F6E82`; `#94A3B8` only for chevrons.
  Neutrals: white page, borders `#E5E7EB`, text `#111827`, secondary text `#6B7280`, assistant panel `#F7F8FA`.
  Font Inter (Google Fonts, system sans-serif fallback, so it is not required to run); bold button labels;
  tabular figures for amounts. Money (UI P4, owner): one format "S$106.43" (`sgd()` in the page, `dcta.money.display()`
  in the backend); other currencies "USD 1,234.56"; limits whole ("S$10,000"). Payload amounts stay "106.43".
- Accessibility (UI P4): text at least 4.5:1 (a test computes it); visible `:focus-visible` ring; the chat is an
  `aria-live="polite"` log; loading areas show skeletons with `aria-busy`, then an empty or error state (Try again).
- Visual reference: `docs/mockups/*.png` (14 states) and `docs/mockups/payee-biometric/` (payee and biometric
  flows a1-a8, b1-b8, owner-approved 20 Dec; the rule and decision still win on colour and wording, e.g. button text
  `#1B5BAE`); the redesign in `docs/ui-proposal/` (mockups 02-05) wins for
  the shell and layout. Where a mock-up's text differs from a decision
  (banner wording, freeze message wording), the decision wins.
- Persistent play-money notice: a thin amber strip (UI P1, owner) reading "Demo, play money. Not a bank and not affiliated
  with any bank." No bank names, logos or red brand colour.
- Logo: `static/logo.svg` (mark + outlined "VoicePay demo" wordmark) in `#logoSlot`, 32 px tall; `logo-on-dark.svg`
  only on a dark surface (none yet). Favicon tags as in `static/README.md`.
- Status colours: green = passed check, amber = step-up, dark red + icon + words = frozen/blocked.
- The chat panel never shows a Pay button. Money moves only from the confirmation modal.
- The confirmation modal is built from the canonical payload object only (never from LLM text),
  and the signature is over exactly those bytes.
- Signing key: WebCrypto ECDSA P-256, `extractable: false`, stored in IndexedDB. Signed payloads go
  straight to `/gateway/payments`, not via `/api`.
- Works from 360 px to 1440 px and at 200% zoom (docs/06, "Width, scrolling and progress"). See docs/06-frontend.md for every state.
