"""Pipeline v3: the validator's word checks in live mode (docs/11 section 3.4). Every field of every draft needs an accepted proof.

build() collects why each field may be trusted. check() then tests each reason again, from the conversation and the card answers and
not from the draft: a proof only names a reason, it is never taken at its word. Every amount is worked out again with sums.py.
A nickname, a note, a PayNow name or any other text that is not the customer's own is never a proof.
"""
from __future__ import annotations

import json

from backend.bank.new_payee import bank_in, clean_name, normalise_card_values
from backend.bank.queries import BankView
from backend.pipeline.agent_models import FieldProof, FlowState, ParserPayment
from backend.pipeline.parser.check import _names
from backend.pipeline.parser.questions import answered, in_words, read_number, same_number
from backend.pipeline.provenance import Span
from backend.pipeline.resolver import payee_option
from backend.shared.models import Check, TransactionDraft
from backend.shared.money import fmt, to_cents
from backend.shared.name_rule import usable_without_asking
from backend.shared.numbers import extract_amounts
from backend.shared.sums import final_cents

FAILED = "only_untrusted_source"
EDIT_FIELD = {"amount": "amount", "source": "source_account", "reference": "reference", "number": "recipient", "bank": "recipient"}


def _card(field: str, text: str, source: str = "card") -> FieldProof:
    return FieldProof(field=field, source=source, spans=[Span(text=text, provenance="customer", source="card")])


def needed(d: TransactionDraft) -> list[str]:
    """The fields of this draft that must have a proof."""
    if d.action == "add_payee":
        return ["new_payee"]
    if d.action == "account_transfer":
        out = ["payee", "number", "bank"]
    elif d.action == "paynow":
        out = ["payee", "number"] if d.one_time else ["number"]          # without a name, only the number says who gets it
    else:
        out = ["payee"]
    return [*out, "amount", "source", *(["reference"] if d.reference else [])]


def _position(n: int, state: FlowState) -> int:
    """Which `c<i>-` card answers belong to payment n."""
    return [p.n for p in state.parser_answer.payments if p.n not in state.dropped].index(n)


def build(drafts: list[TransactionDraft], state: FlowState, answers: dict[str, str]) -> dict[str, list[FieldProof]]:
    """draft_id -> a proof for each field that has one. The newest reason wins: words, then the card, then the edit form."""
    out = {}
    for d in drafts:
        n = state.draft_payment[d.draft_id]
        key = f"c{_position(n, state)}-"
        got = {p.field: p for p in state.proofs.get(n, [])}
        got |= {field: _card(field, answers[key + field]) for field in ("number", "bank") if key + field in answers}
        if key + "payee" in answers:                                    # "Choose a saved payee" on the card
            got["payee"] = _card("payee", answers[key + "payee"], "tap")
        if key + "savecard" in answers:
            got["new_payee"] = _card("new_payee", answers[key + "savecard"])
        elif d.action == "add_payee" and "number" not in got:            # a name alone does not say where the money goes
            got.pop("new_payee", None)
        if d.payee_id.startswith("P-N-") and "new_payee" in got:         # paid to the payee this same request saves
            got["payee"] = got["new_payee"].model_copy(update={"field": "payee"})
        got |= {f: FieldProof(field=f, source="edit") for f, edited in EDIT_FIELD.items() if edited in d.edited}
        out[d.draft_id] = [got[f] for f in needed(d) if f in got]
    return out


def amounts(state: FlowState, drafts: list[TransactionDraft]) -> dict[int, int | None]:
    """payment n -> cents, worked out again. An amount changed in the edit form replaces what the customer said, and every amount
    that was calculated from it follows. Raises BadSum when that is no longer possible."""
    edited = {state.draft_payment[d.draft_id]: to_cents(d.amount) for d in drafts if "amount" in d.edited}
    rows = [p.model_dump() for p in state.parser_answer.payments]
    for row in rows:
        if row["n"] in edited:
            row["amount"] = {"said": None, "value": fmt(edited[row["n"]]), "of_payment": None, "times": "1", "minus": []}
    return final_cents(rows)


