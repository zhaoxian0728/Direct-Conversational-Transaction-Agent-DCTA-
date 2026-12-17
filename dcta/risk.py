"""Velocity and value rules. Enforced by the gateway as well as shown to the customer up front.

- blocked: payment refused (rate limit, scam-flagged recipient, KYC not verified)
- step_up: needs an out-of-band one-time code (mock hardware token) as well as the signature
"""
from __future__ import annotations

import time

from .bank import CUSTOMER, LIMITS, PAYNOW_DIRECTORY, payee_by_id
from .models import RiskReport, TransactionDraft


class RiskEngine:
    def __init__(self):
        self.executed: list[tuple[float, float, str]] = []  # (timestamp, amount, payee_id)

    def record(self, drafts: list[TransactionDraft]):
        now = time.time()
        self.executed += [(now, d.amount, d.payee_id) for d in drafts]

    def assess(self, drafts: list[TransactionDraft]) -> RiskReport:
        now = time.time()
        blocked, step_up = [], []
        if CUSTOMER["kyc_status"] != "Verified":
            blocked.append(f"KYC status is {CUSTOMER['kyc_status']}")
        if CUSTOMER["risk_rating"] == "High":
            step_up.append("Customer risk rating is High: every payment needs a one-time code")
        for d in drafts:
            if d.action == "paynow" and PAYNOW_DIRECTORY.get(d.payee_id.removeprefix("PN-"), ("", False))[1]:
                blocked.append(f"{d.payee_account_masked} is flagged in scam reports. This payment is blocked to protect you.")
            if d.amount > LIMITS["step_up_single"]:
                step_up.append(f"{d.payee_display}: SGD {d.amount:,.2f} is above the SGD {LIMITS['step_up_single']:,.0f} single-payment threshold")
            if d.payee_id.startswith(("P-", "B-")):
                p = payee_by_id(d.payee_id)
                paid_before = any(pid == d.payee_id for _, _, pid in self.executed)
                if p.added_days_ago * 24 < LIMITS["new_payee_hours"] and not paid_before and d.amount > LIMITS["new_payee_amount"]:
                    step_up.append(f"{p.display_name} was added in the last {LIMITS['new_payee_hours']} hours and this first payment is above SGD {LIMITS['new_payee_amount']:,.0f}")
        today = sum(a for t, a, _ in self.executed if now - t < 86_400) + sum(d.amount for d in drafts)
        if today > LIMITS["step_up_daily"]:
            step_up.append(f"Today's total would be SGD {today:,.2f}, above the SGD {LIMITS['step_up_daily']:,.0f} daily threshold")
        recent = sum(1 for t, _, _ in self.executed if now - t < 600) + len(drafts)
        if recent > LIMITS["max_payments_per_10_min"]:
            blocked.append(f"{recent} payments in 10 minutes is above the limit of {LIMITS['max_payments_per_10_min']}. Please try again later.")
        if blocked:
            return RiskReport(level="blocked", reasons=blocked + step_up)
        return RiskReport(level="step_up" if step_up else "low", reasons=step_up)
