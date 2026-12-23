# 02. Architecture

Live mode is described in `docs/11-pipeline-v3.md`, which wins where they differ. What this file says about the pipeline is offline mode.

## Three trust zones
| Zone | Contains | Can move money? |
|---|---|---|
| Agent backend (`/api`) | Speech relay, input shield, parser agent (Claude), resolver, Validation Agent (rules + blind Claude check), risk pre-check, orchestrator, audit | **No.** Drafts only |
| User device (browser) | Page, confirmation modal (fixed code), mock biometric, WebCrypto signing key | Signs only what it displayed |
| Bank side (`/gateway`) | Mock gateway: verifies signature/nonce/expiry/validation/risk, writes ledger | **Yes, the only component** |

A draft that fails validation never reaches the device. A request without the device's signature
never gets past the gateway. Clarifying questions loop back to the user before anything is signed.

## LLMs, agents, tools at a glance
- One LLM provider (Claude): **one parser tool loop (up to 6 calls) plus one blind check per request** (blind check re-runs after each clarification), one speech model, **4 read-only tools**, **no MCP servers**.
| Piece | Kind | Tech | Tools | Moves money |
|---|---|---|---|---|
| Parser agent | Short LLM tool loop | `claude-opus-5-5` | 4 read-only bank tools | No |
| Validation Agent | Rules + one blind LLM call | Python + `claude-haiku-5-5` | None | No |
| Speech to text | Speech model | Deepgram Nova-3 (fallback OpenAI gpt-4o-transcribe) | None | No |
| Shield, resolver, risk | Deterministic code | Python | Read-only data | No |
| Mock gateway | Deterministic code | Python, ECDSA verify | Writes ledger | **Yes** |

Why no MCP: tools are plain Python functions in one process via Messages API tool use; MCP adds a
process and a hop with no gain. Why not Managed Agents: the loop lasts seconds and must stay in our
process with our logging. Why two models: a different, independent reader is less likely to repeat
the parser's misreading.

## Session state machine (orchestrator; each transition writes one audit event)
1. `LISTENING`: browser streams audio; backend relays to Deepgram; captions back.
2. `TRANSCRIBED`: final transcript stored with SHA-256.
3. `SHIELDED`: injection screen; suspicious sentences dropped (drop-and-show).
4. `PARSED`: parser returns intents or a question.
5. `NEEDS_CLARIFICATION`: one question; answer returns to step 4 with the original transcript (max 3 questions).
6. `VALIDATED`: rules + blind check pass, else `FROZEN`.
7. `RISK_CHECKED`: KYC, scam list, limits; else `BLOCKED`; step-up need noted.
8. `AWAITING_SIGNATURE`: canonical payload sent to browser.
9. `STEP_UP`: only when a step-up rule fires.
10. `SUBMITTED`, then `COMPLETED` or `REJECTED` (with gateway code).
The LLM decides what a draft says, never which state comes next.

## Worked example (12 steps, parser loop + 1 blind check, ~4 tool calls, money moves only at step 11)
"Move a grand to my savings and then pay my SP bill, 182 dollars 40."
| # | Component | Output | Audit event |
|---|---|---|---|
| 1 | Browser | Audio over WebSocket | `AUDIO_RECEIVED` |
| 2 | Speech | Transcript (+ keyterms = payee names) | `TRANSCRIBED` |
| 3 | Shield | Clean text, 0 dropped | `SHIELDED` |
| 4 | Parser | `list_my_accounts`, `search_payees("SP")` | `TOOL_CALL` xN |
| 5 | Parser | 2 intents | `DRAFT_CREATED` |
| 6 | Resolver | 2 full drafts, no question | `RESOLVED` |
| 7 | Validation rules | all pass | `VALIDATED` (rules) |
| 8 | Blind check (runs **in parallel** with steps 4-5) | diff empty | `VALIDATED` (blind) |
| 9 | Risk | low, no step-up | `RISK_CHECKED` |
| 10 | Browser | modal, biometric, signature | `CONFIRM_SHOWN`, `SIGNED` |
| 11 | Gateway | verified, ledger debited | `GATEWAY_RESULT` |
| 12 | Browser | success with references | `COMPLETED` |

## Audit trail
Append-only, hash-chained (`prev_hash`, `hash`). Events: `AUDIO_RECEIVED`, `TRANSCRIBED`, `SHIELDED`/
`INPUT_FLAGGED`, `TOOL_CALL`, `DRAFT_CREATED`, `CLARIFICATION`, `RESOLVED`, `VALIDATED`, `RISK_CHECKED`,
`CONFIRM_SHOWN`, `SIGNED`, `STEP_UP`, `GATEWAY_RESULT`, `COMPLETED`/`REJECTED`/`FROZEN`/`BLOCKED`.
Audit view renders a session as a timeline with a Verify button (recomputes the chain).
