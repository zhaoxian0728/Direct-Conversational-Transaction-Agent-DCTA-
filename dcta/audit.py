"""Append-only, hash-chained audit trail (JSON Lines). Each entry stores the hash of the one before it,
so any edit or deletion breaks the chain and `verify()` reports where."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


class AuditLog:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _last_hash(self) -> str:
        if not self.path.exists():
            return "GENESIS"
        last = None
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    last = line
        return json.loads(last)["hash"] if last else "GENESIS"

    def write(self, session_id: str, event: str, data: dict) -> dict:
        with self._lock:
            entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session_id": session_id,
                     "event": event, "data": data, "prev_hash": self._last_hash()}
            entry["hash"] = hashlib.sha256(_canon(entry).encode()).hexdigest()
            with self.path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(_canon(entry) + "\n")
            return entry

    def entries(self, session_id: str | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        out = [json.loads(l) for l in self.path.read_text(encoding="utf-8").splitlines() if l.strip()]
        return [e for e in out if session_id is None or e["session_id"] == session_id]

    def verify(self) -> dict:
        prev = "GENESIS"
        for i, e in enumerate(self.entries()):
            body = {k: v for k, v in e.items() if k != "hash"}
            if e["prev_hash"] != prev or hashlib.sha256(_canon(body).encode()).hexdigest() != e["hash"]:
                return {"ok": False, "broken_at": i}
            prev = e["hash"]
        return {"ok": True, "entries": len(self.entries())}
