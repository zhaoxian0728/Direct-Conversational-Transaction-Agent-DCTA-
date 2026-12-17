"""Single place for settings: paths, model ids, limits and timeouts. Read env vars here only."""
from __future__ import annotations

import os
from datetime import timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
SEED_DIR = ROOT / "seed"


def db_path() -> Path:
    """SQLite file. `DCTA_DB_PATH` overrides (tests point it at a tmp file)."""
    return Path(os.environ.get("DCTA_DB_PATH") or DATA_DIR / "dcta.db")


DEFAULT_CUSTOMER = "CUST-0001"

# Claude (used only when DCTA_PARSER selects it; tests mock the client)
PARSER_MODEL = "claude-opus-5-5"
BLIND_MODEL = "claude-haiku-5-5"
MAX_TOOL_ROUNDS = 6            # Claude calls per parse (one tool loop)
PARSER_TIMEOUT_S = 20          # per HTTP call; the SDK retries timeouts too
PARSER_MAX_RETRIES = 2
PARSER_DEADLINE_S = 60         # whole parse (all rounds and retries); past it, fail closed
PARSER_EFFORT = "medium"
PARSER_MAX_TOKENS = 16000
PARSER_PROMPT_VERSION = "parser_v1"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
BLIND_TIMEOUT_S = 8

# Clarifications
MAX_CLARIFY_ROUNDS = 3
IDLE_TIMEOUT_S = 300
HISTORY_N = 5                  # payments per payee that get_payee_history and the plausibility rule look at
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

PAYLOAD_TTL_S = 120

# Singapore has no daylight saving, so a fixed +08:00 offset is exact and needs no tzdata package on Windows.
SG_TZ = timezone(timedelta(hours=8))

# Risk thresholds, in integer cents. "> limit" steps up: 10,000.00 passes, 10,000.01 steps up.
LIMITS_CENTS = {
    "step_up_single": 1_000_000,
    "step_up_daily": 1_000_000,
    "new_payee_amount": 100_000,
}
MAX_PAYMENTS_PER_10_MIN = 5
NEW_PAYEE_HOURS = 24
