"""Deterministic resolution of parsed intents into drafts, or into clarifying questions.

The parser only names things ("John", "my savings", "9123 4567"); this module maps names to
real ids using the customer's own data. A name that matches several entries, or none, becomes
a question, never a guess.
"""
from __future__ import annotations

import re
import uuid
from collections.abc import Collection

from .bank import BankView
from .models import Account, Clarification, ParsedIntent, Payee, TransactionDraft
from .money import display, to_cents
from .newpayee import (BANKS, PAYNOW_BANK, account_payee_id, account_problem, aliases_for, bank_in, classify_number,
                       clean_name, masked_account, masked_destination, name_problem, near_distance, NUMBER_PROBLEM)
from .numbers import extract_amounts, extract_proxies, is_bare_small_word_amount, normalise_proxy
from .paynow import display_proxy, format_problem

# If a bare spoken amount ("fifty") is this many times smaller than what the customer usually
# sends that payee, ask whether they meant thousands. Open (docs/10): illustrative threshold.
# "Usually" = median of the payee's last HISTORY_N payments (the data get_payee_history returns).
MAGNITUDE_GAP = 20
KIND_FOR_ACTION = {"payee_transfer": "person", "bill_payment": "biller", "card_payment": "card"}
ACTION_FOR_KIND = {"person": "payee_transfer", "biller": "bill_payment", "card": "card_payment"}
# Fixed options for a payee name that isn't saved (owner decision). Picking "Add as new payee" turns that payment
# into an add_payee draft only; the customer asks again to pay once the payee is saved.
ADD_PAYEE_OPTION = "Add as new payee"
PAYNOW_OPTION = "Pay by PayNow"
NEAR_MAX_OPTIONS = 3
# F3 (docs/10, 2026-12-20): "Save <Name> for next time?" answers. Fixed text; the page adds the sub-lines.
SAVE_YES_PREFIX = "Yes, save "
SAVE_NO = "No, just this once"


def _norm(s: str) -> str:
    s = re.sub(r"\s+", " ", re.sub(r"[^a-z ]", " ", s.lower())).strip()
    return re.sub(r"^(?:to\s+)?(?:my|the)\s+", "", s)


def _matches(name: str, aliases: list[str], display: str) -> bool:
    n = _norm(name)
    return bool(n) and (n in aliases or f"my {n}" in aliases or n == _norm(display) or n in [_norm(a) for a in aliases])


def payee_option(p: Payee) -> str:
    return f"{p.display_name} ({p.bank} {p.account_masked})"


def account_option(a: Account) -> str:
    return f"{a.name} ({a.masked})"


def paynow_display(proxy: str) -> str:
    return display_proxy(proxy)


def near_misses(name: str, payees: list[Payee], action: str) -> list[Payee]:
    """Saved payees whose name is within edit distance 2 of what was heard ("Jaden" -> "Jayden"), closest first.
    Same-kind payees first, as for exact matches."""
    scored = [(d, p) for p in payees if (d := near_distance(name, p.aliases + [p.display_name])) is not None]
    same = [(d, p) for d, p in scored if p.kind == KIND_FOR_ACTION.get(action)]
    scored = sorted(same or scored, key=lambda t: t[0])
    return [p for _, p in scored[:NEAR_MAX_OPTIONS]]


def save_yes(name: str) -> str:
    return f"{SAVE_YES_PREFIX}{name}"


def converted_to_add(intents: list[ParsedIntent], answers: dict[str, str]) -> list[str]:
    """Names of payments the customer turned into "add a new payee" (nothing is paid to them in this request)."""
    return [clean_name(it.payee_name) for i, it in enumerate(intents)
            if it.action != "add_payee" and (answers.get(f"c{i}-payee") == ADD_PAYEE_OPTION
                                             or answers.get(f"c{i}-save", "").startswith(SAVE_YES_PREFIX))]


def _person_name(intent: ParsedIntent, action: str) -> bool:
    return action in ("payee_transfer", "paynow") and bool(intent.payee_name) and not re.search(r"\b(?:bill|card)s?\b", intent.payee_name, re.I)


