"""Presenter stats for `GET /api/stats` (docs/05): request latency and Claude usage and cost for today.

Read-only: it only uses `read_session()`. "Today" is the Singapore calendar day (decision log, M1).
Request latency = the duration of each pipeline run (a new request or a re-run after an answer), from the
session snapshots' `run_ms`. Claude numbers come from the `llm_calls` table.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median

from sqlmodel import col, select

from backend.shared import config
from backend.shared.db import LlmCallRow, SessionRow, read_session, utcnow

PURPOSES = ("shield", "parser", "blind")


def sg_day_start(now: datetime | None = None) -> datetime:
    """Midnight today in Singapore, as a UTC datetime."""
    local = (now or utcnow()).astimezone(config.SG_TZ)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def call_cost_usd(row: LlmCallRow) -> float:
    """Unknown model -> 0 (shown as unpriced calls)."""
    p = config.PRICES_PER_MTOK.get(row.model)
    if p is None:
        return 0.0
    return (row.input_tokens * p["input"] + row.output_tokens * p["output"]
            + row.cache_read_tokens * p["cache_read"] + row.cache_creation_tokens * p["cache_write"]) / 1_000_000


def _ms_summary(values: list[int]) -> dict:
    return {"median": round(median(values)) if values else None, "slowest": max(values) if values else None,
            "count": len(values)}


def _usage(rows: list[LlmCallRow]) -> dict:
    return {"calls": len(rows),
            "input_tokens": sum(r.input_tokens for r in rows), "output_tokens": sum(r.output_tokens for r in rows),
            "cache_read_tokens": sum(r.cache_read_tokens for r in rows),
            "cache_creation_tokens": sum(r.cache_creation_tokens for r in rows),
            "ms": _ms_summary([r.ms for r in rows]),
            "cost_usd": round(sum(call_cost_usd(r) for r in rows), 4)}


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def today(db_path: Path | None = None, now: datetime | None = None) -> dict:
    start = sg_day_start(now)
    end = start + timedelta(days=1)
    # SQLite stores datetimes as text without a zone, so filter by day in Python (a demo DB is small).
    with read_session(db_path) as db:
        sessions = [s for s in db.exec(select(SessionRow)).all() if start <= _aware(s.created_at) < end]
        calls = [c for c in db.exec(select(LlmCallRow).where(col(LlmCallRow.created_at).is_not(None))).all()
                 if start <= _aware(c.created_at) < end]
    runs = [ms for s in sessions for ms in (s.snapshot or {}).get("run_ms", []) if isinstance(ms, int)]
    by_purpose = {p: _usage([c for c in calls if c.purpose == p]) for p in PURPOSES}
    total = _usage(calls)
    return {
        "date": start.astimezone(config.SG_TZ).date().isoformat(),
        "requests_today": len(sessions),
        "latency_ms": _ms_summary(runs),
        "llm": {**total, "by_purpose": by_purpose,
                "unpriced_calls": sum(1 for c in calls if c.model not in config.PRICES_PER_MTOK)},
        "cost_usd_today": total["cost_usd"],
    }