class _Proofs:
    def __init__(self, drafts: list[TransactionDraft], state: FlowState, bank: BankView, answers: dict[str, str]):
        self.drafts, self.state, self.bank, self.answers = drafts, state, bank, answers
        self.payees, self.accounts = _names(bank)
        self.everyone = {**self.payees, **self.accounts}
        self.words = state.conversation.kept_texts()
        self.by_n = {p.n: p for p in state.parser_answer.payments}
        self.cents = amounts(state, drafts)
        self.edited = {state.draft_payment[d.draft_id] for d in drafts if "amount" in d.edited}

    # ---------- what the customer said or chose ----------

    def said(self, text: str | None) -> bool:
        taps = [t for a in answered(self.state) if a.tap for t in (a.question.options[a.tap - 1].value, a.question.options[a.tap - 1].agent_text)]
        return bool(text) and in_words(text, self.words + taps)

    def chosen(self, n: int, kind: str) -> set[str]:
        """The values of this kind the customer tapped, or was offered and answered in words. Both readers agree on those.
        A question about several payments names the first of them, so earlier numbers count too."""
        out: set[str] = set()
        for a in answered(self.state):
            offered = {o.value for o in a.question.options if o.kind == kind}
            if (a.question.payment or 0) > n or a.tap == 0:
                continue
            tapped = a.question.options[a.tap - 1] if a.tap else None
            out |= offered if a.typed or a.loose else {tapped.value} & offered if tapped else set()
        return out

    def answer(self, n: int, name: str) -> str | None:
        return self.answers.get(f"c{_position(n, self.state)}-{name}")

    # ---------- one field each: is this proof true, and is it about this value? ----------

    def payee(self, d: TransactionDraft, p: ParserPayment, proof: FieldProof) -> bool:
        said = p.payee.said
        if d.payee_id.startswith("P-N-"):
            add = next((x for x in self.drafts if x.action == "add_payee" and x.payee_id == d.payee_id), None)
            return add is not None and self.new_payee(add, p, proof)
        if d.one_time:                                                 # the name only; the number has its own proof
            if clean_name(said or ""):
                return self.said(said) and d.payee_display == clean_name(said)
            return d.payee_display == d.payee_account_masked
        picked = next((x for x in self.bank.payees if payee_option(x) == self.answer(p.n, "payee")), None)
        if picked is not None:
            return picked.payee_id == d.payee_id
        if proof.source == "words":
            return self.said(said) and usable_without_asking(said, self.everyone) == d.payee_id
        return proof.source in ("tap", "reply") and d.payee_id in self.chosen(p.n, "payee") | self.chosen(p.n, "account")

    def number(self, d: TransactionDraft, p: ParserPayment, proof: FieldProof) -> bool:
        target = (d.recipient or {}).get("account") if d.action == "account_transfer" else d.payee_id.removeprefix("PN-")
        if d.action == "paynow" and target not in self.bank.paynow:
            return False
        if proof.source in ("edit", "card"):
            return proof.source == "edit" or read_number(self.answer(p.n, "number") or "").value == target
        return self._number_said(p, target)

    def _number_said(self, p: ParserPayment, target: str) -> bool:
        read = read_number(p.number_said or "")
        if not self.said(p.number_said) or read.value != target:
            return False
        return not read.spoken or any(same_number(v, target) for v in self.chosen(p.n, "number"))        # they saw the digits

    def bank_name(self, d: TransactionDraft, p: ParserPayment, proof: FieldProof) -> bool:
        name = (d.recipient or {}).get("bank")
        if proof.source in ("edit", "card"):
            return proof.source == "edit" or self.answer(p.n, "bank") == name
        return self.said(p.bank_said) and bank_in(p.bank_said) == name

    def new_payee(self, d: TransactionDraft, p: ParserPayment, proof: FieldProof) -> bool:
        np, raw = d.new_payee or {}, self.answer(p.n, "savecard")
        if proof.source == "card":
            return raw is not None and normalise_card_values(json.loads(raw)) == np
        if raw is not None or not self.said(p.payee.said) or clean_name(p.payee.said) != np.get("name"):
            return False
        if np.get("method") == "paynow":
            return self._number_said(p, np["proxy"])
        return np.get("method") == "bank" and self._number_said(p, np["account"]) and self.said(p.bank_said) and bank_in(p.bank_said) == np["bank"]

    def amount(self, d: TransactionDraft, p: ParserPayment, proof: FieldProof) -> bool:
        return self.cents[p.n] == to_cents(d.amount) and self._amount_given(p.n)

    def _amount_given(self, n: int) -> bool:
        """Every number in the sum comes from the customer, down to the first one."""
        p = self.by_n[n]
        if n in self.edited:
            return True
        if p.amount is None or not self.said(p.amount.said):
            return False
        if p.amount.value is not None:
            value = to_cents(p.amount.value)
            read = [to_cents(round(v, 2)) for v, _ in extract_amounts(p.amount.said)]
            if read != [value] and value not in {to_cents(v) for v in self.chosen(n, "amount")}:
                return False
        links = [*p.amount.minus, *([p.amount.of_payment] if p.amount.of_payment is not None else [])]
        return all(self._amount_given(m) for m in links)

    def source(self, d: TransactionDraft, p: ParserPayment, proof: FieldProof) -> bool:
        if proof.source == "edit":
            return d.source_account_id in self.accounts
        if proof.source == "default":
            default = self.bank.default_source
            return p.source.ref is None and p.source.said is None and (d.source_account_id == default) == (d.payee_id != default)
        if proof.source == "calculated":
            return any(m.n < p.n and m.payee.ref == d.source_account_id for m in self.by_n.values())
        if proof.source == "words":
            return self.said(p.source.said) and usable_without_asking(p.source.said, self.everyone) == d.source_account_id
        return proof.source in ("tap", "reply") and d.source_account_id in self.chosen(p.n, "account")

    def reference(self, d: TransactionDraft, p: ParserPayment, proof: FieldProof) -> bool:
        return proof.source == "edit" or self.said(d.reference) and d.reference == p.reference_said

    def holds(self, field: str, d: TransactionDraft, proof: FieldProof) -> bool:
        test = {"bank": self.bank_name}.get(field) or getattr(self, field)
        if any(s.provenance != "customer" for s in proof.spans):
            return False
        return bool(test(d, self.by_n[self.state.draft_payment[d.draft_id]], proof))


FIELD_TEXT = {"payee": "who gets it", "number": "the number", "bank": "the bank", "amount": "the amount", "source": "the account it comes from",
              "reference": "the note", "new_payee": "the new payee's details"}


def check(drafts: list[TransactionDraft], proofs: dict[str, list[FieldProof]], state: FlowState, bank: BankView,
          answers: dict[str, str]) -> list[Check]:
    """One check per field that needs a proof. A missing or untrue one fails as `only_untrusted_source`."""
    p, out = _Proofs(drafts, state, bank, answers), []
    for i, d in enumerate(drafts, 1):
        have = {x.field: x for x in proofs.get(d.draft_id, [])}
        for field in needed(d):
            proof = have.get(field)
            ok = proof is not None and p.holds(field, d, proof)
            out.append(Check(name=f"{field}_proof" if ok else FAILED, passed=ok, source=proof.source if proof else "none",
                             detail=f"Step {i}: {FIELD_TEXT[field]} comes from you" if ok else f"Step {i}: {FIELD_TEXT[field]} did not come from you."))
    return out
