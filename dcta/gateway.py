"""Mock payment API gateway. It is the only component that moves money, and it trusts no one:
not the browser, not the agent backend.

Checks, in order:
 1. signature present            -> else UNSIGNED
 2. device enrolled              -> else UNKNOWN_DEVICE
 3. signature valid over the exact canonical payload -> else BAD_SIGNATURE (tampered / wrong key)
 4. not expired, nonce unused    -> else EXPIRED / REPLAY
 5. payload is exactly a draft set that passed validation -> else NOT_VALIDATED
 6. risk re-assessed here: blocked -> BLOCKED; step-up needs a valid approval token -> STEP_UP_REQUIRED
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Callable

from .models import TransactionDraft
from .risk import RiskEngine
from .signing import OtpService, canonical, load_public_key, verify


class GatewayRejected(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class MockGateway:
    def __init__(self, otp: OtpService, risk: RiskEngine, balances: dict[str, float],
                 is_validated: Callable[[str], bool], on_decision: Callable[[dict | None, dict], None]):
        self.devices: dict[str, object] = {}
        self.used_nonces: set[str] = set()
        self.ledger: list[dict] = []
        self.otp, self.risk, self.balances = otp, risk, balances
        self.is_validated, self.on_decision = is_validated, on_decision
        self.last_accepted: dict | None = None

    def enrol(self, device_id: str, public_key_b64: str):
        """Mock enrolment. A real bank binds the device key during a strongly authenticated login."""
        self.devices[device_id] = load_public_key(public_key_b64)

    def submit(self, request: dict) -> dict:
        payload = None
        try:
            result, payload = self._submit(request)
        except GatewayRejected as e:
            self.on_decision(payload, {"accepted": False, "code": e.code, "reason": e.message})
            raise
        self.on_decision(payload, result)
        return result

    def _submit(self, request: dict):
        pc = request.get("payload_canonical")
        if not isinstance(pc, str) or not pc:
            raise GatewayRejected("MALFORMED", "missing payload")
        try:
            payload = json.loads(pc)
        except json.JSONDecodeError:
            raise GatewayRejected("MALFORMED", "payload is not JSON")
        if canonical(payload) != pc:
            raise GatewayRejected("MALFORMED", "payload is not in canonical form")
        sig = request.get("signature")
        if not sig:
            raise GatewayRejected("UNSIGNED", "missing client signature")
        key = self.devices.get(request.get("device_id"))
        if key is None:
            raise GatewayRejected("UNKNOWN_DEVICE", f"device {request.get('device_id')!r} is not enrolled")
        if not verify(key, pc, sig):
            raise GatewayRejected("BAD_SIGNATURE", "signature does not match payload (tampered or wrong key)")
        if payload.get("expires_at", 0) < time.time():
            raise GatewayRejected("EXPIRED", "signed payload expired")
        if payload.get("nonce") in self.used_nonces:
            raise GatewayRejected("REPLAY", "nonce already used")
        if not self.is_validated(pc):
            raise GatewayRejected("NOT_VALIDATED", "payload does not match a draft that passed validation")

        drafts = [TransactionDraft(**d) for d in payload["drafts"]]
        risk = self.risk.assess(drafts)
        if risk.level == "blocked":
            raise GatewayRejected("BLOCKED", "; ".join(risk.reasons))
        if risk.level == "step_up" and not self.otp.check(pc, request.get("step_up_token")):
            raise GatewayRejected("STEP_UP_REQUIRED", "one-time code approval missing or invalid")

        self.used_nonces.add(payload["nonce"])
        self.risk.record(drafts)
        receipts = []
        for d in drafts:
            self.balances[d.source_account_id] -= d.amount
            if d.action == "own_transfer":
                self.balances[d.payee_id] += d.amount
            rec = {"txn_id": f"TXN-{uuid.uuid4().hex[:10].upper()}", "draft_id": d.draft_id, "rail": d.rail,
                   "payee": d.payee_display, "to": d.payee_account_masked, "from": d.source_account,
                   "amount": d.amount, "currency": d.currency, "reference": d.reference,
                   "status": "SUCCESS", "ts": time.strftime("%Y-%m-%d %H:%M")}
            self.ledger.append(rec)
            receipts.append(rec)
        self.last_accepted = request
        return {"accepted": True, "receipts": receipts}, payload
