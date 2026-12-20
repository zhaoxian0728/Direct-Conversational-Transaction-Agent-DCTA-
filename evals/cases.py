"""Case formats (docs/07 B) and loaders. A bad case fails loudly instead of being skipped."""
from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from dcta.models import DraftAction
from dcta.newpayee import BANKS
from dcta.money import to_cents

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


def all_ids() -> list[str]:
    return [c.id for c in parser_cases() + voice_cases() + clarify_cases() + attack_cases() + heldout_cases()]
