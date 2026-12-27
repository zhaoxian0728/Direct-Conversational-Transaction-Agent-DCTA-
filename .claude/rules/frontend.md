---
paths:
  - "frontend/**"
---
# Frontend rules
- One page in three files (`index.html`, `styles.css`, `app.js`), plain JavaScript, no framework, no build step, no CDN that is required to run.
- Colours, font, money format, screen sizes and every state: `docs/frontend.md`. The running app and `docs/images/` are the visual reference.
- Text has at least 4.5:1 contrast (a test computes it), so text on or in blue uses the dark blue. Visible `:focus-visible` ring. The chat is an
  `aria-live="polite"` log. Loading areas show skeletons with `aria-busy`, then an empty or error state.
- Money: `sgd()` in the page, `backend.shared.money.display()` in the backend. Payload amounts stay "106.43".
- The play-money strip is always visible. No bank names, logos or red brand colour.
- Logo and favicon files: `frontend/README.md`.
- The chat panel never shows a Pay button. Money moves only from the confirmation screen.
- The confirmation screen is built from the canonical payload object only (never from LLM text), and the signature is over exactly those bytes.
- Signing key: WebCrypto ECDSA P-256, `extractable: false`, stored in IndexedDB. Signed payloads go straight to `/gateway/payments`, not via `/api`.
- Works from 360 px up and at 200% zoom.
