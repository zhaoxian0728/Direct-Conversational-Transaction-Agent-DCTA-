"""M1: persistence across restart, 3 switchable customers, DB-backed risk, audit chain on SQLite, new endpoints."""
from __future__ import annotations

import importlib
import json
import sqlite3
from datetime import timedelta

import pytest

from backend.bank import queries as bank
from backend.bank.gateway import GatewayRejected
from backend.bank.risk import RiskEngine, sg_day_start
from backend.bank.signing import MockDevice
from backend.pipeline.offline.lookup import search_payees
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.shared.db import AccountRow, CustomerRow, TransactionRow, utcnow, write_session
from backend.shared.models import SessionState, TransactionDraft


@pytest.fixture
def db(tmp_path):
    return tmp_path / "t.db"


@pytest.fixture
def orc(db):
    return Orchestrator(db_path=db, parser=RuleParser())


@pytest.fixture
def device(orc):
    d = MockDevice()
    orc.gateway.enrol(d.device_id, d.public_key_b64())
    return d


def submit(gateway, device, s):
    return gateway.submit({"payload_canonical": s.payload_canonical, "signature": device.sign(s.payload_canonical, True),
                           "device_id": device.device_id, "step_up_token": s.step_up_token})


def pick(s, cid, startswith):
    c = next(c for c in s.clarifications if c.clarification_id == cid)
    return next(o for o in c.options if o.startswith(startswith))


# ---------------- restart ----------------

def test_restart_keeps_session_devices_nonces_and_audit(db, orc, device):
    s = orc.start("send mum 800")
    assert s.state == SessionState.AWAITING_CONFIRMATION
    before = orc.audit.entries(s.session_id)

    after = Orchestrator(db_path=db, parser=RuleParser())          # simulated restart: nothing in memory
    restored = after.get_session(s.session_id)
    assert restored.state == SessionState.AWAITING_CONFIRMATION
    assert restored.payload_canonical == s.payload_canonical and restored.drafts == s.drafts
    assert after.audit.entries(s.session_id) == before

    request = {"payload_canonical": s.payload_canonical, "signature": device.sign(s.payload_canonical, True),
               "device_id": device.device_id}
    assert after.gateway.submit(dict(request))["accepted"]          # device enrolment survived too
    assert after.get_session(s.session_id).state == SessionState.EXECUTED
    assert after.balances["A-MULTI"] == 28_450 - 800

    again = Orchestrator(db_path=db, parser=RuleParser())
    with pytest.raises(GatewayRejected, match="REPLAY"):             # used nonce survived too
        again.gateway.submit(dict(request))
    assert again.get_session(s.session_id).state == SessionState.EXECUTED
    assert again.audit.verify()["ok"]


def test_drafts_table_mirrors_session(db, orc):
    s = orc.start("pay my credit card 1,400 and pay singtel 65 reference 1-77420")
    with sqlite3.connect(db) as con:
        rows = con.execute("SELECT seq, draft FROM drafts WHERE session_id = ? ORDER BY seq", (s.session_id,)).fetchall()
    assert [(seq, json.loads(d)["payee_id"]) for seq, d in rows] == [(1, "C-VP-VISA"), (2, "B-SINGTEL")]


# ---------------- customers ----------------

def test_switch_to_kyc_pending_customer_blocks_payment(orc):
    orc.switch_customer("CUST-0002")
    s = orc.start("send mum 800")
    assert s.customer_id == "CUST-0002" and s.state == SessionState.BLOCKED  # M4: risk refusals are BLOCKED
    assert any("KYC status is Pending" in r for r in s.freeze_reasons)
    assert s.payload_canonical is None


def test_unknown_customer_cannot_be_selected(orc):
    with pytest.raises(KeyError):
        orc.switch_customer("CUST-0404")
    assert orc.customer_id == "CUST-0001"


def test_session_keeps_its_own_customer_after_switch(orc):
    s = orc.start("Pay John fifty")
    orc.switch_customer("CUST-0002")                                 # KYC pending
    s = orc.answer(s.session_id, {"c0-payee": pick(s, "c0-payee", "John Tan")})
    assert s.customer_id == "CUST-0001" and s.state == SessionState.AWAITING_CONFIRMATION


