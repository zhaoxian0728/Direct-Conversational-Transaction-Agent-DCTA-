"""Single place for settings: paths, model ids, limits and timeouts. Read env vars here only."""
from __future__ import annotations

import os
import secrets
from datetime import timedelta, timezone
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
SEED_DIR = ROOT / "seed"


def db_path() -> Path:
    """SQLite file. `DCTA_DB_PATH` overrides (tests point it at a tmp file)."""
    return Path(os.environ.get("DCTA_DB_PATH") or DATA_DIR / "dcta.db")


ID_KEY_MIN = 32         # characters


def id_key() -> bytes:
    """The secret behind the ids of unsaved bank accounts (newpayee.account_payee_id). `DCTA_ID_KEY`, else a random one kept in the
    gitignored data folder. Another key gives other ids, and the S$500 cap per account starts at 0. Never log, print or show it."""
    key = (os.environ.get("DCTA_ID_KEY") or "").strip() or _id_key_from_file(DATA_DIR / "id_key")
    if len(key) < ID_KEY_MIN:
        raise ValueError(f"The id key (DCTA_ID_KEY or data/id_key) must have at least {ID_KEY_MIN} characters")
    return key.encode("utf-8")


@lru_cache
def _id_key_from_file(path: Path) -> str:
    """Made once. A damaged file is an error (id_key), never a reason for a new key."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as f:
            f.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    return path.read_text(encoding="utf-8").strip()


DEFAULT_CUSTOMER = "CUST-0001"


def parser_choice() -> str:
    """DCTA_PARSER: rules (default) | auto | claude. An unknown value raises (fail closed)."""
    choice = (os.environ.get("DCTA_PARSER") or "rules").strip().lower()
    if choice not in ("rules", "auto", "claude"):
        raise ValueError(f"DCTA_PARSER must be rules, auto or claude, not {choice!r}")
    return choice


def has_anthropic_credentials() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
                or os.path.isdir(os.path.expanduser("~/.config/anthropic")))


def use_claude() -> bool:
    """rules -> False; claude -> True; auto -> only with credentials. Parser and blind check both follow this."""
    choice = parser_choice()
    return choice == "claude" or (choice == "auto" and has_anthropic_credentials())


def _env_str(name: str, default: str) -> str:
    return (os.environ.get(name) or "").strip() or default


def _env_int(name: str, default: int) -> int:
    """A whole number above zero. Anything else raises at start-up (fail closed)."""
    raw = _env_str(name, str(default))
    if not raw.isdecimal() or int(raw) < 1:
        raise ValueError(f"{name} must be a whole number above 0, not {raw!r}")
    return int(raw)


def claude_mode() -> str:
    """CLAUDE_MODE: live (default) | record | record-missing | replay (docs/11 section 2). An unknown value raises.
    Read at call time. pytest and evals set `replay`, which never calls the API."""
    mode = _env_str("CLAUDE_MODE", "live").lower()
    if mode not in ("live", "record", "record-missing", "replay"):
        raise ValueError(f"CLAUDE_MODE must be live, record, record-missing or replay, not {mode!r}")
    return mode


# Claude (used only when DCTA_PARSER selects it; tests mock the client)
PARSER_MODEL = "claude-opus-5-5"
BLIND_MODEL = "claude-haiku-5-5"
MAX_TOOL_ROUNDS = 6            # Claude calls per parse (one tool loop)
PARSER_TIMEOUT_S = 20          # per HTTP call; the SDK retries timeouts too
PARSER_MAX_RETRIES = 2
PARSER_DEADLINE_S = 60         # whole parse (all rounds and retries); past it, fail closed
PARSER_EFFORT = "medium"
PARSER_MAX_TOKENS = 16000
PARSER_PROMPT_VERSION = "parser_v3"   # v3 (F3): a named person + number keeps the name; v2 (M8): PayNow proxy types, add_payee
FALLBACK_BETA = "server-side-fallback-2026-07-01"
BLIND_TIMEOUT_S = 8           # whole blind check, from the moment it starts (runs beside the parser)
BLIND_EFFORT = "low"
BLIND_MAX_TOKENS = 2048
BLIND_PROMPT_VERSION = "blind_v4"     # v4 (F4): "Payee details - " answers, save + pay; v3 (F3): payments carry account_words, "Yes, save"; v2 (M8): add_payee items, PayNow proxies

# Pipeline v3 agents (docs/11 section 3). The parser and the blind check reuse the model, effort, token and timeout settings
# above. PARSER_PROMPT_VERSION and BLIND_PROMPT_VERSION belong to the old Claude classes until Phase E.
SHIELD_MODEL = _env_str("SHIELD_MODEL", "claude-haiku-5-5")
SHIELD_EFFORT = _env_str("SHIELD_EFFORT", "low")
SHIELD_MAX_TOKENS = _env_int("SHIELD_MAX_TOKENS", 1500)
SHIELD_TIMEOUT_S = _env_int("SHIELD_TIMEOUT_S", 5)                      # per try
SHIELD_MAX_QUESTIONS = _env_int("SHIELD_MAX_QUESTIONS", 3)              # per request
SHIELD_MAX_REMOVED_REPLIES = _env_int("SHIELD_MAX_REMOVED_REPLIES", 3)  # the third reply removed whole stops the request
SHIELD_PROMPT = _env_str("SHIELD_PROMPT", "shield_v1")
AGENT_PARSER_PROMPT = _env_str("AGENT_PARSER_PROMPT", "parser_v4")
AGENT_PARSER_MAX_CALLS = _env_int("AGENT_PARSER_MAX_CALLS", 10)         # model calls per request
AGENT_PARSER_MAX_ASK_ROUNDS = _env_int("AGENT_PARSER_MAX_ASK_ROUNDS", 3)
AGENT_PARSER_ACCOUNT_TRIES = _env_int("AGENT_PARSER_ACCOUNT_TRIES", 2)      # question rounds about an account they do not have
VALIDATION_ASK_ROUNDS = _env_int("VALIDATION_ASK_ROUNDS", 1)            # reserved for a parser / blind check difference
AGENT_PARSER_DEADLINE_S = _env_int("AGENT_PARSER_DEADLINE_S", 60)       # model time, without the customer's reply time
AGENT_BLIND_PROMPT = _env_str("AGENT_BLIND_PROMPT", "blind_v5")
BLIND_TRIES = _env_int("BLIND_TRIES", 2)
REPLY_MAX_CHARS = 500                                                   # each text sent to /reply (docs/10, 2026-12-24)
CASSETTE_DIR = ROOT / "evals" / "cassettes"

# US$ per million tokens, for /api/stats "cost today" (docs/05). Cache reads for Haiku and cache writes
# (1.25x input, 5-minute cache) are open (docs/10); docs/05 gives only Opus in/out/cache-read and Haiku in/out.
PRICES_PER_MTOK = {
    PARSER_MODEL: {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00},
    BLIND_MODEL: {"input": 0.10, "output": 0.50, "cache_read": 0.01, "cache_write": 0.125},
}

# Clarifications
MAX_CLARIFY_ROUNDS = 3
MAX_CARD_ROUNDS = 6            # F3: number card, bank and save steps for an unsaved payee (GUESS, open: docs/10)
IDLE_TIMEOUT_S = 300
BIO_MAX_TRIES = 3              # biometric tries per canonical payload (docs/10, 2026-12-20)
EDIT_NOTE_MAX = 35             # F2: longest note typed in the edit form
# GUESS (open, docs/10): each edit resets the biometric tries, so cap edits per session to stop unlimited tries.
MAX_EDITS_PER_SESSION = 5
HISTORY_N = 5                 # payments per payee that get_payee_history and the plausibility rule look at
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

PAYLOAD_TTL_S = 120
APPROVAL_TTL_S = 120           # step-up approval token, bound to one payload hash (docs/04: valid 2 minutes)

# Singapore has no daylight saving, so a fixed +08:00 offset is exact and needs no tzdata package on Windows.
SG_TZ = timezone(timedelta(hours=8))

# Risk thresholds, in integer cents. "> limit" steps up: 10,000.00 passes, 10,000.01 steps up.
LIMITS_CENTS = {
    "step_up_single": 1_000_000,
    "step_up_daily": 1_000_000,
    "new_payee_amount": 100_000,
    # Payees added through the assistant (add_payee): hard cap on what they can receive in their first
    # NEW_PAYEE_HOURS (owner decision). Above it the payment is BLOCKED, not stepped up.
    "new_payee_cap": 50_000,
}
MAX_PAYMENTS_PER_10_MIN = 5
NEW_PAYEE_HOURS = 24

# Speech (M5): Deepgram Nova-3 streaming. Tests replace the client with a fake; the key never leaves the backend.
DEEPGRAM_URL = "wss://api.deepgram.com/v1/listen"
DEEPGRAM_MODEL = "nova-3"
DEEPGRAM_ENDPOINTING_MS = 300
DEEPGRAM_CONNECT_TIMEOUT_S = 5
DEEPGRAM_FINALIZE_TIMEOUT_S = 5   # after CloseStream: wait this long for the last results, then fail closed
VOICE_MAX_S = 30                  # one recording; the server stops it here even if the page does not
VOICE_MAX_BYTES = 2_000_000       # ~30 s of opus is ~150 KB; anything far bigger is not a mic
MAX_KEYTERMS = 50                 # Deepgram allows 500 tokens in total; its guide suggests 20-50 terms
AUDIO_MIME = "audio/webm"


def deepgram_key() -> str:
    return (os.environ.get("DEEPGRAM_API_KEY") or "").strip()


def voice_enabled() -> bool:
    return bool(deepgram_key())


def audio_dir() -> Path:
    """Saved recordings, `<sha256>.webm`. `DCTA_AUDIO_DIR` overrides (tests point it at a tmp dir)."""
    return Path(os.environ.get("DCTA_AUDIO_DIR") or DATA_DIR / "audio")
