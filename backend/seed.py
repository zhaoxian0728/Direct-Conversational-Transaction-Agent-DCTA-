"""Rebuild the demo database from data/seed/*.json.   Run:  python -m backend.seed

Every file is validated with Pydantic before anything is written. Relative times
(`added_hours_ago`, `days_ago`) become absolute UTC timestamps at seed time.
This is the only module besides the write-list owners allowed to write, and only to rebuild.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from datetime import timedelta
from pathlib import Path
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlmodel import select

from backend.shared import config
from backend.shared.db import AccountRow, BillerRow, CustomerRow, PayeeRow, PaynowRow, TransactionRow, dispose, init_db, read_session, utcnow, write_session
from backend.shared.money import to_cents
from backend.shared.paynow import classify, format_problem

_AMOUNT = r"^\d+\.\d{2}$"


class SeedCustomer(BaseModel):
    id: str = Field(pattern=r"^CUST-\d{4}$")
    name: str
    kyc_status: Literal["Verified", "Pending", "Expired"]
    risk_rating: Literal["Low", "High"]
    preferred_name: str | None = None


class SeedAccount(BaseModel):
    customer_id: str
    id: str
    name: str
    aliases: list[str]
    number_masked: str
    balance: str = Field(pattern=_AMOUNT)
    is_default: bool


class SeedPayee(BaseModel):
    customer_id: str
    id: str
    kind: Literal["person", "biller", "card"]
    display_name: str
    nickname: Optional[str] = None
    aliases: list[str]
    bank: str
    account_masked: str
    bill_ref: Optional[str] = None
    bill_ref_format: Optional[str] = None
    usual_amount: str = Field(pattern=_AMOUNT)
    added_hours_ago: float = Field(ge=0)

    @model_validator(mode="after")
    def _biller_has_ref(self):
        if self.kind == "biller" and not (self.bill_ref and self.bill_ref_format):
            raise ValueError(f"biller {self.id} needs bill_ref and bill_ref_format")
        return self


class SeedPaynow(BaseModel):
    proxy: str = Field(pattern=r"^(?:[0-9A-Z]+|[a-z0-9._-]+@[a-z]+)$")
    masked_name: str
    scam_flag: bool
    name: Optional[str] = None           # made up, for the presenter's list; every mobile number has one

    @model_validator(mode="after")
    def _name_fits_mask(self):
        if self.name is None:
            if classify(self.proxy) == "mobile":
                raise ValueError(f"PayNow proxy {self.proxy} needs a name")
        elif not re.fullmatch(re.escape(self.masked_name).replace(r"\*", "[A-Z]"), self.name.upper()):
            raise ValueError(f"PayNow proxy {self.proxy}: {self.name!r} doesn't fit {self.masked_name!r}")
        return self

    @field_validator("proxy")
    @classmethod
    def _well_formed(cls, v: str) -> str:
        problem = format_problem(v)
        if problem:
            raise ValueError(f"PayNow proxy {v}: {problem}")
        return v


class SeedBiller(BaseModel):
    id: str
    name: str
    aliases: list[str]
    ref_format: str
    ref_hint: str
    example: str

    @model_validator(mode="after")
    def _example_fits(self):
        if not re.fullmatch(self.ref_format, self.example):
            raise ValueError(f"biller {self.id}: example doesn't match ref_format")
        return self


class SeedHistory(BaseModel):
    id: str
    customer_id: str
    source_account_id: str
    payee_id: str
    amount: str = Field(pattern=_AMOUNT)
    rail: Literal["Internal", "FAST", "PayNow", "Bill payment", "Card payment"]
    reference: Optional[str] = None
    days_ago: float = Field(gt=0)

    @field_validator("amount")
    @classmethod
    def _positive(cls, v: str) -> str:
        if to_cents(v) <= 0:
            raise ValueError("amount must be positive")
        return v


class SeedData(BaseModel):
    customers: list[SeedCustomer]
    accounts: list[SeedAccount]
    payees: list[SeedPayee]
    paynow: list[SeedPaynow]
    history: list[SeedHistory]
    billers: list[SeedBiller] = []

    @model_validator(mode="after")
    def _consistent(self):
        cids = {c.id for c in self.customers}
        _unique("customer id", [c.id for c in self.customers])
        _unique("account id", [(a.customer_id, a.id) for a in self.accounts])
        _unique("payee id", [(p.customer_id, p.id) for p in self.payees])
        _unique("PayNow proxy", [p.proxy for p in self.paynow])
        _unique("history id", [h.id for h in self.history])
        _unique("biller id", [b.id for b in self.billers])
        for row in [*self.accounts, *self.payees, *self.history]:
            if row.customer_id not in cids:
                raise ValueError(f"{type(row).__name__} {row.id} has unknown customer {row.customer_id}")
        for cid in cids:
            defaults = [a for a in self.accounts if a.customer_id == cid and a.is_default]
            if len(defaults) != 1:
                raise ValueError(f"{cid} must have exactly one default account, has {len(defaults)}")
        accounts = {(a.customer_id, a.id) for a in self.accounts}
        payees = {(p.customer_id, p.id): p for p in self.payees}
        for h in self.history:
            if (h.customer_id, h.source_account_id) not in accounts:
                raise ValueError(f"history {h.id}: unknown source account {h.source_account_id}")
            p = payees.get((h.customer_id, h.payee_id))
            if p is None:
                raise ValueError(f"history {h.id}: unknown payee {h.payee_id}")
            if h.days_ago * 24 > p.added_hours_ago:
                raise ValueError(f"history {h.id}: paid {h.payee_id} before it was added")
        return self


def _unique(what: str, keys: list) -> None:
    dupes = [k for k, n in Counter(keys).items() if n > 1]
    if dupes:
        raise ValueError(f"duplicate {what}: {dupes[0]}")


def load_seed(seed_dir: Path = config.SEED_DIR) -> SeedData:
    def read(name: str):
        return json.loads((seed_dir / f"{name}.json").read_text(encoding="utf-8"))
    return SeedData(customers=read("customers"), accounts=read("accounts"), payees=read("payees"),
                    paynow=read("paynow"), history=read("history"),
                    billers=read("billers") if (seed_dir / "billers.json").exists() else [])


def _rows(data: SeedData) -> list:
    now = utcnow()
    payees = {(p.customer_id, p.id): p for p in data.payees}
    rows: list = [CustomerRow(**c.model_dump()) for c in data.customers]
    rows += [AccountRow(customer_id=a.customer_id, id=a.id, name=a.name, aliases=a.aliases, number_masked=a.number_masked,
                        balance_cents=to_cents(a.balance), is_default=a.is_default) for a in data.accounts]
    rows += [PayeeRow(customer_id=p.customer_id, id=p.id, kind=p.kind, display_name=p.display_name, nickname=p.nickname,
                      aliases=p.aliases, bank=p.bank, account_masked=p.account_masked, bill_ref=p.bill_ref,
                      bill_ref_format=p.bill_ref_format, usual_amount_cents=to_cents(p.usual_amount),
                      added_at=now - timedelta(hours=p.added_hours_ago)) for p in data.payees]
    rows += [PaynowRow(**p.model_dump()) for p in data.paynow]
    rows += [BillerRow(**b.model_dump()) for b in data.billers]
    for h in data.history:
        p = payees[(h.customer_id, h.payee_id)]
        masked = p.account_masked if p.kind in ("biller", "card") else f"{p.bank} {p.account_masked}"
        rows.append(TransactionRow(id=h.id, customer_id=h.customer_id, source_account_id=h.source_account_id,
                                   payee_id=h.payee_id, payee_display=p.display_name, payee_account_masked=masked,
                                   amount_cents=to_cents(h.amount), rail=h.rail, reference=h.reference,
                                   session_id=None, created_at=now - timedelta(days=h.days_ago)))
    return rows


def rebuild(path: Path | None = None, seed_dir: Path = config.SEED_DIR) -> dict[str, int]:
    """Delete the DB file and recreate it from seed JSON. Validates first: a bad file changes nothing."""
    data = load_seed(seed_dir)
    p = Path(path or config.db_path())
    dispose(p)
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(f"{p}{suffix}").unlink(missing_ok=True)
    init_db(p)
    rows = _rows(data)
    with write_session("seed", p) as s:
        # No ORM relationships, so insert parents first for the foreign keys.
        s.add_all([r for r in rows if isinstance(r, CustomerRow)])
        s.flush()
        s.add_all([r for r in rows if not isinstance(r, CustomerRow)])
    return {"customers": len(data.customers), "accounts": len(data.accounts), "payees": len(data.payees),
            "paynow": len(data.paynow), "billers": len(data.billers), "transactions": len(data.history)}


def _add_new_directory_rows(p: Path) -> None:
    """A DB built before the directory grew gets the missing numbers and names; its payments and payees stay."""
    with read_session(p) as s:
        have = {r.proxy: r.name for r in s.exec(select(PaynowRow)).all()}
    rows = [r for r in load_seed().paynow if r.proxy not in have or r.name and not have[r.proxy]]
    if rows:
        with write_session("seed", p) as s:
            for r in rows:
                if r.proxy in have:
                    s.get(PaynowRow, r.proxy).name = r.name
                else:
                    s.add(PaynowRow(**r.model_dump()))


def ensure_seeded(path: Path | None = None) -> bool:
    """Seed only if the DB is missing or has no customers. Returns True if it seeded."""
    p = Path(path or config.db_path())
    if p.exists():
        current = False
        init_db(p)   # adds any table created since the DB was built
        with read_session(p) as s:
            if s.get(CustomerRow, config.DEFAULT_CUSTOMER) is not None and s.exec(select(BillerRow)).first() is not None:
                current = True                # F4: a DB built before the biller directory is rebuilt (play money only)
        if current:
            _add_new_directory_rows(p)
            return False
    rebuild(p)
    return True


if __name__ == "__main__":
    counts = rebuild()
    print(f"Rebuilt {config.db_path()}: " + ", ".join(f"{n} {k}" for k, n in counts.items()))
