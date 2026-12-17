"""Read-only queries over the bank tables (seeded from seed/*.json by `python -m dcta.seed`).

`load(customer_id)` returns a `BankView`: one customer's accounts, payees and the PayNow directory,
as the pipeline's Pydantic models. Nothing here writes; it only uses `read_session()`.

TEMPORARY (M1 phase A): the module-level CUSTOMER / ACCOUNTS / PAYEES / PAYNOW_DIRECTORY / LIMITS
below are the prototype's in-code data, still imported by resolver, validator, risk, lookup and parser.
They are removed in M1 step 6, when those modules take a `BankView` instead.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlmodel import col, select

from .db import AccountRow, CustomerRow, PaynowRow, PayeeRow, TransactionRow, read_session, utcnow
from .models import Account, Payee
from .money import from_cents


@dataclass(frozen=True)
class BankView:
    """Snapshot of one customer's bank data. Balances are as of `load()`."""
    customer: dict
    accounts: list[Account]
    payees: list[Payee]
    paynow: dict[str, tuple[str, bool]]          # proxy -> (masked registered name, scam flag)
    default_source: str
    balances_cents: dict[str, int] = field(default_factory=dict)

    @property
    def customer_id(self) -> str:
        return self.customer["customer_id"]

    def account_by_id(self, account_id: str) -> Account:
        for a in self.accounts:
            if a.account_id == account_id:
                return a
        raise KeyError(account_id)

    def payee_by_id(self, payee_id: str) -> Payee:
        for p in self.payees:
            if p.payee_id == payee_id:
                return p
        raise KeyError(payee_id)


def _account(r: AccountRow) -> Account:
    return Account(account_id=r.id, name=r.name, aliases=list(r.aliases), masked=r.number_masked,
                   balance=float(from_cents(r.balance_cents)))


def _payee(r: PayeeRow, now: datetime) -> Payee:
    return Payee(payee_id=r.id, display_name=r.display_name, aliases=list(r.aliases), kind=r.kind, bank=r.bank,
                 account_masked=r.account_masked, typical_amount=float(from_cents(r.usual_amount_cents)),
                 added_days_ago=(now - r.added_at).total_seconds() / 86_400, nickname=r.nickname)


def load(customer_id: str, path: Path | None = None) -> BankView:
    """Raises KeyError for an unknown customer."""
    now = utcnow()
    with read_session(path) as s:
        c = s.get(CustomerRow, customer_id)
        if c is None:
            raise KeyError(f"unknown customer {customer_id}")
        accts = s.exec(select(AccountRow).where(AccountRow.customer_id == customer_id).order_by(col(AccountRow.is_default).desc(), AccountRow.id)).all()
        payees = s.exec(select(PayeeRow).where(PayeeRow.customer_id == customer_id)).all()
        paynow = s.exec(select(PaynowRow)).all()
    default = next((a.id for a in accts if a.is_default), None)
    if default is None:
        raise ValueError(f"{customer_id} has no default account")
    return BankView(
        customer={"customer_id": c.id, "name": c.name, "kyc_status": c.kyc_status, "risk_rating": c.risk_rating},
        accounts=[_account(a) for a in accts],
        payees=[_payee(p, now) for p in sorted(payees, key=lambda p: (p.added_at, p.id))],
        paynow={p.proxy: (p.masked_name, p.scam_flag) for p in paynow},
        default_source=default,
        balances_cents={a.id: a.balance_cents for a in accts},
    )


def list_customers(path: Path | None = None) -> list[dict]:
    with read_session(path) as s:
        rows = s.exec(select(CustomerRow).order_by(CustomerRow.id)).all()
    return [{"customer_id": r.id, "name": r.name, "kyc_status": r.kyc_status, "risk_rating": r.risk_rating} for r in rows]


def customer_exists(customer_id: str, path: Path | None = None) -> bool:
    with read_session(path) as s:
        return s.get(CustomerRow, customer_id) is not None


def balances_cents(customer_id: str, path: Path | None = None) -> dict[str, int]:
    with read_session(path) as s:
        rows = s.exec(select(AccountRow).where(AccountRow.customer_id == customer_id)).all()
    return {r.id: r.balance_cents for r in rows}


