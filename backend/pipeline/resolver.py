"""Deterministic resolution of parsed intents into drafts, or into clarifying questions.

The parser only names things ("John", "my savings", "9123 4567"); this module maps names to
real ids using the customer's own data. A name that matches several entries, or none, becomes
a question, never a guess.
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Collection

from backend.bank.new_payee import (
    BANKS,
    KINDS,
    NOT_ON_PAYNOW,
    NUMBER_PROBLEM,
    PAYNOW_BANK,
    account_payee_id,
    account_problem,
    aliases_for,
    bank_in,
    card_field_problems,
    classify_number,
    classify_said,
    clean_name,
    kind_for,
    masked_account,
    masked_destination,
    name_problem,
    name_warning,
    near_distance,
    normalise_card_values,
    registered_line,
)
from backend.bank.queries import BankView
from backend.shared.models import Account, CheckedIntent, Clarification, ParsedIntent, Payee, SpokenIntent, TransactionDraft
from backend.shared.money import display, to_cents
from backend.shared.name_rule import exact_matches
from backend.shared.numbers import extract_amounts, extract_proxies, is_bare_small_word_amount, normalise_proxy
from backend.shared.paynow import classify, display_proxy, format_problem

# If a bare spoken amount ("fifty") is this many times smaller than what the customer usually
# sends that payee, ask whether they meant thousands. Open (docs/10): illustrative threshold.
# "Usually" = median of the payee's last HISTORY_N payments.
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
SKIP_OPTION = "Drop this payment"          # the answer; the button's own text is written per payment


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
            if it.action != "add_payee" and answers.get(f"c{i}-payee") == ADD_PAYEE_OPTION]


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
            typed_answers: Collection[str] = (), owners: dict[str, int] | None = None) -> tuple[list[TransactionDraft], list[Clarification]]:
    """`answers`: click answers by clarification_id. `typed_answers`: ids the customer answered by typing
    (those answers are already in the re-parsed intents). A typed reply to the amount question counts as
    the customer's confirmation, so the 50 vs 50,000 question is not asked again for that intent.
    `owners` (pipeline v3) is filled in for the caller: draft_id -> the payment number it belongs to."""
    accounts, payees, paynow = bank.accounts, bank.payees, bank.paynow
    drafts: list[TransactionDraft] = []
    questions: list[Clarification] = []

    for i, intent in enumerate(intents):
        asked_before = len(questions)
        def ask(field: str, q: str, opts: list[str], key: str | None = None) -> Clarification:
            c = Clarification(clarification_id=f"c{i}-{key or field}", intent_index=i, field=field, question=q, options=opts)
            questions.append(c)
            return c

        if answers.get(f"c{i}-other") == SKIP_OPTION:
            continue

        if isinstance(intent, CheckedIntent):          # pipeline v3: the parser check has settled names and amounts
            made = _checked_payment(i, intents, answers, bank, ask)
            drafts += made
            if owners is not None:
                owners.update({d.draft_id: intent.n for d in made})
            continue

        # ---------- destination ----------
        dest_payee: Payee | None = None
        dest_account: Account | None = None
        proxy: str | None = None
        one_time: dict | None = None          # F3: pay someone who isn't saved, once
        pending_add: TransactionDraft | None = None   # F4: add_payee draft that goes before this payment
        action = intent.action
        picked = answers.get(f"c{i}-payee")
        unsaved = (picked is None and not intent.payee_ref and _person_name(intent, action)
                   and not any(_matches(intent.payee_name, p.aliases, p.display_name) for p in payees)
                   and (action == "payee_transfer" or intent.payee_name))
        # "paynow 50 to 8123 4000": a number and no name. It goes straight through when it can be used, else the number card opens.
        # So does a saved name with a PayNow number.
        number_only = (picked is None and action == "paynow" and not unsaved
                       and bool(intent.paynow_proxy or intent.new_payee_account or isinstance(intent, SpokenIntent) or f"c{i}-number" in answers))
        unsaved = unsaved or number_only
        if unsaved:
            step = _unsaved(i, intent, answers, bank, ask)
            if step and step.get("new"):                # F4: saved on the Save payee card; the payment follows in the same payload
                pending_add = _add_draft(step["new"], bank, intent.payee_name or "")
                dest_payee = bank.with_new_payees([pending_add]).payee_by_id(pending_add.payee_id)
                action = ACTION_FOR_KIND[dest_payee.kind]
            elif step and step.get("pay"):
                one_time = _with_name(step["pay"])
                action = "paynow" if step["pay"].get("proxy") else "account_transfer"
                proxy = step["pay"].get("proxy")
        if picked == ADD_PAYEE_OPTION:
            action = "add_payee"
        elif picked == PAYNOW_OPTION and action != "add_payee":
            action = "paynow"

        if action == "add_payee":
            new = _new_payee(i, intent, answers, bank, ask)
            if len(questions) == asked_before and new:
                drafts.append(_add_draft(new, bank, intent.payee_name or new["name"]))
            continue

        if pending_add is not None:
            pass                                       # F4: the destination is the payee this payload saves
        elif unsaved:
            pass                                       # settled above, or a question about the number, the bank or saving is open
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
                ask("payee", NOT_ON_PAYNOW, [], key)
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
        dest_name = (one_time["name"] if one_time else dest_payee.display_name if dest_payee
                     else (dest_account.name if dest_account else (paynow_display(proxy) if proxy else intent.payee_name or "this payee")))
        if aid in answers:
            parsed = extract_amounts(answers[aid])
            amount, heard_amount = (parsed[0][0], answers[aid]) if parsed else (None, "")
            if amount is None:
                ask("amount", f"Sorry, I didn't catch an amount. How much should I send to {dest_name}?", [])
        elif amount is None or amount <= 0:
            ask("amount", f"How much should I send to {dest_name}?", [])
        elif dest_payee and pending_add is None and aid not in typed_answers and _implausibly_small(intent.amount_text, amount, dest_payee, bank):
            typical = bank.typical_cents(dest_payee.payee_id)
            ask("amount", f"You said '{intent.amount_text}'. You usually send {dest_payee.display_name} about {display(typical, whole=True)}. Which amount did you mean?",
                [display(to_cents(amount)), display(to_cents(amount) * 1000)])

        # ---------- parser-flagged ambiguity ----------
        oid = f"c{i}-other"
        if intent.ambiguity and len(questions) == asked_before and oid not in answers and not any(k.startswith(f"c{i}-") for k in answers):
            ask("other", intent.ambiguity, [f"Send {display(to_cents(amount))} to {dest_name}" if amount else "Continue", SKIP_OPTION])

        if len(questions) > asked_before:
            continue

        # ---------- build the draft ----------
        common = dict(amount=round(amount, 2), currency=intent.currency or "SGD",
                      source_account_id=source.account_id, source_account=account_option(source),
                      reference=intent.reference, heard_payee=intent.payee_name or proxy or (one_time or {}).get("name", ""), heard_amount=heard_amount)
        drafts += _build(action, common, bank, dest_payee, dest_account, one_time, proxy, pending_add)
    return drafts, questions


def _with_name(pay: dict) -> dict | None:
    """A one-time payment needs something to show as the name. Without one a bank account shows as itself, masked (docs/10), and a
    PayNow number is an ordinary PayNow payment to its registered name (None)."""
    if pay["name"]:
        return pay
    return None if pay.get("proxy") else {**pay, "name": masked_account(pay["bank"], pay["account"])}


def _build(action: str, common: dict, bank: BankView, dest_payee: Payee | None = None, dest_account: Account | None = None,
           one_time: dict | None = None, proxy: str | None = None, pending_add: TransactionDraft | None = None) -> list[TransactionDraft]:
    """The draft of one payment whose fields are all settled, after the add_payee draft it needs, if any."""
    if one_time and action == "account_transfer":
        bank_name, digits = one_time["bank"], one_time["account"]
        return [_new_draft(action="account_transfer", rail="Internal" if bank_name == "VoicePay" else "FAST",
                           payee_id=account_payee_id(bank_name, digits), payee_display=one_time["name"],
                           payee_account_masked=masked_account(bank_name, digits), one_time=True,
                           recipient={"bank": bank_name, "account": digits}, **common)]
    if one_time:
        return [_new_draft(action="paynow", rail="PayNow", payee_id=f"PN-{proxy}", payee_display=one_time["name"],
                           payee_account_masked=paynow_display(proxy), one_time=True, recipient={"proxy": proxy},
                           registered_name=bank.paynow[proxy][0], **common)]
    if action == "paynow":
        return [_new_draft(action="paynow", rail="PayNow", payee_id=f"PN-{proxy}",
                           payee_display=f"{bank.paynow[proxy][0]} (PayNow)", payee_account_masked=paynow_display(proxy), **common)]
    if dest_account:
        return [_new_draft(action="own_transfer", rail="Internal", payee_id=dest_account.account_id,
                           payee_display=dest_account.name, payee_account_masked=dest_account.masked, **common)]
    rail = ({"biller": "Bill payment", "card": "Card payment"}.get(dest_payee.kind)
            or ("PayNow" if dest_payee.paynow_proxy else "Internal" if dest_payee.bank == "VoicePay" else "FAST"))
    masked = dest_payee.account_masked if dest_payee.paynow_proxy else f"{dest_payee.bank} {dest_payee.account_masked}"
    if pending_add is not None:                # the shown details are exactly the add draft's
        masked = pending_add.payee_account_masked
    pay = [_new_draft(action=action, rail=rail, payee_id=dest_payee.payee_id, payee_display=dest_payee.display_name,
                      payee_account_masked=masked, **common)]
    return [pending_add, *pay] if pending_add is not None else pay


# ---------- pipeline v3: payments the parser check has passed ----------

def _checked_payment(i: int, intents: list[ParsedIntent], answers: dict[str, str], bank: BankView, ask) -> list[TransactionDraft]:
    """No name matching, near miss, amount or magnitude question: the parser asked those. Only the cards are left, for a payee
    that is not saved. [] after asking."""
    intent: CheckedIntent = intents[i]
    live = _live_card(i, intents, answers, bank)
    picked = answers.get(f"c{i}-payee")                                        # "Choose a saved payee" on the card
    dest_payee = next((p for p in bank.payees if payee_option(p) == picked), None)
    dest_account, one_time, proxy, pending_add = None, None, None, None
    if dest_payee is None and intent.payee_ref:
        dest_payee = next((p for p in bank.payees if p.payee_id == intent.payee_ref), None)
        dest_account = next((a for a in bank.accounts if a.account_id == intent.payee_ref), None)
    if dest_payee is None and dest_account is None:
        if intent.kind == "own_account":                                       # parser_check drops these
            raise ValueError("an own account without a ref can't be paid")
        if intent.action == "add_payee" or intent.kind in ("bill", "card") and not intent.paynow_proxy:
            new = _checked_new_payee(i, intent, answers, bank, ask, live)
            if new is None:
                return []
            pending_add = _add_draft(new, bank, intent.payee_name or new["name"])
            if intent.amount is None:
                return [pending_add]
            dest_payee = bank.with_new_payees([pending_add]).payee_by_id(pending_add.payee_id)
        else:
            step = _unsaved(i, intent, answers, bank, ask, live)
            if step is None:
                return []
            if step.get("new"):
                pending_add = _add_draft(step["new"], bank, intent.payee_name or "")
                dest_payee = bank.with_new_payees([pending_add]).payee_by_id(pending_add.payee_id)
            else:
                one_time, proxy = step["pay"], step["pay"].get("proxy")
    if intent.amount is None:
        raise ValueError("a checked payment has no amount")
    heard = intent.payee_name
    if one_time:
        action = "paynow" if proxy else "account_transfer"
        heard = heard or proxy or masked_account(one_time["bank"], one_time["account"])
        one_time = _with_name(one_time)
    else:
        action = "own_transfer" if dest_account else ACTION_FOR_KIND[dest_payee.kind]
    source = bank.account_by_id(intent.from_account_ref or bank.default_source)
    if dest_account and dest_account.account_id == source.account_id:
        source = next(a for a in bank.accounts if a.account_id != dest_account.account_id)
    common = dict(amount=round(intent.amount, 2), currency="SGD", source_account_id=source.account_id, source_account=account_option(source),
                  reference=intent.reference, heard_payee=heard, heard_amount=intent.amount_text)
    return _build(action, common, bank, dest_payee, dest_account, one_time, proxy, pending_add)


def _live_card(i: int, intents: list[ParsedIntent], answers: dict[str, str], bank: BankView) -> dict:
    """What the live cards show besides their fields: the full saved list, and "Skip this payment" with who still gets what."""
    me = intents[i]
    kept = [it for k, it in enumerate(intents) if me.n in it.depends_on and answers.get(f"c{k}-other") != SKIP_OPTION]
    still = " and ".join(f"{clean_name(it.payee_name) or 'the other payment'} still gets {display(to_cents(it.amount))}" for it in kept)
    skip = f"Skip {clean_name(me.payee_name) or 'this payment'}. {still[:1].upper()}{still[1:]}." if still else "Skip this payment"
    return {"saved_payees": [payee_option(p) for p in bank.payees], "skip": skip}


def _checked_new_payee(i: int, intent: CheckedIntent, answers: dict[str, str], bank: BankView, ask, live: dict) -> dict[str, str] | None:
    """The save-payee card: for add_payee, and for a bill or card that is not saved (on its own option, amount kept)."""
    with_payment = intent.amount is not None
    paying = live if intent.action == "pay" or with_payment else None
    if intent.paynow_proxy or intent.kind == "person" and not intent.number_prefill:
        return _new_payee(i, intent, answers, bank, ask, with_payment, paying)
    name, number, bank_name = clean_name(intent.payee_name), intent.number_prefill, bank_in(intent.new_payee_bank or "") or ""
    problems: dict = {}
    if intent.kind == "card":                          # the number is never filled in: chat text holds it masked
        values = {"name": name, "method": "card", "bank": bank_name}
    elif intent.kind == "bill":
        values = {"name": name, "method": "bill", "ref": intent.reference or number or ""}
    elif classify_number(number)["type"] == "account":
        values = {"name": name, "method": "bank", "account": number, "bank": bank_name}
    else:
        values = {"name": name, "method": "paynow", "proxy": number, "proxy_kind": classify(normalise_proxy(number)) or "mobile"}
        problems = {"proxy": intent.number_problem} if intent.number_problem else {}
    origins = {k: "said" for k in values if values[k]}
    return _save_card_step(i, name, values, origins, answers, bank, ask, with_payment, problems=problems, live=paying)


def _add_draft(np: dict[str, str], bank: BankView, heard: str) -> TransactionDraft:
    """The add_payee draft for a new payee. The id is minted here; the gateway checks it is new."""
    return _new_draft(
        action="add_payee", rail="Payee setup", payee_id=f"P-N-{uuid.uuid4().hex[:8].upper()}", payee_display=np["name"],
        payee_account_masked=masked_destination(np), amount=0.0, currency="SGD", source_account_id=bank.default_source,
        source_account=account_option(bank.account_by_id(bank.default_source)), reference=None, heard_payee=heard,
        heard_amount="", new_payee=np,
        registered_name=bank.paynow.get(np.get("proxy", ""), (None, False))[0] if np.get("method") == "paynow" else None)


def number_warning(name: str | None, value: str, bank: BankView) -> str | None:
    """The one rule for the name warning and its tick, for the cards, the edit form and the page's check. `value` is a registered PayNow
    number. Only for someone who isn't a saved payee: a saved name with a different number has its own question, which shows the registered
    name, and choosing the new number adds no warning (docs/10, docs/11 check 11). A flagged number is blocked by the risk rules, tick or not."""
    registered, scam = bank.paynow[value]
    if scam or not name or "*" in name:                    # "AS****** TA* (PayNow)": no name was given, so the registered one is shown
        return None
    saved = exact_matches(name, {p.payee_id: [p.display_name, *p.aliases] for p in bank.payees}) or any(
        _matches(name, p.aliases, p.display_name) for p in bank.payees)
    return None if saved else name_warning(name, registered)


def _name_check(name: str, value: str, bank: BankView, seen: str | None) -> dict:
    """What a card shows when the PayNow name isn't the name the customer gave, or {}. `seen`: the number the customer ticked the
    warning for. The tick belongs to that number, so another number asks again."""
    warning = number_warning(name, value, bank)
    if warning is None or normalise_proxy(seen or "") == value:
        return {}
    return {"registered": bank.paynow[value][0], "name_warning": warning}


def _ask_card(i: int, ask, name: str, values: dict, origins: dict, problems: dict, with_payment: bool,
              alert: str | None = None, live: dict | None = None) -> None:
    q = ask("save_card", f"Save {name or 'this payee'}: name and one way to pay.", [], "savecard")
    q.kind, q.name, q.alert = "save_card", name, alert
    q.card = {"values": values, "origins": origins, "problems": problems, "with_payment": with_payment, **(live or {})}


def _save_card_step(i: int, name: str, values: dict, origins: dict, answers: dict[str, str], bank: BankView, ask,
                    with_payment: bool, alert: str | None = None, problems: dict | None = None,
                    live: dict | None = None) -> dict[str, str] | None:
    """F4: the Save payee card. Its answer (`c<i>-savecard`, JSON of the visible fields) comes from fixed UI. Everything is
    re-checked here with the same functions the gateway uses; a problem asks the card again with the messages.
    Returns the `new_payee` dict, or None after asking."""
    raw = answers.get(f"c{i}-savecard")
    if raw is None:
        _ask_card(i, ask, name, values, origins, problems or {}, with_payment, alert, live)
        return None
    try:
        got = json.loads(raw)
        if not isinstance(got, dict):
            raise ValueError
    except ValueError:
        _ask_card(i, ask, name, values, origins, {}, with_payment, "Those details didn't come through. Please check them.", live)
        return None
    problems = card_field_problems(got, bank.billers)
    np = normalise_card_values(got)
    if not problems.get("name") and np["name"].lower() in {a.lower() for p in bank.payees for a in p.aliases + [p.display_name]}:
        problems["name"] = f"You already have a saved payee called '{np['name']}'. Use a different name."
    if not problems and np["method"] == "paynow" and np["proxy"] not in bank.paynow:
        problems["proxy"] = NOT_ON_PAYNOW
    warn = {}
    if not problems and np["method"] == "paynow":
        warn = _name_check(np["name"], np["proxy"], bank, str(got.get("name_ok") or ""))
    if problems or warn:
        _ask_card(i, ask, np["name"] or name, got, got.get("origins") or origins, problems, with_payment, live={**(live or {}), **warn})
        return None
    return np


def _prefill(intent: ParsedIntent, name: str) -> tuple[dict, dict]:
    """What the customer already said, as card values, with where each came from ("said")."""
    values: dict = {"name": name}
    proxy = normalise_proxy(intent.paynow_proxy or "")
    if proxy:
        values.update(method="paynow", proxy=proxy, proxy_kind=classify(proxy) or "mobile")
    elif intent.new_payee_account:
        values.update(method="bank", account=intent.new_payee_account, bank=bank_in(intent.new_payee_bank or "") or "")
    return values, {k: "said" for k in values if values[k]}


def _new_payee(i: int, intent: ParsedIntent, answers: dict[str, str], bank: BankView, ask, with_payment: bool = False,
               live: dict | None = None) -> dict[str, str] | None:
    """An explicit "add X as a payee" request (no payment). If the request itself gave a valid name and a registered PayNow
    number or a demo bank + account number, that is the new payee. Anything missing or wrong shows the Save payee card
    (F4), pre-filled with what was said. A scam-flagged proxy is not refused here: risk blocks it, so the reason is shown."""
    name = clean_name(intent.payee_name)
    values, origins = _prefill(intent, name)
    if f"c{i}-savecard" in answers:
        return _save_card_step(i, name, values, origins, answers, bank, ask, with_payment, live=live)
    problem, warn = None, {}
    taken = {a.lower() for p in bank.payees for a in p.aliases + [p.display_name]}
    proxy = normalise_proxy(intent.paynow_proxy or "")
    if name_problem(name):
        problem = "What name should I save the new payee under? Letters only, up to 4 words."
    elif aliases_for(name)[0] in taken:
        problem = f"You already have a saved payee called '{name}'. What name should I use for the new one?"
    elif proxy:
        problem = format_problem(proxy) or (None if proxy in bank.paynow else NOT_ON_PAYNOW)
        warn = {} if problem else _name_check(name, proxy, bank, None)
        if problem is None and not warn:
            return {"name": name, "method": "paynow", "bank": PAYNOW_BANK, "proxy": proxy}
    elif not intent.new_payee_account:
        problem = f"Which bank and account number, or PayNow number, should I save for {name}?"
    elif account_problem(intent.new_payee_account):
        problem = account_problem(intent.new_payee_account)
    else:
        bank_name = bank_in(intent.new_payee_bank or "")
        if bank_name:
            return {"name": name, "method": "bank", "bank": bank_name, "account": re.sub(r"\D", "", intent.new_payee_account)}
        problem = f"Which bank is {name}'s account with?"
    problems = {"proxy": problem} if problem == NOT_ON_PAYNOW else {}
    _ask_card(i, ask, name, values, origins, problems, with_payment, None if problems else problem, {**(live or {}), **warn})
    return None


def _unsaved(i: int, intent: ParsedIntent, answers: dict[str, str], bank: BankView, ask, live: dict | None = None) -> dict | None:
    """A person's name that isn't a saved payee (docs/10, 2026-12-20), or a number without a name. One step at a time:

    1. the number card (the customer picks the type first) unless the request already gave a number that can be used. It also comes
       back with a warning to tick when the PayNow name isn't the name the customer gave (`c<i>-nameok` holds the ticked number);
    2. the bank, only for an account number nobody gave a bank for;
    3. "Save <Name> for next time?".
    Returns {"pay": recipient} for "No, just this once", {"add": intent} for "Yes" (the add-payee path takes over),
    or None after asking. The number, its type and the bank come from fixed UI (`c<i>-number`, `c<i>-kind`, `c<i>-bank`) or from
    the request.

    `live` (pipeline v3, checked payments): the card also offers the full saved list and "Skip this payment", and no near misses.
    There may be no name. Without a name, or when the name is exactly a saved one, saving is not offered.
    """
    name = clean_name(intent.payee_name)
    known = bool(exact_matches(name, {p.payee_id: [p.display_name, *p.aliases] for p in bank.payees})) or (
        live is None and any(_matches(intent.payee_name, p.aliases, p.display_name) for p in bank.payees))

    typed, kind = answers.get(f"c{i}-number"), answers.get(f"c{i}-kind")
    kind = kind if kind in (*KINDS, "vpa") else None
    named_bank = bank_in(intent.new_payee_bank or "")
    account_meant = bool(named_bank or isinstance(intent, CheckedIntent) and intent.new_payee_account)

    def number_card(problem: str | None = None, prefill: str | None = None, heard: bool = False, warn: dict | None = None) -> None:
        near = near_misses(intent.payee_name, bank.payees, "payee_transfer") if live is None else []
        whose = f"What's {name}'s" if name else "What's the"
        q = ask("pay_number", f"{whose} number? Choose the type, then type or paste it, or tap the mic.",
                [payee_option(p) for p in near], "payee")
        q.kind, q.alert, q.name, q.problem, q.prefill = "number_card", f"{name} isn't one of your saved payees.", name, problem, prefill
        opens = (kind if kind and typed is not None else "account" if account_meant and classify_number(prefill)["type"] is None
                 else kind_for(prefill) if prefill else "mobile")
        chosen = answers.get(f"c{i}-bank") or named_bank
        q.card = {**(live or {}), "kind": opens, "bank": chosen if chosen in BANKS else "", "heard": heard, **(warn or {})}
        q.alert = q.alert if name and not known else None

    raw = typed if typed is not None else (intent.paynow_proxy or intent.new_payee_account or "")
    if not raw.strip():
        if live is not None or isinstance(intent, SpokenIntent):
            number_card(intent.number_problem, intent.number_prefill, isinstance(intent, SpokenIntent))
        else:
            number_card()
        return None
    found = classify_number(raw, kind) if typed is not None else classify_said(raw, account_meant)
    if found["problem"] or found["type"] is None:
        number_card(found["problem"] or NUMBER_PROBLEM, raw)
        return None
    value, registered, bank_name = found["value"], None, None
    if found["type"] == "account":
        bank_name = answers.get(f"c{i}-bank")
        bank_name = bank_name if bank_name in BANKS else named_bank
        if not bank_name:
            ask("new_payee", f"Which bank is {name}'s account with?" if name else "Which bank is this account with?", list(BANKS), "bank")
            return None
    else:
        if value not in bank.paynow:
            number_card(NOT_ON_PAYNOW, raw)
            return None
        registered = bank.paynow[value][0]
        warn = _name_check(name, value, bank, answers.get(f"c{i}-nameok"))
        if warn:
            number_card(None, raw, warn=warn)
            return None
    choice = answers.get(f"c{i}-save")
    if known or not name:
        choice = SAVE_NO
    if choice is None:
        q = ask("save_choice", f"Do you want to save {name} for next time?", [save_yes(name), SAVE_NO], "save")
        q.kind, q.name = "save_choice", name
        q.info = registered_line(registered) if registered else None
        return None
    if choice == SAVE_NO:
        # Offline, a saved name with a new number is shown under the number's own registered name, as before.
        rec = {"name": "" if known and live is None else name, "registered": registered}
        return {"pay": {**rec, "proxy": value} if registered else {**rec, "bank": bank_name, "account": value}}
    # "Yes": the Save payee card (F4), pre-filled with the number just given; the payment follows in the same payload
    values: dict = ({"name": name, "method": "paynow", "proxy": value, "proxy_kind": classify(value) or "mobile"} if registered
                    else {"name": name, "method": "bank", "bank": bank_name, "account": value})
    origins = {k: ("typed" if k in ("proxy", "account") and typed is not None else "said") for k in values}
    if registered and answers.get(f"c{i}-nameok"):
        values["name_ok"] = value                      # ticked on the number card, for this name and number
    np = _save_card_step(i, name, values, origins, answers, bank, ask, True, live=live)
    return {"new": np} if np else None
