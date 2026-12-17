"""FastAPI server for the DCTA prototype. Run: uvicorn app:app --reload

Two separate surfaces, as in the architecture doc:
  /api/...      agent backend: drafting, clarifying, validation, audit (holds no signing key)
  /gateway/...  mock bank payment API: device enrolment and signed payment submission
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
# Real environment variables win over .env (override=False), so tests can force settings.
load_dotenv(HERE / ".env", override=False)

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from dcta.gateway import GatewayRejected
from dcta.orchestrator import Orchestrator
from dcta.signing import canonical

app = FastAPI(title="DCTA prototype")
orc = Orchestrator(audit_path=os.environ.get("DCTA_AUDIT_PATH") or HERE / "data" / "audit.jsonl")
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


class StartReq(BaseModel):
    text: str


class AnswerReq(BaseModel):
    answers: dict[str, str]


class BiometricReq(BaseModel):
    passed: bool
    device_id: str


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
    return FileResponse(HERE / "static" / "index.html")


@app.get("/api/info")
def info():
    return {"parser": orc.parser.name}


@app.get("/api/customer")
def customer():
    return {**orc.customer_view(), "transactions": list(reversed(orc.gateway.ledger))}


@app.post("/api/sessions")
def start(req: StartReq):
    return orc.start(req.text).view()


@app.get("/api/sessions/{sid}")
def get_session(sid: str):
    if sid not in orc.sessions:
        raise HTTPException(404, "unknown session")
    return orc.sessions[sid].view()


@app.post("/api/sessions/{sid}/answer")
def answer(sid: str, req: AnswerReq):
    return _wrap(orc.answer, sid, req.answers)


@app.post("/api/sessions/{sid}/biometric")
def biometric(sid: str, req: BiometricReq):
    return _wrap(orc.record_biometric, sid, req.passed, req.device_id)


@app.post("/api/sessions/{sid}/step-up")
def step_up(sid: str, req: StepUpReq):
    return _wrap(orc.verify_step_up, sid, req.code)


@app.post("/api/sessions/{sid}/cancel")
def cancel(sid: str):
    return _wrap(orc.cancel, sid)


@app.get("/api/audit")
def audit(session_id: str | None = None):
    return {"entries": orc.audit.entries(session_id), "chain": orc.audit.verify()}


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
        status = 401 if e.code in ("UNSIGNED", "BAD_SIGNATURE", "UNKNOWN_DEVICE") else 403
        raise HTTPException(status, {"code": e.code, "reason": e.message})


@app.post("/api/demo/attack")
def attack(req: AttackReq):
    """Demo helper: send a bad request straight to the gateway and report what it said."""
    last = orc.gateway.last_accepted
    if req.kind != "unsigned" and last is None:
        raise HTTPException(400, "Complete one signed payment first")
    if req.kind == "unsigned":
        pending = next((s for s in reversed(list(orc.sessions.values())) if s.payload_canonical), None)
        request = {"payload_canonical": pending.payload_canonical if pending else canonical({"session_id": "S-forged", "nonce": "x", "drafts": []})}
    elif req.kind == "tampered":
        p = json.loads(last["payload_canonical"])
        p["drafts"][0]["amount"] = round(p["drafts"][0]["amount"] * 100, 2)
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
