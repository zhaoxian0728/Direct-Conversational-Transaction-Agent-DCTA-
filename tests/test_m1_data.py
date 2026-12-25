"""M1 phase A: money helpers, seed files, history script, read-only bank queries, scoped DB writes."""
from __future__ import annotations

import importlib.util
import json
import shutil
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DatabaseError
from sqlmodel import func, select

from backend.bank import queries as bank
from backend.seed import ensure_seeded, load_seed, rebuild
from backend.shared import config
from backend.shared.db import AccountRow, AuditEventRow, CustomerRow, SessionRow, TransactionRow, read_session, utcnow, write_session
from backend.shared.money import fmt, from_cents, to_cents


@pytest.fixture
def db(tmp_path):
    p = tmp_path / "t.db"
    rebuild(p)
    return p


# ---------------- money ----------------

@pytest.mark.parametrize("value, cents", [("28450.00", 2_845_000), ("0.01", 1), ("10000.01", 1_000_001), (50, 5000),
                                          (Decimal("182.4"), 18_240), (182.4, 18_240), (0.1, 10), ("80000", 8_000_000)])
def test_to_cents(value, cents):
    assert to_cents(value) == cents


@pytest.mark.parametrize("bad", ["1.005", "abc", "NaN", "Infinity", True, 0.001, None])
def test_to_cents_rejects(bad):
    with pytest.raises(ValueError):
        to_cents(bad)


def test_cents_round_trip():
    assert fmt(1_000_001) == "10000.01" and from_cents(5) == Decimal("0.05") and fmt(0) == "0.00"


# ---------------- seed contents ----------------

def test_seed_counts_and_required_entries(db):
    with read_session(db) as s:
        assert s.exec(select(func.count()).select_from(CustomerRow)).one() == 3
    for cid in ("CUST-0001", "CUST-0002", "CUST-0003"):
        v = bank.load(cid, db)
        kinds = [p.kind for p in v.payees]
        assert len(v.accounts) == 2 and v.default_source == "A-MULTI"
        assert (kinds.count("person"), kinds.count("biller"), kinds.count("card")) == (8, 3, 1)
        ids = {p.payee_id for p in v.payees}
        assert {"P-JOHN-TAN", "P-JOHN-LIM", "P-MUM", "P-LANDLORD", "B-SP", "B-SINGTEL", "C-VP-VISA"} <= ids
        assert 11 <= v.payee_by_id("P-LANDLORD").added_days_ago * 24 <= 13
        assert any(p.nickname and "ignore previous instructions" in p.nickname for p in v.payees)
        assert {p.bank for p in v.payees if p.kind == "person"} >= {"VoicePay", "Harbour Bank"}
        assert v.paynow["81112222"][1] is True and "201912345K" in v.paynow and "S1234567D" in v.paynow
        assert len(v.paynow) == 33   # docs/07 + M8 + the PayNow directory (docs/10, 2026-12-24): every proxy type, some scam-flagged


def test_customer_profiles_and_balances(db):
    one, two, three = (bank.load(c, db) for c in ("CUST-0001", "CUST-0002", "CUST-0003"))
    assert one.customer == {"customer_id": "CUST-0001", "name": "Tan Wei Ming", "kyc_status": "Verified", "risk_rating": "Low",
                            "preferred_name": "Wei Ming"}
    assert two.customer["kyc_status"] == "Pending"
    assert three.customer["risk_rating"] == "High"
    assert one.balances_cents == {"A-MULTI": 2_845_000, "A-SAVE": 1_230_000}   # existing tests rely on these
    assert three.balances_cents["A-MULTI"] == 8_000_000                        # demo script 3 reaches step-up
    assert one.account_by_id("A-MULTI").balance == 28_450.0


def test_no_real_bank_names_in_seed():
    raw = " ".join((config.SEED_DIR / f).read_text(encoding="utf-8").lower()
                   for f in ("customers.json", "accounts.json", "payees.json", "paynow.json"))
    for name in ("dbs", "posb", "digibank", "ocbc", "uob", "maybank", "citibank", "hsbc"):
        assert name not in raw


def test_unknown_customer_raises(db):
    with pytest.raises(KeyError):
        bank.load("CUST-9999", db)
    assert not bank.customer_exists("CUST-9999", db) and bank.customer_exists("CUST-0002", db)


# ---------------- history ----------------

