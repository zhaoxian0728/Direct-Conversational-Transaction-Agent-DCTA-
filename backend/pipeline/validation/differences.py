"""What happens when the parser and the blind check read a request differently (docs/11 section 3.4).

Plain code. It turns the output of compare() into the fixed <check_result> texts, checks that the parser's question covers every
point, says which points a tap has settled, and names a point in plain words if it stays unclear. The customer only ever sees the
parser's question or that plain sentence, never that two readings disagreed.
"""
from __future__ import annotations

from backend.bank.queries import BankView
from backend.pipeline.agent_models import AskCustomer, AskQuestion, FlowState, Unclear
from backend.pipeline.conversation import Conversation
from backend.pipeline.parser.check import ACCOUNT_ASK, AMOUNT_TWO, NUMBER_ASK, _names
from backend.pipeline.parser.questions import answered, same_number
from backend.pipeline.validation.compare import _blind_number, _default_source, _num, _pick, _same_bank, _source, compare, final_blind_cents
from backend.shared.money import display, fmt, to_cents
from backend.shared.name_rule import exact_matches
from backend.shared.sums import final_cents

MAX_POINTS = 4                  # one ask_customer call holds 4 questions
# The texts of docs/11 section 3.4, word for word.
PAYEE = 'Payment {n}: the payee can also be read as "{words}", which is not exactly a saved name. Ask the customer who they mean.'
PAYEE_ENTRY = 'Payment {n}: the payee can also be read as "{words}", which is {ref}. Ask the customer who they mean, offering both.'
AMOUNT_NONE = "Payment {n}: the amount may not have been given. Ask the customer how much."
SOURCE = "Payment {n}: the money could come from {a} or {b}. Ask the customer which, offering both."
ACTION = "Payment {n}: it is not clear whether to pay, or only to save the payee. Ask the customer."
EXTRA = "Payment {n}: it is not clear that the customer asked for this. Ask whether they want it."
MISSING = 'The words "{words}" may be another payment. Ask whether the customer wants it.'
NOT_NOW = "Payment {n}: the customer may not want this now. Ask whether to make it now."
FUNDS = "Payment {n}: the account does not have enough money. Ask for a smaller amount or another account."


def options_shown(conversation: Conversation) -> dict[tuple[int, int], str]:
    """(question, option) -> the ref of a payee or account button, else its text, marked so that it can never look like a ref."""
    return {(q.id, i): o.value if o.kind in ("payee", "account") else f"text: {o.agent_text}"
            for q in conversation.questions for i, o in enumerate(q.options, 1)}