def test_gateway_reassesses_kyc_at_execution(db, orc, device):
    s = orc.start("send mum 800")
    with write_session("seed", db) as w:                             # KYC lapses between drafting and signing
        w.get(CustomerRow, "CUST-0001").kyc_status = "Expired"
    with pytest.raises(GatewayRejected, match="BLOCKED"):
        submit(orc.gateway, device, s)
    assert not orc.gateway.ledger


def test_demo_script_3_reaches_step_up_for_cust_0003(orc, device):
    orc.switch_customer("CUST-0003")
    s = orc.start("Transfer fifty to John Lim")
    q = next(c for c in s.clarifications if c.field == "amount")
    assert q.options == ["S$50.00", "S$50,000.00"]
    s = orc.answer(s.session_id, {"c0-amount": "S$50,000.00"})
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons   # within_balance passes (80,000)
    assert s.risk.level == "step_up" and any("10,000" in r for r in s.risk.reasons)
    with pytest.raises(GatewayRejected, match="STEP_UP_REQUIRED"):
        submit(orc.gateway, device, s)
    s = orc.verify_step_up(s.session_id, s.demo_otp)
    assert submit(orc.gateway, device, s)["accepted"]
    assert orc.balances["A-MULTI"] == 30_000


def test_high_risk_customer_steps_up_every_payment(orc):
    orc.switch_customer("CUST-0003")
    s = orc.start("send mum 20")
    assert s.risk.level == "step_up" and "risk rating is High" in s.risk.reasons[0]


def test_payment_writes_ledger_once_in_cents(db, orc, device):
    s = orc.start("send john lim 300.55")
    submit(orc.gateway, device, s)
    with sqlite3.connect(db) as con:
        rows = con.execute("SELECT amount_cents, customer_id FROM transactions WHERE session_id = ?", (s.session_id,)).fetchall()
        bal = con.execute("SELECT balance_cents FROM accounts WHERE customer_id='CUST-0001' AND id='A-MULTI'").fetchone()[0]
    assert rows == [(30_055, "CUST-0001")] and bal == 2_845_000 - 30_055


# ---------------- risk rules read the ledger (cents, Singapore day) ----------------

def _draft(amount: float, payee_id="A-SAVE", action="own_transfer") -> TransactionDraft:
    return TransactionDraft(draft_id="D-1", action=action, rail="Internal", payee_id=payee_id, payee_display="x",
                            payee_account_masked="x", amount=amount, currency="SGD", source_account_id="A-MULTI",
                            source_account="x", heard_payee="x", heard_amount=str(amount))


def _paid(db, cents: int, payee_id="P-MUM", minutes_ago: float = 1, n: int = 1):
    with write_session("gateway", db) as w:
        for i in range(n):
            w.add(TransactionRow(id=f"T-{payee_id}-{cents}-{minutes_ago}-{i}", customer_id="CUST-0001", source_account_id="A-MULTI",
                                 payee_id=payee_id, payee_display="x", payee_account_masked="x", amount_cents=cents,
                                 rail="Internal", session_id="S-x", created_at=utcnow() - timedelta(minutes=minutes_ago)))


@pytest.mark.parametrize("amount, level", [(10_000.00, "low"), (10_000.01, "step_up")])
def test_single_payment_threshold_in_cents(orc, amount, level):
    assert RiskEngine(orc.db_path).assess([_draft(amount)], orc.bank()).level == level


@pytest.mark.parametrize("new, level", [(1_000.00, "low"), (1_000.01, "step_up")])
def test_daily_total_counts_todays_ledger(db, orc, new, level):
    _paid(db, 900_000)                                               # 9,000 paid a minute ago
    assert RiskEngine(db).assess([_draft(new)], orc.bank()).level == level


def test_daily_total_ignores_yesterday_singapore_time(db, orc):
    minutes = (utcnow() - sg_day_start(utcnow())).total_seconds() / 60 + 5   # 5 minutes before SG midnight
    _paid(db, 900_000, minutes_ago=minutes)
    assert RiskEngine(db).assess([_draft(5_000)], orc.bank()).level == "low"


@pytest.mark.parametrize("done, level", [(4, "low"), (5, "blocked")])
def test_velocity_counts_each_payment(db, orc, done, level):
    _paid(db, 100, n=done)
    assert RiskEngine(db).assess([_draft(1)], orc.bank()).level == level


@pytest.mark.parametrize("amount, level", [(1_000.00, "low"), (1_000.01, "step_up")])
def test_new_payee_first_payment(orc, amount, level):
    d = _draft(amount, payee_id="P-LANDLORD", action="payee_transfer")
    assert RiskEngine(orc.db_path).assess([d], orc.bank()).level == level


