"""Data shapes shared by every stage of the pipeline.

The LLM only ever produces `ParsedIntent` objects (a *draft*). Everything after
that - payee resolution, validation, risk, signing, execution - is deterministic
code that the LLM cannot influence.
"""
from __future__ import annotations

from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from backend.shared import config

Action = Literal["own_transfer", "payee_transfer", "paynow", "bill_payment", "card_payment", "add_payee"]
# Draft-only (F3): a one-time payment to a bank account the customer typed. The parser never returns it.
DraftAction = Literal["own_transfer", "payee_transfer", "paynow", "bill_payment", "card_payment", "add_payee", "account_transfer"]
QuestionField = Literal["payee", "amount", "source", "reference", "new_payee", "other", "pay_number", "save_choice", "save_card"]


# ---------- What the parser (LLM or rule-based) returns ----------

class ParsedIntent(BaseModel):
    """One transaction intent as heard in the user's words. No account numbers are invented."""

    action: Action = Field(description=(
        "own_transfer = between the customer's own accounts; payee_transfer = to a saved payee (person or company); "
        "paynow = PayNow to a mobile number, NRIC/FIN or UEN the customer states; bill_payment = pay a saved biller; "
        "card_payment = pay the customer's VoicePay credit card bill; "
        "add_payee = save a new payee (bank and account number, or a PayNow proxy). add_payee moves no money"))
    payee_name: str = Field(description="Payee or destination exactly as the customer referred to them, e.g. 'John', 'my savings', 'SP Group', 'my credit card'. Empty for PayNow to a number.")
    payee_ref: Optional[str] = Field(default=None, description="payee_ref or account_ref returned by a lookup tool when exactly one entry matches; null otherwise. Never invent one.")
    paynow_proxy: Optional[str] = Field(default=None, description="For paynow, or add_payee by PayNow: the mobile number, NRIC/FIN, UEN or VPA (name@bank) exactly as stated (no spaces)")
    from_account: Optional[str] = Field(default=None, description="Source account if the customer named one, e.g. 'my savings'; else null")
    from_account_ref: Optional[str] = Field(default=None, description="account_ref from list_my_accounts for the named source account; null if none was named")
    amount: Optional[float] = Field(description="Amount as a number, null if the customer gave none")
    amount_text: str = Field(description="The exact words in the transcript that state the amount, e.g. 'fifty', '$1,200', '5k'")
    currency: str = Field(default="SGD", description="ISO currency code; SGD unless the customer says otherwise")
    reference: Optional[str] = Field(default=None, description="Bill reference or note the customer stated, else null")
    ambiguity: Optional[str] = Field(default=None, description="If something about this intent is unclear, one short clarifying question; else null")
    new_payee_bank: Optional[str] = Field(default=None, description="add_payee only: the bank the customer named for the new payee, as said; else null")
    new_payee_account: Optional[str] = Field(default=None, description="add_payee only: the account number the customer said for the new payee (digits and dashes); else null. Never invent one.")


class CheckedIntent(ParsedIntent):
    """Pipeline v3: a payment the parser check has passed (made only by parser_check.to_intents). resolve() asks no question the
    parser has already settled. A class of its own, not a field of ParsedIntent: that is the form the old Claude parser fills in,
    and a model must never be able to mark its own answer as checked."""
    checked: Literal[True] = True
    n: int                                           # the parser's payment number
    kind: Literal["person", "bill", "card", "own_account"]
    number_said: Optional[str] = None                # as said; None when it is a masked card number
    number_prefill: Optional[str] = None             # shown in the number card for the customer to check
    number_problem: Optional[str] = None             # why that number can't be used as it is
    depends_on: list[int] = Field(default_factory=list)   # payments this amount was worked out from


class SpokenIntent(ParsedIntent):
    """Offline mode: the number was said one digit at a time, so the card opens with the digits heard, for the customer to check.
    A class of its own for the same reason as CheckedIntent."""
    number_prefill: str
    number_problem: Optional[str] = None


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
    field: QuestionField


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
    added_by: Literal["seed", "assistant"] = "seed"   # "assistant": added by an add_payee payload (S$500 cap rule)
    paynow_proxy: Optional[str] = None               # saved PayNow payee: paid on the PayNow rail


# ---------- Deterministic downstream objects ----------

class TransactionDraft(BaseModel):
    """A fully resolved draft. This is what the customer confirms and signs."""

    draft_id: str
    action: DraftAction
    rail: Literal["Internal", "FAST", "PayNow", "Bill payment", "Card payment", "Payee setup"]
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
    # add_payee only (amount is 0, nothing is paid): {"name", "method", ...that method's fields} (see newpayee.METHOD_KEYS)
    new_payee: Optional[dict[str, str]] = None
    # F2: fields the customer changed in the edit form ("source_account", "amount", "reference"). Goes into the
    # signed payload so the audit log and the gateway can see it. Empty for a draft nobody edited.
    edited: list[str] = Field(default_factory=list)
    # F3: a payment to someone who isn't a saved payee, paid once ("No, just this once"). `recipient` is
    # {"proxy"} (PayNow) or {"bank", "account"}; `registered_name` is the PayNow directory's masked name.
    one_time: bool = False
    recipient: Optional[dict[str, str]] = None
    registered_name: Optional[str] = None


class EditRecord(BaseModel):
    """One field the customer changed in the confirmation edit form (audit event `draft_edited`)."""
    draft_id: str
    field: Literal["source_account", "amount", "reference", "recipient"]
    before: Optional[str] = None
    after: Optional[str] = None


class Clarification(BaseModel):
    clarification_id: str
    intent_index: int
    field: QuestionField
    question: str
    options: list[str]
    # F3: how the page draws it. "choice" = option buttons (default); "number_card" = alert + one number field + chips
    # (options = near-miss chips); "save_choice" = "Save X for next time?" (options = the two fixed answers).
    kind: Literal["choice", "number_card", "save_choice", "save_card"] = "choice"
    alert: Optional[str] = None      # amber line above the question ("Jayden isn't one of your saved payees.")
    info: Optional[str] = None       # a fact found by code ("PayNow found this number: TAN J** H**")
    prefill: Optional[str] = None    # a number the customer already said, shown in the card ("From what you said")
    problem: Optional[str] = None    # why that number can't be used
    name: Optional[str] = None       # the payee name the card is about
    # F4 (kind "save_card"): {"values": {...}, "origins": {field: said|typed}, "problems": {field: text}, "with_payment": bool}
    # Number card: {"kind": the type it opens on, "bank": the bank already named, "heard": bool}. Both cards: "registered" (masked name)
    # and "name_warning" when the PayNow name isn't the name the customer gave.
    card: Optional[dict] = None


class Check(BaseModel):
    name: str
    passed: bool
    detail: str
    source: str = "words"      # "edit": grounded by a value the customer typed in the edit form (F2)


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


# ---------- What the page sends (pipeline v3) ----------

MAX_REPLIES = 20                    # items in one round, far above the 4 questions a round can hold


class ReplyItemReq(BaseModel):
    """The answer to one live question. The same form in `POST /reply` and in the mic's start message."""
    model_config = ConfigDict(extra="forbid")
    question_id: StrictInt
    option: StrictInt | Literal["none"] | None = None
    text: str | None = Field(default=None, max_length=config.REPLY_MAX_CHARS)
