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
from .numbers import extract_amount_spans, extract_amounts, extract_proxies, proxy_spans, show_amount

CURRENCY_WORDS = {"USD": ["usd", "us dollar", "us$"], "MYR": ["myr", "ringgit", "rm"]}
EXPECTED_RAIL = {"own_transfer": {"Internal"}, "payee_transfer": {"Internal", "FAST"},
                 "paynow": {"PayNow"}, "bill_payment": {"Bill payment"}, "card_payment": {"Card payment"}}


# Clause boundaries for `pairing`: commas/periods not inside a number, semicolons, and joining words.
_CLAUSE_BREAK = re.compile(r",(?!\d)|;|\.(?!\d)|\band\b|\bthen\b|\balso\b")


def _said(low: str, names: list[str]) -> bool:
    return any(f" {re.sub(r'[^a-z0-9 ]', ' ', n.lower()).strip()} " in low for n in names)


def payee_names(d: TransactionDraft, bank: BankView) -> list[str]:
    """Words that name this draft's destination: PayNow number, own account or saved payee names."""
    if d.action == "paynow":
        return [d.payee_id.removeprefix("PN-")]
    if d.action == "own_transfer":
        a = bank.account_by_id(d.payee_id)
        return a.aliases + [a.name]
    p = bank.payee_by_id(d.payee_id)
    return p.aliases + [p.display_name]


