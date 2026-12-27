"""FastAPI server for the VoicePay demo. Run: uvicorn backend.main:app --reload

Two separate surfaces, as in the architecture doc:
  /api/...      agent backend: drafting, clarifying, validation, audit (holds no signing key)
  /gateway/...  mock bank payment API: device enrolment and signed payment submission
"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import time
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parents[1]
# Real environment variables win over .env (override=False), so tests can force settings.
load_dotenv(HERE / ".env", override=False)

from fastapi import FastAPI, Header, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text

from backend import speech
from backend.bank import queries as bank
from backend.bank.gateway import GatewayRejected
from backend.bank.new_payee import BANKS, KINDS, NOT_ON_PAYNOW, card_field_problems, classify_number, normalise_card_values
from backend.bank.signing import canonical
from backend.pipeline.conversation import ReplyItem, ReplyRejected
from backend.pipeline.editing import EditRejected
from backend.pipeline.orchestrator import Orchestrator
from backend.pipeline.resolver import number_warning
from backend.shared import config, stats
from backend.shared.db import read_session
from backend.shared.events import PAUSE_EVENTS
from backend.shared.models import MAX_REPLIES, ReplyItemReq
from backend.shared.money import fmt, to_cents
from backend.shared.paynow import display_proxy, mask_deep

# Windows can have other types for these in its registry, and a browser refuses a style sheet that isn't text/css.
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("text/javascript", ".js")
NO_CACHE = {"Cache-Control": "no-cache"}       # ask for a newer version every time, so the page's files always fit together


class PageFiles(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers.update(NO_CACHE)
        return response


app = FastAPI(title="VoicePay demo (DCTA)")
orc = Orchestrator(db_path=config.db_path())   # DCTA_DB_PATH overrides; seeds the DB on first run
app.mount("/static", PageFiles(directory=HERE / "frontend"), name="static")
app.state.stt_factory = speech.open_deepgram   # tests swap in a fake speech-to-text stream


class StartReq(BaseModel):
    text: str
    wait: bool = True   # False: return at once (state "checking") and follow GET /api/sessions/{id}/events


class AnswerReq(BaseModel):
    """Either click answers ({clarification_id: option}) or one typed answer (clarification_id + text)."""
    answers: dict[str, str] | None = None
    clarification_id: str | None = None
    text: str | None = Field(default=None, max_length=500)
    wait: bool = True

    @model_validator(mode="after")
    def _one_form(self):
        typed = self.clarification_id is not None or self.text is not None
        if (self.answers is not None) == typed:
            raise ValueError("send either answers, or clarification_id and text")
        if typed and not (self.clarification_id and self.text and self.text.strip()):
            raise ValueError("a typed answer needs clarification_id and non-empty text")
        return self


class ReplyReq(BaseModel):
    """Live mode (docs/pipeline.md): all answers of a round together. The outer `text` is the main input box or the mic: it answers
    every question of the round that was not tapped."""
    model_config = ConfigDict(extra="forbid")
    replies: list[ReplyItemReq] = Field(default_factory=list, max_length=MAX_REPLIES)
    text: str | None = Field(default=None, max_length=config.REPLY_MAX_CHARS)
    wait: bool = True


class BiometricReq(BaseModel):
    passed: bool
    device_id: str


class EditReq(BaseModel):
    """The confirmation edit form. Omitted = unchanged; `note: ""` clears the note. Amount is a string (rule 7)."""
    draft_index: int = Field(ge=0)
    source_account: str | None = Field(default=None, max_length=40)
    amount: str | None = Field(default=None, max_length=20)
    note: str | None = Field(default=None, max_length=200)
    recipient: str | None = Field(default=None, max_length=40)        # A one-time recipient's new number
    recipient_bank: str | None = Field(default=None, max_length=40)   # And its bank (accounts only)
    name_ok: str | None = Field(default=None, max_length=40)          # the number whose name warning was ticked


class NumberCheckReq(BaseModel):
    """Ask what a typed number is. Read-only; nothing is stored."""
    value: str = Field(max_length=60)
    name: str | None = Field(default=None, max_length=60)
    kind: Literal["mobile", "account", "nric", "uen", "vpa"] | None = None      # the type picked on the card


class PayeeCheckReq(BaseModel):
    """The Save payee card's values (name, method and that method's fields). Read-only; nothing is stored."""
    values: dict = Field(default_factory=dict)


class EditPayeeReq(BaseModel):
    values: dict = Field(default_factory=dict)


class StepUpReq(BaseModel):
    code: str


class EnrolReq(BaseModel):
    device_id: str
    public_key: str  # base64 SPKI, ECDSA P-256


class PaymentReq(BaseModel):
    payload_canonical: str | None = None
    signature: str | None = None
    device_id: str | None = None
    step_up_token: str | None = None


class SwitchReq(BaseModel):
    customer_id: str


class ToggleReq(BaseModel):
    enabled: bool


class AttackReq(BaseModel):
    kind: str  # unsigned | tampered | replay


def _wrap(fn, *a):
    try:
        return fn(*a).view()
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.get("/")
def index():
    return FileResponse(HERE / "frontend" / "index.html", headers=NO_CACHE)


@app.get("/api/info")
def info():
    return {"parser": orc.parser_name, "blind_mode": orc.blind_mode,
            "simulate_parser_error": orc.simulate_parser_error,
            "voice": "deepgram" if config.voice_enabled() else "off"}


@app.get("/api/stats")
def api_stats():
    """Presenter: today's request latency and Claude usage/cost (read-only)."""
    return {**stats.today(orc.db_path), "parser": orc.parser_name, "blind_mode": orc.blind_mode}


