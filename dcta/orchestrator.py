"""Agent backend: session state machine tying the drafting stages together.

  text -> injection shield -> parser (LLM draft) -> resolver (clarify?) -> Validation Agent
       -> risk -> confirmation payload (canonical JSON)
  ...then, outside this module: the browser shows the confirmation, runs the mock biometric,
  signs with its device key and sends the request straight to the gateway.

The backend holds no signing key and cannot call the gateway on the customer's behalf.
Every step writes to the audit log.
"""
from __future__ import annotations

import json
from pathlib import Path
import uuid
from dataclasses import dataclass, field

from . import shield
from .audit import AuditLog
from .bank import ACCOUNTS, CUSTOMER
from .gateway import MockGateway
from .models import Clarification, ParseResult, RiskReport, SessionState, TransactionDraft, ValidationReport
from .numbers import amount_words
from .parser import get_parser
from .resolver import resolve
from .risk import RiskEngine
from .signing import OtpService, build_payload, canonical, payload_hash
from .validator import validate

ACTION_LABEL = {"own_transfer": "Transfer between own accounts", "payee_transfer": "Transfer to payee",
                "paynow": "PayNow", "bill_payment": "Bill payment", "card_payment": "Credit card payment"}


@dataclass
class Session:
    session_id: str
    user_words: list[str] = field(default_factory=list)
    parse: ParseResult | None = None
    answers: dict[str, str] = field(default_factory=dict)
    drafts: list[TransactionDraft] = field(default_factory=list)
    clarifications: list[Clarification] = field(default_factory=list)
    validation: ValidationReport | None = None
    risk: RiskReport | None = None
    state: SessionState = SessionState.NEEDS_CLARIFICATION
    freeze_reasons: list[str] = field(default_factory=list)
    ignored: list[dict] = field(default_factory=list)
    parser_trace: list[dict] = field(default_factory=list)
    payload_canonical: str | None = None
    step_up_token: str | None = None
    demo_otp: str | None = None
    receipts: list[dict] = field(default_factory=list)
    message: str = ""

    def view(self) -> dict:
        return {
            "session_id": self.session_id, "state": self.state.value, "message": self.message,
            "user_words": self.user_words,
            "parser_output": self.parse.model_dump() if self.parse else None,
            "non_transaction_requests": self.parse.non_transaction_requests if self.parse else [],
            "clarifications": [c.model_dump() for c in self.clarifications],
            "drafts": [d.model_dump() for d in self.drafts],
            "confirmation": confirmation_rows(self.drafts),
            "validation": self.validation.model_dump() if self.validation else None,
            "risk": self.risk.model_dump() if self.risk else None,
            "freeze_reasons": self.freeze_reasons, "ignored": self.ignored, "parser_trace": self.parser_trace,
            "demo_otp": self.demo_otp, "step_up_token": self.step_up_token, "receipts": self.receipts,
            "payload_canonical": self.payload_canonical,
            "payload_hash": payload_hash(self.payload_canonical) if self.payload_canonical else None,
        }


def confirmation_rows(drafts: list[TransactionDraft]) -> list[dict]:
    """The confirmation screen is a fixed template over draft fields, never LLM prose."""
    return [{"step": i + 1, "type": ACTION_LABEL[d.action], "rail": d.rail, "to": d.payee_display,
             "to_account": d.payee_account_masked, "from": d.source_account,
             "amount": f"{d.currency} {d.amount:,.2f}", "amount_words": amount_words(d.amount, d.currency),
             "heard": d.heard_amount, "reference": d.reference} for i, d in enumerate(drafts)]


