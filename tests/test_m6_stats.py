"""M6: one llm_calls row per Claude call (parser and blind, failures too), run timings, and GET /api/stats
(latency, usage, cost today in Singapore time). Claude is never called: fake parser/blind report usage."""
import importlib
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import select

from backend.pipeline.offline.blind_check import BlindRun, BlindUnavailable, OfflineBlindChecker
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.shared import config, stats
from backend.shared.db import AuditEventRow, LlmCallRow, read_session, utcnow, write_session
from backend.shared.models import SessionState

PARSER_CALL = {"model": config.PARSER_MODEL, "purpose": "parser", "prompt_version": "parser_v1", "stop_reason": "tool_use",
               "input_tokens": 1000, "output_tokens": 200, "cache_read_tokens": 3000, "cache_creation_tokens": 0,
               "ms": 1500, "fell_back": False}
BLIND_CALL = {"model": config.BLIND_MODEL, "purpose": "blind", "prompt_version": "blind_v1", "stop_reason": "end_turn",
              "input_tokens": 400, "output_tokens": 100, "cache_read_tokens": None, "ms": 700}


class CallingParser(RuleParser):
    """RuleParser answers, but reports two Claude calls the way the live agents do."""
    name = "fake-claude"

    def parse(self, transcript, bank, turns=()):
        result = super().parse(transcript, bank, turns)
        self.last_calls = [dict(PARSER_CALL), {**PARSER_CALL, "stop_reason": "end_turn", "fell_back": True}]
        return result


class CallingBlind(OfflineBlindChecker):
    mode = "live"

    def check(self, transcript, answers=()):
        run = super().check(transcript, answers)
        return BlindRun(run.result, [dict(BLIND_CALL)])


class RefusingBlind(OfflineBlindChecker):
    mode = "live"

    def check(self, transcript, answers=()):
        raise BlindUnavailable("declined", [{**BLIND_CALL, "stop_reason": "refusal"}])


def _rows(orc):
    with read_session(orc.db_path) as db:
        return db.exec(select(LlmCallRow).order_by(LlmCallRow.id)).all()


@pytest.fixture
def orc(tmp_path):
    return Orchestrator(db_path=tmp_path / "s.db", parser=CallingParser(), blind=CallingBlind())


# ---------- llm_calls rows ----------

def test_one_row_per_claude_call(orc):
    s = orc.start("send mum 800")
    assert s.state == SessionState.AWAITING_CONFIRMATION
    rows = _rows(orc)
    assert [r.purpose for r in rows] == ["parser", "parser", "blind"]
    p, p2, b = rows
    assert (p.session_id, p.model, p.input_tokens, p.output_tokens, p.cache_read_tokens, p.ms, p.stop_reason) == \
        (s.session_id, config.PARSER_MODEL, 1000, 200, 3000, 1500, "tool_use")
    assert p.prompt_version == "parser_v1" and p2.fell_back and not p.fell_back
    assert b.model == config.BLIND_MODEL and b.cache_read_tokens == 0          # None from the API -> 0
    assert all(r.created_at is not None for r in rows)


def test_llm_call_audit_events_stay(orc):
    s = orc.start("send mum 800")
    with read_session(orc.db_path) as db:
        events = db.exec(select(AuditEventRow).where(AuditEventRow.session_id == s.session_id,
                                                     AuditEventRow.type == "llm_call")).all()
    assert len(events) == 3


def test_failed_blind_call_is_still_logged_and_freezes(tmp_path):
    o = Orchestrator(db_path=tmp_path / "f.db", parser=CallingParser(), blind=RefusingBlind())
    s = o.start("send mum 800")
    assert s.state == SessionState.FROZEN and "blind_check" in s.failed_checks
    assert [(r.purpose, r.stop_reason) for r in _rows(o)][-1] == ("blind", "refusal")


def test_offline_run_writes_no_rows(tmp_path):
    o = Orchestrator(db_path=tmp_path / "r.db", parser=RuleParser(), blind=OfflineBlindChecker())
    o.start("send mum 800")
    assert _rows(o) == []


def test_row_write_failure_is_audited(orc, monkeypatch):
    real = LlmCallRow.__init__

    def boom(self, *a, **k):
        raise RuntimeError("bad row")
    monkeypatch.setattr(LlmCallRow, "__init__", boom)
    s = orc.start("send mum 800")
    monkeypatch.setattr(LlmCallRow, "__init__", real)
    assert s.state == SessionState.AWAITING_CONFIRMATION
    with read_session(orc.db_path) as db:
        types = [e.type for e in db.exec(select(AuditEventRow).where(AuditEventRow.session_id == s.session_id)).all()]
    assert "llm_calls_write_failed" in types and _rows(orc) == []