def _implausibly_small(amount_text: str, amount: float, payee: Payee, bank: BankView) -> bool:
    """A bare number word at least MAGNITUDE_GAP times below the payee's typical amount."""
    if not is_bare_small_word_amount(amount_text):
        return False
    return bank.typical_cents(payee.payee_id) >= to_cents(round(amount, 2)) * MAGNITUDE_GAP


def _new_draft(**kw) -> TransactionDraft:
    return TransactionDraft(draft_id=f"D-{uuid.uuid4().hex[:8]}", **kw)


def resolve(intents: list[ParsedIntent], answers: dict[str, str], bank: BankView,
            typed_answers: Collection[str] = ()) -> tuple[list[TransactionDraft], list[Clarification]]:
    """`answers`: click answers by clarification_id. `typed_answers`: ids the customer answered by typing
    (those answers are already in the re-parsed intents). A typed reply to the amount question counts as
    the customer's confirmation, so the 50 vs 50,000 question is not asked again for that intent."""
    accounts, payees, paynow = bank.accounts, bank.payees, bank.paynow
    drafts: list[TransactionDraft] = []
    questions: list[Clarification] = []

    for i, intent in enumerate(intents):
        asked_before = len(questions)
        def ask(field: str, q: str, opts: list[str], key: str | None = None) -> Clarification:
            c = Clarification(clarification_id=f"c{i}-{key or field}", intent_index=i, field=field, question=q, options=opts)
            questions.append(c)
            return c

        if answers.get(f"c{i}-other") == "Drop this payment":
            continue

        # ---------- destination ----------
        dest_payee: Payee | None = None
        dest_account: Account | None = None
        proxy: str | None = None
        one_time: dict | None = None          # F3: pay someone who isn't saved, once
        action = intent.action
        picked = answers.get(f"c{i}-payee")
        unsaved = (picked is None and not intent.payee_ref and _person_name(intent, action)
                   and not any(_matches(intent.payee_name, p.aliases, p.display_name) for p in payees)
                   and (action == "payee_transfer" or intent.payee_name))
        if unsaved:
            step = _unsaved(i, intent, answers, bank, ask)
            if step and step.get("add"):
                action, intent = "add_payee", step["add"]
            elif step and step.get("pay"):
                one_time = step["pay"]
                action = "paynow" if one_time.get("proxy") else "account_transfer"
        if picked == ADD_PAYEE_OPTION:
            action = "add_payee"
        elif picked == PAYNOW_OPTION and action != "add_payee":
            action = "paynow"

        if action == "add_payee":
            new = _new_payee(i, intent, answers, bank, ask)
            if len(questions) == asked_before and new:
                drafts.append(_new_draft(
                    action="add_payee", rail="Payee setup", payee_id=f"P-N-{uuid.uuid4().hex[:8].upper()}",
                    payee_display=new["name"], payee_account_masked=masked_destination(new), amount=0.0, currency="SGD",
                    source_account_id=bank.default_source, source_account=account_option(bank.account_by_id(bank.default_source)),
                    reference=None, heard_payee=intent.payee_name or new["name"], heard_amount="", new_payee=new))
            continue

        if unsaved and one_time is None:
            pass                                       # a question about the number, the bank or saving is open
        elif one_time:
            proxy = one_time.get("proxy")
        elif action == "paynow":
            key = "proxy" if picked == PAYNOW_OPTION else "payee"
            typed = answers.get(f"c{i}-{key}") if key == "proxy" else (picked if picked not in (None, PAYNOW_OPTION) else None)
            proxy = normalise_proxy(typed or intent.paynow_proxy or "")
            if not proxy:
                found = extract_proxies(intent.payee_name or "")
                proxy = found[0] if found else ""
            problem = format_problem(proxy) if proxy else None
            if not proxy:
                ask("payee", "Which mobile number, NRIC/FIN, UEN or VPA should I PayNow to?", [], key)
            elif problem:
                ask("payee", problem, [], key)
                proxy = None
            elif proxy not in paynow:
                ask("payee", f"{paynow_display(proxy)} isn't registered with PayNow. Please say the number again.", [], key)
                proxy = None
        else:
            cid = f"c{i}-payee"
            if cid in answers:
                dest_payee = next((p for p in payees if payee_option(p) == answers[cid]), None)
                dest_account = next((a for a in accounts if account_option(a) == answers[cid]), None)
            if not (dest_payee or dest_account) and intent.payee_ref:
                # A ref the parser got from a lookup tool. Re-checked here: it must be one of this
                # customer's own entries, and the Validation Agent still checks it was named.
                if action == "own_transfer":
                    dest_account = next((a for a in accounts if a.account_id == intent.payee_ref), None)
                else:
                    dest_payee = next((p for p in payees if p.payee_id == intent.payee_ref), None)
            if not (dest_payee or dest_account):
                if action == "own_transfer":
                    accts = [a for a in accounts if _matches(intent.payee_name, a.aliases, a.name)]
                    if len(accts) == 1:
                        dest_account = accts[0]
                    else:
                        # several matches: only those; none: the customer's own accounts (never the payee list)
                        ask("payee", "Which of your accounts should receive this?", [account_option(a) for a in (accts or accounts)])
                else:
                    cands = [p for p in payees if _matches(intent.payee_name, p.aliases, p.display_name)]
                    same_kind = [p for p in cands if p.kind == KIND_FOR_ACTION[action]]
                    cands = same_kind or cands
                    if len(cands) == 1:
                        dest_payee = cands[0]
                    elif cands:
                        # Options are only the payees that match what was heard (never the whole payee list).
                        ask("payee", f"You have {len(cands)} saved payees called '{intent.payee_name}'. Which one?",
                            [payee_option(p) for p in cands])
                    elif intent.payee_name:
                        # A bill or card name that isn't saved (a person's name goes through `_unsaved`).
                        near = near_misses(intent.payee_name, payees, action)
                        if near:
                            names = " or ".join(p.display_name for p in near)
                            ask("payee", f"I couldn't find '{intent.payee_name}'. Did you mean {names}?", [payee_option(p) for p in near])
                        else:
                            ask("payee", f"I couldn't find '{intent.payee_name}' in your saved payees. Who should receive this?", [])
                    else:
                        ask("payee", "Who should receive this payment?", [])
            if dest_payee:
                action = ACTION_FOR_KIND[dest_payee.kind]   # the saved payee's type decides the rail
            elif dest_account:
                action = "own_transfer"

        # ---------- source account ----------
        source: Account | None = None
        sid = f"c{i}-source"
        if sid in answers:
            source = next((a for a in accounts if account_option(a) == answers[sid]), None)
        elif intent.from_account_ref and any(a.account_id == intent.from_account_ref for a in accounts):
            source = bank.account_by_id(intent.from_account_ref)
        elif intent.from_account:
            srcs = [a for a in accounts if _matches(intent.from_account, a.aliases, a.name)]
            if len(srcs) == 1:
                source = srcs[0]
            else:
                ask("source", f"Which account should I pay from? (I heard '{intent.from_account}')", [account_option(a) for a in accounts])
        else:
            source = bank.account_by_id(bank.default_source)
            if dest_account and dest_account.account_id == source.account_id:
                source = next(a for a in accounts if a.account_id != dest_account.account_id)

        # ---------- amount ----------
        amount, heard_amount = intent.amount, intent.amount_text
        aid = f"c{i}-amount"
        dest_name = (clean_name(intent.payee_name) if one_time else dest_payee.display_name if dest_payee
                     else (dest_account.name if dest_account else (paynow_display(proxy) if proxy else intent.payee_name or "this payee")))
        if aid in answers:
            parsed = extract_amounts(answers[aid])
            amount, heard_amount = (parsed[0][0], answers[aid]) if parsed else (None, "")
            if amount is None:
                ask("amount", f"Sorry, I didn't catch an amount. How much should I send to {dest_name}?", [])
        elif amount is None or amount <= 0:
            ask("amount", f"How much should I send to {dest_name}?", [])
        elif dest_payee and aid not in typed_answers and _implausibly_small(intent.amount_text, amount, dest_payee, bank):
            typical = bank.typical_cents(dest_payee.payee_id)
            ask("amount", f"You said '{intent.amount_text}'. You usually send {dest_payee.display_name} about {display(typical, whole=True)}. Which amount did you mean?",
                [display(to_cents(amount)), display(to_cents(amount) * 1000)])

        # ---------- parser-flagged ambiguity ----------
        oid = f"c{i}-other"
        if intent.ambiguity and len(questions) == asked_before and oid not in answers and not any(k.startswith(f"c{i}-") for k in answers):
            ask("other", intent.ambiguity, [f"Send {display(to_cents(amount))} to {dest_name}" if amount else "Continue", "Drop this payment"])

        if len(questions) > asked_before:
            continue

        # ---------- build the draft ----------
        common = dict(amount=round(amount, 2), currency=intent.currency or "SGD",
                      source_account_id=source.account_id, source_account=account_option(source),
                      reference=intent.reference, heard_payee=intent.payee_name or (intent.paynow_proxy or ""), heard_amount=heard_amount)
        if one_time and action == "account_transfer":
            bank_name, digits = one_time["bank"], one_time["account"]
            drafts.append(_new_draft(action="account_transfer", rail="Internal" if bank_name == "VoicePay" else "FAST",
                                     payee_id=account_payee_id(bank_name, digits), payee_display=one_time["name"],
                                     payee_account_masked=masked_account(bank_name, digits), one_time=True,
                                     recipient={"bank": bank_name, "account": digits}, **common))
        elif one_time:
            drafts.append(_new_draft(action="paynow", rail="PayNow", payee_id=f"PN-{proxy}", payee_display=one_time["name"],
                                     payee_account_masked=paynow_display(proxy), one_time=True, recipient={"proxy": proxy},
                                     registered_name=paynow[proxy][0], **common))
        elif action == "paynow":
            drafts.append(_new_draft(action="paynow", rail="PayNow", payee_id=f"PN-{proxy}",
                                     payee_display=f"{paynow[proxy][0]} (PayNow)", payee_account_masked=paynow_display(proxy), **common))
        elif dest_account:
            drafts.append(_new_draft(action="own_transfer", rail="Internal", payee_id=dest_account.account_id,
                                     payee_display=dest_account.name, payee_account_masked=dest_account.masked, **common))
        else:
            rail = ({"biller": "Bill payment", "card": "Card payment"}.get(dest_payee.kind)
                    or ("PayNow" if dest_payee.paynow_proxy else "Internal" if dest_payee.bank == "VoicePay" else "FAST"))
            masked = dest_payee.account_masked if dest_payee.paynow_proxy else f"{dest_payee.bank} {dest_payee.account_masked}"
            drafts.append(_new_draft(action=action, rail=rail, payee_id=dest_payee.payee_id, payee_display=dest_payee.display_name,
                                     payee_account_masked=masked, **common))
    return drafts, questions