def _name_spans(segment: str, d: TransactionDraft, bank: BankView) -> list[tuple[int, int]]:
    if d.action == "paynow":
        proxy = d.payee_id.removeprefix("PN-")
        return [(a, b) for p, a, b in proxy_spans(segment) if p == proxy]
    norm = re.sub(r"[^a-z0-9]", " ", segment.lower())          # same length as segment
    spans = []
    for name in payee_names(d, bank):
        n = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]", " ", name.lower())).strip()
        if n:
            spans += [(m.start(), m.end()) for m in re.finditer(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", norm)]
    return spans


def _pairing(user_words: list[str], drafts: list[TransactionDraft], bank: BankView) -> list[tuple[bool, str]]:
    """Each amount must sit closer to its own payee than to another draft's payee.

    Distance is (clauses apart, characters apart), so "50 to John Tan and 500 to Mum" pairs 50 with John Tan.
    Runs per segment (transcript, each answer) and only where 2+ drafts' amounts appear together.
    A name inside a longer name of a different payee ("john" in "john lim") does not count for the shorter one.
    """
    results: list[tuple[bool, str]] = []
    for segment in user_words:
        amounts = extract_amount_spans(segment)
        here = [d for d in drafts if any(abs(v - d.amount) < 0.005 for v, _, _, _ in amounts)]
        if len(here) < 2:
            continue
        breaks = [m.start() for m in _CLAUSE_BREAK.finditer(segment.lower())]
        clause = lambda pos: sum(1 for b in breaks if b < pos)  # noqa: E731
        raw = {d.draft_id: _name_spans(segment, d, bank) for d in drafts}
        names: dict[str, list[tuple[int, int]]] = {}
        for d in drafts:
            others = [sp for o in drafts if o.payee_id != d.payee_id for sp in raw[o.draft_id]]
            names[d.draft_id] = [(a, b) for a, b in raw[d.draft_id]
                                 if not any(oa <= a and b <= ob and (ob - oa) > (b - a) for oa, ob in others)]

        def dist(span: tuple[int, int], name: tuple[int, int]) -> tuple[int, int]:
            return abs(clause(span[0]) - clause(name[0])), max(0, name[0] - span[1], span[0] - name[1])

        for d in here:
            own = names[d.draft_id]
            if not own:
                continue                      # payee named in another segment: nothing to compare here
            others = [(o, sp) for o in drafts if o.payee_id != d.payee_id for sp in names[o.draft_id]]
            spans = [(a, b) for v, _, a, b in amounts if abs(v - d.amount) < 0.005]
            best_other = None
            ok = False
            for sp in spans:
                mine = min(dist(sp, n) for n in own)
                theirs = min(((dist(sp, n), o) for o, n in others), default=None, key=lambda t: t[0])
                if theirs is None or mine <= theirs[0]:
                    ok = True
                    break
                best_other = best_other or theirs[1]
            amt = show_amount(d.amount)
            if ok:
                results.append((True, f"{d.payee_display}: amount {amt} is next to this payee in what you said"))
            else:
                results.append((False, f"Amount {amt} is next to {best_other.payee_display} in what you said, not {d.payee_display}."))
    return results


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
    add("has_drafts", drafts, f"{len(drafts)} draft(s) to audit" if drafts else "There is no payment draft to check.")

    used, by_source = Counter(), defaultdict(int)
    for d in drafts:
        tag = f"{d.payee_display}, {d.currency} {d.amount:,.2f}"
        amt = show_amount(d.amount)
        n = stated[round(d.amount, 2)] > 0
        add("amount_grounded", n, f"{tag}: amount appears in the customer's words" if n
            else f"Amount in draft ({amt}) doesn't appear in what you said.")
        used[round(d.amount, 2)] += 1
        by_source[d.source_account_id] += to_cents(d.amount)

        if d.action == "paynow":
            proxy = d.payee_id.removeprefix("PN-")
            ok = proxy in proxies and proxy in bank.paynow
            add("payee_grounded", ok, f"{tag}: PayNow ID was said by the customer" if ok
                else f"PayNow number in draft ({d.payee_account_masked}) wasn't said by you.")
        elif d.action == "own_transfer":
            a = bank.account_by_id(d.payee_id)
            ok = _said(low, a.aliases + [a.name])
            add("payee_grounded", ok, f"{tag}: destination account is named in the customer's words" if ok
                else f"Destination account in draft ({a.name}) wasn't named in what you said.")
            differ = d.payee_id != d.source_account_id
            add("own_accounts_differ", differ, f"{tag}: from and to accounts differ" if differ
                else f"From and to accounts in draft are the same ({a.name}).")
        else:
            p = bank.payee_by_id(d.payee_id)
            ok = _said(low, p.aliases + [p.display_name])
            add("payee_grounded", ok, f"{tag}: payee is named in the customer's words" if ok
                else f"Payee in draft ({p.display_name}) wasn't named in what you said.")
            kind_ok = {"payee_transfer": "person", "bill_payment": "biller", "card_payment": "card"}[d.action] == p.kind
            add("action_matches_payee", kind_ok, f"{tag}: {d.action} to a saved {p.kind}" if kind_ok
                else f"Payment type in draft ({d.action}) doesn't fit {p.display_name}, a saved {p.kind}.")

        rail_ok = d.rail in EXPECTED_RAIL[d.action]
        add("rail_matches_action", rail_ok, f"{tag}: {d.action} via {d.rail}" if rail_ok
            else f"Rail in draft ({d.rail}) doesn't fit a {d.action}.")

        if d.source_account_id != bank.default_source:
            src = bank.account_by_id(d.source_account_id)
            implicit = d.action == "own_transfer"  # "move 500 to my current" implies the other account
            ok = implicit or _said(low, src.aliases + [src.name])
            add("source_grounded", ok, f"{tag}: non-default source account {src.name} was chosen by the customer" if ok
                else f"Source account in draft ({src.name}) wasn't chosen by you.")

        ok = d.currency == "SGD" or _said(low, CURRENCY_WORDS.get(d.currency, [d.currency]))
        add("currency_grounded", ok, f"{tag}: currency {d.currency}" if ok
            else f"Currency in draft ({d.currency}) wasn't said by you.")

    for amount, n in used.items():
        if not stated[amount]:
            continue                      # never said at all: amount_grounded already fails for it
        ok = n <= stated[amount]
        add("no_extra_drafts", ok, f"SGD {amount:,.2f} used by {n} draft(s), stated {stated[amount]} time(s)" if ok
            else f"Amount {show_amount(amount)} is used by {n} drafts but you said it {stated[amount]} time{'s' if stated[amount] != 1 else ''}.")

    for acc_id, total in by_source.items():
        a = bank.account_by_id(acc_id)
        bal = bank.balances_cents.get(acc_id, 0)
        ok = total <= bal
        add("within_balance", ok, f"{a.name}: total {from_cents(total):,.2f} vs balance {from_cents(bal):,.2f}" if ok
            else f"Total from {a.name} ({from_cents(total):,.2f}) is more than its balance ({from_cents(bal):,.2f}).")

    for ok, detail in _pairing(user_words, drafts, bank):
        add("pairing", ok, detail)

    return ValidationReport(passed=all(c.passed for c in checks), checks=checks)
