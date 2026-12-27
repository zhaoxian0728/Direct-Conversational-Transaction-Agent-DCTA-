# Decisions

The main choices and the reasons for them.

## Safety

| Decision | Why |
|---|---|
| The AI only drafts. Only the gateway can move money | A mistake or an attack on the AI can then never pay by itself |
| The browser signs, and the backend has no key | Someone who takes over the backend still can't approve a payment |
| The confirmation screen is drawn from the signed data | What the customer sees is what is paid. AI text could describe something else |
| A second agent reads the request without seeing the first answer | A reader who sees an answer tends to agree with it |
| If the two readings differ, ask once, then stop | Most differences are honest doubts that the customer can settle. Freezing at once blocked fair requests |
| An unclear name is always asked, never guessed | A wrong payee is hard to undo, and a question takes seconds |
| Code reads the amounts too, but doesn't overrule the agents | If code and AI disagree, the customer knows best |
| A sentence with a payment and an attack is removed whole | Cutting it apart risks keeping something the attacker wanted |
| Signs of a scam add a warning and a one-time code, but nothing is removed | They are the customer's own words, and the payment may be fine |
| An agent that fails twice stops the request | Going on without a check would make the check worthless |
| A new payee can get at most S$500 in the first 24 hours, also an account that is paid once | It limits the damage of a scam |
| A database rule and a test limit which part may write | A rule that is only written down gets broken by accident |

## Product

| Decision | Why |
|---|---|
| A neutral name and look, with a play-money notice | Nobody should take it for a real bank |
| Offline mode is the default | It is free, and the app has no spending limit yet |
| Live mode never switches to offline mode | A failed AI check must not turn into a weaker one without anyone noticing |
| A payee can be paid once without saving | People don't want to save everyone they pay |
| An 8-digit number that starts with 8 or 9 is always a mobile number | In Singapore it is one, and calling it a bank account confused people |
| A new request replaces the open one | One open payment at a time is easier to understand and safer |

## Technology

| Decision | Why |
|---|---|
| Claude Opus for the parser, Claude Haiku for the other two | The parser has the hardest job. The other two must be quick and cheap |
| No agent framework | The flow is short and fixed. Plain functions are easier to test |
| SQLite | No server to install, and enough for one computer |
| One page in three plain files (HTML, CSS, JavaScript) without a build step | Quick to change and to run, and each file has one job |
| Money in whole cents | Decimal fractions in computers are not exact |
| Recorded AI answers in the repository | Anyone can repeat the scores and the demo without a key |
| Deepgram for speech | Live captions, and it accepts payees' names as hints |

## Known limits that were accepted

- A bank account number of 13 or 14 digits can look like a card number. It is then masked and has to be typed again.
- An 8-digit bank account number that starts with 8 or 9 can't be paid.
- After a restart, a payment to an ID number can be sent but no longer edited, because only the masked number was saved.
- The app assumes Singapore time, dollars and phone numbers.
