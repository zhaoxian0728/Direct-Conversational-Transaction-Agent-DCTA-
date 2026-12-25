"""Clarification wording and the "Payment in progress" rows (UI proposal P0).

Pure functions over the resolver's questions and the parsed intents: no database, no LLM. The orchestrator
calls them and stores the results on the session. Question ids and options are never changed here, so click
answers still go to the resolver deterministically; only the question text is reworded.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.bank.new_payee import clean_name
from backend.bank.queries import BankView
from backend.pipeline.resolver import ADD_PAYEE_OPTION, PAYNOW_OPTION, account_option
from backend.shared.models import Clarification, ParsedIntent
from backend.shared.money import display, to_cents
from backend.shared.paynow import display_proxy

ONE_MORE_TRY = "One more try: "
# Question field -> the strip's column that is still missing.
STRIP_FIELD = {"payee": "to", "new_payee": "to", "pay_number": "to", "save_choice": "to", "save_card": "to", "amount": "amount", "source": "from"}


def is_card_step(c: Clarification) -> bool:
    """F3: questions of the unsaved-payee steps (number card, bank for that number, save choice). They are fixed UI
    steps with their own round cap (`config.MAX_CARD_ROUNDS`), so they don't use up the ambiguity questions."""
    return c.field in ("pay_number", "save_choice", "save_card") or c.clarification_id.endswith("-bank")


def _quote(text: str, limit: int = 40) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _amount(intent: ParsedIntent | None) -> str | None:
    if intent is None or not intent.amount or intent.amount <= 0:
        return None
    return display(to_cents(intent.amount), intent.currency or "SGD")


def _to(intent: ParsedIntent | None) -> str | None:
    if intent is None:
        return None
    if intent.payee_name:
        return clean_name(intent.payee_name) or intent.payee_name
    return display_proxy(intent.paynow_proxy) if intent.paynow_proxy else None


def rephrase(c: Clarification, heard: str, intent: ParsedIntent | None) -> str:
    """A different wording of a question the customer has already seen, using what they said."""
    said = _quote(heard)
    name = _to(intent)
    if c.field == "pay_number":
        who = f"{clean_name(intent.payee_name)}'s" if intent and clean_name(intent.payee_name) else "the"
        return f"Choose the type, then type or paste {who} number again."
    if c.field == "save_card":
        return f"Fill in how to pay {name or 'them'}, then tap Continue."
    if c.field == "save_choice":
        return f"Please choose: save {name or 'them'} for next time, or pay just this once."
    if c.field == "payee" and name and (ADD_PAYEE_OPTION in c.options or PAYNOW_OPTION in c.options):
        return (f"'{name}' still doesn't match a saved payee. Choose {PAYNOW_OPTION} or {ADD_PAYEE_OPTION}, "
                "or type the name of a saved payee.")
    if c.field == "payee" and c.options:
        return f"I still can't tell which one you mean{f' from {said!r}' if said else ''}. Please pick one below."
    if c.field == "payee":
        return (f"I didn't catch who{f' from {said!r}' if said else ''}. Type a saved payee's name, "
                "or a mobile number to pay by PayNow.")
    if c.field == "amount":
        to = f" to {name}" if name else ""
        return (f"I still didn't catch an amount{f' in {said!r}' if said else ''}. How much should I send{to}? "
                "For example, 50 or 1,200.")
    return f"Sorry, I didn't get that{f' from {said!r}' if said else ''}. {c.question}"


def avoid_repeat(questions: Sequence[Clarification], asked: Mapping[str, Sequence[str]],
                 heard: Mapping[str, str], intents: Sequence[ParsedIntent]) -> list[Clarification]:
    """Reword any question whose exact text was already shown for the same clarification id.

    `asked`: id -> texts shown before. `heard`: id -> the customer's last answer to it. The result never repeats
    the previous text for an id, so no question is shown twice in a row.
    """
    out = []
    for c in questions:
        before = list(asked.get(c.clarification_id, []))
        last = before[-1] if before else None
        text = c.question
        if text in before:
            intent = intents[c.intent_index] if 0 <= c.intent_index < len(intents) else None
            text = rephrase(c, heard.get(c.clarification_id, ""), intent)
        if text == last:                 # the rewording was itself the last question: mark the new attempt
            text = ONE_MORE_TRY + text
        out.append(c.model_copy(update={"question": text}))
    return out


def _missing_phrase(c: Clarification, intent: ParsedIntent | None) -> str:
    amount, name = _amount(intent), _to(intent)
    payment = f"the {amount} payment" if amount else "this payment"
    if c.field in ("payee", "pay_number"):
        return f"who '{name}' is for {payment}" if name else f"who should receive {payment}"
    if c.field == "amount":
        return f"how much to send to {name}" if name else "how much to send"
    if c.field == "source":
        return f"which account to pay {payment} from"
    if c.field == "save_card":
        return f"the details for saving {name}" if name else "the details for saving the payee"
    if c.field == "save_choice":
        return f"whether to save {name} for next time" if name else "whether to save the payee for next time"
    if c.field == "new_payee":
        return f"the new payee's details for {name}" if name else "the new payee's details"
    if c.field == "reference":
        return f"the reference for {payment}"
    return f"whether to go ahead with the payment to {name}" if name else "whether to go ahead with this payment"


def missing_summary(questions: Sequence[Clarification], intents: Sequence[ParsedIntent]) -> str:
    """'I still don't know who 'Jayden' is for the SGD 50.00 payment.' for the round-cap message."""
    phrases: list[str] = []
    for c in questions:
        intent = intents[c.intent_index] if 0 <= c.intent_index < len(intents) else None
        p = _missing_phrase(c, intent)
        if p not in phrases:
            phrases.append(p)
    return f"I still don't know {'; '.join(phrases)}." if phrases else ""


def progress_rows(intents: Sequence[ParsedIntent], questions: Sequence[Clarification], bank: BankView) -> list[dict]:
    """One row per payment for the "Payment in progress" strip: Amount / To / From and which are still missing.

    Values are what the customer said (as data) plus the default account's masked label; never LLM prose.
    """
    default = bank.account_by_id(bank.default_source)
    rows = []
    for i, intent in enumerate(intents):
        missing = sorted({STRIP_FIELD[c.field] for c in questions if c.intent_index == i and c.field in STRIP_FIELD})
        if intent.action == "add_payee":
            amount = "No money moves"
        else:
            amount = None if "amount" in missing else _amount(intent)
        ref = next((a for a in bank.accounts if a.account_id == intent.from_account_ref), None)
        src = account_option(ref) if ref else intent.from_account or (account_option(default) if default else None)
        rows.append({"amount": amount, "to": _to(intent), "from": None if "from" in missing else src,
                     "missing": missing})
    return rows
