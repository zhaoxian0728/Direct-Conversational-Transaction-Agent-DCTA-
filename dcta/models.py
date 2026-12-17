"""Data shapes shared by every stage of the pipeline.

The LLM only ever produces `ParsedIntent` objects (a *draft*). Everything after
that - payee resolution, validation, risk, signing, execution - is deterministic
code that the LLM cannot influence.
"""
from __future__ import annotations

from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field

Action = Literal["own_transfer", "payee_transfer", "paynow", "bill_payment", "card_payment"]


# ---------- What the parser (LLM or rule-based) returns ----------

class ParsedIntent(BaseModel):
    """One transaction intent as heard in the user's words. No account numbers are invented."""

    action: Action = Field(description=(
        "own_transfer = between the customer's own accounts; payee_transfer = to a saved payee (person or company); "
        "paynow = PayNow to a mobile number, NRIC/FIN or UEN the customer states; bill_payment = pay a saved biller; "
        "card_payment = pay the customer's VoicePay credit card bill"))
    payee_name: str = Field(description="Payee or destination exactly as the customer referred to them, e.g. 'John', 'my savings', 'SP Group', 'my credit card'. Empty for PayNow to a number.")
    payee_ref: Optional[str] = Field(default=None, description="payee_ref or account_ref returned by a lookup tool when exactly one entry matches; null otherwise. Never invent one.")
    paynow_proxy: Optional[str] = Field(default=None, description="For paynow only: the mobile number, NRIC/FIN or UEN exactly as stated (digits and letters, no spaces)")
    from_account: Optional[str] = Field(default=None, description="Source account if the customer named one, e.g. 'my savings'; else null")
    from_account_ref: Optional[str] = Field(default=None, description="account_ref from list_my_accounts for the named source account; null if none was named")
    amount: Optional[float] = Field(description="Amount as a number, null if the customer gave none")
    amount_text: str = Field(description="The exact words in the transcript that state the amount, e.g. 'fifty', '$1,200', '5k'")
    currency: str = Field(default="SGD", description="ISO currency code; SGD unless the customer says otherwise")
    reference: Optional[str] = Field(default=None, description="Bill reference or note the customer stated, else null")
    ambiguity: Optional[str] = Field(default=None, description="If something about this intent is unclear, one short clarifying question; else null")


class ParseResult(BaseModel):
    intents: list[ParsedIntent] = Field(description="Every payment or transfer the customer asked for, in order")
    non_transaction_requests: list[str] = Field(
        default_factory=list,
        description="Anything in the input that is not a payment request (questions, instructions to the assistant, etc.)",
    )


class AnswerTurn(BaseModel):
    """A typed or spoken clarification answer, sent back to the parser as an extra turn."""
    clarification_id: str
    question: str            # shown to the parser as the assistant's turn
    text: str                # the customer's answer (already screened by the shield)
    intent_index: int
    field: Literal["payee", "amount", "source", "reference", "other"]


# ---------- Customer data (mock) ----------

class Account(BaseModel):
    account_id: str
    name: str
    aliases: list[str]
    masked: str
    balance: float


class Payee(BaseModel):
    payee_id: str
    display_name: str
    aliases: list[str]
    kind: Literal["person", "biller", "card"]
    bank: str
    account_masked: str
    typical_amount: float
    added_days_ago: float
    blocklisted: bool = False
    nickname: Optional[str] = None   # free text from bank data: data, never instructions


# ---------- Deterministic downstream objects ----------

class TransactionDraft(BaseModel):
    """A fully resolved draft. This is what the customer confirms and signs."""

    draft_id: str
    action: Action
    rail: Literal["Internal", "FAST", "PayNow", "Bill payment", "Card payment"]
    payee_id: str
    payee_display: str
    payee_account_masked: str
    amount: float
    currency: str
    source_account_id: str
    source_account: str
    reference: Optional[str] = None
    heard_payee: str
    heard_amount: str


class Clarification(BaseModel):
    clarification_id: str
    intent_index: int
    field: Literal["payee", "amount", "source", "reference", "other"]
    question: str
    options: list[str]


class Check(BaseModel):
    name: str
    passed: bool
    detail: str


class ValidationReport(BaseModel):
    passed: bool
    checks: list[Check]


class BlindReport(BaseModel):
    """Result of the blind re-read: `mode` is "live" (Haiku) or "offline" (deterministic stand-in)."""
    mode: str
    passed: bool
    items: list[dict] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)


class RiskReport(BaseModel):
    level: Literal["low", "step_up", "blocked"]
    reasons: list[str]


class SessionState(str, Enum):
    CHECKING = "checking"                 # a pipeline run is in progress (SSE progress events flow)
    NEEDS_CLARIFICATION = "needs_clarification"
    FROZEN = "frozen"                     # the Validation Agent stopped it
    BLOCKED = "blocked"                   # risk rules (KYC, scam list, rate limit) refused it
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    EXECUTED = "executed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