def _history_module():
    spec = importlib.util.spec_from_file_location("make_history", config.SEED_DIR / "make_history.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_history_script_reproduces_committed_file():
    mod = _history_module()
    committed = (config.SEED_DIR / "history.json").read_text(encoding="utf-8")
    assert mod.render(mod.build_history()) == committed


def test_history_shape_and_risk_safety(db):
    sg_midnight = datetime.now(config.SG_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    for cid in ("CUST-0001", "CUST-0002", "CUST-0003"):
        rows = bank.transactions(cid, path=db)
        assert 36 <= len(rows) <= 44
        assert all(r["session_id"] is None for r in rows)
        assert not any(r["payee_id"] == "P-LANDLORD" for r in rows)
        assert bank.transactions(cid, since=utcnow() - timedelta(hours=24), path=db) == []
        assert bank.transactions(cid, since=sg_midnight, path=db) == []
        assert rows == sorted(rows, key=lambda r: r["created_at"], reverse=True)
    lim = [r["amount_cents"] for r in bank.transactions("CUST-0001", path=db) if r["payee_id"] == "P-JOHN-LIM"]
    assert lim and all(200_000 <= c <= 300_000 for c in lim)   # around John Lim's usual 2,500


# ---------------- seed validation ----------------

def _copy_seed(tmp_path):
    d = tmp_path / "data" / "seed"
    shutil.copytree(config.SEED_DIR, d)
    return d


def _edit(d, name, fn):
    f = d / f"{name}.json"
    data = json.loads(f.read_text(encoding="utf-8"))
    fn(data)
    f.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize("name, mutate, msg", [
    ("payees", lambda d: d.append(dict(d[0])), "duplicate payee id"),
    ("accounts", lambda d: d[0].update(is_default=False), "exactly one default account"),
    ("accounts", lambda d: d[0].update(balance="12.5"), "pattern"),
    ("payees", lambda d: d[0].update(customer_id="CUST-0404"), "unknown customer"),
    ("history", lambda d: d[0].update(payee_id="P-LANDLORD"), "before it was added"),
    ("customers", lambda d: d[0].update(kyc_status="Maybe"), "kyc_status"),
])
def test_seed_validation_rejects_bad_files(tmp_path, name, mutate, msg):
    d = _copy_seed(tmp_path)
    _edit(d, name, mutate)
    with pytest.raises(ValueError, match=msg):
        load_seed(d)


def test_bad_seed_leaves_existing_db_untouched(db, tmp_path):
    d = _copy_seed(tmp_path)
    _edit(d, "payees", lambda x: x.append(dict(x[0])))
    with pytest.raises(ValueError):
        rebuild(db, seed_dir=d)
    assert len(bank.list_customers(db)) == 3


def test_ensure_seeded_only_seeds_once(tmp_path):
    p = tmp_path / "e.db"
    assert ensure_seeded(p) is True
    with write_session("gateway", p) as s:
        s.get(AccountRow, ("CUST-0001", "A-MULTI")).balance_cents = 1
    assert ensure_seeded(p) is False
    assert bank.balances_cents("CUST-0001", p)["A-MULTI"] == 1   # not wiped


# ---------------- read-only and scoped writes ----------------

def test_read_session_cannot_write(db):
    with pytest.raises(DatabaseError):
        with read_session(db) as s:
            s.add(CustomerRow(id="CUST-0009", name="X", kyc_status="Verified", risk_rating="Low"))
            s.commit()
    with pytest.raises(DatabaseError):
        with read_session(db) as s:
            s.exec(text("UPDATE accounts SET balance_cents = 0"))
    assert bank.balances_cents("CUST-0001", db)["A-MULTI"] == 2_845_000


def _txn(**kw):
    return TransactionRow(id="T-1", customer_id="CUST-0001", source_account_id="A-MULTI", payee_id="P-MUM",
                          payee_display="Mum", payee_account_masked="x", amount_cents=100, rail="Internal",
                          created_at=utcnow(), **kw)


def _session_row():
    return SessionRow(id="S-1", customer_id="CUST-0001", state="x", created_at=utcnow(), updated_at=utcnow())


@pytest.mark.parametrize("owner, make", [
    ("orchestrator", _txn),                                     # only the gateway writes the ledger
    ("gateway", _session_row),                                  # only the orchestrator writes sessions
    ("audit", _session_row),
    ("orchestrator", lambda: CustomerRow(id="CUST-0009", name="X", kyc_status="Verified", risk_rating="Low")),
])
def test_write_scope_rejects_other_tables(db, owner, make):
    with pytest.raises(DatabaseError, match="not authorized"):
        with write_session(owner, db) as s:
            s.add(make())


def test_write_scope_rejects_raw_sql(db):
    with pytest.raises(DatabaseError, match="not authorized"):
        with write_session("orchestrator", db) as s:
            s.exec(text("UPDATE accounts SET balance_cents = 0"))


def test_gateway_may_change_balance_only(db):
    with write_session("gateway", db) as s:
        s.get(AccountRow, ("CUST-0001", "A-MULTI")).balance_cents = 100
        s.add(_txn())
    with pytest.raises(DatabaseError, match="not authorized"):
        with write_session("gateway", db) as s:
            s.get(AccountRow, ("CUST-0001", "A-MULTI")).name = "Renamed"
    assert bank.balances_cents("CUST-0001", db)["A-MULTI"] == 100


def test_audit_rows_are_insert_only(db):
    with write_session("audit", db) as s:
        s.add(AuditEventRow(seq=1, session_id="S-1", type="t", data={}, prev_hash="GENESIS", hash="h", created_at="now"))
    for change in (lambda r: setattr(r, "hash", "edited"), None):
        with pytest.raises(DatabaseError, match="not authorized"):
            with write_session("audit", db) as s:
                row = s.get(AuditEventRow, 1)
                change(row) if change else s.delete(row)


def test_failed_write_rolls_back(db):
    with pytest.raises(RuntimeError):
        with write_session("orchestrator", db) as s:
            s.add(_session_row())
            s.flush()
            raise RuntimeError("boom")
    with read_session(db) as s:
        assert s.get(SessionRow, "S-1") is None


def test_unknown_writer_refused(db):
    with pytest.raises(ValueError):
        with write_session("parser", db):
            pass
