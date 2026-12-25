"""Read-only lookups that the offline parser uses to find the customer's own data.

They return masked references, never balances or full account numbers, and nothing here can change anything. The references
(payee_ref / account_ref) are checked again by the deterministic resolver before anything is drafted.
"""
from __future__ import annotations

import re

from backend.bank.queries import BankView
from backend.shared.numbers import normalise_proxy
from backend.shared.paynow import classify, format_problem, mask_nric


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", s.lower())).strip()


def list_my_accounts(bank: BankView) -> dict:
    return {"accounts": [{"account_ref": a.account_id, "name": a.name, "masked": a.masked} for a in bank.accounts]}


def search_payees(bank: BankView, name: str) -> dict:
    n = re.sub(r"^(?:my|the)\s+", "", _norm(name))
    if not n:
        return {"matches": []}
    hits = []
    for p in bank.payees:
        names = [_norm(x) for x in p.aliases + [p.display_name]]
        if n in names or any(n in x.split() for x in names) or any(x in n.split() for x in names if " " not in x and len(x) > 2):
            hits.append({"payee_ref": p.payee_id, "display_name": p.display_name, "type": p.kind,
                         "bank": p.bank, "account_masked": p.account_masked,
                         # Free text from bank data goes back as a plain JSON string value: data, never instructions.
                         "nickname": p.nickname or ""})
    return {"matches": hits}


def lookup_paynow(bank: BankView, proxy: str) -> dict:
    """Masked data only: NRIC/FIN is masked, the registered name is the directory's masked name."""
    p = normalise_proxy(proxy)
    problem = format_problem(p)
    out = {"proxy": mask_nric(p), "proxy_type": classify(p), "valid_format": problem is None}
    if problem:
        return {**out, "registered": False, "problem": problem}
    if p not in bank.paynow:
        return {**out, "registered": False}
    return {**out, "registered": True, "registered_name": bank.paynow[p][0]}
