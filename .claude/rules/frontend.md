---
paths:
  - "static/**"
---
# Frontend rules
- One page, plain JavaScript, no framework, no build step, no CDN that is required to run.
- Brand: "VoicePay demo". Primary `#2A78D6` (wordmark, buttons, links, mic, user chat bubbles, active nav bar),
  dark `#1B5BAE` (demo banner, button hover), tint `#EAF2FC` (active nav background, highlights).
  Neutrals: white page, borders `#E5E7EB`, text `#111827`, secondary text `#6B7280`, assistant panel `#F7F8FA`.
  Font Inter (Google Fonts, system sans-serif fallback, so it is not required to run); bold button labels;
  tabular figures for amounts.
- Visual reference: `docs/mockups/*.png` (14 states). Where a mock-up's text differs from a decision
  (banner wording, freeze message wording), the decision wins.
- Persistent banner: "Demo, play money. Not a bank and not affiliated with any bank." No bank names, logos or red brand colour.
- Status colours: green = passed check, amber = step-up, dark red + icon + words = frozen/blocked.
- The chat panel never shows a Pay button. Money moves only from the confirmation modal.
- The confirmation modal is built from the canonical payload object only (never from LLM text),
  and the signature is over exactly those bytes.
- Signing key: WebCrypto ECDSA P-256, `extractable: false`, stored in IndexedDB. Signed payloads go
  straight to `/gateway/payments`, not via `/api`.
- Desktop only (1280 to 1440 px). See docs/06-frontend.md for every state.
