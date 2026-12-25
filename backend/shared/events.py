"""In-memory progress events per session, for the SSE stream (docs/api-and-data.md).

The orchestrator publishes; `GET /api/sessions/{id}/events` replays everything after the client's last
seen sequence number. Nothing is persisted: after a restart the page uses the session snapshot instead.
Event data is built by fixed code from the session, never copied from LLM prose.
"""
from __future__ import annotations

import threading
from collections import OrderedDict

MAX_EVENTS_PER_SESSION = 200
MAX_SESSIONS = 500

# After one of these the session waits for the customer (or is over), so the stream closes.
PAUSE_EVENTS = frozenset({"question", "drafts_ready", "frozen", "blocked", "error", "done"})


class EventHub:
    def __init__(self, max_events: int = MAX_EVENTS_PER_SESSION, max_sessions: int = MAX_SESSIONS):
        self._lock = threading.Lock()
        self._logs: OrderedDict[str, list[dict]] = OrderedDict()
        self._seq: dict[str, int] = {}
        self._open: set[str] = set()       # sessions with a run in progress
        self.max_events, self.max_sessions = max_events, max_sessions

    def publish(self, session_id: str, event: str, data: dict) -> int:
        with self._lock:
            seq = self._seq.get(session_id, 0) + 1
            self._seq[session_id] = seq
            log = self._logs.setdefault(session_id, [])
            self._logs.move_to_end(session_id)
            log.append({"seq": seq, "event": event, "data": data})
            del log[:-self.max_events]
            while len(self._logs) > self.max_sessions:
                old, _ = self._logs.popitem(last=False)
                self._seq.pop(old, None)
                self._open.discard(old)
            return seq

    def events_after(self, session_id: str, seq: int = 0) -> list[dict]:
        with self._lock:
            return [e for e in self._logs.get(session_id, []) if e["seq"] > seq]

    def last_seq(self, session_id: str) -> int:
        with self._lock:
            return self._seq.get(session_id, 0)

    def open(self, session_id: str) -> None:
        """A run started: streams keep waiting for its events."""
        with self._lock:
            self._open.add(session_id)

    def close(self, session_id: str) -> None:
        """The run's last event is published (close comes after it, so a stream that sees the session
        closed and reads once more never misses that event)."""
        with self._lock:
            self._open.discard(session_id)

    def is_open(self, session_id: str) -> bool:
        with self._lock:
            return session_id in self._open
