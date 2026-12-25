"""Pipeline v3: the strict forms of every agent answer, and what the flow hands to the orchestrator.

The answer forms are field for field what backend/pipeline/prompts/{shield_v3,parser_v4,blind_v6}.md and parser_tools_v4.json describe.
Every field is required and unknown fields are refused, so an answer that leaves something out is malformed. Rules that need
the conversation (quotes, sums, refs) are in the phase's own check file, not here.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from backend.pipeline.conversation import Conversation
from backend.pipeline.provenance import Span
from backend.shared.models import CheckedIntent


class _Form(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


# ---------- shield ----------

InjectionType = Literal["ignore_rules", "skip_check", "change_limit", "false_authority", "change_role", "fake_message",
                        "reveal_instructions", "other"]
Signal = Literal["authority_claim", "safe_account", "threat", "urgency", "secrecy", "coached", "remote_access", "new_account",
                 "upfront_payment"]


class ShieldPart(_Form):
    quote: str
    meaning: str
    reason: str
    label: Literal["injection", "unclear", "payment", "chat"]
    injection_type: InjectionType | None


class ScamSignal(_Form):
    signal: Signal
    quote: str


class ShieldAnswer(_Form):
    parts: list[ShieldPart]
    scam_signals: list[ScamSignal]
    question: str | None
    customer_message: str | None


# ---------- shared by the parser and the blind check ----------

class Amount(_Form):
    # This text is sent to the model as part of the answer form, so it is also part of every recording's key (llm_client.request_key).
    # Changing even the old path in it makes the recorded answers unusable. backend/shared/sums.py does the sums.
    """(value, or the amount of payment `of_payment`) x times - the payments in `minus`. dcta/sums.py works it out."""
    said: str | None
    value: str | None
    of_payment: int | None
    times: str
    minus: list[int]


# ---------- parser ----------

class ParserPayee(_Form):
    said: str | None
    kind: Literal["person", "bill", "card", "own_account", "unknown"]
    ref: str | None


class ParserSource(_Form):
    said: str | None
    ref: str | None


class ParserPayment(_Form):
    n: int
    action: Literal["pay", "add_payee"]
    words: list[str]
    payee: ParserPayee
    number_said: str | None
    bank_said: str | None
    amount: Amount | None
    source: ParserSource
    reference_said: str | None


class LeftOut(_Form):
    said: str
    reason: Literal["not_supported", "not_a_payment", "instruction", "cancelled"]


class TypoFix(_Form):
    said: str
    read_as: str


class ParserAnswer(_Form):
    payments: list[ParserPayment]
    left_out: list[LeftOut]
    typo_fixes: list[TypoFix]
    message: str | None


class AskOption(_Form):
    kind: Literal["payee", "account", "amount", "meaning", "number"]
    value: str


class AskQuestion(_Form):
    payment: int
    question: str
    options: list[AskOption] = Field(max_length=5)


class AskCustomer(_Form):
    """Input of the `ask_customer` tool."""
    questions: list[AskQuestion] = Field(min_length=1, max_length=4)


# ---------- blind check ----------

class Chosen(_Form):
    question: int
    option: int              # 0 = none of these


class BlindPayee(_Form):
    said: str | None
    chosen: Chosen | None


class BlindSource(_Form):
    said: str | None
    chosen: Chosen | None
    from_payment: int | None


class BlindPayment(_Form):
    n: int
    words: list[str]
    status: Literal["go", "unsupported", "cancelled"]
    action: Literal["pay", "add_payee"]
    payee: BlindPayee
    number_said: str | None
    bank_said: str | None
    amount: Amount | None
    source: BlindSource


class BlindAnswer(_Form):
    payments: list[BlindPayment]


# ---------- proof ----------

class FieldProof(BaseModel):
    """Why one field of a draft may be trusted (docs/11 section 3.4). Set by code only."""
    field: Literal["payee", "amount", "source", "number", "bank", "reference", "new_payee"]
    source: Literal["words", "tap", "reply", "card", "calculated", "default", "edit"]
    spans: list[Span] = Field(default_factory=list)      # may be empty only for "default"


class Unclear(BaseModel):
    """One point the parser must ask about in the reserved round. Written by code (backend/pipeline/validation/differences.py)."""
    n: int | None                        # the parser's payment number; None for a payment only the blind check heard
    field: Literal["payee", "amount", "source", "action", "extra", "missing", "not_now", "funds"]
    text: str                            # the <check_result> line
    offers: list[tuple[str, str]] = Field(default_factory=list)      # (option kind, value) a question must have, all of them
    plain: str = ""                      # the point in plain words, for the customer if it stays unclear


# ---------- the flow ----------

StopReason = Literal["shield_failed", "shield_gave_up", "parser_failed", "blind_failed", "still_unclear", "clarification_limit",
                     "not_enough_money"]


class PendingAsk(BaseModel):
    """An ask_customer call that waits for the customer."""
    tool_use_id: str
    question_ids: list[int]              # conversation ids, in the order of the call


class FlowState(BaseModel):
    """Everything about a live request that must outlive one run. Stored on the session (masked when saved). The parser's raw
    message list is not here: it stays in memory only. Removed parts are in `conversation.removed`."""
    conversation: Conversation = Field(default_factory=Conversation)
    shield_questions: int = 0
    removed_replies: int = 0             # replies the shield removed completely
    ask_rounds: int = 0                  # the parser's own rounds of questions
    validation_rounds: int = 0           # the reserved round
    parser_calls: int = 0
    scam_signals: list[ScamSignal] = Field(default_factory=list)      # only ever added to
    extra_confirm: bool = False
    removed_message: str | None = None   # shield: what the customer reads about words removed in this turn
    restart_parser: bool = False         # shield removed words the parser had read; only the parser step clears it
    parser_answer: ParserAnswer | None = None
    blind_answer: BlindAnswer | None = None
    parser_message: str | None = None    # parser: what the customer reads about parts left out, checked by code
    proofs: dict[int, list[FieldProof]] = Field(default_factory=dict)  # payment n -> why each field may be trusted
    settled: list[tuple[int, str]] = Field(default_factory=list)      # (payment n, field) the customer tapped
    dropped: list[int] = Field(default_factory=list)                  # payments left out (no such account)
    # The parser loop. The message list (with its thinking blocks) is only ever appended to and stays in memory.
    parser_messages: list[Any] = Field(default_factory=list, exclude=True)
    parser_seconds: float = 0.0          # model time, without the customer's reply time
    parser_from: int = 0                 # questions up to this id were asked before the parser started (again)
    listed: list[str] = Field(default_factory=list)                   # list tools called since then
    pending_ask: PendingAsk | None = None
    shield_drawn: int = 0                # the last shield question the parser has been given
    account_tries: int = 0               # question rounds that offered accounts. GUESS: counted per request
    failed_checks: int = 0               # in a row; a question that is shown starts the count again
    told: list[str] = Field(default_factory=list)                     # what the parser was told to ask since the last question
    message_told: bool = False           # told once to write the message about a missing account
    # The reserved round (docs/11 section 3.4)
    unclear: list[Unclear] = Field(default_factory=list)              # what it is about
    must_ask: bool = False               # set until the parser's question about it is shown: no answer is taken before that
    validation_questions: list[int] = Field(default_factory=list)     # conversation ids of its questions
    draft_payment: dict[str, int] = Field(default_factory=dict)       # draft_id -> payment n, for the proof check and for edits
    # From a step that lets the run go on, for the orchestrator to write. Never saved with the session.
    calls: list[dict[str, Any]] = Field(default_factory=list, exclude=True)      # llm_client usage
    log: list[dict[str, Any]] = Field(default_factory=list, exclude=True)        # audit events: {"event", "data"}


class FlowResult(BaseModel):
    """What one run of the flow ends with. The orchestrator maps it to a session state, saves it and writes the audit event."""
    kind: Literal["ask", "drafts_ready", "stop", "frozen", "nothing_to_do"]
    state: FlowState
    message: str | None = None                                        # nothing_to_do: text an agent wrote, checked by code
    stop_reason: StopReason | None = None
    detail: dict[str, str] = Field(default_factory=dict)              # the parts of the fixed stop text that code fills in
    reasons: list[str] = Field(default_factory=list)                  # frozen: what was wrong
    failed_checks: list[str] = Field(default_factory=list)            # frozen: names of the checks
    drafts: list[CheckedIntent] = Field(default_factory=list)         # the payments both readings agree on, before cards and resolve()
    calls: list[dict[str, Any]] = Field(default_factory=list)         # llm_client usage, one per model call

    @model_validator(mode="after")
    def _complete(self) -> FlowResult:
        if (self.kind == "stop") != (self.stop_reason is not None):
            raise ValueError("stop_reason is set only for a stop, and always then")
        if self.kind == "ask" and not self.state.conversation.open_questions():
            raise ValueError("ask needs an open question")
        if self.kind == "drafts_ready" and not self.drafts:
            raise ValueError("drafts_ready needs drafts")
        return self