class _Readings:
    """Both answers side by side, for the texts. Meaning is worked out with compare()'s own functions, never a second way."""

    def __init__(self, state: FlowState, bank: BankView):
        self.state, self.bank = state, bank
        self.payees, self.accounts = _names(bank)
        self.everyone = {**self.payees, **self.accounts}
        self.options = options_shown(state.conversation)
        self.parser, self.blind = state.parser_answer.model_dump(), state.blind_answer.model_dump()
        self.ours = {p["n"]: p for p in self.parser["payments"]}
        self.theirs = {b["n"]: b for b in self.blind["payments"]}
        self.cents = final_cents(self.parser["payments"])
        self.blind_cents = final_blind_cents(self.blind["payments"])
        self.pairs: dict[int, int] = {}

    def issues(self) -> list[tuple[int | None, str]]:
        settled = {tuple(x) for x in self.state.settled} | settled_by_tap(self.state, self.cents)
        return compare(self.parser, self.blind, self.payees, self.accounts, self.options, self.bank.default_source, settled,
                       set(self.state.dropped), self.pairs)

    # ---------- one point each: the text, and what the question must offer ----------

    def payee(self, p: dict, b: dict) -> tuple[str, list[tuple[str, str]]]:
        n, ref, said = p["n"], p["payee"]["ref"], b["payee"]["said"]
        entry = _pick(b["payee"], self.everyone, self.options)
        number, other = p["number_said"], b["number_said"] or (said if _blind_number(b) else None)
        if entry and entry != ref:
            both = [self._entry(entry), *([self._entry(ref)] if ref else [("number", number)] if number else [])]
            return PAYEE_ENTRY.format(n=n, words=said or " / ".join(b["words"]), ref=entry), both
        numbers_differ = _num(number) != _blind_number(b)
        if ref in self.payees and numbers_differ:           # Assumption: only one reader heard a number beside the saved name
            return NUMBER_ASK.format(n=n), [("payee", ref), ("number", other or number)]
        words = other if numbers_differ and other else said
        if not words or not _same_bank(p["bank_said"], b["bank_said"]) or exact_matches(words, self.everyone):
            words = " / ".join(b["words"])
        return PAYEE.format(n=n, words=words), []

    def _entry(self, ref: str) -> tuple[str, str]:
        return ("account" if ref in self.accounts else "payee", ref)

    def amount(self, p: dict, b: dict) -> tuple[str, list[tuple[str, str]]]:
        ours, theirs = self.cents[p["n"]], self.blind_cents.get(b["n"])
        if ours is None or theirs is None:
            return AMOUNT_NONE.format(n=p["n"]), []
        return AMOUNT_TWO.format(n=p["n"], a=fmt(ours), b=fmt(theirs)), [("amount", fmt(ours)), ("amount", fmt(theirs))]

    def source(self, p: dict, b: dict) -> tuple[str, list[tuple[str, str]]]:
        ours = p["source"]["ref"] or _default_source(p["payee"]["ref"], self.accounts, self.bank.default_source)
        theirs = _source(b, self.theirs, self.everyone, self.accounts, self.options, self.bank.default_source)
        if ours is None or theirs is None:                  # Assumption: the words name none of their accounts, as in parser check 10
            return ACCOUNT_ASK.format(n=p["n"]), []
        return SOURCE.format(n=p["n"], a=ours, b=theirs), [("account", ours), ("account", theirs)]

    # ---------- plain words, for the customer ----------

    def plain(self, n: int, field: str) -> str:
        p, cents = self.ours[n], self.cents[n]
        amount = display(cents) if cents is not None else None
        ref, name = p["payee"]["ref"], p["payee"]["said"] or "that number"
        if ref:
            name = self.bank.payee_by_id(ref).display_name if ref in self.payees else self.bank.account_by_id(ref).name
        what = f"send {amount} to {name}" if amount else f"save {name} as a payee"
        return {"payee": f"who should get the {amount}" if amount else "who you want to save",
                "amount": f"how much to send to {name}",
                "source": f"which account to use to {what}",
                "action": f"whether to pay {name} or only save them",
                "extra": f"whether you want to {what}",
                "not_now": f"whether to {what} now"}[field]

    def point(self, n: int | None, field: str) -> Unclear:
        if n is None:
            words = field.removeprefix("missing: ")
            return Unclear(n=None, field="missing", text=MISSING.format(words=words), plain=f'whether "{words}" is another payment')
        offers: list[tuple[str, str]] = []
        if field in ("payee", "amount", "source"):
            text, offers = getattr(self, field)(self.ours[n], self.theirs[self.pairs[n]])
        else:
            text = {"action": ACTION, "extra": EXTRA, "not_now": NOT_NOW}[field].format(n=n)
        return Unclear(n=n, field=field, text=text, offers=offers, plain=self.plain(n, field))


def find(state: FlowState, bank: BankView) -> list[Unclear]:
    """Everything the two answers differ in and the customer has not settled. [] = they agree."""
    r = _Readings(state, bank)
    return [r.point(n, field) for n, field in r.issues()]


def in_plain_words(points: list[Unclear]) -> str:
    """For "I'm still not sure {...}": at most two points, so that the sentence stays readable."""
    return ", or ".join(p.plain for p in points[:2])


# ---------- the parser's question ----------

def _offers(q: AskQuestion, point: Unclear) -> bool:
    has = {(o.kind, o.value) for o in q.options}
    return all((k, v) in has or k == "number" and any(kind == k and same_number(v, value) for kind, value in has) for k, v in point.offers)


def not_asked(ask: AskCustomer, points: list[Unclear]) -> str | None:
    """The first point these questions do not cover, else None. Assumption: another payment may carry any number that is not itself
    being asked about, because the tool does not say how to number it."""
    named = {p.n for p in points if p.n is not None}
    for p in points:
        about = [q for q in ask.questions if (q.payment == p.n if p.n is not None else q.payment not in named)]
        if not any(_offers(q, p) for q in about):
            return p.text
    return None


# ---------- taps ----------

def settled_by_tap(state: FlowState, cents: dict[int, int | None]) -> set[tuple[int, str]]:
    """The points of the reserved round the customer tapped. Only if no words were typed in that round or later, and only if the
    new answer holds exactly the tapped value. "None of these" and yes/no buttons settle nothing: the readings must agree."""
    points, out = {(p.n, p.field) for p in state.unclear}, set()
    payments = {p.n: p for p in state.parser_answer.payments}
    for a in answered(state):
        p = payments.get(a.question.payment)
        if a.question.id not in state.validation_questions or not a.tap or a.loose or p is None:
            continue
        o = a.question.options[a.tap - 1]
        holds = {"payee": o.kind in ("payee", "account") and p.payee.ref == o.value
                 or o.kind == "number" and p.payee.ref is None and same_number(p.number_said, o.value),
                 "amount": o.kind == "amount" and cents[p.n] == to_cents(o.value),
                 "source": o.kind == "account" and p.source.ref == o.value}
        out |= {(p.n, f) for f, held in holds.items() if held and ((p.n, f) in points or f != "payee" and (p.n, "funds") in points)}
    return out
