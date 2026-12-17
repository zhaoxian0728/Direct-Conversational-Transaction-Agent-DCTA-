"""Mock payment API gateway. It is the only component that moves money, and it trusts no one:
not the browser, not the agent backend.

Checks, in order:
 1. payload present, JSON, canonical form -> else MALFORMED
 2. signature present            -> else UNSIGNED
 3. device enrolled              -> else UNKNOWN_DEVICE
 4. signature valid over the exact canonical payload -> else BAD_SIGNATURE (tampered / wrong key)
 5. not expired                  -> else EXPIRED
 6. nonce unused                 -> else REPLAY
 7. payload is exactly a draft set that passed validation -> else NOT_VALIDATED
 8. risk re-assessed here: blocked -> BLOCKED
 9. step-up needs a valid approval token -> STEP_UP_REQUIRED

Checks 3-9 and every ledger write run in one SQLite BEGIN IMMEDIATE transaction (`write_session("gateway")`),
so two submissions of the same payload cannot both pass the nonce check.
"""
from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from sqlmodel import col, select

from . import bank as bank_queries
from .db import AccountRow, DeviceRow, NonceRow, TransactionRow, init_db, read_session, sg_time_str, utcnow, write_session
from .models import TransactionDraft
from .money import from_cents, to_cents
from .risk import RiskEngine
from .signing import OtpService, canonical, load_public_key, verify


class GatewayRejected(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class MockGateway:
    def __init__(self, otp: OtpService, risk: RiskEngine, is_validated: Callable[[str], bool],
                 on_decision: Callable[[dict | None, dict], None], db_path: Path | None = None):
        self.db_path = db_path
        init_db(db_path)
        self.otp, self.risk = otp, risk
        self.is_validated, self.on_decision = is_validated, on_decision
        self.last_accepted: dict | None = None   # presenter attack helper only (in memory)

    def enrol(self, device_id: str, public_key_b64: str) -> None:
        """Mock enrolment. A real bank binds the device key during a strongly authenticated login."""
        load_public_key(public_key_b64)          # raises ValueError if not an ECDSA P-256 key
        with write_session("gateway", self.db_path) as s:
            row = s.get(DeviceRow, device_id)
            if row is None:
                s.add(DeviceRow(device_id=device_id, public_key=public_key_b64, enrolled_at=utcnow()))
            else:
                row.public_key, row.enrolled_at = public_key_b64, utcnow()

    @property
    def ledger(self) -> list[dict]:
        """Payments this gateway executed (not seeded history), oldest first, as receipts."""
        q = select(TransactionRow).where(col(TransactionRow.session_id).is_not(None)).order_by(col(TransactionRow.created_at))
        with read_session(self.db_path) as s:
            return [_receipt(r) for r in s.exec(q).all()]

    def submit(self, request: dict) -> dict:
        payload = None
        try:
            payload = _parse(request)
            result = self._execute(request, payload)
        except GatewayRejected as e:
            self.on_decision(payload, {"accepted": False, "code": e.code, "reason": e.message})
            raise
        self.last_accepted = request
        self.on_decision(payload, result)        # after commit: the orchestrator and audit write in their own transactions
        return result

    def _execute(self, request: dict, payload: dict) -> dict:
        pc = request["payload_canonical"]
        if not request.get("signature"):
            raise GatewayRejected("UNSIGNED", "missing client signature")
        with write_session("gateway", self.db_path) as s:
            device = s.get(DeviceRow, request.get("device_id") or "")
            if device is None:
                raise GatewayRejected("UNKNOWN_DEVICE", f"device {request.get('device_id')!r} is not enrolled")
            if not verify(load_public_key(device.public_key), pc, request["signature"]):
                raise GatewayRejected("BAD_SIGNATURE", "signature does not match payload (tampered or wrong key)")
            if payload.get("expires_at", 0) < time.time():
                raise GatewayRejected("EXPIRED", "signed payload expired")
            nonce = payload.get("nonce")
            if not isinstance(nonce, str) or s.get(NonceRow, nonce) is not None:
                raise GatewayRejected("REPLAY", "nonce already used")
            if not self.is_validated(pc):
                raise GatewayRejected("NOT_VALIDATED", "payload does not match a draft that passed validation")

            customer_id = payload["customer_id"]
            drafts = [TransactionDraft(**d) for d in payload["drafts"]]
            view = bank_queries.load(customer_id, self.db_path)
            risk = self.risk.assess(drafts, view)
            if risk.level == "blocked":
                raise GatewayRejected("BLOCKED", "; ".join(risk.reasons))
            if risk.level == "step_up" and not self.otp.check(pc, request.get("step_up_token")):
                raise GatewayRejected("STEP_UP_REQUIRED", "one-time code approval missing or invalid")

            now = utcnow()
            s.add(NonceRow(nonce=nonce, session_id=payload["session_id"],
                           expires_at=datetime.fromtimestamp(payload["expires_at"], timezone.utc), used_at=now))
            rows = []
            for d in drafts:
                cents = to_cents(d.amount)
                s.get(AccountRow, (customer_id, d.source_account_id)).balance_cents -= cents
                if d.action == "own_transfer":
                    s.get(AccountRow, (customer_id, d.payee_id)).balance_cents += cents
                row = TransactionRow(id=f"TXN-{uuid.uuid4().hex[:10].upper()}", customer_id=customer_id,
                                     source_account_id=d.source_account_id, payee_id=d.payee_id,
                                     payee_display=d.payee_display, payee_account_masked=d.payee_account_masked,
                                     amount_cents=cents, currency=d.currency, rail=d.rail, reference=d.reference,
                                     session_id=payload["session_id"], created_at=now)
                s.add(row)
                rows.append((row, d))
        receipts = [{**_receipt(r), "draft_id": d.draft_id, "from": d.source_account} for r, d in rows]
        return {"accepted": True, "receipts": receipts}


def _parse(request: dict) -> dict:
    pc = request.get("payload_canonical")
    if not isinstance(pc, str) or not pc:
        raise GatewayRejected("MALFORMED", "missing payload")
    try:
        payload = json.loads(pc)
    except json.JSONDecodeError:
        raise GatewayRejected("MALFORMED", "payload is not JSON")
    if not isinstance(payload, dict) or canonical(payload) != pc:
        raise GatewayRejected("MALFORMED", "payload is not in canonical form")
    return payload


def _receipt(r: TransactionRow) -> dict:
    return {"txn_id": r.id, "rail": r.rail, "payee": r.payee_display, "to": r.payee_account_masked,
            "from": r.source_account_id, "amount": float(from_cents(r.amount_cents)), "currency": r.currency,
            "reference": r.reference, "status": "SUCCESS", "ts": sg_time_str(r.created_at)}
