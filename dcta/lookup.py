"""Read-only lookup tools the parser can call to find the customer's own data.

The parser starts knowing nothing about the customer. When it hears "John" it calls
search_payees("John") and gets back masked references; it never sees balances, full account
numbers or any tool that can change anything. Results are references (payee_ref / account_ref)
that the deterministic resolver checks again before anything is drafted.
"""
from __future__ import annotations

import re

from .bank import BankView
from .money import fmt
from .numbers import normalise_proxy
from .paynow import classify, format_problem, mask_nric

TOOLS = [
    {
        "name": "list_my_accounts",
        "description": "List the customer's own deposit accounts (name and masked number). Use when the customer mentions moving money between their own accounts or names a source account.",
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "search_payees",
        "description": "Search the customer's saved payees, billers and VoicePay credit cards by the name the customer used (e.g. 'John', 'SP', 'credit card'). Returns every match; more than one match means you must flag an ambiguity rather than pick one.",
        "input_schema": {"type": "object", "properties": {"name": {"type": "string", "description": "Name or nickname as the customer said it"}},
                         "required": ["name"], "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "lookup_paynow",
        "description": "Check a PayNow proxy (Singapore mobile number, NRIC/FIN, UEN or VPA like name@vpay): its type, whether its format is valid (NRIC/FIN check letter, UEN shape, VPA bank), whether it is registered, and the masked registered name. NRIC/FIN comes back masked.",
        "input_schema": {"type": "object", "properties": {"proxy": {"type": "string", "description": "Number, ID or VPA exactly as the customer said it"}},
                         "required": ["proxy"], "additionalProperties": False},
        "strict": True,
    },
    {
        "name": "get_payee_history",
        "description": "Recent amounts the customer paid to one saved payee, biller or card (newest first) and the typical amount. Use a payee_ref returned by search_payees. Never use history to fill in an amount the customer did not say.",
        "input_schema": {"type": "object", "properties": {"payee_ref": {"type": "string", "description": "payee_ref from search_payees"}},
                         "required": ["payee_ref"], "additionalProperties": False},
        "strict": True,
    },
]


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


def get_payee_history(bank: BankView, payee_ref: str) -> dict:
    """Amounts only (2-decimal strings), for this customer's own payees; anything else is an error."""
    if not any(p.payee_id == payee_ref for p in bank.payees):
        return {"error": f"no saved payee with payee_ref {payee_ref!r}"}
    return {"payee_ref": payee_ref,
            "last_amounts": [fmt(c) for c in bank.history.get(payee_ref, [])],
            "typical_amount": fmt(bank.typical_cents(payee_ref))}


def run_tool(name: str, args: dict, bank: BankView) -> dict:
    """Run one read-only tool. Never raises: errors come back as {"error": ...} for the model to see."""
    try:
        if name == "list_my_accounts":
            return list_my_accounts(bank)
        if name == "search_payees" and isinstance(args.get("name"), str):
            return search_payees(bank, args["name"])
        if name == "lookup_paynow" and isinstance(args.get("proxy"), str):
            return lookup_paynow(bank, args["proxy"])
        if name == "get_payee_history" and isinstance(args.get("payee_ref"), str):
            return get_payee_history(bank, args["payee_ref"])
    except Exception as e:  # a broken tool must not crash the loop; the model gets an error result
        return {"error": f"tool {name} failed: {type(e).__name__}"}
    return {"error": f"unknown tool or bad arguments: {name}"}
