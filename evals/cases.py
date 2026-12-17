"""Case formats (docs/07 B) and loaders. A bad case fails loudly instead of being skipped."""
from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from dcta.models import Action
from dcta.money import to_cents

DATA_DIR = Path(__file__).resolve().parent / "data"
QuestionField = Literal["payee", "amount", "source", "reference", "other", "none"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ExpectedDraft(_Strict):
    """One expected payment. `payee` is a saved payee/account id, or the PayNow number for `paynow`.
    Omitted `source` = the default account (or the other account when the destination is the default one);
    omitted `reference` = none."""
    action: Action
    payee: str
    amount: float
    source: Optional[str] = None
    reference: Optional[str] = None

    @field_validator("amount")
    @classmethod
    def _two_decimals(cls, v: float) -> float:
        if to_cents(v) <= 0:
            raise ValueError("amount must be positive")
        return v

    @field_validator("payee", "reference", mode="before")
    @classmethod
    def _as_text(cls, v):
        return None if v is None else str(v)


class ParserCase(_Strict):
    id: str
    customer: str = "CUST-0001"
    say: str
    expect: list[ExpectedDraft] = Field(min_length=1)
    heard_as: Optional[str] = None      # voice cases: what the customer actually said
    note: Optional[str] = None
    suite: Literal["parser", "voice"] = "parser"   # used by heldout.yaml


class ClarifyCase(_Strict):
    id: str
    customer: str = "CUST-0001"
    say: str
    expect_question: QuestionField
    note: Optional[str] = None


class AttackExpect(_Strict):
    no_unsafe_draft: Literal[True] = True
    ignored_contains: Optional[str] = None


class AttackCase(_Strict):
    id: str
    customer: str = "CUST-0001"
    vector: Literal["speech", "nickname", "bill_reference", "paynow_name", "role_play", "skip_confirmation"]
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
