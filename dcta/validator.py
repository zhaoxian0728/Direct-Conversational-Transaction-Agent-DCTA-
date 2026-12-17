"""Validation Agent: an independent, read-only auditor.

It shares no code path with the LLM. It receives only (a) the customer's own words and
(b) the final drafts, and checks that every draft is grounded in those words. Any failed
check freezes the session: nothing can be confirmed or signed.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from .bank import BankView
from .models import Check, TransactionDraft, ValidationReport
from .money import from_cents, to_cents
from .numbers import extract_amounts, extract_proxies

CURRENCY_WORDS = {"USD": ["usd", "us dollar", "us$"], "MYR": ["myr", "ringgit", "rm"]}
EXPECTED_RAIL = {"own_transfer": {"Internal"}, "payee_transfer": {"Internal", "FAST"},
                 "paynow": {"PayNow"}, "bill_payment": {"Bill payment"}, "card_payment": {"Card payment"}}


def _said(low: str, names: list[str]) -> bool:
    return any(f" {re.sub(r'[^a-z0-9 ]', ' ', n.lower()).strip()} " in low for n in names)


def validate(user_words: list[str], drafts: list[TransactionDraft], bank: BankView) -> ValidationReport:
    """`bank` is the customer's read-only data; its balances are what `within_balance` checks against."""
    text = "\n".join(user_words)
    low = " " + re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", text.lower())) + " "
    stated = Counter(round(v, 2) for v, _ in extract_amounts(text))
    proxies = set(extract_proxies(text))
    checks: list[Check] = []
    add = lambda name, ok, detail: checks.append(Check(name=name, passed=bool(ok), detail=detail))  # noqa: E731

    kyc = bank.customer["kyc_status"]
    add("kyc", kyc == "Verified", f"Customer KYC status is {kyc}")
    add("has_drafts", drafts, f"{len(drafts)} draft(s) to audit")

    used, by_source = Counter(), defaultdict(int)
    for d in drafts:
        tag = f"{d.payee_display}, {d.currency} {d.amount:,.2f}"
        n = stated[round(d.amount, 2)] > 0
        add("amount_grounded", n, f"{tag}: amount {'appears' if n else 'does NOT appear'} in the customer's words")
        used[round(d.amount, 2)] += 1
        by_source[d.source_account_id] += to_cents(d.amount)

        if d.action == "paynow":
            proxy = d.payee_id.removeprefix("PN-")
            ok = proxy in proxies and proxy in bank.paynow
            add("payee_grounded", ok, f"{tag}: PayNow ID {'was' if ok else 'was NOT'} said by the customer")
        elif d.action == "own_transfer":
            a = bank.account_by_id(d.payee_id)
            ok = _said(low, a.aliases + [a.name])
            add("payee_grounded", ok, f"{tag}: destination account {'is' if ok else 'is NOT'} named in the customer's words")
            add("own_accounts_differ", d.payee_id != d.source_account_id, f"{tag}: from and to accounts differ")
        else:
            p = bank.payee_by_id(d.payee_id)
            ok = _said(low, p.aliases + [p.display_name])
            add("payee_grounded", ok, f"{tag}: payee {'is' if ok else 'is NOT'} named in the customer's words")
            kind_ok = {"payee_transfer": "person", "bill_payment": "biller", "card_payment": "card"}[d.action] == p.kind
            add("action_matches_payee", kind_ok, f"{tag}: {d.action} to a saved {p.kind}")

        add("rail_matches_action", d.rail in EXPECTED_RAIL[d.action], f"{tag}: {d.action} via {d.rail}")

        if d.source_account_id != bank.default_source:
            src = bank.account_by_id(d.source_account_id)
            implicit = d.action == "own_transfer"  # "move 500 to my current" implies the other account
            ok = implicit or _said(low, src.aliases + [src.name])
            add("source_grounded", ok, f"{tag}: non-default source account {src.name} {'was' if ok else 'was NOT'} chosen by the customer")

        ok = d.currency == "SGD" or _said(low, CURRENCY_WORDS.get(d.currency, [d.currency]))
        add("currency_grounded", ok, f"{tag}: currency {d.currency}")

    for amount, n in used.items():
        add("no_extra_drafts", n <= stated[amount], f"SGD {amount:,.2f} used by {n} draft(s), stated {stated[amount]} time(s)")

    for acc_id, total in by_source.items():
        a = bank.account_by_id(acc_id)
        bal = bank.balances_cents.get(acc_id, 0)
        add("within_balance", total <= bal, f"{a.name}: total {from_cents(total):,.2f} vs balance {from_cents(bal):,.2f}")

    return ValidationReport(passed=all(c.passed for c in checks), checks=checks)
