"""Agent backend: session state machine tying the drafting stages together.

  text -> injection shield -> parser (LLM draft) -> resolver (clarify?) -> Validation Agent
       -> risk -> confirmation payload (canonical JSON)
  ...then, outside this module: the browser shows the confirmation, runs the mock biometric,
  signs with its device key and sends the request straight to the gateway.

The backend holds no signing key and cannot call the gateway on the customer's behalf.
Every step writes to the audit log. Sessions and drafts are stored in SQLite (this module is
their only writer), so a restart keeps them.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field
from sqlalchemy import delete
from sqlmodel import col, select

from backend.bank import queries as bank_queries
from backend.bank.gateway import MockGateway
from backend.bank.new_payee import BANKS, card_field_problems, card_words, find_accounts, normalise_card_values, plain_account
from backend.bank.queries import BankView
from backend.bank.risk import RiskEngine, shield_warnings
from backend.bank.signing import OtpService, build_payload, canonical, payload_hash
from backend.pipeline import flow as agent_flow
from backend.pipeline.agent_models import FlowResult, FlowState
from backend.pipeline.clarify import avoid_repeat, is_card_step, missing_summary, progress_rows
from backend.pipeline.conversation import CardOpen, ReplyItem
from backend.pipeline.editing import EditRejected, apply_edit, cap_message, recalculate, unedited_problems
from backend.pipeline.offline import shield
from backend.pipeline.offline.blind_check import DROP_OPTION, FAIL_MESSAGE, BlindItem, BlindUnavailable, OfflineBlindChecker, compare
from backend.pipeline.offline.parser import ParserError, ParserNoOutput, ParserRefused, ParserUnavailable, RuleParser
from backend.pipeline.parser.check import depends_on, to_intents
from backend.pipeline.resolver import SKIP_OPTION, converted_to_add, resolve
from backend.pipeline.validation import proof
from backend.pipeline.validation.validator import short_of_money, validate
from backend.seed import ensure_seeded
from backend.shared import config
from backend.shared.audit import AuditLog
from backend.shared.db import DraftRow, LlmCallRow, SessionRow, init_db, read_session, sg_time_str, utcnow, write_session
from backend.shared.events import EventHub
from backend.shared.models import (
    AnswerTurn,
    BlindReport,
    CheckedIntent,
    Clarification,
    ParsedIntent,
    ParseResult,
    RiskReport,
    SessionState,
    TransactionDraft,
    ValidationReport,
)
from backend.shared.money import display, fmt, from_cents, to_cents
from backend.shared.name_rule import _forms
from backend.shared.numbers import amount_words, extract_proxies
from backend.shared.paynow import classify, display_proxy, mask_accounts, mask_accounts_deep, mask_card, mask_cards_deep, mask_deep
from backend.shared.sums import BadSum

# Parser failure -> what the customer is told. Nothing is drafted in any of these cases.
# Open (docs/10): the session ends CANCELLED; docs/05's TRANSCRIBED state and retry come with M4/M5.
PARSER_FAILURE_MESSAGE = {
    ParserRefused: "Sorry, I can't help with that request.",
    ParserNoOutput: "Could you say that another way?",
    ParserUnavailable: "Something went wrong on our side. Please try again.",
}
START_AGAIN = "Let's start again. Nothing was sent."
CANCELLED = "Cancelled. Nothing was sent."
SUPERSEDED = "Replaced by a newer request. Nothing was sent."
BIO_CANCELLED = "We couldn't verify it's you after 3 tries, so we cancelled this payment. Nothing was sent."
# Pipeline v3 (docs/11, "How a request ends without a payment"): what the customer reads. Code fills in the braces.
STOP_TEXT = {
    "shield_failed": "I couldn't check that safely. Nothing was sent. Please try again.",
    "shield_gave_up": "I can't do this safely. Please rephrase, or choose a payee from the list.",
    "blind_failed": "I couldn't double-check this. Nothing was sent. Please try again.",
    "still_unclear": "I'm still not sure {unclear}. Nothing was sent. You can change your message and send it again.",
    "not_enough_money": "{account} doesn't have enough for {payment}. Nothing was sent.",
}
STOP_FILL = {"unclear": "about part of your request", "account": "Your account", "payment": "this"}   # if a part is missing
PARSER_FAILED_CAUSE = {"refused": ParserRefused, "no_output": ParserNoOutput, "unavailable": ParserUnavailable}
RESTARTED = "Please send that again. Nothing was sent."
_ONLY_NUMBER = re.compile(r"[\d\s+-]*\d[\d\s+-]*")
CARD_FIELDS = ("payee", "number", "kind", "nameok", "bank", "save", "savecard", "other")      # what the page may answer on a live card
NOT_WORDS = ("-kind", "-nameok")                       # a button and a tick on the number card: never added to the customer's words
UNREGISTERED_EXAMPLE = "89990000"                       # for the presenter: a number that is not in the directory (a test checks it)
OPEN_STATES = (SessionState.CHECKING, SessionState.NEEDS_CLARIFICATION, SessionState.AWAITING_CONFIRMATION)

# The blind check runs beside the parser. The orchestrator and the Anthropic client are synchronous, so a
# small thread pool gives the parallelism docs/03 asks for (decision log, M3).
_BLIND_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="blind")
# `wait=False` runs (the browser listens on the SSE stream meanwhile) go here.
_RUN_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="run")

ACTION_LABEL = {"own_transfer": "Transfer between own accounts", "payee_transfer": "Transfer to payee",
                "account_transfer": "Bank transfer (one time)", "paynow": "PayNow", "bill_payment": "Bill payment", "card_payment": "Credit card payment",
                "add_payee": "Add new payee"}


class Session(BaseModel):
    session_id: str
    customer_id: str
    transcript: str = ""
    user_words: list[str] = Field(default_factory=list)
    parse: ParseResult | None = None
    prompt_version: str | None = None
    answers: dict[str, str] = Field(default_factory=dict)          # click answers: clarification_id -> option
    turns: list[AnswerTurn] = Field(default_factory=list)          # typed answers, re-parsed by the parser
    clarify_rounds: int = 0
    card_rounds: int = 0                                           # F3: number card / bank / save steps (own cap)
    asked: dict[str, list[str]] = Field(default_factory=dict)      # clarification_id -> question texts shown (no-repeat rule)
    progress: list[dict] = Field(default_factory=list)             # "Payment in progress" rows while clarifying
    drafts: list[TransactionDraft] = Field(default_factory=list)
    clarifications: list[Clarification] = Field(default_factory=list)
    validation: ValidationReport | None = None
    blind: BlindReport | None = None
    dropped: int = 0                                                # payments the customer removed while clarifying
    risk: RiskReport | None = None
    state: SessionState = SessionState.NEEDS_CLARIFICATION
    freeze_reasons: list[str] = Field(default_factory=list)       # frozen or blocked: the reasons shown
    failed_checks: list[str] = Field(default_factory=list)        # names, e.g. amount_grounded, blind_check
    error: bool = False                                           # parser unavailable/refused/no output
    scam_warnings: list[str] = Field(default_factory=list)        # pressure phrases: modal warning + tick
    ignored: list[dict] = Field(default_factory=list)
    parser_trace: list[dict] = Field(default_factory=list)
    payload_canonical: str | None = None
    step_up_token: str | None = None
    demo_otp: str | None = None
    bio_failures: int = 0                                         # failed biometric tries for the current payload
    original_drafts: list[TransactionDraft] = Field(default_factory=list)   # drafts as first confirmed (F2 blind guard)
    edits: list[dict] = Field(default_factory=list)               # F2: fields the customer edited (presenter drawer)
    edit_count: int = 0                                           # F2: successful edits (capped per session)
    receipts: list[dict] = Field(default_factory=list)
    run_ms: list[int] = Field(default_factory=list)               # each pipeline run's duration (for /api/stats)
    flow: FlowState | None = None                                 # pipeline v3: set only for a live-mode request
    stop_reason: str | None = None                                # pipeline v3: why a live request stopped
    message: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    last_activity: datetime = Field(default_factory=utcnow)

    def view(self) -> dict:
        """For the page and the API. NRIC/FIN is masked everywhere except `payload_canonical`, which must stay
        byte-exact because the browser signs it (the modal shows only its masked display fields)."""
        payload = self.payload_canonical
        out = mask_deep({**self._view(), **self.live_view()})
        out["payload_canonical"] = payload
        return out

    def live_view(self) -> dict:
        """Pipeline v3 fields. Empty for an offline session, so its view is the same as before v3."""
        if self.flow is None:
            return {}
        conversation, answer = self.flow.conversation, self.flow.parser_answer
        waiting = self.state == SessionState.AWAITING_CONFIRMATION
        return {"questions": conversation.questions_view() if self.state == SessionState.NEEDS_CLARIFICATION else [],
                "stop_reason": self.stop_reason, "removed_message": self.flow.removed_message,
                "restore_text": conversation.request_text() if self.stop_reason else None,
                "kept_text": conversation.request_text(),
                "typo_fixes": [f.model_dump() for f in answer.typo_fixes] if waiting and answer else [],
                "parser_message": self.flow.parser_message if waiting else None,
                "confirmation": self.confirmation()}

    def confirmation(self) -> list[dict]:
        """The rows of the confirmation screen. Live mode adds the full number the customer gave for a bank account that is not
        saved, so they can check every digit (docs/12). For the page only: the audit log gets the rows without it."""
        rows = confirmation_rows(self.drafts)
        if self.flow is None:
            return rows
        return [{**r, "account_number": (d.recipient or d.new_payee or {}).get("account")} for r, d in zip(rows, self.drafts)]

    def _view(self) -> dict:
        return {
            "session_id": self.session_id, "customer_id": self.customer_id, "state": self.state.value,
            "message": self.message, "transcript": self.transcript, "user_words": self.user_words,
            "parser_output": self.parse.model_dump() if self.parse else None, "prompt_version": self.prompt_version,
            "typed_answers": [t.model_dump() for t in self.turns], "clarify_rounds": self.clarify_rounds,
            "non_transaction_requests": self.parse.non_transaction_requests if self.parse else [],
            "clarifications": [c.model_dump() for c in self.clarifications],
            "progress": self.progress if self.state in (SessionState.NEEDS_CLARIFICATION, SessionState.CHECKING) else [],
            "drafts": [d.model_dump() for d in self.drafts],
            "confirmation": confirmation_rows(self.drafts),
            "validation": self.validation.model_dump() if self.validation else None,
            "blind": self.blind.model_dump() if self.blind else None,
            "risk": self.risk.model_dump() if self.risk else None,
            "freeze_reasons": self.freeze_reasons, "failed_checks": self.failed_checks, "error": self.error,
            "scam_warnings": self.scam_warnings, "ignored": self.ignored, "parser_trace": self.parser_trace,
            "demo_otp": self.demo_otp, "step_up_token": self.step_up_token, "receipts": self.receipts,
            "payload_canonical": self.payload_canonical,
            "payload_hash": payload_hash(self.payload_canonical) if self.payload_canonical else None,
            "tries_left": max(0, config.BIO_MAX_TRIES - self.bio_failures),
            "edits": self.edits, "edits_left": max(0, config.MAX_EDITS_PER_SESSION - self.edit_count),
        }


def confirmation_rows(drafts: list[TransactionDraft]) -> list[dict]:
    """The confirmation screen is a fixed template over draft fields, never LLM prose."""
    return [{"step": i + 1, "type": ACTION_LABEL[d.action], "rail": d.rail, "to": d.payee_display,
             "to_account": d.payee_account_masked, "from": None if d.action == "add_payee" else d.source_account,
             "amount": "No money moves" if d.action == "add_payee" else display(to_cents(d.amount), d.currency),
             "amount_words": "" if d.action == "add_payee" else amount_words(d.amount, d.currency),
             "heard": d.heard_amount, "reference": d.reference, "edited": d.edited, "one_time": d.one_time,
             "registered_name": d.registered_name} for i, d in enumerate(drafts)]


class Orchestrator:
    def __init__(self, db_path: str | Path | None = None, parser=None, blind=None, flow=None,
                 clients: agent_flow.Clients | None = None):
        self.db_path = Path(db_path) if db_path else config.db_path()
        init_db(self.db_path)
        ensure_seeded(self.db_path)
        self.audit = AuditLog(self.db_path)
        # Live mode is chosen once, here. flow None = the path below, as before v3.
        # A parser or blind check that is passed in (tests, evals) is used on that path.
        live = config.use_claude() and parser is None and blind is None
        self.flow = flow or (agent_flow.run if live else None)
        self.parser = parser or (None if live else RuleParser())
        self.blind = blind or (None if live else OfflineBlindChecker())
        self.flow_clients = clients or agent_flow.Clients()
        self._blind_runs: dict[str, tuple[Future, float]] = {}   # session_id -> (running check, deadline); memory only
        # Presenter toggle "simulate parser error 50 -> 500". Open (docs/10): in memory, stays on until turned off.
        self.simulate_parser_error = False
        self.customer_id = config.DEFAULT_CUSTOMER   # open (docs/10): active demo customer is in memory; resets on restart
        self.otp = OtpService()                      # pending codes in memory: a restart fails closed; tokens live in the gateway's table
        self.risk = RiskEngine(self.db_path)
        self.gateway = MockGateway(self.otp, self.risk, is_validated=self._is_validated,
                                   on_decision=self._on_gateway_decision, db_path=self.db_path)
        self._cache: dict[str, Session] = {}
        self.events = EventHub()
        self._locks: dict[str, threading.RLock] = {}      # per-session lock (docs/05)
        self._locks_guard = threading.Lock()
        self._own: dict[str, frozenset[str]] = {}
        self._superseded: set[str] = set()                 # replaced while a run was in progress
        self._cancelled: set[str] = set()                  # cancelled by the customer while a run was in progress
        config.id_key()                                    # a missing or damaged key fails here, not in the middle of a payment
        self._end_sessions_that_cannot_go_on()

    @property
    def parser_name(self) -> str:
        """For the presenter: "claude" also in live mode, where there is no old parser object."""
        return self.parser.name if self.parser else "claude"

    @property
    def blind_mode(self) -> str:
        return getattr(self.blind, "mode", "live")

    # ---------- demo customer ----------

    def switch_customer(self, customer_id: str) -> None:
        if not bank_queries.customer_exists(customer_id, self.db_path):
            raise KeyError(f"unknown customer {customer_id}")
        self.customer_id = customer_id

    def bank(self, customer_id: str | None = None) -> BankView:
        return bank_queries.load(customer_id or self.customer_id, self.db_path)

    @property
    def balances(self) -> dict[str, float]:
        return {k: float(from_cents(v)) for k, v in bank_queries.balances_cents(self.customer_id, self.db_path).items()}

    def customer_view(self) -> dict:
        b = self.bank()
        names = {a.account_id: a.name for a in b.accounts}
        txns = [{"txn_id": t["id"], "rail": t["rail"], "payee": t["payee_display"], "payee_id": t["payee_id"], "to": t["payee_account_masked"],
                 "from": names.get(t["source_account_id"], t["source_account_id"]),
                 "amount": float(from_cents(t["amount_cents"])), "currency": t["currency"], "reference": t["reference"],
                 "ts": sg_time_str(t["created_at"])}
                for t in bank_queries.transactions(b.customer_id, path=self.db_path, limit=20)]
        return {**{k: b.customer[k] for k in ("customer_id", "name", "preferred_name", "kyc_status", "risk_rating")},
                # Masked payee list for the Pay and transfer page. Nicknames are bank free text: shown as data only.
                "payees": [{"id": p.payee_id, "name": p.display_name, "kind": p.kind, "bank": p.bank,
                            "masked": p.account_masked, "nickname": p.nickname, "added_by": p.added_by,
                            "usual_amount": p.typical_amount,
                            "new": p.added_by == "assistant" and p.added_days_ago * 24 < config.NEW_PAYEE_HOURS}
                           for p in b.payees],
                "new_payee_cap": float(from_cents(config.LIMITS_CENTS["new_payee_cap"])),
                # F4: choices for the Save payee card (read-only directory data)
                "banks": list(BANKS),
                "billers": [{"id": x["id"], "name": x["name"], "hint": x["ref_hint"], "example": x["example"]}
                            for x in b.billers.values()],
                "accounts": [{"id": a.account_id, "name": a.name, "masked": a.masked, "balance": a.balance,
                              "is_default": a.account_id == b.default_source} for a in b.accounts],
                "transactions": txns}

    def paynow_test_numbers(self) -> dict:
        """The directory's mobile numbers for "Behind the scenes", with the made-up full names. No agent and no customer screen reads
        this. `saved`: the active customer has a payee with this number or this name."""
        payees = self.bank().payees
        names = {n.casefold() for p in payees for n in (p.display_name, *p.aliases)}
        proxies = {p.paynow_proxy for p in payees}
        rows = [{"number": display_proxy(r["proxy"]), "name": r["name"], "scam": r["scam_flag"],
                 "saved": r["proxy"] in proxies or r["name"].casefold() in names}
                for r in bank_queries.paynow_directory(self.db_path) if classify(r["proxy"]) == "mobile"]
        return {"numbers": rows, "not_registered": display_proxy(UNREGISTERED_EXAMPLE)}

    # ---------- drafting ----------

    def start(self, text: str, wait: bool = True, voice: dict | None = None) -> Session:
        """A new utterance always starts a new session; the customer's open session is cancelled first.

        wait=False returns at once (state CHECKING) and runs the pipeline in the background; the browser
        follows it on the SSE stream. The returned object is then a copy, safe to read while the run goes on.
        `voice` (from backend.speech) = the recording's audit data; a spoken request then logs `audio_received` first.
        """
        s = self.begin(text, voice)
        return self._continue(s, self._run_start if s.flow is None else self._run_flow, wait)

    def begin(self, text: str, voice: dict | None = None) -> Session:
        self._supersede_open_sessions(self.customer_id)
        s = Session(session_id=f"S-{uuid.uuid4().hex[:10]}", customer_id=self.customer_id, transcript=text,
                    state=SessionState.CHECKING)
        if self.flow:
            s.flow = FlowState()
            s.flow.conversation.add_request(text)
        self._cache[s.session_id] = s
        self.events.open(s.session_id)
        if voice:
            self._log(s, "audio_received", voice)
        self._log(s, "transcript_received", {"text": text, "text_sha256": _sha256(text), **_input_mode(voice),
                                             "language": "en", "customer_id": s.customer_id})
        self._step(s, "heard", "done")
        return self._save(s)

    def _run_start(self, s: Session) -> None:
        clean, s.ignored = shield.drop_suspicious(s.transcript)
        self._log(s, "injection_screen", {"dropped": s.ignored, "kept": clean})
        self._step(s, "screened", "done", f"{len(s.ignored)} part(s) ignored" if s.ignored else None)
        if s.ignored:
            self._emit(s, "ignored", {"dropped": [d["text"] for d in s.ignored],
                                      "reason": "I only pay your saved payees, and I never skip confirmation."})
        # Only the kept text goes to the parser, and only the kept text can ground a draft.
        s.user_words.append(clean)
        if not clean:
            s.state, s.message = SessionState.CANCELLED, "I ignored that request because it looked like an instruction to the system. Nothing was drafted."
            self._log(s, "cancelled", {"reason": "everything was ignored"})
            return
        self._flag_scam_pressure(s, clean)
        bank = self.bank(s.customer_id)
        if not self._run_parser(s, bank):
            return
        if not s.parse.intents:
            self._discard_blind(s)
            s.state = SessionState.CANCELLED
            s.message = "I can help with transfers, PayNow, bill payments and credit card payments. I didn't hear one of those."
            self._log(s, "cancelled", {"reason": "no intents"})
            return
        self._advance(s, bank)

    def answer(self, session_id: str, answers: dict[str, str], wait: bool = True) -> Session:
        """Click answers: the option goes straight to the resolver (no LLM call)."""
        with self._lock(session_id):
            s = self._get(session_id, SessionState.NEEDS_CLARIFICATION)
            self._refuse_live_question(s)
            if s.flow is not None:
                self._check_card_answers(s, answers)
            if self._idle_expired(s):
                return self._finish(s)
            s.last_activity = utcnow()
            for cid in [c for c in answers if c.endswith("-number")]:
                self._forget_type(s, cid.removesuffix("-number"))
            if s.flow is not None:                 # a card's fields are checked by code, and no agent or phrase list reads them
                s.answers |= answers
                self._accepted(s, {"answers": answers, "mode": "card"})
                return self._continue(s, self._run_cards, wait)
            for cid, value in answers.items():
                if cid.endswith(NOT_WORDS):            # a button and a tick of the number card: never the customer's words
                    s.answers[cid] = value
                    continue
                words = self._card_words(s, value) if cid.endswith("-savecard") else value
                if not self._screen(s, words or value):
                    return self._finish(s)
                if cid.endswith("-number"):
                    self._forget_number(s, cid.removesuffix("-number"))
                    words = plain_account(value)
                if value == DROP_OPTION and s.answers.get(cid) != DROP_OPTION:
                    s.dropped += 1
                s.answers[cid] = value
                if words:
                    s.user_words.append(words)
            self._accepted(s, {"answers": answers, "mode": "click"})
        return self._continue(s, self._run_click, wait)

    @staticmethod
    def _forget_type(s: Session, payment: str) -> None:
        """The type picked for a number, and the tick under its name warning, go with that number."""
        for field in ("kind", "nameok"):
            s.answers.pop(f"{payment}-{field}", None)

    @staticmethod
    def _forget_number(s: Session, payment: str) -> None:
        """Offline: a new number for this payment ("c0") replaces the one given before, on the card or as a message. The checks read
        every answer, so an old "12" would count as an amount. A message with more than a number in it stays."""
        old = [plain_account(s.answers.pop(f"{payment}-number"))] if f"{payment}-number" in s.answers else []
        gone = [t for t in s.turns if t.clarification_id == f"{payment}-payee" and t.field == "pay_number" and _ONLY_NUMBER.fullmatch(t.text)]
        s.turns = [t for t in s.turns if t not in gone]
        for words in old + [t.text for t in gone]:
            if words in s.user_words[1:]:                  # [0] is the request itself
                del s.user_words[s.user_words.index(words, 1)]

    def _card_words(self, s: Session, value: str) -> str:
        """F4: the Save payee card answer (JSON from fixed UI) as words for the checks. "" when it can't be read: the
        resolver then asks the card again, and nothing is added to what the customer said."""
        try:
            got = json.loads(value)
        except ValueError:
            return ""
        if not isinstance(got, dict):
            return ""
        billers = self.bank(s.customer_id).billers
        np = normalise_card_values(got)
        return card_words(np, billers) if np["method"] else ""

    def _run_click(self, s: Session) -> None:
        self._step(s, "screened", "done")
        self._step(s, "drafted", "done", f"{len(s.parse.intents)} payment(s)")
        self._start_blind(s)                    # no parser call for a click, but the words changed: re-check them
        self._advance(s, self.bank(s.customer_id))

    def answer_text(self, session_id: str, clarification_id: str, text: str, wait: bool = True,
                    voice: dict | None = None) -> Session:
        """Typed/spoken answer: goes back to the parser as an extra turn and everything is re-drafted.
        `voice` = the recording's audit data when the answer was spoken (logged as `audio_received`)."""
        with self._lock(session_id):
            s = self._get(session_id, SessionState.NEEDS_CLARIFICATION)
            self._refuse_live_question(s)
            if s.flow is not None:
                raise CardOpen()
            question = next((c for c in s.clarifications if c.clarification_id == clarification_id), None)
            if question is None:
                raise ValueError(f"no open question {clarification_id!r}")
            text = text.strip()
            if not text:
                raise ValueError("empty answer")
            if voice:                              # logged even if the answer is then refused: the file exists
                self._log(s, "audio_received", voice)
            if self._idle_expired(s):
                return self._finish(s)
            s.last_activity = utcnow()
            if not self._screen(s, text):          # injection inside an answer freezes the session
                return self._finish(s)
            said = text
            if question.kind == "number_card":
                said = plain_account(text)
                if _ONLY_NUMBER.fullmatch(text) or extract_proxies(text) or find_accounts(said):
                    self._forget_type(s, f"c{question.intent_index}")
                    self._forget_number(s, f"c{question.intent_index}")
            s.turns.append(AnswerTurn(clarification_id=clarification_id, question=question.question, text=said,
                                      intent_index=question.intent_index, field=question.field))
            s.user_words.append(said)
            self._flag_scam_pressure(s, text)
            self._accepted(s, {"clarification_id": clarification_id, "text": text, "text_sha256": _sha256(text),
                               "mode": "voice" if voice else "typed", **({"audio_sha256": voice["audio_sha256"]} if voice else {})})
        return self._continue(s, self._run_typed, wait)

    def _run_typed(self, s: Session) -> None:
        self._step(s, "screened", "done")
        bank = self.bank(s.customer_id)
        before = len(s.parse.intents) if s.parse else 0
        if not self._run_parser(s, bank):
            return
        if len(s.parse.intents) < before:
            s.dropped += before - len(s.parse.intents)   # e.g. "never mind John": the blind list may still hold it
        if len(s.parse.intents) != before and s.answers:
            # Open (docs/10): click answers are keyed by intent position; if the re-draft changed the number of
            # payments they may point at the wrong one, so drop them (fail closed: we ask again).
            self._log(s, "click_answers_dropped", {"answers": s.answers})
            s.answers = {}
        if not s.parse.intents:
            self._discard_blind(s)
            s.state, s.message = SessionState.CANCELLED, "I didn't hear a payment in that. Nothing was sent."
            self._log(s, "cancelled", {"reason": "no intents after answer"})
            return
        self._advance(s, bank)

    # ---------- pipeline v3 (live mode) ----------

    @staticmethod
    def _refuse_live_question(s: Session) -> None:
        """An open live question is answered through /reply only: /answer would skip the shield agent."""
        if s.flow is not None and s.flow.conversation.open_questions():
            raise ValueError("this question is answered with /reply")

    def reply(self, session_id: str, replies: list[ReplyItem], text: str | None = None, wait: bool = True,
              voice: dict | None = None) -> Session:
        """All answers of one round of live questions (docs/11, "Answering questions"). ReplyRejected = nothing changed.
        `voice` = the recording's audit data when `text` was spoken (logged as `audio_received`)."""
        with self._lock(session_id):
            s = self._get(session_id, SessionState.NEEDS_CLARIFICATION)
            if s.flow is not None and s.clarifications:
                raise CardOpen()
            if self.flow is None or s.flow is None or not s.flow.conversation.open_questions():
                raise ValueError("this session has no open live question")
            conversation = s.flow.conversation
            conversation.check_round(replies, text)
            if voice:                              # logged even if the request has timed out: the file exists
                self._log(s, "audio_received", voice)
            if self._idle_expired(s):
                return self._finish(s)
            s.last_activity = utcnow()
            conversation.record_round(replies, text)
            self._accepted(s, {"replies": [r.model_dump() for r in replies], "text": text, "mode": "live",
                               **(_input_mode(voice) if voice else {})})
        return self._continue(s, self._run_flow, wait)

    @staticmethod
    def _check_card_answers(s: Session, answers: dict[str, str]) -> None:
        """Live mode: only fields of a card that is open now. Anything else could change a payment both readers agreed on."""
        allowed = {f"c{c.intent_index}-{field}" for c in s.clarifications for field in CARD_FIELDS}
        if not answers or set(answers) - allowed:
            raise ValueError("these answers don't belong to the open card")

    def _run_flow(self, s: Session, flow=None) -> None:
        """One run of the agents. An exception is caught by _run(): the session freezes and nothing is drafted."""
        bank, before = self.bank(s.customer_id), s.parse.intents if s.parse else []
        try:
            result = (flow or self.flow)(s.flow, bank, self.flow_clients, lambda name, status, detail=None: self._step(s, name, status, detail))
        except agent_flow.FlowFailed as e:          # the calls already made are still counted and logged
            self._record_run(s, e.state)
            raise e.__cause__
        self._record_run(s, result.state, result.calls)
        self._apply_flow_result(s, result)
        if result.kind == "drafts_ready":
            s.prompt_version = config.AGENT_PARSER_PROMPT
            s.answers = _carry_over(s.answers, before, result.drafts)
            self._advance_live(s, bank)

    def _record_run(self, s: Session, state: FlowState, calls: list[dict] | None = None) -> None:
        s.flow = state
        self._record_llm_calls(s, state.calls + (calls or []))
        self._record_shield(s)
        state.calls, state.log = [], []

    def _run_cards(self, s: Session) -> None:
        """A card was filled in: no agent runs, and no agent ever sees what was typed there."""
        self._step(s, "screened", "done")
        self._advance_live(s, self.bank(s.customer_id))

    def _advance_live(self, s: Session, bank: BankView) -> None:
        """After both readers agree (docs/11 section 3.4): new-person card, resolve(), validator, risk, confirmation."""
        intents, owners = to_intents(s.flow, bank), {}
        s.parse = ParseResult(intents=intents)
        s.validation = s.blind = s.risk = None
        s.drafts, s.clarifications = resolve(intents, s.answers, bank, owners=owners)
        s.flow.draft_payment = owners
        self._step(s, "drafted", "done", f"{len(intents)} payment{'s' if len(intents) != 1 else ''}")
        s.progress = progress_rows(intents, s.clarifications, bank) if s.clarifications else []
        if s.clarifications:
            self._step(s, "checked", "waiting")     # the readers agree; the rules run once the card is filled in
            self._ask_more(s)
            return
        if not s.drafts:                            # every payment was skipped on its card
            s.state, s.message = SessionState.CANCELLED, CANCELLED
            self._log(s, "cancelled", {"reason": "every payment was skipped"})
            return
        self._log(s, "drafts_resolved", {"drafts": [d.model_dump() for d in s.drafts]})
        self._step(s, "checked", "running")
        s.validation, s.blind = self._validate_live(s, s.drafts, bank), BlindReport(mode="live", passed=True)
        self._log(s, "validation_report", {**s.validation.model_dump(), "blind": s.blind.model_dump()})
        failed = {c.name for c in s.validation.checks if not c.passed}
        if failed == {"within_balance"}:
            self._not_enough_money(s, bank)
        elif failed - {"kyc", "within_balance"}:
            self._step(s, "checked", "failed", ", ".join(sorted(failed)))
            self._freeze(s, [c.detail for c in s.validation.checks if not c.passed], sorted(failed))
        else:                                       # GUESS: KYC decides first, so that customer gets no question about money
            self._step(s, "checked", "done", "kyc" if failed else None)
            self._to_confirmation(s, bank, bool(failed))
            if s.state == SessionState.AWAITING_CONFIRMATION and s.flow.parser_message:
                s.message += f" {s.flow.parser_message}"

    @staticmethod
    def _validate_live(s: Session, drafts: list[TransactionDraft], bank: BankView) -> ValidationReport:
        proofs = proof.build(drafts, s.flow, s.answers)
        return validate([], drafts, bank, proof.check(drafts, proofs, s.flow, bank, s.answers))

    def _not_enough_money(self, s: Session, bank: BankView) -> None:
        """Asked once, if the reserved round is unused. What was typed on the cards is kept (see _carry_over)."""
        d = short_of_money(s.drafts, bank)
        detail = {"account": bank.account_by_id(d.source_account_id).name, "payment": f"{display(to_cents(d.amount))} to {d.payee_display}"}
        n = s.flow.draft_payment[d.draft_id]
        self._run_flow(s, lambda state, bank_, clients, report: agent_flow.not_enough(state, n, detail, bank_, clients, report))

    def _record_shield(self, s: Session) -> None:
        """The shield's verdicts and removed words: audit log and the "ignored" list the page already shows."""
        for entry in s.flow.log:
            self._log(s, entry["event"], entry["data"])
        new = s.flow.conversation.removed[len(s.ignored):]
        s.ignored += [{"text": r.text, "reasons": ["removed by the shield"]} for r in new]
        if new:
            self._emit(s, "ignored", {"dropped": [r.text for r in new], "reason": s.flow.removed_message})

    def _assess(self, s: Session, drafts: list[TransactionDraft], bank: BankView) -> RiskReport:
        """Risk for a first draft and for an edit. What the shield found counts both times, so an edit can't clear it."""
        if s.flow is None:
            return self.risk.assess(drafts, bank)
        flags = {"extra_confirm": s.flow.extra_confirm, "scam_signals": [x.signal for x in s.flow.scam_signals]}
        new = [w for w in shield_warnings(**flags) if w not in s.scam_warnings]
        if new:
            s.scam_warnings += new
            self._log(s, "scam_pressure_flagged", {"warnings": new})
        return self.risk.assess(drafts, bank, **flags)

    def _apply_flow_result(self, s: Session, result: FlowResult) -> None:
        """FlowResult -> session state, with one audit event (docs/11, "How a request ends without a payment")."""
        s.drafts, s.payload_canonical, s.validation, s.blind = [], None, None, None
        if result.kind == "ask":
            s.state, s.message = SessionState.NEEDS_CLARIFICATION, "Before I prepare this, I need to check:"
            self._log(s, "clarification_asked", {"questions": s.flow.conversation.questions_view()})
        elif result.kind == "stop":
            s.state, s.error, s.stop_reason = SessionState.CANCELLED, True, result.stop_reason
            s.message = stop_message(result)
            self._log(s, "request_stopped", {"stop_reason": result.stop_reason, "detail": result.detail})
        elif result.kind == "nothing_to_do":
            s.state, s.message = SessionState.CANCELLED, result.message or "I didn't hear a payment in that. Nothing was sent."
            self._log(s, "cancelled", {"reason": "nothing_to_do", **result.detail})
        elif result.kind == "frozen":
            self._freeze(s, result.reasons, result.failed_checks)
        # drafts_ready: _advance_live() goes on from here

    def _end_sessions_that_cannot_go_on(self) -> None:
        """A live question can't continue after a restart: the parser's messages were only in memory. In both modes, nor can a request
        with a bank account number in it, because that is saved masked (_without_accounts). Done once at start-up,
        not in get_session(), because the gateway calls that inside its own transaction and a write there would lock.
        GUESS: a live request that was still being checked ends the same way. An offline session is left as it is when the app
        starts offline again. In live mode it ends too, also while it waits for confirmation: the offline path can't go on there."""
        q = select(SessionRow).where(col(SessionRow.state).in_([st.value for st in OPEN_STATES]))
        with read_session(self.db_path) as db:
            snapshots = [r.snapshot for r in db.exec(q).all() if self.flow is not None or (r.snapshot or {}).get("flow")
                         or (r.snapshot or {}).get("account_masked")]
        for snapshot in snapshots:
            s = Session.model_validate(snapshot)
            if s.flow is None or s.state == SessionState.CHECKING or snapshot.get("account_masked") or (
                    s.state == SessionState.NEEDS_CLARIFICATION and s.flow.conversation.open_questions()):
                s.state, s.message, s.clarifications = SessionState.CANCELLED, RESTARTED, []
                s.payload_canonical, s.step_up_token, s.demo_otp = None, None, None
                self._log(s, "cancelled", {"reason": "app_restarted"})
                self._save(s)

    def cancel(self, session_id: str) -> Session:
        """Also while a run is in progress: that run holds the lock, so it is told to end CANCELLED (see _finish) and the customer gets
        the answer now. The agents may still finish; what they find is thrown away."""
        s = self.get_session(session_id)
        if s is None:
            raise KeyError("unknown session")
        lock = self._lock(session_id)
        # Only CHECKING is left without waiting: any other holder (an edit, the gateway's answer) is quick and decides first.
        if not lock.acquire(blocking=s.state != SessionState.CHECKING):
            self._cancelled.add(session_id)
            if not lock.acquire(blocking=False):           # else the run ended in between, perhaps without seeing the mark
                return Session(session_id=session_id, customer_id=s.customer_id, transcript=s.transcript, state=SessionState.CANCELLED,
                               message=CANCELLED, flow=FlowState() if s.flow else None)
        try:
            self._cancelled.discard(session_id)
            return self._cancel_now(s)
        finally:
            lock.release()

    def _cancel_now(self, s: Session) -> Session:
        if s.state not in (SessionState.EXECUTED, SessionState.CANCELLED):
            s.state, s.message = SessionState.CANCELLED, CANCELLED
            # GUESS: a cancelled session keeps no signable payload (the gateway refuses it anyway).
            s.payload_canonical, s.step_up_token, s.demo_otp = None, None, None
            self._log(s, "cancelled", {})
        return self._save(s)

    # ---------- runs and progress events ----------

    def _accepted(self, s: Session, data: dict) -> None:
        """An answer was taken: the session is CHECKING again until the re-run ends."""
        s.state, s.message, s.clarifications = SessionState.CHECKING, "", []
        self.events.open(s.session_id)
        self._log(s, "clarification_answered", data)
        self._step(s, "heard", "done")
        self._save(s)

    def _continue(self, s: Session, run, wait: bool) -> Session:
        if wait:
            self._run(s.session_id, run)
            return s
        snapshot = s.model_copy(deep=True)
        _RUN_POOL.submit(self._run, s.session_id, run)
        return snapshot

    def _run(self, session_id: str, run) -> None:
        with self._lock(session_id):
            s = self._cache.get(session_id) or self.get_session(session_id)
            if s is None or s.state != SessionState.CHECKING:     # e.g. superseded before the run began
                self.events.close(session_id)
                return
            started = time.perf_counter()
            try:
                run(s)
            except Exception as e:  # fail closed: an unexpected error never leaves a draft behind
                self._discard_blind(s)
                s.payload_canonical = None
                self._freeze(s, [f"Internal error: {type(e).__name__}"], ["internal_error"])
            s.run_ms.append(round((time.perf_counter() - started) * 1000))
            self._finish(s)
        if session_id in self._cancelled:                  # cancelled after _finish() looked, before the lock was free
            self.cancel(session_id)

    def _finish(self, s: Session) -> Session:
        """Save the outcome of a run, then publish the event that ends this part of the stream."""
        if s.session_id in self._superseded:
            self._superseded.discard(s.session_id)
            self._discard_blind(s)
            s.state, s.message, s.payload_canonical, s.clarifications = SessionState.CANCELLED, SUPERSEDED, None, []
            self._log(s, "superseded", {})
        if s.session_id in self._cancelled:                # before anything is saved or published: no draft, card or payload gets out
            self._cancelled.discard(s.session_id)
            self._discard_blind(s)
            s.error, s.stop_reason = False, None
            s.drafts, s.clarifications, s.progress = [], [], []
            self._cancel_now(s)
        self._save(s)
        st = s.state
        if st == SessionState.NEEDS_CLARIFICATION:
            self._emit(s, "question", {"message": s.message, "clarifications": [c.model_dump() for c in s.clarifications],
                                        **({"questions": s.live_view()["questions"]} if s.flow else {})})
        elif st == SessionState.AWAITING_CONFIRMATION:
            self._emit(s, "drafts_ready", self._drafts_ready(s))
        elif st == SessionState.FROZEN:
            self._emit(s, "frozen", {"reasons": s.freeze_reasons, "failed_checks": s.failed_checks, "message": s.message})
        elif st == SessionState.BLOCKED:
            self._emit(s, "blocked", {"reasons": s.freeze_reasons, "message": s.message})
        elif s.error:
            live = s.live_view()
            self._emit(s, "error", {"message": s.message, **{k: live[k] for k in ("stop_reason", "restore_text") if k in live}})
        else:
            self._emit(s, "done", {"state": st.value, "message": s.message})
        self.events.close(s.session_id)
        return s

    def _drafts_ready(self, s: Session) -> dict:
        return {"message": s.message, "drafts": [d.model_dump() for d in s.drafts],
                "confirmation": s.confirmation(),
                "checks": [c.model_dump() for c in s.validation.checks] if s.validation else [],
                "blind": s.blind.model_dump() if s.blind else None,
                "risk_level": s.risk.level if s.risk else None,
                "step_up": bool(s.risk and s.risk.level == "step_up"),
                "scam_warnings": s.scam_warnings, "payload_canonical": s.payload_canonical,
                "payload_hash": payload_hash(s.payload_canonical) if s.payload_canonical else None}

    def _emit(self, s: Session, event: str, data: dict) -> None:
        payload = data.get("payload_canonical")
        data = mask_deep(data)                   # NRIC/FIN masked in everything the page sees, except the signed bytes
        if payload is not None:
            data["payload_canonical"] = payload
        self.events.publish(s.session_id, event, data)

    def _step(self, s: Session, name: str, status: str, detail: str | None = None) -> None:
        data = {"name": name, "status": status}
        if detail:
            data["detail"] = detail
        self._emit(s, "step", data)

    def _lock(self, session_id: str) -> threading.RLock:
        with self._locks_guard:
            return self._locks.setdefault(session_id, threading.RLock())

    def _flag_scam_pressure(self, s: Session, text: str) -> None:
        new = [w for w in shield.scam_pressure(text) if w not in s.scam_warnings]
        if new:
            s.scam_warnings += new
            self._log(s, "scam_pressure_flagged", {"warnings": new})

    # ---------- confirmation side-channel (browser reports, backend never signs) ----------

    def record_biometric(self, session_id: str, passed: bool, device_id: str) -> Session:
        with self._lock(session_id):
            s = self._get(session_id, SessionState.AWAITING_CONFIRMATION)
            if passed:                       # a pass never resets the count
                self._log(s, "biometric_result", {"passed": True, "device_id": device_id, "attempt": s.bio_failures + 1})
                return s
            s.bio_failures += 1
            self._log(s, "biometric_result", {"passed": False, "device_id": device_id, "attempt": s.bio_failures})
            if s.bio_failures >= config.BIO_MAX_TRIES:
                s.state, s.message = SessionState.CANCELLED, BIO_CANCELLED
                s.payload_canonical, s.step_up_token, s.demo_otp = None, None, None
                self._log(s, "cancelled", {"reason": "biometric_failed_3"})
                self._save(s)
                self.events.publish(session_id, "done", {"state": s.state.value, "message": s.message})
                self.events.close(session_id)
                return s
            return self._save(s)

    def log_field_dictated(self, session_id: str | None, field: str, words: str) -> None:
        """F3: a field was filled by voice (the transcript went to the page, not to the pipeline). Audit only;
        `AuditLog.write` masks any NRIC/FIN. Nothing else changes. No session: logged under "FIELD" (no audio kept)."""
        self.audit.write(session_id or "FIELD", "field_dictated", {"field": field, "words": mask_deep(words)})

    def edit_new_payee(self, session_id: str, values: dict, wait: bool = True) -> Session:
        """F4: "Edit" on the payee check (b5): back to the Save payee card with the values kept. The new card values are
        checked with the same functions as the gateway, then the whole request is resolved, validated, blind-checked and
        risk-checked again: a fresh pair of drafts, a new canonical payload and 3 fresh biometric tries. The old signed
        payload fails the gateway's NOT_VALIDATED check. A problem raises EditRejected and changes nothing."""
        with self._lock(session_id):
            s = self._get(session_id, SessionState.AWAITING_CONFIRMATION)
            if self._idle_expired(s):
                s.payload_canonical, s.step_up_token, s.demo_otp = None, None, None
                self._finish(s)
                raise ValueError("session timed out")
            key = next((k for k in s.answers if k.endswith("-savecard")), None)
            if key is None or not isinstance(values, dict):
                raise ValueError("this request has no new payee to edit")
            s.last_activity = utcnow()
            bank = self.bank(s.customer_id)
            problems = card_field_problems(values, bank.billers)
            if problems or s.edit_count >= config.MAX_EDITS_PER_SESSION:
                field, message = next(iter(problems.items()), ("draft", "You've changed this several times. Cancel it and ask again."))
                self._log(s, "draft_edit_rejected", {"field": field, "reasons": [message]})
                self._save(s)
                raise EditRejected(field, message)
            if s.flow is None:                     # live mode: the card is the proof, and no phrase list reads it
                words = self._card_words(s, json.dumps(values))
                if not self._screen(s, words):
                    return self._finish(s)
                s.user_words.append(words)
            s.edit_count += 1
            s.answers[key] = json.dumps(values)
            s.payload_canonical, s.step_up_token, s.demo_otp = None, None, None
            self.otp.discard(s.session_id)
            self._log(s, "payee_edited", {"clarification_id": key, "method": values.get("method")})
            self._accepted(s, {"answers": {key: json.dumps(values)}, "mode": "edit_new_payee"})
        return self._continue(s, self._run_click if s.flow is None else self._run_cards, wait)

    def edit_draft(self, session_id: str, draft_index: int, source_account: str | None = None, amount: str | None = None,
                   note: str | None = None, note_given: bool = False, recipient: str | None = None,
                   recipient_bank: str | None = None, name_ok: str | None = None) -> Session:
        """F2: the customer changed From, Amount or Note in the fixed edit form (docs/10, 2026-12-20).

        All or nothing. The new drafts are built on copies and every check runs before the session is touched:
        fixed-code input checks, the full Validation Agent (an edited field is grounded by the edit, the rest by the
        customer's words), the stored blind result (not called again) against the unedited fields, and the risk
        rules on all drafts. Any failure raises EditRejected and leaves the old drafts, payload, tries and one-time
        code exactly as they were. Success makes a new canonical payload (fresh nonce, 3 fresh tries); the old signed
        payload then fails the gateway's NOT_VALIDATED check. No LLM is involved at any point.
        """
        with self._lock(session_id):
            s = self._get(session_id, SessionState.AWAITING_CONFIRMATION)
            if self._idle_expired(s):
                s.payload_canonical, s.step_up_token, s.demo_otp = None, None, None
                self._finish(s)
                raise ValueError("session timed out")
            s.last_activity = utcnow()

            def reject(field: str, message: str, reasons: list[str] | None = None):
                self._log(s, "draft_edit_rejected", {"draft_index": draft_index, "field": field, "reasons": reasons or [message]})
                self._save(s)
                raise EditRejected(field, message)

            if not 0 <= draft_index < len(s.drafts):
                reject("draft", "That payment isn't in this confirmation.")
            if s.edit_count >= config.MAX_EDITS_PER_SESSION:
                reject("draft", "You've changed this payment several times. Cancel it and ask again.")
            if s.blind is None or not s.blind.passed:        # never passes by default
                reject("draft", "This payment can't be changed. Cancel it and ask again.")
            bank = self.bank(s.customer_id)
            try:
                new_draft, records = apply_edit(s.drafts[draft_index], bank, source_account, amount, note, note_given,
                                                recipient, recipient_bank, name_ok)
            except EditRejected as e:
                reject(e.field, e.message)
            drafts = [new_draft if i == draft_index else d for i, d in enumerate(s.drafts)]
            # where the form shows an error (the form calls the draft's `reference` its "note")
            field = ("recipient" if any(r.field == "recipient" for r in records) else
                     "amount" if any(r.field == "amount" for r in records) else {"reference": "note"}.get(records[0].field, records[0].field))

            if s.flow is not None:
                drafts, blind_reasons = self._after_live_edit(s, drafts)
                new_draft = drafts[draft_index]
            else:
                blind_reasons = self._blind_after_edit(s, drafts, bank)
            if blind_reasons:
                reject(field, "That change doesn't fit what you originally said. Cancel and ask again.", blind_reasons)

            validation = validate(s.user_words, drafts, bank) if s.flow is None else self._validate_live(s, drafts, bank)
            failed = [c for c in validation.checks if not c.passed]
            if failed:
                can_not = "This payment can't be changed. Cancel it and ask again."
                reject(field, can_not if failed[0].name == proof.FAILED else failed[0].detail, [c.detail for c in failed])
            risk = self._assess(s, drafts, bank)
            if risk.level == "blocked":
                info = self.risk.cap_headroom(new_draft, drafts, bank)
                cents = to_cents(new_draft.amount)
                if info and cents > info["left_cents"]:
                    until = info["ends_at"].astimezone(config.SG_TZ).strftime("%d %b, %H:%M").lstrip("0")
                    msg = cap_message(info["payee"], config.LIMITS_CENTS["new_payee_cap"], info["left_cents"],
                                      config.NEW_PAYEE_HOURS, until)
                else:
                    msg = " ".join(risk.reasons[:1])
                reject(field, msg, risk.reasons)

            # Everything passed: only now does the session change.
            followed = [(d, to_cents(o.amount)) for o, d in zip(s.drafts, drafts) if d.draft_id != new_draft.draft_id and d.amount != o.amount]
            s.drafts, s.validation, s.risk = drafts, validation, risk
            s.edit_count += 1
            s.edits += [{"draft_index": draft_index, **r.model_dump()} for r in records]
            step_up = risk.level == "step_up"
            payload = build_payload(s.session_id, s.customer_id, [d.model_dump() for d in drafts], step_up)
            self._new_payload(s, canonical(payload))         # resets the biometric tries
            s.step_up_token = None                           # an approval was bound to the old payload hash
            if step_up:
                s.demo_otp = self.otp.send(s.session_id)
                self._log(s, "step_up_sent", {"channel": "hardware token (mock)"})
            else:
                s.demo_otp = None
                self.otp.discard(s.session_id)
            for r in records:
                self._log(s, "draft_edited", {"draft_index": draft_index, "field": r.field, "before": r.before, "after": r.after})
            for d, cents in followed:                        # live mode: shown, because the customer did not type it
                self._log(s, "draft_recalculated", {"draft_id": d.draft_id, "before": fmt(cents), "after": fmt(to_cents(d.amount))})
            if s.flow is not None:
                s.message = " ".join(["Please review and confirm.", *(f"{d.payee_display} now gets {display(to_cents(d.amount))}." for d, _ in followed)])
            self._log(s, "validation_report", {**validation.model_dump(), "blind": s.blind.model_dump(), "after_edit": True})
            self._log(s, "risk_report", risk.model_dump())
            self._log(s, "confirmation_shown", {"rows": confirmation_rows(s.drafts), "payload_hash": payload_hash(s.payload_canonical)})
            return self._save(s)

    @staticmethod
    def _blind_after_edit(s: Session, drafts: list[TransactionDraft], bank: BankView) -> list[str]:
        """Unedited fields must still agree with what the blind reader heard: compare against the drafts with
        every edited field put back to its first-confirmed value (a regression guard, not a second LLM read)."""
        originals = {d.draft_id: d for d in s.original_drafts}
        view = []
        for d in drafts:
            o = originals.get(d.draft_id)
            view.append(d if o is None or not d.edited else d.model_copy(update={
                **({"payee_id": o.payee_id, "payee_account_masked": o.payee_account_masked, "recipient": o.recipient,
                    "rail": o.rail, "registered_name": o.registered_name} if "recipient" in d.edited else {}),
                "amount": o.amount if "amount" in d.edited else d.amount,
                "source_account_id": o.source_account_id if "source_account" in d.edited else d.source_account_id,
                "source_account": o.source_account if "source_account" in d.edited else d.source_account}))
        try:
            return compare([BlindItem(**i) for i in s.blind.items], view, bank, s.dropped)
        except Exception as e:  # noqa: BLE001 - fail closed
            return [f"compare: {type(e).__name__}: {e}"]

    @staticmethod
    def _after_live_edit(s: Session, drafts: list[TransactionDraft]) -> tuple[list[TransactionDraft], list[str]]:
        """Live mode: amounts that were calculated from an edited one are worked out again, unless they were edited themselves.
        Everything else must be exactly what was first confirmed. No agent is called."""
        try:
            cents = proof.amounts(s.flow, drafts)
        except (BadSum, ValueError) as e:
            return drafts, [str(e)]
        paying = {d.draft_id: cents[s.flow.draft_payment[d.draft_id]] for d in drafts if d.action != "add_payee"}
        edited = {s.flow.draft_payment[d.draft_id] for d in drafts if "amount" in d.edited}
        depends = depends_on(s.flow.parser_answer)
        follows = {d.draft_id for d in drafts if edited & depends[s.flow.draft_payment[d.draft_id]]}
        drafts = recalculate(drafts, paying)
        return drafts, unedited_problems(drafts, s.original_drafts, follows)

    def verify_step_up(self, session_id: str, code: str) -> Session:
        with self._lock(session_id):
            s = self._get(session_id, SessionState.AWAITING_CONFIRMATION)
            token = self.gateway.issue_approval(s.session_id, code, s.payload_canonical or "")
            self._log(s, "step_up_result", {"passed": token is not None, "channel": "hardware token (mock)"})
            if token:
                s.step_up_token, s.message = token, "Code accepted."
            else:
                s.message = "That code didn't match. Try again."
            return self._save(s)

    # ---------- sessions ----------

    def get_session(self, session_id: str) -> Session | None:
        """Memory first, then SQLite (so sessions survive a restart)."""
        if session_id in self._cache:
            return self._cache[session_id]
        with read_session(self.db_path) as db:
            row = db.get(SessionRow, session_id)
        if row is None:
            return None
        s = Session.model_validate(row.snapshot)
        self._cache[session_id] = s
        return s

    def recent_sessions(self, limit: int = 20) -> list[dict]:
        """Newest sessions of the active customer, for the Audit trail page's picker (read-only)."""
        q = (select(SessionRow).where(SessionRow.customer_id == self.customer_id)
             .order_by(col(SessionRow.created_at).desc()).limit(limit))
        with read_session(self.db_path) as db:
            return [{"session_id": r.id, "state": r.state, "transcript": r.transcript, "created": sg_time_str(r.created_at)}
                    for r in db.exec(q).all()]

    def latest_payload(self) -> str | None:
        """Newest session of the active customer that has a canonical payload (presenter attack helper)."""
        q = (select(SessionRow).where(SessionRow.customer_id == self.customer_id)
             .order_by(col(SessionRow.updated_at).desc()).limit(50))
        with read_session(self.db_path) as db:
            ids = [row.id for row in db.exec(q).all()]
        return next((s.payload_canonical for s in map(self.get_session, ids) if s and s.payload_canonical), None)

    # ---------- internals ----------

    def _run_parser(self, s: Session, bank: BankView) -> bool:
        """Parse the kept transcript plus typed answers. False (session closed) on any failure.

        The blind check starts first and runs beside the parser; it only needs the customer's words.
        """
        self._start_blind(s)
        self._step(s, "drafted", "running")
        try:
            s.parse = self.parser.parse(s.user_words[0], bank, turns=list(s.turns))
        except ParserError as e:
            self._discard_blind(s)
            kind = next((k for k in PARSER_FAILURE_MESSAGE if isinstance(e, k)), None)
            self._step(s, "drafted", "failed")
            if kind is None:                    # e.g. a 400: our bug, not the customer's
                self._freeze(s, [f"Parser error: {e}"], ["parser"])
                return False
            s.parse, s.drafts, s.clarifications = None, [], []
            s.state, s.message, s.error = SessionState.CANCELLED, PARSER_FAILURE_MESSAGE[kind], True
            self._log(s, "parser_failed", {"kind": kind.__name__, "detail": str(e)})
            return False
        except Exception as e:  # a parser failure must never fall through to execution
            self._discard_blind(s)
            self._step(s, "drafted", "failed")
            self._freeze(s, [f"Parser error: {e}"], ["parser"])
            return False
        finally:
            self._log_parser_calls(s)
        if self.simulate_parser_error:
            self._inject_parser_error(s)
        s.prompt_version = getattr(self.parser, "prompt_version", None)
        self._log(s, "parser_output", {"parser": self.parser.name, "prompt_version": s.prompt_version,
                                       "turns": len(s.turns), "result": s.parse.model_dump()})
        n = len(s.parse.intents)
        self._step(s, "drafted", "done", f"{n} payment{'s' if n != 1 else ''}")
        return True

    def _inject_parser_error(self, s: Session) -> None:
        """Presenter toggle: the 'model' writes ten times the amount (50 -> 500) but copies the words right."""
        intents = [i.model_copy(update={"amount": round(i.amount * 10, 2)}) if i.amount else i for i in s.parse.intents]
        s.parse = s.parse.model_copy(update={"intents": intents})
        self._log(s, "demo_parser_error_injected", {"amounts": [i.amount for i in intents]})

    # ---------- blind check ----------

    def _start_blind(self, s: Session) -> None:
        words = list(s.user_words)
        future = _BLIND_POOL.submit(self.blind.check, words[0], words[1:])
        self._blind_runs[s.session_id] = (future, time.monotonic() + config.BLIND_TIMEOUT_S)

    def _discard_blind(self, s: Session) -> None:
        self._blind_runs.pop(s.session_id, None)

    def _collect_blind(self, s: Session, bank: BankView) -> BlindReport:
        """Wait (up to the 8 s deadline set at start) and compare. Anything but a clean answer fails closed."""
        mode = getattr(self.blind, "mode", "live")
        run = self._blind_runs.pop(s.session_id, None)
        if run is None:
            return BlindReport(mode=mode, passed=False, reasons=[FAIL_MESSAGE])
        future, deadline = run
        try:
            out = future.result(timeout=max(0.0, deadline - time.monotonic()))
        except FuturesTimeout:
            self._log(s, "blind_check_failed", {"error": f"no answer within {config.BLIND_TIMEOUT_S} s"})
            return BlindReport(mode=mode, passed=False, reasons=[FAIL_MESSAGE])
        except Exception as e:  # BlindUnavailable, or anything unexpected: never pass by default
            self._record_llm_calls(s, getattr(e, "calls", []) if isinstance(e, BlindUnavailable) else [])
            self._log(s, "blind_check_failed", {"error": f"{type(e).__name__}: {e}"})
            return BlindReport(mode=mode, passed=False, reasons=[FAIL_MESSAGE])
        self._record_llm_calls(s, out.calls)
        try:
            reasons = compare(out.result.items, s.drafts, bank, s.dropped)
        except Exception as e:  # e.g. a draft ref that no longer exists: fail closed
            self._log(s, "blind_check_failed", {"error": f"compare: {type(e).__name__}: {e}"})
            reasons = [FAIL_MESSAGE]
        return BlindReport(mode=mode, passed=not reasons, items=[i.model_dump() for i in out.result.items], reasons=reasons)

    def _log_parser_calls(self, s: Session) -> None:
        trace = list(getattr(self.parser, "last_trace", []) or [])
        s.parser_trace = trace
        for call in trace:
            self._log(s, "parser_tool_call", call)
        self._record_llm_calls(s, getattr(self.parser, "last_calls", []) or [])

    def _record_llm_calls(self, s: Session, calls: list[dict]) -> None:
        """One `llm_calls` row per Claude call (docs/05), plus the `llm_call` audit event (tamper-evident copy).

        Open (docs/10): a failed stats-row write is audited and ignored; it moves no money and the audit event
        already holds the same numbers.
        """
        if not calls:
            return
        for call in calls:
            self._log(s, "llm_call", call)
        now = utcnow()
        try:
            with write_session("orchestrator", self.db_path) as db:
                for c in calls:
                    db.add(LlmCallRow(session_id=s.session_id, model=str(c.get("model") or "unknown"),
                                      purpose=str(c.get("purpose") or "unknown"),
                                      input_tokens=_int(c.get("input_tokens")), output_tokens=_int(c.get("output_tokens")),
                                      cache_read_tokens=_int(c.get("cache_read_tokens")),
                                      cache_creation_tokens=_int(c.get("cache_creation_tokens")),
                                      ms=_int(c.get("ms")), stop_reason=c.get("stop_reason"),
                                      prompt_version=c.get("prompt_version"), fell_back=bool(c.get("fell_back")),
                                      created_at=now))
        except Exception as e:  # noqa: BLE001 - logging only, see docstring
            self._log(s, "llm_calls_write_failed", {"error": f"{type(e).__name__}: {e}"})

    def _supersede_open_sessions(self, customer_id: str) -> None:
        q = select(SessionRow.id).where(SessionRow.customer_id == customer_id,
                                        col(SessionRow.state).in_([st.value for st in OPEN_STATES]))
        with read_session(self.db_path) as db:
            ids = list(db.exec(q).all())
        for sid in ids:
            lock = self._lock(sid)
            if not lock.acquire(blocking=False):
                self._superseded.add(sid)      # a run is in progress: it ends CANCELLED when it finishes
                continue
            try:
                old = self.get_session(sid)
                if old and old.state in OPEN_STATES:
                    old.state, old.message, old.clarifications = SessionState.CANCELLED, SUPERSEDED, []
                    self._log(old, "superseded", {})
                    self._save(old)
                    self.events.publish(sid, "done", {"state": old.state.value, "message": old.message})
                    self.events.close(sid)
            finally:
                lock.release()

    def _idle_expired(self, s: Session) -> bool:
        if (utcnow() - s.last_activity).total_seconds() <= config.IDLE_TIMEOUT_S:
            return False
        s.state, s.message, s.clarifications = SessionState.CANCELLED, START_AGAIN, []
        self._log(s, "timed_out", {"idle_seconds": config.IDLE_TIMEOUT_S})
        return True

    def _advance(self, s: Session, bank: BankView) -> None:
        s.drafts, s.clarifications = resolve(s.parse.intents, s.answers, bank, {t.clarification_id for t in s.turns})
        s.progress = progress_rows(s.parse.intents, s.clarifications, bank) if s.clarifications else []
        if s.clarifications:
            self._ask_more(s)
            return
        self._log(s, "drafts_resolved", {"drafts": [d.model_dump() for d in s.drafts]})

        # Validation Agent: two independent checks, both must pass (docs/03).
        self._step(s, "checked", "running")
        s.validation = validate(s.user_words, s.drafts, bank)
        s.blind = self._collect_blind(s, bank)
        self._log(s, "validation_report", {**s.validation.model_dump(), "blind": s.blind.model_dump()})
        failed = [c for c in s.validation.checks if not c.passed]
        # Decision (M4): a draft that only fails KYC is right but not allowed, so it is BLOCKED, not FROZEN;
        # risk still runs so every reason the payment is refused is shown together.
        kyc_only = s.blind.passed and failed and all(c.name == "kyc" for c in failed)
        if failed and not kyc_only or not s.blind.passed:
            names = ([] if s.blind.passed else ["blind_check"]) + [c.name for c in failed]
            self._step(s, "checked", "failed", ", ".join(names))
            self._freeze(s, s.blind.reasons + [c.detail for c in failed], names)
            return
        self._step(s, "checked", "done", None if not failed else "kyc")

        self._to_confirmation(s, bank, kyc_only)

    def _to_confirmation(self, s: Session, bank: BankView, kyc_only: bool) -> None:
        """The last part of both modes: risk, then the payload the customer confirms and signs."""
        self._step(s, "risk", "running")
        s.risk = self._assess(s, s.drafts, bank)
        self._log(s, "risk_report", s.risk.model_dump())
        if s.risk.level == "blocked" or kyc_only:
            self._step(s, "risk", "failed")
            self._block(s, s.risk.reasons)
            return
        self._step(s, "risk", "done", "extra check needed" if s.risk.level == "step_up" else None)
        s.original_drafts = [d.model_copy(deep=True) for d in s.drafts]
        payload = build_payload(s.session_id, s.customer_id, [d.model_dump() for d in s.drafts], s.risk.level == "step_up")
        self._new_payload(s, canonical(payload))
        if s.risk.level == "step_up":
            s.demo_otp = self.otp.send(s.session_id)
            self._log(s, "step_up_sent", {"channel": "hardware token (mock)"})
        s.state, s.message = SessionState.AWAITING_CONFIRMATION, "Please review and confirm."
        later = converted_to_add(s.parse.intents, s.answers)
        if later:
            s.message += " " + " ".join(f"Nothing will be paid to {n} now: once {n} is added, ask me again to pay them."
                                        for n in later)
        self._log(s, "confirmation_shown", {"rows": confirmation_rows(s.drafts), "payload_hash": payload_hash(s.payload_canonical)})

    def _ask_more(self, s: Session) -> None:
        """Show the open questions or cards, or stop when there were too many rounds."""
        card_only = all(is_card_step(c) for c in s.clarifications)
        if card_only:
            s.card_rounds += 1
        if (s.card_rounds > config.MAX_CARD_ROUNDS) if card_only else (s.clarify_rounds >= config.MAX_CLARIFY_ROUNDS):
            self._discard_blind(s)
            # Open (docs/10): the cap counts rounds of questions (one round may ask about several payments).
            # The message says what was still missing (UI proposal P0), not only "start again".
            missing = missing_summary(s.clarifications, s.parse.intents)
            fields = sorted({c.field for c in s.clarifications})
            s.message = START_AGAIN.replace(" Nothing was sent.", f" {missing} Nothing was sent.") if missing else START_AGAIN
            s.state, s.clarifications, s.drafts, s.progress = SessionState.CANCELLED, [], [], []
            if s.flow is not None:              # v3: a stop, so the customer's words go back into the input box
                s.error, s.stop_reason = True, "clarification_limit"
            self._log(s, "clarification_limit", {"rounds": s.clarify_rounds + s.card_rounds, "missing": fields})
            return
        if not card_only:
            s.clarify_rounds += 1
        # No-repeat rule (UI proposal P0): a question already shown for the same id is reworded.
        s.clarifications = avoid_repeat(s.clarifications, s.asked, self._heard(s), s.parse.intents)
        for c in s.clarifications:
            s.asked.setdefault(c.clarification_id, []).append(c.question)
        self._discard_blind(s)              # re-runs on the full words after the answer
        s.state, s.message = SessionState.NEEDS_CLARIFICATION, "Before I prepare this, I need to check:"
        self._log(s, "clarification_asked", {"questions": [c.model_dump() for c in s.clarifications]})

    @staticmethod
    def _new_payload(s: Session, payload_canonical: str) -> None:
        """The only place a canonical payload is set. A new payload (first draft, or an F2 edit) gets 3 fresh tries."""
        s.payload_canonical, s.bio_failures = payload_canonical, 0

    @staticmethod
    def _heard(s: Session) -> dict[str, str]:
        """The customer's last answer to each question id: typed turns, then click answers (newer wins)."""
        heard = {t.clarification_id: t.text for t in s.turns}
        heard.update(s.answers)
        return heard

    def _is_validated(self, payload_canonical: str) -> bool:
        try:
            sid = json.loads(payload_canonical)["session_id"]
        except (KeyError, ValueError, TypeError):
            return False
        s = self.get_session(sid) if isinstance(sid, str) else None
        return bool(s and s.state == SessionState.AWAITING_CONFIRMATION and s.validation and s.validation.passed
                    and s.blind and s.blind.passed and s.payload_canonical == payload_canonical)

    def _on_gateway_decision(self, payload: dict | None, decision: dict):
        sid = (payload or {}).get("session_id", "")
        s = self.get_session(sid) if isinstance(sid, str) and sid else None
        self.audit.write(s.session_id if s else "GATEWAY", "gateway_decision", decision)
        if s and decision.get("accepted"):
            with self._lock(s.session_id):
                s.receipts, s.state, s.message = decision["receipts"], SessionState.EXECUTED, "Done. Your payments have been sent."
                self._save(s)

    def _screen(self, s: Session, text: str) -> bool:
        flags = shield.screen(text)
        self._log(s, "injection_screen", {"flags": flags})
        if flags:
            self._freeze(s, [f"Possible prompt injection: {f}" for f in flags], ["injection_screen"])
            return False
        return True

    def _freeze(self, s: Session, reasons: list[str], failed_checks: list[str] | None = None) -> Session:
        s.state, s.freeze_reasons, s.failed_checks = SessionState.FROZEN, reasons, failed_checks or []
        s.message = "I've stopped this request. Nothing was sent."
        self._log(s, "frozen", {"reasons": reasons, "failed_checks": s.failed_checks})
        return s

    def _block(self, s: Session, reasons: list[str]) -> Session:
        s.state, s.freeze_reasons = SessionState.BLOCKED, reasons
        s.message = "I can't make this payment. Nothing was sent."
        self._log(s, "blocked", {"reasons": reasons})
        return s

    def _get(self, session_id: str, expected: SessionState) -> Session:
        s = self.get_session(session_id)
        if s is None:
            raise KeyError("unknown session")
        if s.state != expected:
            raise ValueError(f"session is {s.state.value}, expected {expected.value}")
        return s

    def _own_numbers(self, customer_id: str) -> frozenset[str]:
        """The customer's own account numbers, digits only. Read once: nothing in the app adds or changes an account."""
        if customer_id not in self._own:
            self._own[customer_id] = frozenset(re.sub(r"\D", "", a.masked) for a in self.bank(customer_id).accounts)
        return self._own[customer_id]

    def _save(self, s: Session) -> Session:
        """Persist the session row and its current drafts (one transaction)."""
        now = utcnow()
        snapshot = mask_cards_deep(s.model_dump(mode="json"))      # F4: a card number is never persisted
        if s.flow is not None:
            snapshot["flow"] = mask_deep(snapshot["flow"])         # v3: the saved conversation holds no NRIC/FIN either
        own = self._own_numbers(s.customer_id)
        snapshot = _without_accounts(snapshot, own)
        with write_session("orchestrator", self.db_path) as db:
            row = db.get(SessionRow, s.session_id)
            if row is None:
                row = SessionRow(id=s.session_id, customer_id=s.customer_id, state=s.state.value, created_at=s.created_at,
                                 updated_at=now)
                db.add(row)
            row.state, row.transcript, row.updated_at = s.state.value, mask_accounts(mask_card(s.transcript), own), now
            row.answers, row.ignored, row.snapshot = snapshot["answers"], snapshot["ignored"], snapshot
            db.execute(delete(DraftRow).where(DraftRow.session_id == s.session_id))
            parse = {**snapshot["parse"], "prompt_version": s.prompt_version} if s.parse else None
            for i, d in enumerate(s.drafts):
                db.add(DraftRow(id=f"{s.session_id}:{d.draft_id}", session_id=s.session_id, seq=i + 1, draft=snapshot["drafts"][i],
                                parser_output=parse, validation=snapshot["validation"], risk=snapshot["risk"]))
        return s

    def _log(self, s: Session, event: str, data: dict):
        self.audit.write(s.session_id, event, data)