# ---------- run timing ----------

def test_each_run_records_its_duration(tmp_path):
    o = Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser(), blind=OfflineBlindChecker())
    s = o.start("send fifty to john")
    assert s.state == SessionState.NEEDS_CLARIFICATION and len(s.run_ms) == 1
    s = o.answer_text(s.session_id, s.clarifications[0].clarification_id, "Tan")
    assert len(s.run_ms) == 2 and all(isinstance(ms, int) and ms >= 0 for ms in s.run_ms)


# ---------- stats ----------

def _cost(c):
    p = config.PRICES_PER_MTOK[c["model"]]
    return (c["input_tokens"] * p["input"] + c["output_tokens"] * p["output"]
            + (c["cache_read_tokens"] or 0) * p["cache_read"] + c.get("cache_creation_tokens", 0) * p["cache_write"]) / 1e6


def test_stats_today(orc):
    orc.start("send mum 800")
    orc.start("pay my SP bill 120")
    st = stats.today(orc.db_path)
    assert st["requests_today"] == 2 and st["latency_ms"]["count"] == 2
    assert st["latency_ms"]["slowest"] >= st["latency_ms"]["median"] >= 0
    assert st["llm"]["calls"] == 6
    assert st["llm"]["by_purpose"]["parser"]["calls"] == 4 and st["llm"]["by_purpose"]["blind"]["calls"] == 2
    assert st["llm"]["by_purpose"]["parser"]["ms"] == {"median": 1500, "slowest": 1500, "count": 4}
    assert st["cost_usd_today"] == pytest.approx(round(4 * _cost(PARSER_CALL) + 2 * _cost(BLIND_CALL), 4))
    assert st["llm"]["unpriced_calls"] == 0


def test_singapore_day_boundary():
    late_utc = datetime(2026, 12, 17, 17, 0, tzinfo=timezone.utc)          # 01:00 on the 18th in Singapore
    assert stats.sg_day_start(late_utc) == datetime(2026, 12, 17, 16, 0, tzinfo=timezone.utc)


def test_yesterdays_calls_and_unknown_models(orc):
    with write_session("orchestrator", orc.db_path) as db:
        db.add(LlmCallRow(session_id="S-old", model=config.PARSER_MODEL, purpose="parser", input_tokens=10**6,
                          created_at=stats.sg_day_start() - timedelta(minutes=1)))
        db.add(LlmCallRow(session_id="S-x", model="some-other-model", purpose="parser", input_tokens=10**6,
                          created_at=utcnow()))
    st = stats.today(orc.db_path)
    assert st["llm"]["calls"] == 1 and st["llm"]["unpriced_calls"] == 1 and st["cost_usd_today"] == 0


def test_older_db_gets_the_new_llm_calls_columns(tmp_path):
    import sqlite3

    from backend.shared.db import dispose, init_db
    p = tmp_path / "old.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE llm_calls (id INTEGER PRIMARY KEY, session_id VARCHAR NOT NULL, model VARCHAR NOT NULL, "
                "purpose VARCHAR NOT NULL, input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, "
                "cache_read_tokens INTEGER NOT NULL, ms INTEGER NOT NULL, stop_reason VARCHAR)")
    con.execute("INSERT INTO llm_calls VALUES (1, 'S-1', 'm', 'parser', 1, 2, 3, 4, 'end_turn')")
    con.commit()
    con.close()
    init_db(p)
    try:
        assert stats.today(p)["llm"]["calls"] == 0          # old row has no created_at: not "today"
        with read_session(p) as db:
            old = db.get(LlmCallRow, 1)
        assert (old.cache_creation_tokens, old.fell_back, old.created_at) == (0, False, None)
    finally:
        dispose(p)


# ---------- API ----------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DCTA_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("DCTA_PARSER", "rules")
    from backend import main as app_module
    importlib.reload(app_module)
    from fastapi.testclient import TestClient
    return TestClient(app_module.app)


def test_stats_route(client):
    empty = client.get("/api/stats").json()
    assert empty["requests_today"] == 0 and empty["latency_ms"] == {"median": None, "slowest": None, "count": 0}
    client.post("/api/sessions", json={"text": "send mum 800"})
    st = client.get("/api/stats").json()
    assert st["requests_today"] == 1 and st["latency_ms"]["count"] == 1
    assert st["parser"] == "rules" and st["blind_mode"] == "offline"
    assert st["llm"]["calls"] == 0 and st["cost_usd_today"] == 0
    assert set(st) >= {"date", "requests_today", "latency_ms", "llm", "cost_usd_today"}
