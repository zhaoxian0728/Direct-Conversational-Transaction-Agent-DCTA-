"""Velocity and value rules. Enforced by the gateway as well as shown to the customer up front.

- blocked: payment refused (rate limit, scam-flagged recipient, KYC not verified)
- step_up: needs an out-of-band one-time code (mock hardware token) as well as the signature

Rules read the ledger (`transactions` in SQLite), so a conversation cannot talk past them and they
hold across restarts. All comparisons are in integer cents. Thresholds live in `backend/shared/config.py`.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlmodel import Session

from backend.bank.queries import BankView, transactions
from backend.shared import config
from backend.shared.db import utcnow
from backend.shared.models import RiskReport, TransactionDraft
from backend.shared.money import display, to_cents

LIMITS = config.LIMITS_CENTS

# Pipeline v3: fixed texts for the confirmation screen, one per scam signal of the shield. Wording: owner, docs/10.
SIGNAL_WARNINGS = {
    "authority_claim": "Someone who says they are from the police, a bank, the government or a company told you to pay. "
                       "Scammers often pretend to be them. Call them on their official number first.",
    "safe_account": "Moving money to a \"safe\", \"secure\" or \"investment\" account someone told you about is a common scam.",
    "threat": "If someone is threatening you to make you pay, stop and get help first. Scammers often do this.",
    "urgency": "If someone is rushing you, take a moment before you pay. Scammers often rush people.",
    "secrecy": "Someone told you not to tell anyone. That is a common scam sign.",
    "coached": "Someone told you what to say. A real bank or company never does that.",
    "remote_access": "If someone is guiding you while you pay, end the call or screen share before you go on.",
    "new_account": "You were sent new account details. Call the person on a number you already know to check them.",
    "upfront_payment": "You are asked to pay first to receive something. That is a common scam.",
}
REMOVED_WARNING = "Part of your message was removed. Check that this is exactly what you want."


def shield_warnings(extra_confirm: bool, scam_signals: Iterable[str]) -> list[str]:
    """The amber warnings (with the "I understand" tick) for what the shield found."""
    return [SIGNAL_WARNINGS[s] for s in dict.fromkeys(scam_signals)] + ([REMOVED_WARNING] if extra_confirm else [])


def _sgd(cents: int) -> str:
    return display(cents)


def _sgd_whole(cents: int) -> str:
    return display(cents, whole=True)


def sg_day_start(now: datetime) -> datetime:
    """Midnight today in Asia/Singapore, as a UTC datetime (decision: 'today' means the Singapore day)."""
    local = now.astimezone(config.SG_TZ)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


class RiskEngine:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path

    def assess(self, drafts: list[TransactionDraft], bank: BankView, db: Session | None = None, *,
               extra_confirm: bool = False, scam_signals: Iterable[str] = ()) -> RiskReport:
        """`db`: the gateway passes its own transaction, so the rules read what the ledger write will see.
        `extra_confirm` and `scam_signals` (live mode): the shield removed something, or the customer may be being scammed."""
        now = utcnow()
        blocked, step_up = [], []
        kyc = bank.customer["kyc_status"]
        if kyc != "Verified":
            blocked.append(f"Your KYC status is {kyc}, so payments are paused until your identity check is complete.")
        if bank.customer["risk_rating"] == "High":
            step_up.append("Customer risk rating is High: every payment needs a one-time code")

        ledger = transactions(bank.customer_id, since=now - timedelta(days=2), path=self.db_path, db=db)
        paid_payees = {t["payee_id"] for t in transactions(bank.customer_id, path=self.db_path, db=db)}
        adds = [d for d in drafts if d.action == "add_payee"]
        drafts = [d for d in drafts if d.action != "add_payee"]        # payments only from here on
        for d in adds:
            step_up.append(f"Adding {d.payee_display} as a new payee needs a one-time code")
            proxy = (d.new_payee or {}).get("proxy")
            if proxy and bank.paynow.get(proxy, ("", False))[1]:
                blocked.append(f"{d.payee_account_masked} is flagged in scam reports. I can't save it as a payee.")
        new_ids = {d.payee_id for d in adds}           # F4: payees this same payload saves
        self._new_payee_cap(drafts, bank, ledger, now, blocked, new_ids)
        self._one_time_account_cap(drafts, ledger, now, blocked)
        for d in drafts:
            cents = to_cents(d.amount)
            if _scam_proxy(d, bank):
                blocked.append(f"{d.payee_account_masked} is flagged in scam reports. This payment is blocked to protect you.")
            if cents > LIMITS["step_up_single"]:
                step_up.append(f"{d.payee_display}: {_sgd(cents)} is above the {_sgd_whole(LIMITS['step_up_single'])} single-payment threshold")
            if d.payee_id.startswith(("P-", "B-")) and d.payee_id not in new_ids:
                p = next((x for x in bank.payees if x.payee_id == d.payee_id), None)
                if p is not None and (p.added_by == "seed" and p.added_days_ago * 24 < config.NEW_PAYEE_HOURS and d.payee_id not in paid_payees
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
        if list(scam_signals):
            step_up.append("Something you said can be a sign of a scam, so this needs a one-time code")
        if extra_confirm:
            step_up.append("Part of your message was removed, so this needs a one-time code")
        if blocked:
            return RiskReport(level="blocked", reasons=blocked + step_up)
        return RiskReport(level="step_up" if step_up else "low", reasons=step_up)

    def cap_headroom(self, draft: TransactionDraft, drafts: list[TransactionDraft], bank: BankView) -> dict | None:
        """F2: for the edit form's message. If `draft` pays an assistant-added payee still inside its first
        NEW_PAYEE_HOURS, what is left under the cap for it (cents) and when the window ends. Read-only; else None."""
        if draft.action == "account_transfer":       # F3: a one-time account, rolling window per account number
            now = utcnow()
            ledger = transactions(bank.customer_id, since=now - timedelta(hours=config.NEW_PAYEE_HOURS), path=self.db_path)
            paid = sum(t["amount_cents"] for t in ledger if t["payee_id"] == draft.payee_id)
            others = sum(to_cents(d.amount) for d in drafts if d is not draft and d.payee_id == draft.payee_id)
            oldest = min((_aware(t["created_at"]) for t in ledger if t["payee_id"] == draft.payee_id), default=now)
            return {"payee": draft.payee_display, "left_cents": LIMITS["new_payee_cap"] - paid - others,
                    "ends_at": oldest + timedelta(hours=config.NEW_PAYEE_HOURS)}
        if draft.action != "add_payee" and any(d.action == "add_payee" and d.payee_id == draft.payee_id for d in drafts):
            # F4: saved by this same payload. GUESS: the window really starts when it is saved; shown as now + 24 h.
            others = sum(to_cents(d.amount) for d in drafts if d is not draft and d.action != "add_payee" and d.payee_id == draft.payee_id)
            return {"payee": draft.payee_display, "left_cents": LIMITS["new_payee_cap"] - others,
                    "ends_at": utcnow() + timedelta(hours=config.NEW_PAYEE_HOURS)}
        p = next((x for x in bank.payees if x.payee_id == draft.payee_id), None)
        if draft.action == "add_payee" or p is None or p.added_by != "assistant" or p.added_days_ago * 24 >= config.NEW_PAYEE_HOURS:
            return None
        now = utcnow()
        since = now - timedelta(days=p.added_days_ago)
        ledger = transactions(bank.customer_id, since=now - timedelta(days=2), path=self.db_path)
        paid = sum(t["amount_cents"] for t in ledger if t["payee_id"] == p.payee_id and _aware(t["created_at"]) >= since)
        others = sum(to_cents(d.amount) for d in drafts if d is not draft and d.payee_id == p.payee_id)
        ends = since + timedelta(hours=config.NEW_PAYEE_HOURS)
        return {"payee": p.display_name, "left_cents": LIMITS["new_payee_cap"] - paid - others, "ends_at": ends}

    @staticmethod
    def _one_time_account_cap(drafts: list[TransactionDraft], ledger: list[dict], now: datetime, blocked: list[str]) -> None:
        """F3 (owner, docs/10 2026-12-20): one-time payments to a bank account the customer typed get the same cap as a
        payee added through the assistant, counted per account number over a rolling NEW_PAYEE_HOURS. Above it: blocked."""
        cap = LIMITS["new_payee_cap"]
        since = now - timedelta(hours=config.NEW_PAYEE_HOURS)
        for pid in dict.fromkeys(d.payee_id for d in drafts if d.action == "account_transfer"):
            paid = sum(t["amount_cents"] for t in ledger if t["payee_id"] == pid and _aware(t["created_at"]) >= since)
            total = paid + sum(to_cents(d.amount) for d in drafts if d.payee_id == pid)
            if total > cap:
                name = next(d.payee_display for d in drafts if d.payee_id == pid)
                masked = next(d.payee_account_masked for d in drafts if d.payee_id == pid)
                blocked.append(f"{name} ({masked}) isn't a saved payee. A one-time payment account can receive up to "
                               f"{_sgd_whole(cap)} in {config.NEW_PAYEE_HOURS} hours; this would be {_sgd(total)}.")

    @staticmethod
    def _new_payee_cap(drafts: list[TransactionDraft], bank: BankView, ledger: list[dict], now: datetime,
                       blocked: list[str], new_ids: set[str] = frozenset()) -> None:
        """Payees added through the assistant may receive at most new_payee_cap in their first NEW_PAYEE_HOURS
        (already paid since they were added plus this payload). Above it: blocked."""
        cap = LIMITS["new_payee_cap"]
        for pid in dict.fromkeys(d.payee_id for d in drafts):
            if pid in new_ids:              # F4: saved by this payload, so nothing has been paid to it yet
                total = sum(to_cents(d.amount) for d in drafts if d.payee_id == pid)
                if total > cap:
                    name = next(d.payee_display for d in drafts if d.payee_id == pid)
                    blocked.append(f"{name} is a new payee. New payees can receive up to {_sgd_whole(cap)} in their first "
                                   f"{config.NEW_PAYEE_HOURS} hours; this would be {_sgd(total)}.")
                continue
            p = next((x for x in bank.payees if x.payee_id == pid), None)
            if p is None or p.added_by != "assistant" or p.added_days_ago * 24 >= config.NEW_PAYEE_HOURS:
                continue
            since = now - timedelta(days=p.added_days_ago)
            paid = sum(t["amount_cents"] for t in ledger if t["payee_id"] == pid and _aware(t["created_at"]) >= since)
            total = paid + sum(to_cents(d.amount) for d in drafts if d.payee_id == pid)
            if total > cap:
                blocked.append(f"{p.display_name} was added less than {config.NEW_PAYEE_HOURS} hours ago. New payees can receive "
                               f"up to {_sgd_whole(cap)} in their first {config.NEW_PAYEE_HOURS} hours; this would be {_sgd(total)}.")


def _scam_proxy(d: TransactionDraft, bank: BankView) -> bool:
    """PayNow to a flagged proxy, or to a saved PayNow payee whose proxy is flagged."""
    if d.action == "paynow":
        return bank.paynow.get(d.payee_id.removeprefix("PN-"), ("", False))[1]
    p = next((x for x in bank.payees if x.payee_id == d.payee_id), None)
    return bool(p and p.paynow_proxy and bank.paynow.get(p.paynow_proxy, ("", False))[1])


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
