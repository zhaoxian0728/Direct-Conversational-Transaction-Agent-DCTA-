"""The code check of the parser's answer (docs/11 section 3.2, checks 1 to 11), and its handover to resolve().

No AI, and no rule about what words mean: name_rule, sums and numbers decide, or the customer does. A field is recorded with its
proof while it is checked. Nothing here changes the parser's answer.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import NamedTuple

from backend.bank.new_payee import bank_in
from backend.bank.queries import BankView
from backend.pipeline.agent_models import FieldProof, FlowState, ParserAnswer, ParserPayment
from backend.pipeline.conversation import NONE
from backend.pipeline.message_check import message_problem
from backend.pipeline.parser.questions import PROXY_TYPES, Choice, answered, choice, in_words, is_card_number, number_problem, read_number, same_number
from backend.pipeline.provenance import Span
from backend.pipeline.resolver import ACTION_FOR_KIND, MAGNITUDE_GAP, _implausibly_small
from backend.shared import config
from backend.shared.models import CheckedIntent, Payee
from backend.shared.money import display, fmt, from_cents, to_cents
from backend.shared.name_rule import _forms, exact_matches, usable_without_asking
from backend.shared.numbers import extract_amounts
from backend.shared.sums import BadSum, final_cents

MESSAGE_MAX = 300
READ_AS_MAX = 60
KIND_OF_PAYEE = {"person": "person", "biller": "bill", "card": "card"}
# The texts of docs/11 section 3.2, word for word.
AMOUNT_UNSURE = "Payment {n}: the amount could be read in more than one way. Confirm it with the customer."
AMOUNT_TWO = "Payment {n}: the amount can be read as {a} or {b}. Ask the customer which, offering both."
ACCOUNT_ASK = "Payment {n}: that is not one of the customer's accounts. Ask which account they mean, offering their accounts."
ACCOUNT_STOP = ("Payment {n}: the customer has no such account and you may not ask again. Keep the payment as it is, with that ref null, "
                "and say in message that they have no such account and that it will not be made.")
NUMBER_ASK = ("Payment {n}: the customer named a saved payee and also gave a different number. Ask where the money should go, offering "
              "the saved payee and the number.")
NO_ACCOUNT_MESSAGE = "You don't have that account, so I left that payment out."


class Told(NamedTuple):
    """Something the parser must ask the customer. Not a failure."""
    n: int
    about: str                  # payee | amount | source
    text: str


@dataclass
class Checked:
    failures: list[str] = field(default_factory=list)
    ask: list[Told] = field(default_factory=list)
    write_message: list[str] = field(default_factory=list)          # check 10: say so in `message`
    dropped: list[int] = field(default_factory=list)
    message: str | None = None                                      # what the customer reads
    settled: list[tuple[int, str]] = field(default_factory=list)
    proofs: dict[int, list[FieldProof]] = field(default_factory=dict)


def rounds_left(state: FlowState) -> bool:
    return state.ask_rounds < config.AGENT_PARSER_MAX_ASK_ROUNDS


def may_ask_account(state: FlowState) -> bool:
    return state.account_tries < config.AGENT_PARSER_ACCOUNT_TRIES and rounds_left(state)


def _names(bank: BankView) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    return ({p.payee_id: [p.display_name, *p.aliases] for p in bank.payees}, {a.account_id: [a.name, *a.aliases] for a in bank.accounts})


def is_own_number(p: Payee, number: str, bank_said: str | None) -> bool:
    """Is this the number already saved for this entry? PayNow: the same number. An account number: the last 4 digits, and the
    bank if one was named. A bill: the whole saved number."""
    read, saved, digits = read_number(number), re.sub(r"\D", "", p.account_masked), re.sub(r"\D", "", number)
    if p.kind == "card" and "*" in number:                          # both are masked
        return len(digits) == 4 and digits == saved[-4:]
    if p.kind == "biller" and digits and digits == saved:
        return True
    if read.problem:
        return False
    if read.type in PROXY_TYPES:
        return read.value == p.paynow_proxy
    return not p.paynow_proxy and read.value[-4:] == saved[-4:] and (not bank_said or bank_in(bank_said) == p.bank)


class _Check:
    def __init__(self, answer: ParserAnswer, state: FlowState, bank: BankView):
        self.answer, self.state, self.bank, self.out = answer, state, bank, Checked()
        self.payees, self.accounts = _names(bank)
        self.everyone = {**self.payees, **self.accounts}
        self.words = state.conversation.kept_texts()
        self.taps = self._tapped_texts()
        self.by_n = {p.n: p for p in answer.payments}
        self.cents: dict[int, int | None] = {}

    # ---------- small helpers ----------

    def fail(self, n: int, text: str) -> None:
        self.out.failures.append(f"Payment {n}: {text}")

    def _tapped_texts(self) -> list[tuple[str, int]]:
        out = []
        for a in answered(self.state):
            if a.tap:
                o = a.question.options[a.tap - 1]
                out += [(o.value, a.question.id), (o.agent_text, a.question.id)]
        return out

    def _said(self, phrase: str) -> bool:
        return in_words(phrase, self.words + [t for t, _ in self.taps])

    def _same_words(self, p: ParserPayment, said: Callable[[ParserPayment], str | None]) -> set[int]:
        """The payments whose questions count for `p`. Assumption: a question about several payments names the first of them, so an
        answer also counts for a later payment with the same words ("john 50 and john 20")."""
        mine = _forms(said(p) or "")
        return {p.n} | {m.n for m in self.answer.payments if m.n < p.n and mine and _forms(said(m) or "") == mine}

    def _who(self, p: ParserPayment) -> Choice:
        return choice(self.state, self._same_words(p, lambda x: x.payee.said), {"payee", "account", "number"})

    def _choice(self, p: ParserPayment, kind: str, said: Callable[[ParserPayment], str | None]) -> Choice:
        return choice(self.state, self._same_words(p, said), {kind})

    def prove(self, n: int, name: str, phrase: str | None, source: str | None = None, tap: str | None = None) -> None:
        """`tap`: the value of the tapped option that settled this field. `source` overrides where the words came from."""
        span = None
        if tap is not None:
            q = next((q for t, q in self.taps if t == tap), None)
            text = next((t for t, i in reversed(self.taps) if i == q), tap)
            span, source = Span(text=text, provenance="customer", source=f"tap:{q}"), source or "tap"
        elif phrase:
            for e in self.state.conversation.said:
                if e.kept and in_words(phrase, [e.kept]):
                    where = f"reply:{e.id}" if e.question_ids else "transcript"
                    span = Span(text=phrase, provenance="customer", source=where)
                    source = source or ("reply" if e.question_ids else "words")
                    break
            else:
                q = next((q for t, q in self.taps if in_words(phrase, [t])), None)
                span, source = Span(text=phrase, provenance="customer", source=f"tap:{q}"), source or "tap"
        self.out.proofs.setdefault(n, []).append(FieldProof(field=name, source=source or "default", spans=[span] if span else []))

    # ---------- the checks ----------

    def run(self) -> Checked:
        self._shape()
        if self.out.failures:
            return self.out
        missing = {p.n: self._payment(p) for p in self.answer.payments}
        self._no_such_account({n: m for n, m in missing.items() if m})
        self._message(bool(any(missing.values())))
        self.out.ask = [t for t in self.out.ask if t.n not in self.out.dropped]
        self.out.proofs = {n: p for n, p in self.out.proofs.items() if n not in self.out.dropped}
        return self.out

    def _shape(self) -> None:
        """Checks 1, 5 and 9: quotes, numbering, sums and amounts that are there."""
        a = self.answer
        ns = [p.n for p in a.payments]
        if ns != sorted(set(ns)) or ns and ns[0] < 1:
            self.out.failures.append("Payment numbers must start at 1 or more, go up, and be used once.")
        for p in a.payments:
            quotes = [*p.words, p.payee.said, p.number_said, p.bank_said, p.amount and p.amount.said, p.source.said, p.reference_said]
            for q in quotes:
                if q is not None and not self._said(q):
                    self.fail(p.n, f'"{q}" is not in the customer\'s own words. Copy their exact, whole words.')
            if not p.words:
                self.fail(p.n, "words is empty.")
            if p.amount is None and p.action == "pay":
                self.fail(p.n, "there is no amount. Ask the customer how much.")
            elif p.amount is not None and not p.amount.said:
                self.fail(p.n, "the amount has no words from the customer in said.")
        for x in [*a.left_out, *a.typo_fixes]:
            if not self._said(x.said):
                self.out.failures.append(f'"{x.said}" is not in the customer\'s own words. Copy their exact, whole words.')
        for x in a.typo_fixes:
            if problem := message_problem(x.read_as, READ_AS_MAX, self.words):
                self.out.failures.append(f"A typo_fixes entry can't be shown: {problem}.")
        try:
            self.cents = final_cents([p.model_dump() for p in a.payments])
        except BadSum as e:
            self.out.failures.append(f"The amount can't be worked out: {e}.")
            return
        for p in a.payments:
            if p.amount is not None and self.cents[p.n] is None:
                self.fail(p.n, "the amount needs a value or an earlier payment it comes from.")

    def _payment(self, p: ParserPayment) -> str | None:
        """Checks 2 to 4, 7, 8 and 11 for one payment. Returns which account is missing: "payee", "source" or None."""
        missing = self._payee(p)
        self._number(p)
        if p.amount is not None:
            self._amount(p)
        for name, said in (("number", p.number_said), ("bank", p.bank_said), ("reference", p.reference_said)):
            if said:
                self.prove(p.n, name, said)
        return self._source(p) or missing

    def _kind_of(self, ref: str) -> str | None:
        """The parser's kind for a ref that a list tool returned to it in this request (check 2)."""
        if ref in self.payees and "list_saved_payees" in self.state.listed:
            return KIND_OF_PAYEE[self.bank.payee_by_id(ref).kind]
        return "own_account" if ref in self.accounts and "list_my_accounts" in self.state.listed else None

    def _payee(self, p: ParserPayment) -> str | None:
        said, ref, who = p.payee.said, p.payee.ref, self._who(p)
        if p.action == "add_payee":
            if ref is not None:
                self.fail(p.n, "to save a new payee, ref must be null.")
            self.prove(p.n, "new_payee", said)
            return None
        if ref is None:
            if p.payee.kind == "own_account" and not p.number_said:
                if said and not who.asked and exact_matches(said, self.accounts):
                    self.fail(p.n, "that is exactly one of their accounts. Use its ref from list_my_accounts.")
                    return None
                return "payee"
            if not said and not p.number_said:
                self.fail(p.n, "nobody is named to receive the money. Ask the customer who should get it.")
            elif not p.number_said and not who.asked and exact_matches(said, self.everyone):
                # Assumption: an exact saved name may only end without a ref after the customer was asked.
                self.fail(p.n, "the payee is exactly a saved name. Use its ref, or ask if more than one could be meant.")
            if who.bound not in (None, NONE) and not same_number(p.number_said, who.bound):
                self.fail(p.n, "the customer tapped another option for who gets the money. Use that one.")
            self.prove(p.n, "payee", said or p.number_said, tap=who.bound if who.bound not in (None, NONE) else None)
            return None
        kind = self._kind_of(ref)
        if kind is None:
            self.fail(p.n, f"{ref} did not come from a list tool in this request.")
        elif p.payee.kind not in (kind, "unknown"):
            self.fail(p.n, f"{ref} is not a {p.payee.kind.replace('_', ' ')}.")
        elif ref in who.rejected:
            self.fail(p.n, f"the customer said it is not {ref}. Set ref to null.")
        elif who.bound is not None and who.bound != ref:
            self.fail(p.n, "the customer tapped another option for who gets the money. Use that one.")
        elif ref in who.allowed:
            tapped = ref == who.bound or any(a.tap and a.question.options[a.tap - 1].value == ref for a in who.asked)
            self.prove(p.n, "payee", None if tapped else said, None if tapped else "reply", ref if tapped else None)
        elif said and usable_without_asking(said, self.everyone) == ref:
            self.prove(p.n, "payee", said)
        else:
            self.fail(p.n, f'"{said}" is not exactly the saved name of {ref}, or could also mean another entry. Ask the customer who they mean.')
        return None

    def _number(self, p: ParserPayment) -> None:
        """Check 11: a saved name with a number that is not the one saved for it."""
        number, ref = p.number_said, p.payee.ref
        if p.action != "pay":
            return
        who = self._who(p)
        asked_number = who.question is not None and any(o.kind == "number" for o in who.question.options)
        if asked_number and who.bound is not None:
            self.out.settled.append((p.n, "payee"))
            if number and not same_number(number, who.bound):
                self.fail(p.n, "the customer did not choose that number. Set number_said to null.")
                return
        if not number:
            return
        if ref in self.accounts:
            masked = re.sub(r"\D", "", self.bank.account_by_id(ref).masked)
            if read_number(number).value[-4:] != masked[-4:]:
                self.fail(p.n, "that number is not the number of this account.")
            return
        names = {ref} if ref in self.payees else exact_matches(p.payee.said or "", self.payees)
        if not names or ref and is_own_number(self.bank.payee_by_id(ref), number, p.bank_said):
            return
        offered = [{o.value for o in a.question.options} for a in who.asked if any(o.kind == "number" for o in a.question.options)]
        if not any(len(names & o) >= min(len(names), 4) for o in offered):          # a question has room for 4 payees and the number
            self.out.ask.append(Told(p.n, "payee", NUMBER_ASK.format(n=p.n)))
        elif ref:
            self.fail(p.n, "a saved payee and a different number can't both be set. Keep only what the customer chose.")

    def _amount(self, p: ParserPayment) -> None:
        """Check 4. Only the number the customer said is compared; a sum is worked out by code."""
        a, final = p.amount, self.cents[p.n]
        plain = a.value is not None and to_cents(a.value) == final and not a.minus
        if a.value is None:
            self.prove(p.n, "amount", a.said, "calculated")
            return
        value = to_cents(a.value)
        got = self._choice(p, "amount", lambda x: x.amount.said if x.amount else None)
        if got.bound not in (None, NONE) and to_cents(got.bound) not in (value, final):
            self.fail(p.n, "the customer tapped another amount. Use that one.")
            return
        chosen = {to_cents(v) for v in got.allowed} & {value, final}
        if [to_cents(round(v, 2)) for v, _ in extract_amounts(a.said)] != [value] and not chosen:
            self.out.ask.append(Told(p.n, "amount", AMOUNT_UNSURE.format(n=p.n)))
            return
        if p.payee.ref in self.payees and _implausibly_small(a.said, float(from_cents(final)), self.bank.payee_by_id(p.payee.ref), self.bank):
            # Assumption: the final amount is compared with the usual one; the two readings offered are of the words themselves.
            both = {fmt(value), fmt(value * 1000)}
            if not any(both <= {o.value for o in q.question.options} for q in got.asked) or not chosen:
                self.out.ask.append(Told(p.n, "amount", AMOUNT_TWO.format(n=p.n, a=fmt(value), b=fmt(value * 1000))))
                return
        tap = got.bound if got.bound not in (None, NONE) else None
        self.prove(p.n, "amount", a.said, None if plain else "calculated", tap if plain else None)

    def _source(self, p: ParserPayment) -> str | None:
        said, ref = p.source.said, p.source.ref
        if ref is None:
            if said and (p.action == "pay" or p.amount is not None):
                if exact_matches(said, self.accounts) and not self._choice(p, "account", lambda x: x.source.said).asked:
                    self.fail(p.n, "the source is exactly one of their accounts. Use its ref from list_my_accounts.")
                    return None
                return "source"
            self.prove(p.n, "source", None)
            return None
        got = self._choice(p, "account", lambda x: x.source.said)
        paid_into = any(m.n < p.n and m.payee.ref == ref for m in self.answer.payments)
        if ref not in self.accounts or "list_my_accounts" not in self.state.listed:
            self.fail(p.n, f"{ref} is not an account from list_my_accounts in this request.")
        elif ref == p.payee.ref:
            self.fail(p.n, "the money can't come from the account it goes to.")
        elif paid_into:
            self.prove(p.n, "source", said, "calculated")
        elif said and usable_without_asking(said, self.everyone) == ref:
            self.prove(p.n, "source", said)
        elif ref in got.allowed:
            tapped = any(a.tap and a.question.options[a.tap - 1].value == ref for a in got.asked)
            self.prove(p.n, "source", None if tapped else said, None if tapped else "reply", ref if tapped else None)
        else:
            self.fail(p.n, f'"{said}" is not exactly the name of {ref}. Ask the customer which account they mean.' if said
                      else "the customer did not name an account to pay from. Set the source's ref to null.")
        return None

    def _no_such_account(self, missing: dict[int, str]) -> None:
        """Check 10. Assumption: money from an account a missing destination was to fill has no account of its own to ask about, so that
        payment goes the way of the first one."""
        if not missing:
            return
        lost = [n for n, m in missing.items() if self.by_n[n].payee.kind == "own_account" and self.by_n[n].payee.ref is None]
        follows = {n for n, m in missing.items() if m == "source" and n not in lost and any(x < n for x in lost)}
        if may_ask_account(self.state):
            self.out.ask += [Told(n, "source" if m == "source" else "payee", ACCOUNT_ASK.format(n=n)) for n, m in missing.items() if n not in follows]
            return
        self.out.dropped = sorted(missing)
        if self.answer.message is None and not self.state.message_told:
            self.out.write_message = [ACCOUNT_STOP.format(n=n) for n in self.out.dropped]

    def _message(self, missing: bool) -> None:
        """Check 6. A wrong message about a missing account is replaced by the fixed line; any other wrong message is a failure."""
        text = self.answer.message
        problem = message_problem(text, MESSAGE_MAX) if text is not None else None
        if self.out.dropped:
            self.out.message = NO_ACCOUNT_MESSAGE if text is None or problem else text
            return
        if missing:                                 # it is asked about first
            return
        needed = not self.answer.payments or any(x.reason != "cancelled" for x in self.answer.left_out)
        if needed and text is None:
            self.out.failures.append("message is null, but the customer must be told what was left out.")
        elif text is not None and not needed:
            self.out.failures.append("message must be null: nothing was left out.")
        elif problem:
            self.out.failures.append(f"message can't be shown: {problem}.")
        self.out.message = text


