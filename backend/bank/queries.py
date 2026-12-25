"""Read-only queries over the bank tables (seeded from data/seed/*.json by `python -m backend.seed`).

`load(customer_id)` returns a `BankView`: one customer's accounts, payees and the PayNow directory,
as the pipeline's Pydantic models. Nothing here writes; it only uses `read_session()`.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from statistics import median_low

from sqlmodel import Session, col, select

from backend.bank.new_payee import aliases_for, method_of, payee_fields
from backend.shared import config
from backend.shared.db import AccountRow, BillerRow, CustomerRow, PayeeRow, PaynowRow, TransactionRow, read_session, utcnow
from backend.shared.models import Account, Payee
from backend.shared.money import from_cents, to_cents


@dataclass(frozen=True)
class BankView:
    """Snapshot of one customer's bank data. Balances are as of `load()`."""
    customer: dict
    accounts: list[Account]
    payees: list[Payee]
    paynow: dict[str, tuple[str, bool]]          # proxy -> (masked registered name, scam flag)
    default_source: str
    balances_cents: dict[str, int] = field(default_factory=dict)
    history: dict[str, list[int]] = field(default_factory=dict)   # payee_id -> last HISTORY_N amounts (cents), newest first
    billers: dict[str, dict] = field(default_factory=dict)        # F4: biller directory, id -> its row as a dict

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

    def with_new_payees(self, drafts) -> "BankView":
        """F4: a copy that also lists the payees this payload's add_payee drafts would save, so a payment to one of them
        resolves like a saved payee. In memory only; the gateway never uses it for its 'is this name taken' check."""
        known = {p.payee_id for p in self.payees}
        extra = []
        for d in drafts:
            np = d.new_payee
            if d.action != "add_payee" or not np or d.payee_id in known or method_of(np) is None:
                continue
            try:
                f = payee_fields(np, self.billers)
            except (KeyError, TypeError):
                continue                      # malformed: details_problem reports it
            extra.append(Payee(payee_id=d.payee_id, display_name=np.get("name", ""), aliases=aliases_for(np.get("name") or "x"),
                               kind=f["kind"], bank=f["bank"], account_masked=f["account_masked"], typical_amount=0.0,
                               added_days_ago=0.0, added_by="assistant", paynow_proxy=f.get("paynow_proxy")))
        return replace(self, payees=self.payees + extra) if extra else self

    def typical_cents(self, payee_id: str) -> int:
        """Median of the payee's recent payments; the seeded usual amount if there is no history.

        Open (docs/10): median_low of the last HISTORY_N payments (an actual amount, robust to one outlier).
        """
        recent = self.history.get(payee_id)
        if recent:
            return median_low(recent)
        return to_cents(self.payee_by_id(payee_id).typical_amount)


def _account(r: AccountRow) -> Account:
    return Account(account_id=r.id, name=r.name, aliases=list(r.aliases), masked=r.number_masked,
                   balance=float(from_cents(r.balance_cents)))


def _payee(r: PayeeRow, now: datetime) -> Payee:
    return Payee(payee_id=r.id, display_name=r.display_name, aliases=list(r.aliases), kind=r.kind, bank=r.bank,
                 account_masked=r.account_masked, typical_amount=float(from_cents(r.usual_amount_cents)),
                 added_days_ago=(now - _aware(r.added_at)).total_seconds() / 86_400, nickname=r.nickname,
                 added_by=r.added_by or "seed", paynow_proxy=r.paynow_proxy)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@contextmanager
def _reader(path: Path | None, db: Session | None):
    """Use the caller's session if given (the gateway reads inside its own BEGIN IMMEDIATE transaction),
    else a fresh read-only one. Nothing here writes either way."""
    if db is not None:
        yield db
    else:
        with read_session(path) as s:
            yield s


def load(customer_id: str, path: Path | None = None, db: Session | None = None) -> BankView:
    """Raises KeyError for an unknown customer."""
    now = utcnow()
    with _reader(path, db) as s:
        c = s.get(CustomerRow, customer_id)
        if c is None:
            raise KeyError(f"unknown customer {customer_id}")
        accts = s.exec(select(AccountRow).where(AccountRow.customer_id == customer_id).order_by(col(AccountRow.is_default).desc(), AccountRow.id)).all()
        payees = s.exec(select(PayeeRow).where(PayeeRow.customer_id == customer_id)).all()
        paynow = s.exec(select(PaynowRow)).all()
        billers = {b.id: b.model_dump() for b in s.exec(select(BillerRow)).all()}
        txns = s.exec(select(TransactionRow.payee_id, TransactionRow.amount_cents)
                      .where(TransactionRow.customer_id == customer_id)
                      .order_by(col(TransactionRow.created_at).desc(), col(TransactionRow.id).desc())).all()
    default = next((a.id for a in accts if a.is_default), None)
    if default is None:
        raise ValueError(f"{customer_id} has no default account")
    return BankView(
        customer={"customer_id": c.id, "name": c.name, "kyc_status": c.kyc_status, "risk_rating": c.risk_rating,
                  "preferred_name": c.preferred_name or c.name},
        accounts=[_account(a) for a in accts],
        payees=[_payee(p, now) for p in sorted(payees, key=lambda p: (_aware(p.added_at), p.id))],
        paynow={p.proxy: (p.masked_name, p.scam_flag) for p in paynow},
        default_source=default,
        balances_cents={a.id: a.balance_cents for a in accts},
        history=_recent_by_payee(txns, config.HISTORY_N),
        billers=billers,
    )


def paynow_directory(path: Path | None = None) -> list[dict]:
    """For the presenter only: the made-up full names, which BankView (what the checks and the agents read) never holds."""
    with _reader(path, None) as s:
        return [{"proxy": r.proxy, "name": r.name or r.masked_name, "scam_flag": r.scam_flag} for r in s.exec(select(PaynowRow).order_by(PaynowRow.proxy)).all()]


def _recent_by_payee(rows, n: int) -> dict[str, list[int]]:
    """rows: (payee_id, amount_cents), newest first -> payee_id -> first n amounts."""
    out: dict[str, list[int]] = {}
    for payee_id, cents in rows:
        bucket = out.setdefault(payee_id, [])
        if len(bucket) < n:
            bucket.append(cents)
    return out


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
                 limit: int | None = None, db: Session | None = None) -> list[dict]:
    """Ledger rows for one customer, newest first (seeded history has session_id None)."""
    q = select(TransactionRow).where(TransactionRow.customer_id == customer_id)
    if since is not None:
        q = q.where(TransactionRow.created_at >= since)
    q = q.order_by(col(TransactionRow.created_at).desc())
    if limit:
        q = q.limit(limit)
    with _reader(path, db) as s:
        return [r.model_dump() for r in s.exec(q).all()]

