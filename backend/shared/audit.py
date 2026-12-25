"""Append-only, hash-chained audit trail in SQLite (`audit_events`). Insert only.

Each event's hash covers its seq, time, session, type, data and the previous event's hash, so
editing any row breaks the chain. NRIC/FIN, card and bank account numbers are masked in every event. `audit_head` keeps the event count and last hash, so deleting the
newest event is caught too. `verify()` recomputes everything and reports the first broken seq.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from sqlmodel import col, select

from backend.shared.db import AuditEventRow, AuditHeadRow, init_db, read_session, utcnow, write_session
from backend.shared.paynow import mask_accounts_deep, mask_deep

GENESIS = "GENESIS"


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def _hash(seq: int, created_at: str, session_id: str, type_: str, data: dict, prev_hash: str) -> str:
    body = {"seq": seq, "created_at": created_at, "session_id": session_id, "type": type_, "data": data,
            "prev_hash": prev_hash}
    return hashlib.sha256(_canon(body).encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path
        init_db(db_path)

    def write(self, session_id: str, event: str, data: dict) -> dict:
        # NRIC/FIN, card and bank account numbers are masked before hashing: the audit trail never holds one in clear. Store exactly
        # what is hashed.
        data = mask_accounts_deep(mask_deep(json.loads(_canon(data))))
        with write_session("audit", self.db_path) as s:   # BEGIN IMMEDIATE: one writer at a time
            head = s.get(AuditHeadRow, 1)
            if head is None:
                head = AuditHeadRow(id=1, count=0, last_hash=GENESIS)
                s.add(head)
            seq, prev = head.count + 1, head.last_hash
            created_at = utcnow().isoformat(timespec="microseconds")
            h = _hash(seq, created_at, session_id, event, data, prev)
            s.add(AuditEventRow(seq=seq, session_id=session_id, type=event, data=data, prev_hash=prev, hash=h,
                                created_at=created_at))
            head.count, head.last_hash = seq, h
        return _entry(seq, created_at, session_id, event, data, prev, h)

    def entries(self, session_id: str | None = None) -> list[dict]:
        q = select(AuditEventRow).order_by(col(AuditEventRow.seq))
        if session_id is not None:
            q = q.where(AuditEventRow.session_id == session_id)
        with read_session(self.db_path) as s:
            rows = s.exec(q).all()
        return [_entry(r.seq, r.created_at, r.session_id, r.type, r.data, r.prev_hash, r.hash) for r in rows]

    def verify(self) -> dict:
        with read_session(self.db_path) as s:
            rows = s.exec(select(AuditEventRow).order_by(col(AuditEventRow.seq))).all()
            head = s.get(AuditHeadRow, 1)
        prev, expected = GENESIS, 1
        for r in rows:
            if r.seq != expected:
                return _broken(expected, "event missing")
            if r.prev_hash != prev:
                return _broken(r.seq, "previous-hash link broken")
            if _hash(r.seq, r.created_at, r.session_id, r.type, r.data, r.prev_hash) != r.hash:
                return _broken(r.seq, "event content does not match its hash")
            prev, expected = r.hash, expected + 1
        count, last = (head.count, head.last_hash) if head else (0, GENESIS)
        if count != len(rows) or last != prev:
            return _broken(len(rows) + 1 if count > len(rows) else max(len(rows), 1), "newest events missing or head altered")
        return {"ok": True, "entries": len(rows)}


def _entry(seq, created_at, session_id, event, data, prev_hash, h) -> dict:
    return {"seq": seq, "ts": created_at, "session_id": session_id, "event": event, "data": data,
            "prev_hash": prev_hash, "hash": h}


def _broken(seq: int, reason: str) -> dict:
    return {"ok": False, "broken_at": seq, "reason": reason}
