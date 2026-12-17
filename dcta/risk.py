"""Velocity and value rules. Enforced by the gateway as well as shown to the customer up front.

- blocked: payment refused (rate limit, scam-flagged recipient, KYC not verified)
- step_up: needs an out-of-band one-time code (mock hardware token) as well as the signature

Rules read the ledger (`transactions` in SQLite), so a conversation cannot talk past them and they
hold across restarts. All comparisons are in integer cents. Thresholds live in `dcta/config.py`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import Session

from . import config
from .bank import BankView, transactions
from .db import utcnow
from .models import RiskReport, TransactionDraft
from .money import from_cents, to_cents

LIMITS = config.LIMITS_CENTS


def _sgd(cents: int) -> str:
    return f"SGD {from_cents(cents):,.2f}"


def _sgd_whole(cents: int) -> str:
    return f"SGD {from_cents(cents):,.0f}"


def sg_day_start(now: datetime) -> datetime:
    """Midnight today in Asia/Singapore, as a UTC datetime (decision: 'today' means the Singapore day)."""
    local = now.astimezone(config.SG_TZ)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


class RiskEngine:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path

    def assess(self, drafts: list[TransactionDraft], bank: BankView, db: Session | None = None) -> RiskReport:
        """`db`: the gateway passes its own transaction, so the rules read what the ledger write will see."""
        now = utcnow()
        blocked, step_up = [], []
        kyc = bank.customer["kyc_status"]
        if kyc != "Verified":
            blocked.append(f"Your KYC status is {kyc}, so payments are paused until your identity check is complete.")
        if bank.customer["risk_rating"] == "High":
            step_up.append("Customer risk rating is High: every payment needs a one-time code")

        ledger = transactions(bank.customer_id, since=now - timedelta(days=2), path=self.db_path, db=db)
        paid_payees = {t["payee_id"] for t in transactions(bank.customer_id, path=self.db_path, db=db)}
        for d in drafts:
            cents = to_cents(d.amount)
            if d.action == "paynow" and bank.paynow.get(d.payee_id.removeprefix("PN-"), ("", False))[1]:
                blocked.append(f"{d.payee_account_masked} is flagged in scam reports. This payment is blocked to protect you.")
            if cents > LIMITS["step_up_single"]:
                step_up.append(f"{d.payee_display}: {_sgd(cents)} is above the {_sgd_whole(LIMITS['step_up_single'])} single-payment threshold")
            if d.payee_id.startswith(("P-", "B-")):
                p = bank.payee_by_id(d.payee_id)
                if (p.added_days_ago * 24 < config.NEW_PAYEE_HOURS and d.payee_id not in paid_payees
                        and cents > LIMITS["new_payee_amount"]):
                    step_up.append(f"{p.display_name} was added in the last {config.NEW_PAYEE_HOURS} hours and this first "
                                   f"payment is above {_sgd_whole(LIMITS['new_payee_amount'])}")

        day_start = sg_day_start(now)
        today = sum(t["amount_cents"] for t in ledger if _aware(t["created_at"]) >= day_start) + sum(to_cents(d.amount) for d in drafts)
        if today > LIMITS["step_up_daily"]:
            step_up.append(f"Today's total would be {_sgd(today)}, above the {_sgd_whole(LIMITS['step_up_daily'])} daily threshold")

        recent = sum(1 for t in ledger if _aware(t["created_at"]) >= now - timedelta(minutes=10)) + len(drafts)
        if recent > config.MAX_PAYMENTS_PER_10_MIN:
            blocked.append(f"{recent} payments in 10 minutes is above the limit of {config.MAX_PAYMENTS_PER_10_MIN}. Please try again later.")
        if blocked:
            return RiskReport(level="blocked", reasons=blocked + step_up)
        return RiskReport(level="step_up" if step_up else "low", reasons=step_up)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
