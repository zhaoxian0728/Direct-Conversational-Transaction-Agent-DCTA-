"""M3: every gateway reject code has a failing case; checks 3-10 and the ledger writes share one
BEGIN IMMEDIATE transaction; amounts travel as strings; step-up approval tokens live in the gateway's table."""
import json
from datetime import timedelta

import pytest
from sqlmodel import col, select

from backend.bank import gateway as gateway_module
from backend.bank.gateway import GatewayRejected
from backend.bank.signing import MockDevice, canonical
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.shared.db import AccountRow, ApprovalRow, NonceRow, PaynowRow, TransactionRow, read_session, utcnow, write_session
from backend.shared.models import SessionState


@pytest.fixture
def orc(tmp_path):
    return Orchestrator(db_path=tmp_path / "g.db", parser=RuleParser())


@pytest.fixture
def device(orc):
    d = MockDevice()
    orc.gateway.enrol(d.device_id, d.public_key_b64())
    return d


def signed(device, s, token=None, payload=None):
    pc = payload or s.payload_canonical
    return {"payload_canonical": pc, "signature": device.sign(pc, True), "device_id": device.device_id,
            "step_up_token": token if token is not None else s.step_up_token}


def rejects(orc, request, code):
    with pytest.raises(GatewayRejected) as e:
        orc.gateway.submit(request)
    assert e.value.code == code, e.value
    return e.value


def ledger_state(orc, customer="CUST-0001"):
    with read_session(orc.db_path) as s:
        txns = len(s.exec(select(TransactionRow).where(col(TransactionRow.session_id).is_not(None))).all())
        nonces = len(s.exec(select(NonceRow)).all())
        bal = {a.id: a.balance_cents for a in s.exec(select(AccountRow).where(AccountRow.customer_id == customer)).all()}
    return txns, nonces, bal


def set_balance(orc, acc, cents, customer="CUST-0001"):
    with write_session("seed", orc.db_path) as w:
        w.get(AccountRow, (customer, acc)).balance_cents = cents


# ---------- happy path ----------

def test_payload_amounts_are_two_decimal_strings(orc):
    s = orc.start("pay my SP bill 182.40")
    assert [d["amount"] for d in json.loads(s.payload_canonical)["drafts"]] == ["182.40"]


def test_valid_payment_writes_the_ledger_exactly_once(orc, device):
    s = orc.start("send mum 800")
    before = ledger_state(orc)
    assert orc.gateway.submit(signed(device, s))["accepted"]
    txns, nonces, bal = ledger_state(orc)
    assert (txns, nonces) == (before[0] + 1, before[1] + 1)
    assert bal["A-MULTI"] == before[2]["A-MULTI"] - 80_000 and bal["A-SAVE"] == before[2]["A-SAVE"]
    rejects(orc, signed(device, s), "REPLAY")
    assert ledger_state(orc) == (txns, nonces, bal)


def test_checks_read_inside_the_gateway_transaction(orc, device, monkeypatch):
    seen = {}
    real_assess, real_load = orc.gateway.risk.assess, gateway_module.bank_queries.load

    def assess(drafts, bank, db=None):
        seen["risk"] = db is not None and db.in_transaction()
        return real_assess(drafts, bank, db=db)

    def load(customer_id, path=None, db=None):
        seen["bank"] = db is not None and db.in_transaction()
        return real_load(customer_id, path, db=db)

    monkeypatch.setattr(orc.gateway.risk, "assess", assess)
    monkeypatch.setattr(gateway_module.bank_queries, "load", load)
    s = orc.start("send mum 800")
    orc.gateway.submit(signed(device, s))
    assert seen == {"risk": True, "bank": True}


# ---------- 1 MALFORMED ----------

def _with(s, **change):
    p = json.loads(s.payload_canonical)
    p["drafts"][0].update(change)
    return canonical(p)


@pytest.mark.parametrize("make", [
    lambda s: None,
    lambda s: "{not json",
    lambda s: json.dumps(json.loads(s.payload_canonical), indent=2),          # not canonical
    lambda s: _with(s, amount=800.0),                                         # float, not a string
    lambda s: _with(s, amount="800"),
    lambda s: _with(s, amount="800.5"),
    lambda s: _with(s, amount="0.00"),
    lambda s: _with(s, amount="-800.00"),
    lambda s: canonical({**json.loads(s.payload_canonical), "drafts": "all of them"}),
], ids=["missing", "not-json", "not-canonical", "float", "no-decimals", "one-decimal", "zero", "negative", "drafts-not-list"])
def test_malformed(orc, device, make):
    s = orc.start("send mum 800")
    pc = make(s)
    request = {"payload_canonical": pc, "signature": device.sign(pc, True) if pc else "x", "device_id": device.device_id}
    rejects(orc, request, "MALFORMED")
    assert ledger_state(orc)[0] == 0


# ---------- 2-7 ----------

def test_unsigned(orc, device):
    s = orc.start("send mum 800")
    rejects(orc, {**signed(device, s), "signature": None}, "UNSIGNED")