def check(answer: ParserAnswer, state: FlowState, bank: BankView) -> Checked:
    return _Check(answer, state, bank).run()


# ---------- handover ----------

def depends_on(answer: ParserAnswer) -> dict[int, set[int]]:
    """Every earlier payment an amount was worked out from, also through another one."""
    out: dict[int, set[int]] = {}
    for p in answer.payments:
        first = {*p.amount.minus, *([p.amount.of_payment] if p.amount.of_payment is not None else [])} if p.amount else set()
        out[p.n] = first.union(*(out[m] for m in first))
    return out


def to_intents(state: FlowState, bank: BankView) -> list[CheckedIntent]:
    """The checked answer as what resolve() reads. The amounts are final, and worked out before the dropped payments leave."""
    answer = state.parser_answer
    cents, depends = final_cents([p.model_dump() for p in answer.payments]), depends_on(answer)
    check_ = _Check(answer, state, bank)
    out = []
    for p in answer.payments:
        if p.n in state.dropped:
            continue
        ref, kind, action = p.payee.ref, p.payee.kind, "payee_transfer"
        fields: dict = {}
        if ref in check_.accounts:
            kind, action = "own_account", "own_transfer"
        elif ref is not None:
            payee = bank.payee_by_id(ref)
            kind, action = KIND_OF_PAYEE[payee.kind], ACTION_FOR_KIND[payee.kind]
        elif p.number_said:
            fields, action = _number_fields(p, check_, bank)
            if kind == "own_account" or fields.pop("chosen", False):      # Assumption: with a number, it is paid like a person's
                kind = "person"
        out.append(CheckedIntent(
            n=p.n, action="add_payee" if p.action == "add_payee" else action, kind="person" if kind == "unknown" or p.action == "add_payee" and kind == "own_account" else kind,
            payee_name=p.payee.said or "", payee_ref=ref, from_account=p.source.said if p.source.ref else None, from_account_ref=p.source.ref,
            amount=None if cents[p.n] is None else float(from_cents(cents[p.n])), amount_text=(p.amount.said or "") if p.amount else "",
            reference=p.reference_said, new_payee_bank=p.bank_said, depends_on=sorted(depends[p.n]), **fields))
    return out


def _number_fields(p: ParserPayment, check_: _Check, bank: BankView) -> tuple[dict, str]:
    """Checks 7 and 8: a number is used only if it is well formed, and registered or an account number. One said in words is used
    only if the customer saw its digits on a button and chose it. Otherwise the card opens with it."""
    raw = p.number_said
    said = None if is_card_number(raw) else raw
    chosen = p.action == "pay" and any(same_number(raw, v) for v in check_._who(p).allowed)
    read = read_number(raw, chosen or bool(p.bank_said))
    problem = number_problem(read, bank)
    bill_number = p.payee.kind in ("bill", "card") and read.type == "account" and not chosen     # Assumption: it is the bill's own number
    if problem or bill_number or read.spoken and not chosen:
        return {"number_said": said, "number_prefill": read.prefill, "number_problem": problem}, "payee_transfer"
    if read.type == "account":
        return {"number_said": said, "new_payee_account": read.value, "chosen": chosen}, "payee_transfer"
    return {"number_said": said, "paynow_proxy": read.value, "chosen": chosen}, "paynow"
