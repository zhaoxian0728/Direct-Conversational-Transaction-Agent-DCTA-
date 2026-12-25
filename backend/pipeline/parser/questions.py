"""Pipeline v3: the parser's questions (docs/11 section 3.2). Code checks each one, writes every button, and reads what was chosen.

The parser writes the question's text and names the options. It never writes the text of a payee, account, amount or number button.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import NamedTuple

from backend.bank.new_payee import BANKS, NOT_ON_PAYNOW, _low, classify_number, classify_said
from backend.bank.queries import BankView
from backend.pipeline.agent_models import AskCustomer, AskQuestion, FlowState
from backend.pipeline.conversation import NONE, Option, Question
from backend.pipeline.message_check import message_problem
from backend.pipeline.provenance import _flat, escape
from backend.pipeline.resolver import account_option, payee_option
from backend.shared.money import display, to_cents
from backend.shared.numbers import words_to_digits
from backend.shared.paynow import display_proxy, mask_card, mask_nric

QUESTION_MAX = 199              # "under 200 characters"
MEANING_MAX = 59
PROXY_TYPES = ("mobile", "nric", "uen", "vpa")
CARD_NUMBER_PROBLEM = "A card number can't be used here."
_AMOUNT = re.compile(r"\d{1,9}\.\d{2}")


class QuestionRefused(ValueError):
    """The question can't be shown. The parser gets the reason once."""


# ---------- the customer's words ----------

def in_words(phrase: str, texts: Iterable[str]) -> bool:
    """The phrase is in ONE of the texts, lower-cased and with whitespace collapsed, as whole words.
    GUESS: whole words, so "5" is not a quote from "50", nor "1" from "1,000"."""
    p = _flat(escape(phrase))
    if not p:
        return False
    for t in map(_flat, texts):
        for m in re.finditer(re.escape(p), t):
            before, after = t[:m.start()], t[m.end():]
            cut_before = p[0].isalnum() and (before[-1:].isalnum() or p[0].isdigit() and re.search(r"\d[.,]$", before))
            cut_after = p[-1].isalnum() and (after[:1].isalnum() or p[-1].isdigit() and re.match(r"[.,]\d", after))
            if not (cut_before or cut_after):
                return True
    return False


# ---------- numbers ----------

@dataclass(frozen=True)
class NumberRead:
    type: str | None            # mobile | nric | uen | vpa | account
    value: str                  # normalised
    problem: str | None
    spoken: bool = False        # said in words: the digits are what code heard, for the customer to check
    prefill: str | None = None  # what the number card shows


def is_card_number(raw: str) -> bool:
    """A card number, masked when it was stored (docs/10, 2026-12-24) or not: never used as a payee's number."""
    return "*" in raw or mask_card(raw) != raw


def read_number(raw: str, account_meant: bool = False) -> NumberRead:
    """What a number as said is. Shape only; the PayNow lookup is separate. `account_meant`: see classify_said."""
    if is_card_number(raw):
        return NumberRead(None, "", CARD_NUMBER_PROBLEM)
    got = classify_said(raw, account_meant)
    if got["type"] and not got["problem"]:
        return NumberRead(got["type"], got["value"], None, prefill=raw)
    heard = words_to_digits(raw)
    h = classify_number(heard)
    good = bool(h["type"]) and not h["problem"]
    if any(c.isdigit() for c in heard) and (good or not any(c.isdigit() for c in raw)):
        return NumberRead(h["type"], h["value"], h["problem"], True, heard)
    return NumberRead(got["type"], got["value"], got["problem"], prefill=raw)