def test_unknown_device(orc, device):
    s = orc.start("send mum 800")
    rogue = MockDevice("ROGUE")
    rejects(orc, signed(rogue, s), "UNKNOWN_DEVICE")


def test_bad_signature_tampered_amount(orc, device):
    s = orc.start("send mum 800")
    request = signed(device, s)
    rejects(orc, {**request, "payload_canonical": _with(s, amount="8000.00")}, "BAD_SIGNATURE")


def test_expired(orc, device, monkeypatch):
    s = orc.start("send mum 800")
    request = signed(device, s)
    later = json.loads(s.payload_canonical)["expires_at"] + 1
    monkeypatch.setattr(gateway_module.time, "time", lambda: later)
    rejects(orc, request, "EXPIRED")
    assert ledger_state(orc)[:2] == (0, 0)


def test_replay(orc, device):
    s = orc.start("send mum 800")
    orc.gateway.submit(signed(device, s))
    rejects(orc, signed(device, s), "REPLAY")


def test_not_validated_for_a_payload_no_session_validated(orc, device):
    """A validly signed payload that no session validated (here: a copy under a forged session id) is refused."""
    good = orc.start("send mum 800")
    p = json.loads(good.payload_canonical)
    p["session_id"], p["nonce"] = "S-forged", "forged-nonce"
    forged = canonical(p)
    rejects(orc, signed(device, good, payload=forged), "NOT_VALIDATED")


# ---------- 8 BLOCKED ----------

def test_blocked_when_paynow_number_is_flagged_after_drafting(orc, device):
    s = orc.start("PayNow 50 to 9123 4567")
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    with write_session("seed", orc.db_path) as w:
        w.get(PaynowRow, "91234567").scam_flag = True
    err = rejects(orc, signed(device, s), "BLOCKED")
    assert "scam" in err.message


def test_blocked_by_velocity_at_execution(orc, device):
    s = orc.start("send mum 800")
    with write_session("seed", orc.db_path) as w:
        for i in range(5):
            w.add(TransactionRow(id=f"TXN-V{i}", customer_id="CUST-0001", source_account_id="A-MULTI", payee_id="P-MUM",
                                 payee_display="Mum", payee_account_masked="****", amount_cents=100, rail="Internal",
                                 session_id=f"S-v{i}", created_at=utcnow()))
    err = rejects(orc, signed(device, s), "BLOCKED")
    assert "10 minutes" in err.message


# ---------- 9 STEP_UP_REQUIRED and approval tokens ----------

@pytest.fixture
def stepped(orc):
    s = orc.start("Transfer 10,500 from my current account to my savings")
    assert s.risk.level == "step_up"
    return s


def test_step_up_without_token(orc, device, stepped):
    rejects(orc, signed(device, stepped, token=""), "STEP_UP_REQUIRED")


def test_step_up_with_unknown_token(orc, device, stepped):
    rejects(orc, signed(device, stepped, token="made-up"), "STEP_UP_REQUIRED")


def test_token_is_bound_to_its_payload(orc, device, stepped):
    token = orc.verify_step_up(stepped.session_id, stepped.demo_otp).step_up_token
    other = orc.start("Transfer 10,600 from my current account to my savings")       # supersedes, but still a payload
    err = rejects(orc, signed(device, other, token=token), "STEP_UP_REQUIRED")
    assert "different payload" in err.message


def test_token_for_another_payload_in_a_valid_session(orc, device):
    orc.switch_customer("CUST-0003")                               # High risk: every payment steps up
    a = orc.start("send mum 800")
    token_a = orc.verify_step_up(a.session_id, a.demo_otp).step_up_token
    orc.switch_customer("CUST-0001")
    b = orc.start("Transfer 10,500 from my current account to my savings")
    err = rejects(orc, signed(device, b, token=token_a), "STEP_UP_REQUIRED")
    assert "different payload" in err.message


def test_expired_token(orc, device, stepped):
    s = orc.verify_step_up(stepped.session_id, stepped.demo_otp)
    with write_session("seed", orc.db_path) as w:
        row = w.exec(select(ApprovalRow)).one()
        row.expires_at = utcnow() - timedelta(seconds=1)
    err = rejects(orc, signed(device, s), "STEP_UP_REQUIRED")
    assert "expired" in err.message


def test_used_token(orc, device, stepped):
    s = orc.verify_step_up(stepped.session_id, stepped.demo_otp)
    with write_session("seed", orc.db_path) as w:
        w.exec(select(ApprovalRow)).one().used_at = utcnow()
    rejects(orc, signed(device, s), "STEP_UP_REQUIRED")