def _without_accounts(snapshot: dict, own: frozenset[str]) -> dict:
    """A saved session with bank account numbers masked, except the customer's `own` ones: they are part of every payload and of the
    buttons that name an account, and the bank's own table holds them anyway. `account_masked` says that a
    number was taken out: such a request can't go on after a restart and has to be asked for again (_end_sessions_that_cannot_go_on).
    Its signed bytes can't be masked and still fit, so they are not saved."""
    payload = snapshot.get("payload_canonical")
    full = {**snapshot, "payload_canonical": json.loads(payload) if payload else None}
    masked = mask_accounts_deep(full, own)
    fits = masked["payload_canonical"] == full["payload_canonical"]
    return {**masked, "payload_canonical": payload if fits else None, "account_masked": masked != full}


def stop_message(result: FlowResult) -> str:
    """The fixed text for a stop. Only the parts in braces come from the run, and code wrote those too."""
    if result.stop_reason == "parser_failed":
        return PARSER_FAILURE_MESSAGE[PARSER_FAILED_CAUSE.get(result.detail.get("cause", ""), ParserUnavailable)]
    if result.stop_reason == "clarification_limit":
        missing = result.detail.get("missing")
        return START_AGAIN.replace(" Nothing was sent.", f" {missing} Nothing was sent.") if missing else START_AGAIN
    return STOP_TEXT[result.stop_reason].format(**{**STOP_FILL, **result.detail})


def _carry_over(answers: dict[str, str], before: list[ParsedIntent], now: list[CheckedIntent]) -> dict[str, str]:
    """Card answers are kept by position (`c<i>-`). After the agents ran again they go to the same payment, wherever it is now.
    A payment that changed in anything but its amount or account gets its card again."""
    def same(it: ParsedIntent) -> tuple:
        return (it.action, frozenset(_forms(it.payee_name)), it.payee_ref, it.paynow_proxy, it.new_payee_account, it.new_payee_bank, it.reference)

    out, free = {}, list(range(len(now)))
    for i, old in enumerate(before):
        mine = {k: v for k, v in answers.items() if k.startswith(f"c{i}-")}
        j = next((j for j in free if same(now[j]) == same(old)), None)
        if j is not None:
            free.remove(j)
            out |= {f"c{j}-{k.split('-', 1)[1]}": v for k, v in mine.items()}
    return out


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _int(value) -> int:
    """Usage numbers can be None (or a mock's attribute); store 0 then."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _input_mode(voice: dict | None) -> dict:
    return {"input_mode": "voice", "audio_sha256": voice["audio_sha256"]} if voice else {"input_mode": "text"}