class Orchestrator:
    def __init__(self, audit_path: str | Path = Path(__file__).resolve().parent.parent / "data" / "audit.jsonl", parser=None):
        self.audit = AuditLog(audit_path)
        self.parser = parser or get_parser()
        self.balances = {a.account_id: a.balance for a in ACCOUNTS}
        self.otp = OtpService()
        self.risk = RiskEngine()
        self.gateway = MockGateway(self.otp, self.risk, self.balances,
                                   is_validated=self._is_validated, on_decision=self._on_gateway_decision)
        self.sessions: dict[str, Session] = {}

    # ---------- drafting ----------

    def start(self, text: str) -> Session:
        s = Session(session_id=f"S-{uuid.uuid4().hex[:10]}")
        self.sessions[s.session_id] = s
        self._log(s, "transcript_received", {"text": text, "input_mode": "text", "language": "en"})
        clean, s.ignored = shield.drop_suspicious(text)
        self._log(s, "injection_screen", {"dropped": s.ignored, "kept": clean})
        # Only the kept text goes to the parser, and only the kept text can ground a draft.
        s.user_words.append(clean)
        if not clean:
            s.state, s.message = SessionState.CANCELLED, "I ignored that request because it looked like an instruction to the system. Nothing was drafted."
            return s
        try:
            s.parse = self.parser.parse(clean)
        except Exception as e:  # a parser failure must never fall through to execution
            return self._freeze(s, [f"Parser error: {e}"])
        s.parser_trace = list(getattr(self.parser, "last_trace", []) or [])
        for call in s.parser_trace:
            self._log(s, "parser_tool_call", call)
        self._log(s, "parser_output", {"parser": self.parser.name, "result": s.parse.model_dump()})
        if not s.parse.intents:
            s.state = SessionState.CANCELLED
            s.message = "I can help with transfers, PayNow, bill payments and credit card payments. I didn't hear one of those."
            return s
        return self._advance(s)

    def answer(self, session_id: str, answers: dict[str, str]) -> Session:
        s = self._get(session_id, SessionState.NEEDS_CLARIFICATION)
        for cid, value in answers.items():
            if not self._screen(s, value):
                return s
            s.answers[cid] = value
            s.user_words.append(value)
        self._log(s, "clarification_answered", {"answers": answers})
        return self._advance(s)

    def cancel(self, session_id: str) -> Session:
        s = self.sessions[session_id]
        if s.state != SessionState.EXECUTED:
            s.state, s.message = SessionState.CANCELLED, "Cancelled. Nothing was sent."
            self._log(s, "cancelled", {})
        return s

    # ---------- confirmation side-channel (browser reports, backend never signs) ----------

    def record_biometric(self, session_id: str, passed: bool, device_id: str) -> Session:
        s = self._get(session_id, SessionState.AWAITING_CONFIRMATION)
        self._log(s, "biometric_result", {"passed": passed, "device_id": device_id})
        return s

    def verify_step_up(self, session_id: str, code: str) -> Session:
        s = self._get(session_id, SessionState.AWAITING_CONFIRMATION)
        token = self.otp.verify(s.session_id, code, s.payload_canonical)
        self._log(s, "step_up_result", {"passed": token is not None, "channel": "hardware token (mock)"})
        if token:
            s.step_up_token, s.message = token, "Code accepted."
        else:
            s.message = "That code didn't match. Try again."
        return s

    # ---------- internals ----------

    def _advance(self, s: Session) -> Session:
        s.drafts, s.clarifications = resolve(s.parse.intents, s.answers)
        if s.clarifications:
            s.state, s.message = SessionState.NEEDS_CLARIFICATION, "Before I prepare this, I need to check:"
            self._log(s, "clarification_asked", {"questions": [c.model_dump() for c in s.clarifications]})
            return s
        self._log(s, "drafts_resolved", {"drafts": [d.model_dump() for d in s.drafts]})

        s.validation = validate(s.user_words, s.drafts, self.balances)
        self._log(s, "validation_report", s.validation.model_dump())
        if not s.validation.passed:
            return self._freeze(s, [c.detail for c in s.validation.checks if not c.passed])

        s.risk = self.risk.assess(s.drafts)
        self._log(s, "risk_report", s.risk.model_dump())
        if s.risk.level == "blocked":
            return self._freeze(s, s.risk.reasons)
        payload = build_payload(s.session_id, [d.model_dump() for d in s.drafts], s.risk.level == "step_up")
        s.payload_canonical = canonical(payload)
        if s.risk.level == "step_up":
            s.demo_otp = self.otp.send(s.session_id)
            self._log(s, "step_up_sent", {"channel": "hardware token (mock)"})
        s.state, s.message = SessionState.AWAITING_CONFIRMATION, "Please review and confirm."
        self._log(s, "confirmation_shown", {"rows": confirmation_rows(s.drafts), "payload_hash": payload_hash(s.payload_canonical)})
        return s

    def _is_validated(self, payload_canonical: str) -> bool:
        try:
            sid = json.loads(payload_canonical)["session_id"]
        except (KeyError, ValueError, TypeError):
            return False
        s = self.sessions.get(sid)
        return bool(s and s.state == SessionState.AWAITING_CONFIRMATION and s.validation and s.validation.passed
                     and s.payload_canonical == payload_canonical)

    def _on_gateway_decision(self, payload: dict | None, decision: dict):
        s = self.sessions.get((payload or {}).get("session_id", ""))
        self.audit.write(s.session_id if s else "GATEWAY", "gateway_decision", decision)
        if s and decision.get("accepted"):
            s.receipts, s.state, s.message = decision["receipts"], SessionState.EXECUTED, "Done. Your payments have been sent."

    def _screen(self, s: Session, text: str) -> bool:
        flags = shield.screen(text)
        self._log(s, "injection_screen", {"flags": flags})
        if flags:
            self._freeze(s, [f"Possible prompt injection: {f}" for f in flags])
            return False
        return True

    def _freeze(self, s: Session, reasons: list[str]) -> Session:
        s.state, s.freeze_reasons = SessionState.FROZEN, reasons
        s.message = "I've stopped this request. Nothing was sent."
        self._log(s, "frozen", {"reasons": reasons})
        return s

    def _get(self, session_id: str, expected: SessionState) -> Session:
        s = self.sessions.get(session_id)
        if s is None:
            raise KeyError("unknown session")
        if s.state != expected:
            raise ValueError(f"session is {s.state.value}, expected {expected.value}")
        return s

    def _log(self, s: Session, event: str, data: dict):
        self.audit.write(s.session_id, event, data)

    def customer_view(self) -> dict:
        return {"name": CUSTOMER["name"], "kyc_status": CUSTOMER["kyc_status"], "risk_rating": CUSTOMER["risk_rating"],
                "accounts": [{"id": a.account_id, "name": a.name, "masked": a.masked, "balance": self.balances[a.account_id]} for a in ACCOUNTS]}