@app.get("/health")
def health():
    try:
        with read_session(orc.db_path) as s:
            s.exec(text("SELECT 1")).one()
    except Exception:
        return JSONResponse({"status": "error"}, status_code=503)
    return {"status": "ok"}


@app.get("/api/customer")
def customer():
    return orc.customer_view()


@app.get("/api/customers")
def customers():
    """Demo customers for the presenter switcher."""
    return {"active": orc.customer_id, "customers": bank.list_customers(orc.db_path)}


@app.post("/api/customer/switch")
def switch_customer(req: SwitchReq):
    """Presenter control: change the demo customer. Existing sessions keep their own customer."""
    try:
        orc.switch_customer(req.customer_id)
    except KeyError:
        raise HTTPException(404, "unknown customer")
    return orc.customer_view()


@app.post("/api/sessions")
def start(req: StartReq):
    return orc.start(req.text, wait=req.wait).view()


SSE_POLL_S, SSE_KEEPALIVE_S, SSE_MAX_S = 0.1, 15.0, 120.0


def _frame(event: str, data: dict, seq: int | None = None) -> str:
    head = f"id: {seq}\n" if seq is not None else ""
    return f"{head}event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


@app.get("/api/sessions/{sid}/events")
async def session_events(sid: str, request: Request, after: int = 0,
                         last_event_id: str | None = Header(default=None)):
    """Server-sent progress events (docs/api-and-data.md). Replays everything after `after` / Last-Event-ID, then follows
    the run live. Closes after an event that waits for the customer, or with `done` if nothing is running."""
    if orc.get_session(sid) is None:
        raise HTTPException(404, "unknown session")
    seq = max(after, int(last_event_id) if (last_event_id or "").isdigit() else 0)

    async def stream():
        nonlocal seq
        started = last_sent = time.monotonic()
        while True:
            running = orc.events.is_open(sid)          # read before the events: see events.EventHub.close
            for e in orc.events.events_after(sid, seq):
                seq = e["seq"]
                yield _frame(e["event"], e["data"], seq)
                last_sent = time.monotonic()
                if e["event"] in PAUSE_EVENTS:
                    return
            if not running:
                s = orc.get_session(sid)
                yield _frame("done", {"state": s.state.value if s else "unknown", "message": s.message if s else ""})
                return
            now = time.monotonic()
            if now - started > SSE_MAX_S or await request.is_disconnected():
                return
            if now - last_sent > SSE_KEEPALIVE_S:
                yield ": keep-alive\n\n"
                last_sent = now
            await asyncio.sleep(SSE_POLL_S)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.websocket("/api/voice")
