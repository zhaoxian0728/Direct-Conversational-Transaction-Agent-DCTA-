---
paths:
  - "static/**"
---
# Frontend rules
- One page, plain JavaScript, no framework, no build step, no CDN that is required to run.
- Brand: "VoicePay demo", primary teal `#0F766E`; neutrals white page, `#F5F5F5` panels,
  `#1A1A1A` text, `#6B6B6B` secondary. Inter or Open Sans; tabular figures for amounts.
  Persistent banner: "Demo, play money. Not a bank and not affiliated with any bank." No bank names, logos or red brand colour.
- Status colours: green = passed check, amber = step-up, dark red + icon + words = frozen/blocked.
- The chat panel never shows a Pay button. Money moves only from the confirmation modal.
- The confirmation modal is built from the canonical payload object only (never from LLM text),
  and the signature is over exactly those bytes.
- Signing key: WebCrypto ECDSA P-256, `extractable: false`, stored in IndexedDB. Signed payloads go
  straight to `/gateway/payments`, not via `/api`.
- Desktop only (1280 to 1440 px). See docs/06-frontend.md for every state.
