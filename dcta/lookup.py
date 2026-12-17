"""Read-only lookup tools the parser can call to find the customer's own data.

The parser starts knowing nothing about the customer. When it hears "John" it calls
search_payees("John") and gets back masked references; it never sees balances, full account
numbers or any tool that can change anything. Results are references (payee_ref / account_ref)
that the deterministic resolver checks again before anything is drafted.
"""
from __future__ import annotations

import re

from .bank import BankView
from .numbers import normalise_proxy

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
        "description": "Check whether a mobile number, NRIC/FIN or UEN is registered for PayNow and get the masked registered name.",
        "input_schema": {"type": "object", "properties": {"proxy": {"type": "string", "description": "Number or ID exactly as the customer said it"}},
                         "required": ["proxy"], "additionalProperties": False},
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
    p = normalise_proxy(proxy)
    if p not in bank.paynow:
        return {"proxy": p, "registered": False}
    return {"proxy": p, "registered": True, "registered_name": bank.paynow[p][0]}


def run_tool(name: str, args: dict, bank: BankView) -> dict:
    if name == "list_my_accounts":
        return list_my_accounts(bank)
    if name == "search_payees" and isinstance(args.get("name"), str):
        return search_payees(bank, args["name"])
    if name == "lookup_paynow" and isinstance(args.get("proxy"), str):
        return lookup_paynow(bank, args["proxy"])
    return {"error": f"unknown tool or bad arguments: {name}"}
