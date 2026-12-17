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
MAX_TOOL_ROUNDS = 6
PARSER_TIMEOUT_S = 20
BLIND_TIMEOUT_S = 8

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