async def voice(ws: WebSocket):
    """One recording per socket: audio in, live captions out, then the final transcript starts a session
    (or answers the open question). Protocol in backend/speech.py. Drafts nothing by itself."""
    await speech.relay(ws, orc, app.state.stt_factory)


@app.get("/api/sessions")
def list_sessions(limit: int = 20):
    """The active customer's newest sessions (Audit trail picker)."""
    return {"sessions": orc.recent_sessions(max(1, min(limit, 100)))}


@app.get("/api/sessions/{sid}")
def get_session(sid: str):
    s = orc.get_session(sid)
    if s is None:
        raise HTTPException(404, "unknown session")
    return s.view()


@app.post("/api/sessions/{sid}/answer")
def answer(sid: str, req: AnswerReq):
    if req.answers is not None:
        return _wrap(orc.answer, sid, req.answers, req.wait)
    return _wrap(orc.answer_text, sid, req.clarification_id, req.text, req.wait)


@app.post("/api/sessions/{sid}/reply")
def reply(sid: str, req: ReplyReq):
    """Live mode: answer the open questions. 422 = the answers don't fit the questions, and nothing changed."""
    try:
        return orc.reply(sid, [ReplyItem(**r.model_dump()) for r in req.replies], req.text, req.wait).view()
    except ReplyRejected as e:                # before ValueError: it is one
        raise HTTPException(422, str(e))
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.post("/api/sessions/{sid}/biometric")
def biometric(sid: str, req: BiometricReq):
    return _wrap(orc.record_biometric, sid, req.passed, req.device_id)


@app.post("/api/number/check")
def number_check(req: NumberCheckReq):
    """The number card and the edit form ask what a typed, pasted or heard number is. Read-only, masked data only.
    The resolver and the gateway re-check everything; this only enables the page's Continue button."""
    found = classify_number(req.value, req.kind)
    fits = classify_number(req.value)
    out = {"type": found["type"], "problem": found["problem"], "ok": found["type"] is not None and not found["problem"],
           "registered": None, "registered_name": None, "name_warning": None, "display": None, "banks": list(BANKS),
           "fits": fits["type"] if req.kind and fits["type"] in KINDS and fits["type"] != req.kind and not fits["problem"] else None}
    if found["type"] in ("mobile", "nric", "uen", "vpa") and not found["problem"]:
        out["display"] = display_proxy(found["value"])
        b = orc.bank()
        hit = b.paynow.get(found["value"])
        out["registered"] = hit is not None
        if hit is None:
            out["ok"], out["problem"] = False, NOT_ON_PAYNOW
        else:
            out["registered_name"] = hit[0]
            out["name_warning"] = number_warning(req.name, found["value"], b)
    elif found["type"] == "account":
        out["display"] = "Bank account " + "****" + found["value"][-4:]
    return mask_deep(out)


@app.post("/api/payee/check")
def payee_check(req: PayeeCheckReq):
    """Per-field problems for the Save payee card, from the same functions the gateway uses. Read-only. For a PayNow
    number also the masked registered name (looked up in the PayNow directory) so the page can say what was found."""
    b = orc.bank()
    problems = card_field_problems(req.values, b.billers)
    np = normalise_card_values(req.values)
    # "fits": the type this number is, when the customer picked another one ("Use Mobile")
    picked = req.values.get("proxy_kind") if np["method"] == "paynow" else "account" if np["method"] == "bank" else None
    typed = classify_number(np.get("proxy") or np.get("account"))
    fits = typed["type"] if picked and not typed["problem"] and typed["type"] in KINDS and typed["type"] != picked else None
    out = {"fits": fits, "problems": problems, "ok": not problems, "display": None, "registered_name": None, "name_warning": None}
    if np["method"] == "paynow" and not problems.get("proxy") and np["proxy"]:
        hit = b.paynow.get(np["proxy"])
        out["display"] = display_proxy(np["proxy"])
        if hit is None:
            out["problems"]["proxy"] = NOT_ON_PAYNOW
            out["ok"] = False
        else:
            out["registered_name"], out["name_warning"] = hit[0], number_warning(np["name"], np["proxy"], b)
    return mask_deep(out)


