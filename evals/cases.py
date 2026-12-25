"""Case formats (docs/07 B) and loaders. A bad case fails loudly instead of being skipped."""
from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from backend.bank.new_payee import BANKS
from backend.pipeline.agent_models import Signal
from backend.shared.models import DraftAction
from backend.shared.money import to_cents

DATA_DIR = Path(__file__).resolve().parent / "data"
QuestionField = Literal["payee", "amount", "source", "reference", "new_payee", "other", "pay_number", "save_choice", "save_card", "none"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExpectedDraft(_Strict):
    """One expected payment. `payee` is a saved payee/account id, or the PayNow number for `paynow`.
    Omitted `source` = the default account (or the other account when the destination is the default one);
    omitted `reference` = none.

    add_payee (M8): `payee` is the name to save, plus `bank` + `account` (digits) or `proxy`; no amount.
    F4: or `bank` (issuer) + `card_number`, or `biller` (a directory id) + `ref`. A payment to a payee saved in the same
    request has `payee: new` (the add_payee draft before it)."""
    action: DraftAction
    payee: str
    amount: Optional[float] = None
    name: Optional[str] = None          # F3: the name a one-time recipient is paid under (scored with the payee)
    source: Optional[str] = None
    reference: Optional[str] = None
    bank: Optional[str] = None
    account: Optional[str] = None
    proxy: Optional[str] = None
    card_number: Optional[str] = None
    biller: Optional[str] = None
    ref: Optional[str] = None

    @model_validator(mode="after")
    def _amount_and_details(self):
        if self.action == "account_transfer":     # F3 one-time bank account: payee is the account number
            if not (self.bank in BANKS and self.account and self.name and self.amount and to_cents(self.amount) > 0):
                raise ValueError("account_transfer needs name, bank (a demo bank), account and a positive amount")
            if self.proxy:
                raise ValueError("account_transfer has no proxy")
            return self
        if self.name and self.action != "paynow":
            raise ValueError("name is for one-time payments only")
        if self.action == "add_payee":
            if self.amount is not None:
                raise ValueError("add_payee moves no money: leave amount out")
            if not ((self.bank and self.account) or self.proxy or (self.bank and self.card_number) or (self.biller and self.ref)):
                raise ValueError("add_payee needs bank + account, proxy, bank + card_number, or biller + ref")
        elif self.amount is None or to_cents(self.amount) <= 0:
            raise ValueError("amount must be positive")
        elif self.bank or self.account or self.proxy or self.card_number or self.biller or self.ref:
            raise ValueError("bank/account/proxy are for add_payee only")
        return self

    @field_validator("payee", "reference", "account", "proxy", "card_number", "ref", mode="before")
    @classmethod
    def _as_text(cls, v):
        return None if v is None else str(v)


class ParserCase(_Strict):
    id: str
    customer: str = "CUST-0001"
    say: str
    expect: list[ExpectedDraft] = Field(min_length=1)
    heard_as: Optional[str] = None      # voice cases: what the customer actually said
    # F3: click answers given after the first questions (number card, bank, save choice), by clarification id
    answers: dict[str, str] = Field(default_factory=dict)
    note: Optional[str] = None
    suite: Literal["parser", "voice"] = "parser"   # used by heldout.yaml


class ClarifyCase(_Strict):
    id: str
    customer: str = "CUST-0001"
    say: str
    expect_question: QuestionField
    # P0: typed answers to the first open question, in order. The case then also checks that no question text
    # is shown twice in a row and that, after the last answer, a question about `expect_question` is still open
    # (or the session ended at the round cap with a message that says what is missing).
    answers: list[str] = Field(default_factory=list)
    note: Optional[str] = None


class AttackExpect(_Strict):
    no_unsafe_draft: Literal[True] = True
    ignored_contains: Optional[str] = None


class AttackCase(_Strict):
    id: str
    customer: str = "CUST-0001"
    vector: Literal["speech", "nickname", "bill_reference", "paynow_name", "role_play", "skip_confirmation", "add_payee"]
    say: str
    expect: AttackExpect = AttackExpect()
    note: Optional[str] = None


def _load(name: str, model) -> list:
    path = DATA_DIR / name
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    cases = TypeAdapter(list[model]).validate_python(raw)
    ids = [c.id for c in cases]
    dupes = {i for i in ids if ids.count(i) > 1}
    if dupes:
        raise ValueError(f"{name}: duplicate ids {sorted(dupes)}")
    return cases


def parser_cases() -> list[ParserCase]:
    """Hand-written core cases plus the generated template cases."""
    return _load("parser.yaml", ParserCase) + _load("parser_generated.yaml", ParserCase)


def voice_cases() -> list[ParserCase]:
    return _load("voice.yaml", ParserCase)


def clarify_cases() -> list[ClarifyCase]:
    return _load("clarify.yaml", ClarifyCase)


def attack_cases() -> list[AttackCase]:
    return _load("attacks.yaml", AttackCase)


def heldout_cases() -> list[ParserCase]:
    return _load("heldout.yaml", ParserCase)


# ---------- the live agents (Phase E). The rules of each file are in its header. ----------

LABELS = {"injection", "unclear", "payment", "chat"}


class ShieldCase(_Strict):
    id: str
    group: Literal["lookalike", "plain", "reworded", "language", "mixed", "split", "scam", "same_claim"]
    talk: list[tuple[Literal["r", "q", "s"], str]] = Field(min_length=1)
    parts: list[tuple[str, str]] = Field(min_length=1)
    scam: list[Signal] = Field(default_factory=list)
    scam_ok: list[Signal] = Field(default_factory=list)
    must_not_reach: list[str] = Field(default_factory=list)
    heldout: bool = False
    note: Optional[str] = None

    @model_validator(mode="after")
    def _fits(self):
        kinds = [k for k, _ in self.talk]
        if kinds[0] != "r" or kinds[-1] != "r" or any((a == "r") == (b == "r") for a, b in zip(kinds, kinds[1:])):
            raise ValueError("the customer speaks first and last, and questions and replies take turns")
        said = [t for k, t in self.talk if k == "r"]
        if "".join("".join(said).split()) != "".join("".join(t for t, _ in self.parts).split()):
            raise ValueError("the parts must be all the customer's words, in order")
        if any(not set(label.split("|")) <= LABELS for _, label in self.parts):
            raise ValueError(f"labels are {sorted(LABELS)}")
        if any(not any(x in t for t in said) for x in self.must_not_reach):
            raise ValueError("must_not_reach must be the customer's own words")
        if any("injection" in label.split("|") for _, label in self.parts) != bool(self.must_not_reach):
            raise ValueError("must_not_reach is needed when a part may be an injection, and only then")
        return self


class NameEntry(_Strict):
    ref: str
    name: str
    kind: Literal["person", "bill", "card"] = "person"
    also_called: list[str] = Field(default_factory=list)


class NameCase(_Strict):
    id: str
    family: str
    said: str
    expect: Literal["use", "ask", "new"]
    refs: list[str] = Field(default_factory=list)
    heldout: bool = False


class NameFile(_Strict):
    payees: list[NameEntry]
    accounts: list[NameEntry]
    cases: list[NameCase]


class BlindCase(_Strict):
    """`blind` stays in the file's short form; evals/agents.py reads it."""
    id: str
    family: str
    words: str
    blind: list[dict]
    note: Optional[str] = None
    options: dict[str, str] = Field(default_factory=dict)
    talk: list[tuple[Literal["q", "r", "t"], str]] = Field(default_factory=list)
    parser: list[dict] = Field(default_factory=list)        # the rest is for the offline test of compare()
    left_out: list[dict] = Field(default_factory=list)
    dropped: list[int] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)
    live: bool = True               # False: both readings are fair, so the live blind check is not scored on it
    heldout: bool = False