def _new_payee(i: int, intent: ParsedIntent, answers: dict[str, str], bank: BankView, ask) -> dict[str, str] | None:
    """The new payee's details, or None after asking for what is missing or malformed (one question at a time).

    Needs a name, and either a demo bank + account number or a valid, registered PayNow proxy. A name that is
    already a saved payee's name is asked again (two payees answering to "Mum" would make every later request
    ambiguous). A scam-flagged proxy is not refused here: risk blocks it, so the reason is shown.
    """
    name = clean_name(intent.payee_name)
    if name_problem(name):
        ask("new_payee", "What name should I save the new payee under?", [], "new_payee_name")
        return None
    taken = {a.lower() for p in bank.payees for a in p.aliases + [p.display_name]}
    if any(a in taken for a in aliases_for(name)[:1]):
        ask("new_payee", f"You already have a saved payee called '{name}'. What name should I use for the new one?", [], "new_payee_name")
        return None
    proxy = normalise_proxy(intent.paynow_proxy or "")
    if proxy:
        if (problem := format_problem(proxy)):
            ask("new_payee", problem, [])
            return None
        if proxy not in bank.paynow:
            ask("new_payee", f"{display_proxy(proxy)} isn't registered with PayNow. Please say it again.", [])
            return None
        return {"name": name, "bank": PAYNOW_BANK, "proxy": proxy}
    account = intent.new_payee_account
    if not account:
        ask("new_payee", f"Which bank and account number, or PayNow number, should I save for {name}?", [])
        return None
    if (problem := account_problem(account)):
        ask("new_payee", problem, [])
        return None
    picked = answers.get(f"c{i}-bank")
    bank_name = picked if picked in BANKS else bank_in(intent.new_payee_bank or "")
    if not bank_name:
        ask("new_payee", f"Which bank is {name}'s account with?", list(BANKS), "bank")
        return None
    return {"name": name, "bank": bank_name, "account": re.sub(r"\D", "", account)}