def same_number(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    x, y = read_number(a), read_number(b)
    return _flat(a) == _flat(b) or bool(x.value) and x.value == y.value


def number_problem(read: NumberRead, bank: BankView) -> str | None:
    if read.problem or read.type == "account":
        return read.problem
    return None if read.value in bank.paynow else NOT_ON_PAYNOW


def _number_option(raw: str, texts: list[str], bank: BankView) -> Option:
    read = read_number(raw, True)            # the button says which kind it is, and the customer decides
    problem = number_problem(read, bank)
    if read.type in PROXY_TYPES and not read.problem:
        text = f"PayNow {display_proxy(read.value)}"
        page = text if problem else f"{text} (registered to {bank.paynow[read.value][0]})"      # the name is for the page only
    elif read.type == "account" and not read.problem:
        # GUESS: name a bank only if the customer named exactly one, else the button could show the wrong one.
        said = [b for b, words in BANKS.items() if any(f" {w} " in _low(t) for w in words for t in texts)]
        text = page = f"{said[0] if len(said) == 1 else 'Bank account'} {read.value if read.spoken else escape(raw).strip()}"
    else:
        text = page = mask_card(mask_nric(read.prefill or escape(raw).strip()))
    return Option(kind="number", value=raw, page_text=page, agent_text=text, disabled_reason=problem)


# ---------- what the customer chose ----------

class Answered(NamedTuple):
    question: Question
    tap: int | None             # option number, 0 = none of these
    typed: bool
    loose: bool                 # GUESS: typed words in the same or a later round may have changed what was tapped


def answered(state: FlowState) -> list[Answered]:
    """The parser's own questions since it started, that the customer tapped or typed a reply to."""
    c, out = state.conversation, []
    for q in c.questions:
        if q.asked_by != "parser" or q.id <= state.parser_from:
            continue
        tap = c.tapped(q.id)
        typed = any(q.id in e.question_ids and e.kept for e in c.said)
        after = c.entries[next(i for i, e in enumerate(c.entries) if e is q) + 1:]
        loose = any(e.type == "said" and e.question_ids and e.kept for e in after)
        if tap is not None or typed:
            out.append(Answered(q, tap, typed, loose))
    return out


@dataclass
class Choice:
    """What the answers so far allow for one point of one payment."""
    allowed: set[str] = field(default_factory=set)       # offered, and tapped or answered in words
    rejected: set[str] = field(default_factory=set)      # offered, and the customer said none of these
    bound: str | None = None                             # tapped, and no words since: must be exactly this (or NONE)
    question: Question | None = None                     # the question `bound` comes from
    asked: list[Answered] = field(default_factory=list)


def choice(state: FlowState, payments: set[int], kinds: set[str]) -> Choice:
    out = Choice()
    for a in answered(state):
        q = a.question
        offered = {o.value for o in q.options if o.kind in kinds}
        if q.payment not in payments or not offered:
            continue
        out.asked.append(a)
        out.bound = out.question = None
        if a.tap == 0:
            out.rejected |= offered
            out.allowed -= offered
        elif a.tap and not a.loose:
            option = q.options[a.tap - 1]
            if option.kind in kinds:
                out.allowed.add(option.value)
        else:
            out.allowed |= offered
        # A question with accounts only may be about either side of a transfer, so a tap there does not bind the other side.
        settles = a.tap == 0 or bool(a.tap) and q.options[a.tap - 1].kind in kinds
        if settles and not a.loose and {o.kind for o in q.options} != {"account"}:
            out.bound, out.question = (q.options[a.tap - 1].value if a.tap else NONE), q
    return out


# ---------- checking a question and writing its buttons ----------

def _option(o, state: FlowState, bank: BankView, texts: list[str]) -> Option:
    if o.kind == "payee":
        p = next((p for p in bank.payees if p.payee_id == o.value), None) if "list_saved_payees" in state.listed else None
        if p is None:
            raise QuestionRefused(f"{o.value} is not a ref from list_saved_payees in this request")
        return Option(kind="payee", value=o.value, page_text=payee_option(p), agent_text=payee_option(p))
    if o.kind == "account":
        a = next((a for a in bank.accounts if a.account_id == o.value), None) if "list_my_accounts" in state.listed else None
        if a is None:
            raise QuestionRefused(f"{o.value} is not a ref from list_my_accounts in this request")
        return Option(kind="account", value=o.value, page_text=account_option(a), agent_text=account_option(a))
    if o.kind == "amount":
        if not _AMOUNT.fullmatch(o.value) or not to_cents(o.value):
            raise QuestionRefused(f"the amount {o.value!r} must be above zero with two decimals, such as 250.00")
        text = display(to_cents(o.value))
        return Option(kind="amount", value=o.value, page_text=text, agent_text=text)
    if o.kind == "number":
        if not in_words(o.value, texts):
            raise QuestionRefused("a number option must be a number exactly as the customer said it")
        return _number_option(o.value, texts, bank)
    problem = message_problem(o.value, MEANING_MAX, texts)
    if problem:
        raise QuestionRefused(f"an option can't be shown: {problem}")
    return Option(kind="meaning", value=o.value, page_text=o.value, agent_text=o.value)


def _build(q: AskQuestion, state: FlowState, bank: BankView, texts: list[str]) -> tuple[list[Option], str | None]:
    problem = message_problem(q.question, QUESTION_MAX, texts + [o.value for o in q.options if o.kind == "amount"])
    if problem:
        raise QuestionRefused(f"it can't be shown: {problem}")
    options = [_option(o, state, bank, texts) for o in q.options]
    if len({(o.kind, o.value) for o in options}) != len(options):
        raise QuestionRefused("an option is there twice")
    kinds = {o.kind for o in options}
    if "number" in kinds and "payee" not in kinds:
        raise QuestionRefused("a number can only be offered beside a saved payee")
    if {o.value for o in options} & choice(state, {q.payment}, {"payee", "number"}).rejected:
        raise QuestionRefused("the customer has already said it is none of these: don't offer them again")
    if "number" in kinds:
        return options, "Neither" if len(options) == 2 else "None of these"
    return options, "No, someone else" if "payee" in kinds else None


def show(ask: AskCustomer, state: FlowState, bank: BankView) -> list[int]:
    """Check every question, then put all of them in the conversation. Raises QuestionRefused before anything is shown."""
    texts = state.conversation.kept_texts()
    built = []
    for i, q in enumerate(ask.questions, 1):
        if q.payment < 1:
            raise QuestionRefused(f"Question {i}: payment numbers start at 1")
        try:
            built.append((q, *_build(q, state, bank, texts)))
        except QuestionRefused as e:
            raise QuestionRefused(f"Question {i}: {e}.") from e
    return [state.conversation.ask("parser", q.question, options, none_text, q.payment).id for q, options, none_text in built]