def transactions(customer_id: str, since: datetime | None = None, path: Path | None = None,
                 limit: int | None = None) -> list[dict]:
    """Ledger rows for one customer, newest first (seeded history has session_id None)."""
    q = select(TransactionRow).where(TransactionRow.customer_id == customer_id)
    if since is not None:
        q = q.where(TransactionRow.created_at >= since)
    q = q.order_by(col(TransactionRow.created_at).desc())
    if limit:
        q = q.limit(limit)
    with read_session(path) as s:
        return [r.model_dump() for r in s.exec(q).all()]


# ---------------- TEMPORARY prototype data (removed in M1 step 6) ----------------

CUSTOMER = {
    "customer_id": "CUST-0001",
    "name": "Tan Wei Ming",
    "kyc_status": "Verified",   # Verified | Pending | Expired  - payments blocked unless Verified
    "risk_rating": "Low",       # Low | High - High means step-up on every payment
}

ACCOUNTS: list[Account] = [
    Account(account_id="A-MULTI", name="VoicePay Everyday Account", aliases=["current", "current account", "main account", "my current account", "my main account", "everyday", "everyday account", "my everyday account"],
            masked="120-45678-1", balance=28_450.00),
    Account(account_id="A-SAVE", name="VoicePay Savings Account", aliases=["savings", "my savings", "savings account", "my savings account", "voicepay savings"],
            masked="190-12345-0", balance=12_300.00),
]
DEFAULT_SOURCE = "A-MULTI"

PAYEES: list[Payee] = [
    Payee(payee_id="P-JOHN-TAN", display_name="John Tan", aliases=["john", "john tan"],
          kind="person", bank="VoicePay", account_masked="****1182", typical_amount=60, added_days_ago=400),
    Payee(payee_id="P-JOHN-LIM", display_name="John Lim", aliases=["john", "john lim"],
          kind="person", bank="Other bank", account_masked="****7730", typical_amount=2_500, added_days_ago=200),
    Payee(payee_id="P-MUM", display_name="Lee Mei Ling (Mum)", aliases=["mum", "mom", "mother", "my mum", "my mom", "mei ling"],
          kind="person", bank="VoicePay", account_masked="****0099", typical_amount=800, added_days_ago=900),
    Payee(payee_id="P-LANDLORD", display_name="Ahmad Rahman (Landlord)", aliases=["landlord", "my landlord", "ahmad", "ahmad rahman"],
          kind="person", bank="Other bank", account_masked="****5521", typical_amount=3_200, added_days_ago=0.5),
    Payee(payee_id="B-SP", display_name="SP Group", aliases=["sp", "sp group", "sp services", "utilities", "electricity", "sp bill", "utilities bill"],
          kind="biller", bank="Biller", account_masked="Acct 88-2231-4", typical_amount=120, added_days_ago=700),
    Payee(payee_id="B-SINGTEL", display_name="Singtel", aliases=["singtel", "phone bill", "mobile bill", "singtel bill"],
          kind="biller", bank="Biller", account_masked="Acct 1-77420", typical_amount=65, added_days_ago=500),
    Payee(payee_id="C-VP-VISA", display_name="VoicePay Visa Card", aliases=["credit card", "my credit card", "card", "my card", "voicepay card", "my voicepay card", "visa", "visa card"],
          kind="card", bank="VoicePay", account_masked="4119-****-****-2208", typical_amount=1_400, added_days_ago=1200),
]

# PayNow directory: proxy -> (registered display name shown to the payer, blocklisted?)
PAYNOW_DIRECTORY: dict[str, tuple[str, bool]] = {
    "91234567": ("JA**** NG", False),
    "98765432": ("SI** WE* LI", False),
    "81112222": ("QU*** PR*** RE****", True),     # mock scam-flagged recipient
    "201912345K": ("HAPPY BAKERY PTE. LTD.", False),  # UEN
}

LIMITS = {
    "step_up_single": 10_000.00,      # agreed: one S$10,000 threshold
    "step_up_daily": 10_000.00,
    "max_payments_per_10_min": 5,     # above this: rejected (rate limit)
    "new_payee_hours": 24,            # first payment to a payee added within 24h ...
    "new_payee_amount": 1_000.00,     # ... above S$1,000 needs step-up
}


def payee_by_id(payee_id: str) -> Payee:
    for p in PAYEES:
        if p.payee_id == payee_id:
            return p
    raise KeyError(payee_id)


def account_by_id(account_id: str) -> Account:
    for a in ACCOUNTS:
        if a.account_id == account_id:
            return a
    raise KeyError(account_id)
