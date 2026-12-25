"""SQLite tables (SQLModel), engines and the two session helpers.

- `read_session()` is for everyone. Its connections run `PRAGMA query_only=ON`, so any write raises.
- `write_session(owner)` is only for the modules on the write list (CLAUDE.md rule 2). A SQLite authorizer
  on the connection refuses any INSERT/UPDATE/DELETE outside that owner's tables, even raw SQL.
  A test checks that only allowed modules import it.

Money columns are integer cents. Times are timezone-aware UTC datetimes.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Optional

from sqlalchemy import JSON, Column, event
from sqlalchemy.engine import Engine
from sqlmodel import Field, Session, SQLModel, create_engine

from backend.shared import config


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def sg_time_str(dt: datetime) -> str:
    """'2026-12-17 18:05' in Singapore time, for display."""
    aware = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return aware.astimezone(config.SG_TZ).strftime("%Y-%m-%d %H:%M")


# ---------------- bank data (seeded; gateway updates balances) ----------------

class CustomerRow(SQLModel, table=True):
    __tablename__ = "customers"
    id: str = Field(primary_key=True)
    name: str
    kyc_status: str          # Verified | Pending | Expired
    risk_rating: str         # Low | High
    preferred_name: Optional[str] = None   # greeting name ("Wei Ming"); open (docs/10): can't be derived from the name order


class AccountRow(SQLModel, table=True):
    __tablename__ = "accounts"
    # Open (docs/10): ids are scoped per customer (composite key) so every customer uses the same stable ids.
    customer_id: str = Field(primary_key=True, foreign_key="customers.id")
    id: str = Field(primary_key=True)
    name: str
    aliases: list[str] = Field(sa_column=Column(JSON, nullable=False))
    number_masked: str
    balance_cents: int
    is_default: bool = False


class PayeeRow(SQLModel, table=True):
    __tablename__ = "payees"
    customer_id: str = Field(primary_key=True, foreign_key="customers.id")
    id: str = Field(primary_key=True)
    kind: str                # person | biller | card
    display_name: str
    nickname: Optional[str] = None   # free text from bank data: always treated as data, never instructions
    aliases: list[str] = Field(sa_column=Column(JSON, nullable=False))
    bank: str
    account_masked: str
    bill_ref: Optional[str] = None
    bill_ref_format: Optional[str] = None
    # Open (docs/10): used by the resolver's 50 vs 50,000 rule when a payee has no history.
    usual_amount_cents: int
    added_at: datetime
    added_by: str = "seed"               # seed | assistant (inserted by the gateway from a signed add_payee payload)
    paynow_proxy: Optional[str] = None   # saved PayNow payee (added by proxy): paid on the PayNow rail


class PaynowRow(SQLModel, table=True):
    __tablename__ = "paynow_directory"
    proxy: str = Field(primary_key=True)
    masked_name: str
    scam_flag: bool = False
    name: Optional[str] = None           # the made-up full name, for the presenter's list of test numbers only


class BillerRow(SQLModel, table=True):
    """F4: read-only biller directory (seeded). A new bill payee picks one and adds its own reference number."""
    __tablename__ = "billers"
    id: str = Field(primary_key=True)
    name: str
    aliases: list[str] = Field(sa_column=Column(JSON, nullable=False))
    ref_format: str          # regex the account / reference number must match
    ref_hint: str
    example: str


class TransactionRow(SQLModel, table=True):
    __tablename__ = "transactions"
    id: str = Field(primary_key=True)
    customer_id: str = Field(index=True, foreign_key="customers.id")
    source_account_id: str
    payee_id: str
    payee_display: str
    payee_account_masked: str
    amount_cents: int
    currency: str = "SGD"
    rail: str
    reference: Optional[str] = None
    session_id: Optional[str] = Field(default=None, index=True)   # null for seeded history
    created_at: datetime = Field(index=True)


# ---------------- agent backend (orchestrator writes) ----------------

class SessionRow(SQLModel, table=True):
    __tablename__ = "sessions"
    id: str = Field(primary_key=True)
    customer_id: str = Field(index=True)
    state: str
    transcript: str = ""
    answers: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    ignored: list = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    snapshot: dict = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))
    created_at: datetime
    updated_at: datetime


class DraftRow(SQLModel, table=True):
    __tablename__ = "drafts"
    id: str = Field(primary_key=True)
    session_id: str = Field(index=True)
    seq: int
    draft: dict = Field(sa_column=Column(JSON, nullable=False))
    parser_output: Optional[dict] = Field(default=None, sa_column=Column(JSON))
    validation: Optional[dict] = Field(default=None, sa_column=Column(JSON))
    risk: Optional[dict] = Field(default=None, sa_column=Column(JSON))


class LlmCallRow(SQLModel, table=True):
    __tablename__ = "llm_calls"
    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: str = Field(index=True)
    model: str
    purpose: str             # parser | blind
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    ms: int = 0
    stop_reason: Optional[str] = None
    # M6 additions (docs/05 lists the columns above): needed for "cost today" and cache-write pricing.
    cache_creation_tokens: int = 0
    prompt_version: Optional[str] = None
    fell_back: bool = False
    created_at: Optional[datetime] = Field(default=None, index=True)


# ---------------- gateway ----------------

class DeviceRow(SQLModel, table=True):
    __tablename__ = "devices"
    device_id: str = Field(primary_key=True)
    customer_id: Optional[str] = None
    public_key: str
    enrolled_at: datetime


class NonceRow(SQLModel, table=True):
    __tablename__ = "nonces"
    nonce: str = Field(primary_key=True)
    session_id: str
    expires_at: datetime
    used_at: Optional[datetime] = None


class ApprovalRow(SQLModel, table=True):
    """Step-up approval token (only its SHA-256 is stored), bound to one payload hash, single use."""
    __tablename__ = "approvals"
    token_hash: str = Field(primary_key=True)
    payload_hash: str
    session_id: str = Field(index=True)
    expires_at: datetime
    used_at: Optional[datetime] = None


# ---------------- audit (insert only) ----------------

class AuditEventRow(SQLModel, table=True):
    __tablename__ = "audit_events"
    seq: int = Field(primary_key=True)
    session_id: str = Field(index=True)
    type: str
    data: dict = Field(sa_column=Column(JSON, nullable=False))
    prev_hash: str
    hash: str
    created_at: str          # ISO string, part of the hashed body


class AuditHeadRow(SQLModel, table=True):
    """Open (docs/10): one row holding the event count and last hash, so deleting the newest event is detected."""
    __tablename__ = "audit_head"
    id: int = Field(default=1, primary_key=True)
    count: int = 0
    last_hash: str = "GENESIS"


ALL_TABLES = frozenset(SQLModel.metadata.tables)

# Who may write what (CLAUDE.md rule 2, docs/05). Column sets limit UPDATEs; None = any column.
WRITE_SCOPES: dict[str, dict[str, dict[str, Optional[frozenset[str]]]]] = {
    "orchestrator": {"insert": {t: None for t in ("sessions", "drafts", "llm_calls")},
                     "update": {t: None for t in ("sessions", "drafts", "llm_calls")},
                     "delete": {"drafts": None}},
    # Gateway inserts `payees` only for a signed, step-up-approved add_payee payload; it never updates or deletes them.
    "gateway": {"insert": {t: None for t in ("transactions", "nonces", "devices", "approvals", "payees")},
                "update": {"accounts": frozenset({"balance_cents"}), "nonces": None, "devices": None, "approvals": None},
                "delete": {}},
    "audit": {"insert": {"audit_events": None, "audit_head": None},
              "update": {"audit_head": None},
              "delete": {}},
    "seed": {"insert": {t: None for t in ALL_TABLES},
             "update": {t: None for t in ALL_TABLES},
             "delete": {t: None for t in ALL_TABLES}},
}


# ---------------- engines ----------------

_engines: dict[tuple[Path, bool], Engine] = {}


def _make_engine(path: Path, readonly: bool) -> Engine:
    eng = create_engine(f"sqlite:///{path.as_posix()}", connect_args={"check_same_thread": False, "timeout": 10})

    @event.listens_for(eng, "connect")
    def _on_connect(dbapi_conn, _record):
        dbapi_conn.isolation_level = None          # let the "begin" hook below control transactions
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        if readonly:
            cur.execute("PRAGMA query_only=ON")
        cur.close()

    @event.listens_for(eng, "begin")
    def _on_begin(conn):
        # Writers take the write lock up front, so check-then-write sequences cannot interleave.
        conn.exec_driver_sql("BEGIN" if readonly else "BEGIN IMMEDIATE")

    return eng


def engine(path: Path | None = None, *, readonly: bool) -> Engine:
    p = Path(path or config.db_path()).resolve()
    key = (p, readonly)
    if key not in _engines:
        _engines[key] = _make_engine(p, readonly)
    return _engines[key]


def dispose(path: Path | None = None) -> None:
    """Close pooled connections to a DB file (needed before deleting it on Windows)."""
    p = Path(path or config.db_path()).resolve()
    for ro in (True, False):
        eng = _engines.pop((p, ro), None)
        if eng is not None:
            eng.dispose()


def init_db(path: Path | None = None) -> None:
    p = Path(path or config.db_path())
    p.parent.mkdir(parents=True, exist_ok=True)
    SQLModel.metadata.create_all(engine(p, readonly=False))
    _add_missing_columns(p)


# Columns added after a table first shipped: create_all never alters an existing table.
_ADDED_COLUMNS = {"customers": {"preferred_name": "VARCHAR"}, "paynow_directory": {"name": "VARCHAR"},
                  "payees": {"added_by": "VARCHAR NOT NULL DEFAULT 'seed'", "paynow_proxy": "VARCHAR"},
                  "llm_calls": {"cache_creation_tokens": "INTEGER NOT NULL DEFAULT 0", "prompt_version": "VARCHAR",
                                "fell_back": "BOOLEAN NOT NULL DEFAULT 0", "created_at": "DATETIME"}}


def _add_missing_columns(p: Path) -> None:
    """Schema only (no rows): bring a DB built by an older version up to date."""
    con = sqlite3.connect(p)
    try:
        for table, cols in _ADDED_COLUMNS.items():
            have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
            for name, sql_type in cols.items():
                if have and name not in have:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}")
        con.commit()
    finally:
        con.close()


@contextmanager
def read_session(path: Path | None = None) -> Iterator[Session]:
    with Session(engine(path, readonly=True)) as s:
        yield s


def _authorizer(owner: str):
    scope = WRITE_SCOPES[owner]
    ops = {sqlite3.SQLITE_INSERT: "insert", sqlite3.SQLITE_UPDATE: "update", sqlite3.SQLITE_DELETE: "delete"}

    def check(action, arg1, arg2, _db, _trigger):
        op = ops.get(action)
        if op is None or (arg1 or "").startswith("sqlite_"):
            return sqlite3.SQLITE_OK
        allowed = scope[op]
        if arg1 not in allowed:
            return sqlite3.SQLITE_DENY
        cols = allowed[arg1]
        if op == "update" and cols is not None and arg2 not in cols:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    return check


@contextmanager
def write_session(owner: str, path: Path | None = None) -> Iterator[Session]:
    """One BEGIN IMMEDIATE transaction, limited to `owner`'s tables. Commits on success, rolls back on error."""
    if owner not in WRITE_SCOPES:
        raise ValueError(f"unknown writer {owner!r}")
    with Session(engine(path, readonly=False), expire_on_commit=False) as s:
        raw = s.connection().connection.dbapi_connection
        raw.set_authorizer(_authorizer(owner))
        ok = False
        try:
            yield s
            s.flush()            # every INSERT/UPDATE runs here, while the authorizer is on
            ok = True
        finally:
            raw.set_authorizer(None)   # clear before the connection can go back to the pool
            if ok:
                s.commit()
            else:
                s.rollback()
