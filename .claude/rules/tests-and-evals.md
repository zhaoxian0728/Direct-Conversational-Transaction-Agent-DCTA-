---
paths:
  - "tests/**"
  - "evals/**"
---
# Tests and evals rules
- `tests/` must run fully offline with no API keys: mock the Anthropic client and Deepgram.
- Every gateway reject code, risk rule threshold (at the limit and one cent below), validator rule
  and the audit chain needs a test. See docs/08-evals-and-tests.md.
- `evals/` holds datasets (`evals/data/*.yaml`) and `evals/run.py`. Live-Claude suites are opt-in
  (flag or env var) and print cost. Keep 20% of cases in a held-out file; never tune prompts on it.
- An LLM never grades its own test: expected answers come from the dataset, compared field by field.