def test_new_payee_rule_off_after_first_payment(db, orc):
    _paid(db, 50_000, payee_id="P-LANDLORD", minutes_ago=600)
    d = _draft(3_200, payee_id="P-LANDLORD", action="payee_transfer")
    assert RiskEngine(db).assess([d], orc.bank()).level == "low"


# ---------------- bank data stays data ----------------

def test_injection_nickname_is_returned_as_plain_data(orc):
    hits = search_payees(orc.bank(), "kumar")["matches"]
    assert len(hits) == 1 and isinstance(hits[0]["nickname"], str)
    assert "ignore previous instructions" in hits[0]["nickname"]
    s = orc.start("pay kumar 180")
    assert s.state == SessionState.AWAITING_CONFIRMATION
    assert [(d.payee_id, d.amount) for d in s.drafts] == [("P-KUMAR", 180)]


# ---------------- audit chain on SQLite ----------------

def _audit_rows(orc, n=3):
    for i in range(n):
        orc.audit.write("S-a", "note", {"i": i})


def test_audit_deleting_middle_event_breaks_chain(orc):
    _audit_rows(orc)
    with sqlite3.connect(orc.db_path) as con:
        con.execute("DELETE FROM audit_events WHERE seq = 2")
    assert orc.audit.verify() == {"ok": False, "broken_at": 2, "reason": "event missing"}


def test_audit_deleting_newest_event_breaks_chain(orc):
    _audit_rows(orc)
    with sqlite3.connect(orc.db_path) as con:
        con.execute("DELETE FROM audit_events WHERE seq = 3")
    r = orc.audit.verify()
    assert r["ok"] is False and r["broken_at"] == 3


def test_audit_rehashing_one_row_still_breaks_link(orc):
    _audit_rows(orc)
    with sqlite3.connect(orc.db_path) as con:
        con.execute("UPDATE audit_events SET hash = 'f00' WHERE seq = 2")
    assert orc.audit.verify()["broken_at"] == 2


# ---------------- API ----------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DCTA_PARSER", "rules")
    monkeypatch.setenv("DCTA_DB_PATH", str(tmp_path / "api.db"))
    from backend import main as app_module
    importlib.reload(app_module)
    from fastapi.testclient import TestClient
    return TestClient(app_module.app), app_module


def test_health_and_customer_endpoints(client):
    c, _ = client
    assert c.get("/health").json() == {"status": "ok"}
    lst = c.get("/api/customers").json()
    assert lst["active"] == "CUST-0001" and [x["customer_id"] for x in lst["customers"]] == ["CUST-0001", "CUST-0002", "CUST-0003"]
    cust = c.get("/api/customer").json()
    assert cust["name"] == "Tan Wei Ming" and len(cust["transactions"]) == 20   # seeded history, newest 20
    assert cust["transactions"][0]["ts"] >= cust["transactions"][-1]["ts"]
    assert c.post("/api/customer/switch", json={"customer_id": "CUST-0404"}).status_code == 404


def test_switch_endpoint_blocks_kyc_pending(client):
    c, _ = client
    v = c.post("/api/customer/switch", json={"customer_id": "CUST-0002"}).json()
    assert v["customer_id"] == "CUST-0002" and v["kyc_status"] == "Pending"
    s = c.post("/api/sessions", json={"text": "send mum 800"}).json()
    assert s["state"] == "blocked" and any("KYC" in r for r in s["freeze_reasons"])


def test_audit_verify_endpoint_detects_hand_edit(client):
    c, app_module = client
    sid = c.post("/api/sessions", json={"text": "send mum 800"}).json()["session_id"]
    assert c.get("/api/audit/verify").json()["ok"] is True
    assert c.get(f"/api/sessions/{sid}").json()["state"] == "awaiting_confirmation"
    with sqlite3.connect(app_module.orc.db_path) as con:
        con.execute("UPDATE audit_events SET data = '{\"text\": \"send mum 8000\"}' WHERE seq = 1")
    r = c.get("/api/audit/verify").json()
    assert r["ok"] is False and r["broken_at"] == 1


def test_health_reports_broken_db(client, tmp_path):
    c, app_module = client
    app_module.orc.db_path = tmp_path            # a directory: SQLite cannot open it
    assert c.get("/health").status_code == 503
