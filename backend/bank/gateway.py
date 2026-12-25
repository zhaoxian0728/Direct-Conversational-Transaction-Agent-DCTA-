"""Mock payment API gateway. It is the only component that moves money, and it trusts no one:
not the browser, not the agent backend.

Checks, in order (docs/security.md):
  1. payload present, JSON, canonical form, amounts as 2-decimal strings -> else MALFORMED
  2. signature present            -> else UNSIGNED
  3. device enrolled              -> else UNKNOWN_DEVICE
  4. signature valid over the exact canonical payload -> else BAD_SIGNATURE (tampered / wrong key)
  5. not expired                  -> else EXPIRED
  6. nonce unused                 -> else REPLAY
  7. payload is exactly a draft set that passed validation -> else NOT_VALIDATED
  8. a payment to a payee that isn't saved follows that payee's add_payee draft in this same payload -> BAD_PAYEE
  9. risk re-assessed here: blocked -> BLOCKED
 10. step-up needs a valid approval token for this payload -> STEP_UP_REQUIRED
     (when the risk worked out here says so, or the validated payload's own step_up_required flag: the shield's
     findings are visible only through that flag)
 11. a new payee (add_payee) is well formed, unused and not a saved name -> BAD_PAYEE
 12. a one-time recipient matches its number, and every PayNow number is in the directory -> BAD_RECIPIENT
     (BAD_PAYEE for a new payee)
 13. balances still cover the payments -> INSUFFICIENT_FUNDS

An add_payee draft moves no money (amount "0.00"); the gateway inserts the payee row in the same transaction.
Risk always steps it up, so a payee is only ever saved with a signature and a one-time code.

Checks 1-2 only look at the request. Checks 3-13 and every ledger write run in **one** SQLite
`BEGIN IMMEDIATE` transaction (`write_session("gateway")`): risk, balances and the approval token are read
through that same session, so nothing can change between a check and the write, and two submissions of the
same payload cannot both pass. Any reject rolls the whole transaction back.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from sqlmodel import Session, col, select

from backend.bank import queries as bank_queries
from backend.bank.new_payee import (
    BANKS,
    account_digits,
    account_payee_id,
    account_problem,
    aliases_for,
    details_problem,
    masked_account,
    masked_destination,
    method_of,
    payee_fields,
)
from backend.bank.risk import RiskEngine
from backend.bank.signing import OtpService, canonical, load_public_key, payload_hash, verify
from backend.shared import config
from backend.shared.db import AccountRow, ApprovalRow, DeviceRow, NonceRow, PayeeRow, TransactionRow, init_db, read_session, sg_time_str, utcnow, write_session
from backend.shared.models import TransactionDraft
from backend.shared.money import from_cents, to_cents

_AMOUNT = re.compile(r"\d+\.\d{2}")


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

    # ---------- step-up ----------

    def issue_approval(self, session_id: str, code: str, payload_canonical: str) -> str | None:
        """Correct one-time code -> an approval token bound to this payload's hash, valid APPROVAL_TTL_S, single use.
        Only the token's SHA-256 is stored; the token itself goes back to the browser."""
        if not payload_canonical or not self.otp.verify(session_id, code):
            return None
        token = secrets.token_urlsafe(24)
        with write_session("gateway", self.db_path) as s:
            s.add(ApprovalRow(token_hash=_sha(token), payload_hash=payload_hash(payload_canonical), session_id=session_id,
                              expires_at=utcnow() + timedelta(seconds=config.APPROVAL_TTL_S)))
        return token

    # ---------- payments ----------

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
        with write_session("gateway", self.db_path) as s:     # BEGIN IMMEDIATE: checks 3-13 and the writes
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
            cents = [to_cents(d["amount"]) for d in payload["drafts"]]          # from the signed strings, never floats
            view = bank_queries.load(customer_id, self.db_path, db=s)
            self._check_pay_new(drafts, {p.payee_id for p in view.payees})     # before risk, which looks payees up
            risk = self.risk.assess(drafts, view, db=s)
            if risk.level == "blocked":
                raise GatewayRejected("BLOCKED", "; ".join(risk.reasons))
            if risk.level == "step_up" or payload.get("step_up_required"):
                self._use_approval(s, pc, request.get("step_up_token"))
            self._check_new_payees(s, customer_id, drafts, view)
            self._check_one_time(drafts, view)
            self._check_directory(drafts, view)
            self._check_funds(s, customer_id, drafts, cents)

            now = utcnow()
            s.add(NonceRow(nonce=nonce, session_id=payload["session_id"],
                           expires_at=datetime.fromtimestamp(payload["expires_at"], timezone.utc), used_at=now))
            rows, added = [], []
            for d, c in zip(drafts, cents):
                if d.action == "add_payee":
                    added.append(self._insert_payee(s, customer_id, d, now, view.billers))
                    continue
                s.get(AccountRow, (customer_id, d.source_account_id)).balance_cents -= c
                if d.action == "own_transfer":
                    s.get(AccountRow, (customer_id, d.payee_id)).balance_cents += c
                row = TransactionRow(id=f"TXN-{uuid.uuid4().hex[:10].upper()}", customer_id=customer_id,
                                     source_account_id=d.source_account_id, payee_id=d.payee_id,
                                     payee_display=d.payee_display, payee_account_masked=d.payee_account_masked,
                                     amount_cents=c, currency=d.currency, rail=d.rail, reference=d.reference,
                                     session_id=payload["session_id"], created_at=now)
                s.add(row)
                rows.append((row, d))
        receipts = [{**_receipt(r), "draft_id": d.draft_id, "from": d.source_account} for r, d in rows]
        receipts += [{"txn_id": d.payee_id, "rail": d.rail, "payee": d.payee_display, "to": d.payee_account_masked,
                      "from": None, "amount": 0.0, "currency": d.currency, "reference": None, "status": "PAYEE_ADDED",
                      "ts": sg_time_str(now), "draft_id": d.draft_id} for d in added]
        return {"accepted": True, "receipts": receipts}

    @staticmethod
    def _check_new_payees(s: Session, customer_id: str, drafts: list[TransactionDraft], view) -> None:
        taken = {a.lower() for p in view.payees for a in p.aliases + [p.display_name]}
        ids = [d.payee_id for d in drafts if d.action == "add_payee"]
        for d in drafts:
            if d.action != "add_payee":
                continue
            np = d.new_payee or {}
            problem = details_problem(np, view.billers) if np else "missing new payee details"
            if problem:
                raise GatewayRejected("BAD_PAYEE", f"new payee: {problem}")
            if not d.payee_id.startswith("P-N-") or ids.count(d.payee_id) > 1 or s.get(PayeeRow, (customer_id, d.payee_id)):
                raise GatewayRejected("BAD_PAYEE", f"payee id {d.payee_id!r} is not a new id")
            if np["name"].lower() in taken:
                raise GatewayRejected("BAD_PAYEE", f"a saved payee is already called {np['name']!r}")
            if d.payee_display != np["name"] or d.payee_account_masked != masked_destination(np):
                raise GatewayRejected("BAD_PAYEE", "shown payee details don't match the new payee")
        MockGateway._check_pay_new(drafts, {p.payee_id for p in view.payees})

    @staticmethod
    def _check_pay_new(drafts: list[TransactionDraft], saved: set[str]) -> None:
        """A payment to a payee that isn't saved yet is only valid when this payload's own add_payee draft (earlier in
        the list) saves exactly that payee, and the payment's action, rail and shown details follow from it."""
        added: dict[str, TransactionDraft] = {}
        for d in drafts:
            if d.action == "add_payee":
                added[d.payee_id] = d
                continue
            if d.action not in ("payee_transfer", "bill_payment", "card_payment") or d.payee_id in saved:
                continue
            add = added.get(d.payee_id)
            if add is None:
                raise GatewayRejected("BAD_PAYEE", f"payment to {d.payee_id!r}, which isn't saved and isn't added earlier in this payload")
            np, m = add.new_payee or {}, method_of(add.new_payee or {})
            action, rail = {"paynow": ("payee_transfer", "PayNow"), "card": ("card_payment", "Card payment"),
                            "bill": ("bill_payment", "Bill payment"),
                            "bank": ("payee_transfer", "Internal" if np.get("bank") == "VoicePay" else "FAST")}[m]
            if (d.action, d.rail) != (action, rail):
                raise GatewayRejected("BAD_PAYEE", f"a payment to a new {m} payee must be {action} on {rail}")
            if d.payee_display != add.payee_display or d.payee_account_masked != add.payee_account_masked or d.one_time:
                raise GatewayRejected("BAD_PAYEE", "payment details don't match the payee saved in this payload")

    @staticmethod
    def _check_one_time(drafts: list[TransactionDraft], view) -> None:
        """A one-time recipient is exactly what its signed `recipient` says: a registered PayNow number, or a
        well-formed demo-bank account whose id, masked text and rail follow from it. Nothing is written to `payees`."""
        for d in drafts:
            if not d.one_time:
                continue
            rec = d.recipient or {}
            if d.action == "paynow":
                proxy = rec.get("proxy", "")
                if not proxy or d.payee_id != f"PN-{proxy}" or proxy not in view.paynow:
                    raise GatewayRejected("BAD_RECIPIENT", "one-time PayNow recipient doesn't match its number")
            elif d.action == "account_transfer":
                bank, digits = rec.get("bank", ""), account_digits(rec.get("account"))
                if bank not in BANKS or account_problem(digits):
                    raise GatewayRejected("BAD_RECIPIENT", "one-time bank account is not well formed")
                if (d.payee_id != account_payee_id(bank, digits) or d.payee_account_masked != masked_account(bank, digits)
                        or d.rail != ("Internal" if bank == "VoicePay" else "FAST")):
                    raise GatewayRejected("BAD_RECIPIENT", "one-time recipient details don't match the account number")
            else:
                raise GatewayRejected("BAD_RECIPIENT", f"{d.action} can't be a one-time payment")
        for d in drafts:
            if d.action == "account_transfer" and not d.one_time:
                raise GatewayRejected("BAD_RECIPIENT", "a bank-account transfer must be a one-time payment")

    @staticmethod
    def _check_directory(drafts: list[TransactionDraft], view) -> None:
        """Every PayNow number this payload pays or saves is in the PayNow directory."""
        saved = {p.payee_id: p.paynow_proxy for p in view.payees}
        for d in drafts:
            np = d.new_payee or {}
            if d.action == "add_payee" and method_of(np) == "paynow" and np.get("proxy") not in view.paynow:
                raise GatewayRejected("BAD_PAYEE", "new payee: this number isn't registered with PayNow")
            proxy = d.payee_id.removeprefix("PN-") if d.action == "paynow" else saved.get(d.payee_id) if d.action == "payee_transfer" else None
            if proxy is not None and proxy not in view.paynow:
                raise GatewayRejected("BAD_RECIPIENT", "this number isn't registered with PayNow")

    @staticmethod
    def _insert_payee(s: Session, customer_id: str, d: TransactionDraft, now: datetime, billers: dict) -> TransactionDraft:
        np = d.new_payee or {}
        s.add(PayeeRow(customer_id=customer_id, id=d.payee_id, display_name=np["name"], aliases=aliases_for(np["name"]),
                       usual_amount_cents=0, added_at=now, added_by="assistant", **payee_fields(np, billers)))
        return d

    @staticmethod
    def _use_approval(s: Session, payload_canonical: str, token: str | None) -> None:
        row = s.get(ApprovalRow, _sha(token)) if isinstance(token, str) and token else None
        if row is None or row.used_at is not None:
            raise GatewayRejected("STEP_UP_REQUIRED", "one-time code approval missing, unknown or already used")
        if row.payload_hash != payload_hash(payload_canonical):
            raise GatewayRejected("STEP_UP_REQUIRED", "approval was given for a different payload")
        if _aware(row.expires_at) < utcnow():
            raise GatewayRejected("STEP_UP_REQUIRED", "approval expired; ask for a new code")
        row.used_at = utcnow()                   # written only if the whole transaction commits

    @staticmethod
    def _check_funds(s: Session, customer_id: str, drafts: list[TransactionDraft], cents: list[int]) -> None:
        """Payment by payment, in the order they will be executed (docs/pipeline.md): money that an earlier own transfer moved into
        an account may be used by a later payment. The first payment that does not fit rejects the whole payload.
        Deliberately not shared with the validator: the gateway trusts no backend code. Nothing is written here."""
        out: dict[str, int] = defaultdict(int)
        into: dict[str, int] = defaultdict(int)
        for d, c in zip(drafts, cents):
            if d.action == "add_payee":
                continue
            acc_id = d.source_account_id
            acct = s.get(AccountRow, (customer_id, acc_id))
            out[acc_id] += c
            have = (acct.balance_cents if acct else 0) + into[acc_id]
            if acct is None or out[acc_id] > have:
                raise GatewayRejected("INSUFFICIENT_FUNDS",
                                      f"{acc_id}: needs {from_cents(out[acc_id]):,.2f}, balance {from_cents(have):,.2f}")
            if d.action == "own_transfer":
                into[d.payee_id] += c


def _sha(token: str | None) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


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
    drafts = payload.get("drafts")
    if not isinstance(drafts, list) or not all(isinstance(d, dict) for d in drafts):
        raise GatewayRejected("MALFORMED", "drafts must be a list of objects")
    for d in drafts:
        amount = d.get("amount")
        if not isinstance(amount, str) or not _AMOUNT.fullmatch(amount):
            raise GatewayRejected("MALFORMED", "amounts must be strings with 2 decimals, e.g. \"50.00\"")
        if (to_cents(amount) == 0) != (d.get("action") == "add_payee"):
            raise GatewayRejected("MALFORMED", "payment amounts must be above 0.00; adding a payee must be 0.00")
    return payload


def _receipt(r: TransactionRow) -> dict:
    return {"txn_id": r.id, "rail": r.rail, "payee": r.payee_display, "to": r.payee_account_masked,
            "from": r.source_account_id, "amount": float(from_cents(r.amount_cents)), "currency": r.currency,
            "reference": r.reference, "status": "SUCCESS", "ts": sg_time_str(r.created_at)}