def test_token_is_stored_hashed_used_once_and_survives_restart(orc, device, stepped):
    s = orc.verify_step_up(stepped.session_id, stepped.demo_otp)
    with read_session(orc.db_path) as r:
        row = r.exec(select(ApprovalRow)).one()
    assert row.token_hash != s.step_up_token and row.used_at is None
    assert (row.expires_at.replace(tzinfo=None) - utcnow().replace(tzinfo=None)).total_seconds() <= 120

    again = Orchestrator(db_path=orc.db_path, parser=RuleParser())  # restart: the token is in the DB
    assert again.gateway.submit(signed(device, s))["accepted"]
    with read_session(orc.db_path) as r:
        assert r.exec(select(ApprovalRow)).one().used_at is not None


def test_pending_code_fails_closed_after_restart(orc, stepped):
    again = Orchestrator(db_path=orc.db_path, parser=RuleParser())
    assert again.verify_step_up(stepped.session_id, stepped.demo_otp).step_up_token is None


# ---------- 10 INSUFFICIENT_FUNDS ----------

def test_insufficient_funds_when_balance_drops_after_validation(orc, device):
    s = orc.start("send mum 800")
    set_balance(orc, "A-MULTI", 50_000)                            # 500.00 left by the time the customer signs
    before = ledger_state(orc)
    err = rejects(orc, signed(device, s), "INSUFFICIENT_FUNDS")
    assert "A-MULTI" in err.message
    assert ledger_state(orc) == before                             # no ledger row, no nonce, balances unchanged
    assert orc.get_session(s.session_id).state == SessionState.AWAITING_CONFIRMATION


def test_insufficient_funds_counts_all_drafts_from_one_account(orc, device):
    s = orc.start("pay my credit card 1,400 and pay singtel 65 reference 1-77420")
    assert len(s.drafts) == 2
    set_balance(orc, "A-MULTI", 145_000)                           # each fits alone; together 1,465 does not
    rejects(orc, signed(device, s), "INSUFFICIENT_FUNDS")
    set_balance(orc, "A-MULTI", 146_500)                           # exactly enough
    assert orc.gateway.submit(signed(device, s))["accepted"]
    assert ledger_state(orc)[2]["A-MULTI"] == 0


def test_rejection_rolls_back_the_approval_too(orc, device):
    orc.switch_customer("CUST-0003")
    s = orc.start("send mum 800")
    s = orc.verify_step_up(s.session_id, s.demo_otp)
    set_balance(orc, "A-MULTI", 100, customer="CUST-0003")
    rejects(orc, signed(device, s), "INSUFFICIENT_FUNDS")
    with read_session(orc.db_path) as r:
        assert r.exec(select(ApprovalRow)).one().used_at is None   # the token was not spent
    set_balance(orc, "A-MULTI", 8_000_000, customer="CUST-0003")
    assert orc.gateway.submit(signed(device, s))["accepted"]


# ---------- API ----------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DCTA_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("DCTA_PARSER", "rules")
    import importlib

    from backend import main as app_module
    importlib.reload(app_module)
    from fastapi.testclient import TestClient
    return TestClient(app_module.app), app_module


def test_demo_script_4_through_the_api(client):
    c, _ = client
    assert c.get("/api/info").json()["simulate_parser_error"] is False
    assert c.post("/api/demo/parser-error", json={"enabled": True}).json() == {"enabled": True}
    info = c.get("/api/info").json()
    assert info["simulate_parser_error"] is True and info["blind_mode"] == "offline"
    s = c.post("/api/sessions", json={"text": "Pay John Tan fifty"}).json()
    assert s["state"] == "frozen" and s["payload_canonical"] is None
    assert "Amount in draft (500) doesn't match what you said (fifty)." in s["freeze_reasons"]
    assert s["blind"]["mode"] == "offline" and not s["blind"]["passed"]

    c.post("/api/demo/parser-error", json={"enabled": False})
    s = c.post("/api/sessions", json={"text": "Pay John Tan fifty"}).json()
    assert s["state"] == "awaiting_confirmation" and s["drafts"][0]["amount"] == 50


def test_insufficient_funds_is_403_over_http(client):
    c, app_module = client
    dev = MockDevice("BROWSER-2")
    c.post("/gateway/devices", json={"device_id": dev.device_id, "public_key": dev.public_key_b64()})
    s = c.post("/api/sessions", json={"text": "send mum 800"}).json()
    set_balance(app_module.orc, "A-MULTI", 100)
    r = c.post("/gateway/payments", json={"payload_canonical": s["payload_canonical"], "device_id": dev.device_id,
                                          "signature": dev.sign(s["payload_canonical"], True)})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "INSUFFICIENT_FUNDS"


def test_tamper_attack_still_reports_bad_signature(client):
    c, _ = client
    dev = MockDevice("BROWSER-3")
    c.post("/gateway/devices", json={"device_id": dev.device_id, "public_key": dev.public_key_b64()})
    s = c.post("/api/sessions", json={"text": "send mum 800"}).json()
    c.post("/gateway/payments", json={"payload_canonical": s["payload_canonical"], "device_id": dev.device_id,
                                      "signature": dev.sign(s["payload_canonical"], True)})
    out = c.post("/api/demo/attack", json={"kind": "tampered"}).json()
    assert out["accepted"] is False and out["code"] == "BAD_SIGNATURE"
