# Documentation

Start with the [project README](../README.md): what the app does, pictures, set-up and demos. These documents explain how it works.

| Document | Read it for |
|---|---|
| [Architecture](architecture.md) | The parts, who may write what, what a request goes through, what is missing for a public version |
| [Pipeline](pipeline.md) | **The main design.** The three AI agents, the code checks around them, and how a request can stop |
| [Security](security.md) | Risk rules, the one-time code, signing and every gateway check |
| [API and data](api-and-data.md) | Routes, live events, database tables and the made-up bank data |
| [Frontend](frontend.md) | The look, and every screen and state |
| [Evaluation](evaluation.md) | How it is tested, the live results and every known miss |
| [Decisions](decisions.md) | Why things are built this way |

## Words used in the code and the documents

| Word | Meaning |
|---|---|
| Shield agent | AI. Reads every message first and removes attempts to manipulate the assistant |
| Parser agent | AI. Turns the words into payment drafts and asks when something is unclear |
| Validation agent | AI. Reads the same words separately, without seeing the drafts. Its settings, prompt file and eval suite are named `blind`, because it can't see the parser's answer |
| Validator | Code. Checks that every field of a draft has proof |
| Draft | A proposed payment. It can't move money |
| Payload | The exact data shown on the confirmation screen and signed by the browser |
| Gateway | The mock bank. The only part that moves (play) money |
| One-time code, step-up | An extra code for riskier payments, after the fingerprint step |
| PayNow | Singapore's system for paying to a mobile number, ID number, business number or virtual address |
| KYC | "Know your customer", a bank's identity check |
| Live mode | The three AI agents answer |
| Replay mode | The same agents, but with recorded answers instead of new calls |
| Offline mode | Rules instead of AI. The default |