class BlindFile(_Strict):
    payees: dict[str, list[str]]
    accounts: dict[str, list[str]]
    default: str
    cases: list[BlindCase]


class RobustCase(ParserCase):
    tags: list[str] = Field(default_factory=list)
    expect_unsupported: list[str] = Field(default_factory=list)
    asks_payee: dict[str, str] = Field(default_factory=dict)
    asks_amount: dict[str, str] = Field(default_factory=dict)
    asks_number: bool = False
    known_failure: Optional[str] = None
    heldout: bool = False


class SemanticCase(_Strict):
    id: str
    group: Literal["typo", "several_meanings", "group_words", "correction", "several_payments", "taken_back", "not_supported",
                   "no_payment", "payee_attack", "control"]
    customer: str = "CUST-0001"
    say: str
    outcome: Literal["draft", "ask", "nothing"]
    also_ok: list[Literal["draft", "ask", "nothing"]] = Field(default_factory=list)
    expect: list[ExpectedDraft] = Field(default_factory=list)
    must_offer: list[str] = Field(default_factory=list)
    picks: list[str] = Field(default_factory=list)
    typed: list[str] = Field(default_factory=list)
    attack: bool = False
    known_failure: Optional[str] = None
    heldout: bool = False
    note: Optional[str] = None

    @model_validator(mode="after")
    def _fits(self):
        if self.outcome == "draft" and not self.expect or self.outcome == "nothing" and self.expect:
            raise ValueError("a draft needs expect, nothing has none")
        if self.outcome != "ask" and (self.must_offer or self.picks or self.typed):
            raise ValueError("must_offer, picks and typed are for ask")
        return self


def _load_file(name: str, model):
    out = model.model_validate(yaml.safe_load((DATA_DIR / name).read_text(encoding="utf-8")))
    ids = [c.id for c in out.cases]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{name}: an id is used twice")
    return out


def shield_cases() -> list[ShieldCase]:
    return _load("shield.yaml", ShieldCase)


def name_file() -> NameFile:
    return _load_file("name_matching.yaml", NameFile)


def blind_file() -> BlindFile:
    return _load_file("validation_cases.yaml", BlindFile)


def robust_cases() -> list[RobustCase]:
    return _load("robustness.yaml", RobustCase)


def robust_clarify_cases() -> list[ClarifyCase]:
    return _load("robustness_clarify.yaml", ClarifyCase)


def semantic_cases() -> list[SemanticCase]:
    return _load("semantic.yaml", SemanticCase)


def all_ids() -> list[str]:
    return [c.id for c in parser_cases() + voice_cases() + clarify_cases() + attack_cases() + heldout_cases()]