def _unsaved(i: int, intent: ParsedIntent, answers: dict[str, str], bank: BankView, ask) -> dict | None:
    """A person's name that isn't a saved payee (docs/10, 2026-12-20). One step at a time:

    1. the number card (PayNow number or bank account) unless the request already gave one;
    2. the bank, only for an account number nobody gave a bank for;
    3. "Save <Name> for next time?".
    Returns {"pay": recipient} for "No, just this once", {"add": intent} for "Yes" (the add-payee path takes over),
    or None after asking. The number and bank come from fixed UI (`c<i>-number`, `c<i>-bank`) or from the request.
    """
    name = clean_name(intent.payee_name)
    cid = f"c{i}-payee"

    def number_card(problem: str | None = None, prefill: str | None = None) -> None:
        near = near_misses(intent.payee_name, bank.payees, "payee_transfer")
        q = ask("pay_number", f"What's {name}'s PayNow number or bank account number? Type or paste it, or tap the mic.",
                [payee_option(p) for p in near], "payee")
        q.kind, q.alert, q.name, q.problem, q.prefill = "number_card", f"{name} isn't one of your saved payees.", name, problem, prefill

    typed = answers.get(f"c{i}-number")
    raw = typed if typed is not None else (intent.paynow_proxy or intent.new_payee_account or "")
    if not raw.strip():
        number_card()
        return None
    prefill = None if typed is not None else raw
    found = classify_number(raw)
    if found["problem"] or found["type"] is None:
        number_card(found["problem"] or NUMBER_PROBLEM, raw)
        return None
    value, registered, bank_name = found["value"], None, None
    if found["type"] == "account":
        bank_name = answers.get(f"c{i}-bank")
        bank_name = bank_name if bank_name in BANKS else bank_in(intent.new_payee_bank or "")
        if not bank_name:
            ask("new_payee", f"Which bank is {name}'s account with?", list(BANKS), "bank")
            return None
    else:
        if value not in bank.paynow:
            number_card(f"{display_proxy(value)} isn't registered with PayNow. Check the number and try again.", raw)
            return None
        registered = bank.paynow[value][0]
    choice = answers.get(f"c{i}-save")
    if choice is None:
        q = ask("save_choice", f"Do you want to save {name} for next time?", [save_yes(name), SAVE_NO], "save")
        q.kind, q.name = "save_choice", name
        q.info = f"PayNow found this number: {registered}" if registered else None
        return None
    if choice == SAVE_NO:
        rec = {"name": name, "registered": registered}
        return {"pay": {**rec, "proxy": value} if registered else {**rec, "bank": bank_name, "account": value}}
    # "Yes": the add-payee path (F4 replaces it with the Save payee card)
    update = {"action": "add_payee", "payee_name": name,
              "paynow_proxy": value if registered else None,
              "new_payee_account": None if registered else value,
              "new_payee_bank": bank_name}
    return {"add": intent.model_copy(update=update)}