@app.post("/api/sessions/{sid}/edit-payee")
def edit_payee(sid: str, req: EditPayeeReq):
    """Change the new payee's details from the payee check. Re-checked in full; a refusal changes nothing (422)."""
    try:
        return orc.edit_new_payee(sid, req.values).view()
    except EditRejected as e:
        raise HTTPException(422, {"field": e.field, "message": e.message})
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.post("/api/sessions/{sid}/edit")
def edit(sid: str, req: EditReq):
    """Change From, Amount or Note of one draft. Re-checked in full; on a refusal nothing changes (422)."""
    try:
        return orc.edit_draft(sid, req.draft_index, req.source_account, req.amount, req.note,
                              "note" in req.model_fields_set, req.recipient, req.recipient_bank, req.name_ok).view()
    except EditRejected as e:
        raise HTTPException(422, {"field": e.field, "message": e.message})
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(409, str(e))


@app.post("/api/sessions/{sid}/step-up")
def step_up(sid: str, req: StepUpReq):
    return _wrap(orc.verify_step_up, sid, req.code)


@app.post("/api/sessions/{sid}/cancel")
def cancel(sid: str):
    return _wrap(orc.cancel, sid)


@app.get("/api/audit")
def audit(session_id: str | None = None):
    return {"entries": orc.audit.entries(session_id), "chain": orc.audit.verify()}


@app.get("/api/audit/verify")
def audit_verify():
    """Recompute the whole hash chain: {ok: true, entries} or {ok: false, broken_at, reason}."""
    return orc.audit.verify()


# ---------------- mock bank gateway ----------------

@app.post("/gateway/devices")
def enrol(req: EnrolReq):
    try:
        orc.gateway.enrol(req.device_id, req.public_key)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"enrolled": req.device_id}


@app.post("/gateway/payments")
def payments(req: PaymentReq):
    """Anything can call this; it only executes validly signed, validated requests."""
    try:
        return orc.gateway.submit(req.model_dump())
    except GatewayRejected as e:
        status = 401 if e.code in ("UNSIGNED", "BAD_SIGNATURE", "UNKNOWN_DEVICE") else 403   # incl. INSUFFICIENT_FUNDS
        raise HTTPException(status, {"code": e.code, "reason": e.message})


@app.get("/api/demo/paynow")
def paynow_test_numbers():
    """Behind the scenes: the made-up PayNow mobile numbers to try, and which are saved for the active customer. Read-only."""
    return orc.paynow_test_numbers()


@app.post("/api/demo/parser-error")
def parser_error(req: ToggleReq):
    """Presenter toggle: the parser writes 10x the amount (50 -> 500) so the Validation Agent can be seen freezing."""
    orc.simulate_parser_error = req.enabled
    return {"enabled": orc.simulate_parser_error}


@app.post("/api/demo/attack")
def attack(req: AttackReq):
    """Demo helper: send a bad request straight to the gateway and report what it said."""
    last = orc.gateway.last_accepted
    if req.kind != "unsigned" and last is None:
        raise HTTPException(400, "Complete one signed payment first")
    if req.kind == "unsigned":
        pending = orc.latest_payload()
        request = {"payload_canonical": pending or canonical({"session_id": "S-forged", "nonce": "x", "drafts": []})}
    elif req.kind == "tampered":
        p = json.loads(last["payload_canonical"])
        p["drafts"][0]["amount"] = fmt(to_cents(p["drafts"][0]["amount"]) * 100)
        p["nonce"] = "tampered-" + p["nonce"]
        request = {**last, "payload_canonical": canonical(p)}
    elif req.kind == "replay":
        request = dict(last)
    else:
        raise HTTPException(400, "unknown attack")
    try:
        return {"accepted": True, "result": orc.gateway.submit(request)}
    except GatewayRejected as e:
        return {"accepted": False, "code": e.code, "reason": e.message}
