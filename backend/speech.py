"""Speech relay (M5): browser mic -> WS /api/voice -> this module -> Deepgram Nova-3 -> captions back.

The final transcript goes into exactly the same pipeline as typed text (`Orchestrator.start`, or
`answer_text` when a clarifying question is open; `Orchestrator.reply` in live mode). This module drafts nothing and writes no DB table:
it reads bank data for keyterms, saves the recording as `data/audio/<sha256>.webm` and hands the audio's
hash to the orchestrator, which logs `audio_received` through the audit log.

Fail closed: if Deepgram cannot be reached, errors, closes early or is slow to finish, the browser gets an
`error` frame with the partial caption (to finish by typing) and nothing is saved or started.
The Deepgram key is sent only in the Authorization header to Deepgram; never in a URL, log or frame.

WS protocol (JSON text frames plus binary audio):
  browser -> server: {"type":"start", "session_id"?, "clarification_id"?}, audio chunks, {"type":"stop"}
  server -> browser: ready | caption {text, final} | stopping {reason} | final {transcript, session}
                     | empty {message} | error {message, partial}

Live mode (pipeline v3): while questions are open the start frame has the `session_id`, and `replies`: the answers already tapped, in the
same form as `POST /reply`. The words are then the reply to every question that was not tapped, and go through the shield like typed ones.

Field dictation (F3): {"type":"start", "mode":"field", "field":"number"|"name"|"amount"|"note", "session_id"?}.
The words go back to the page as `field {field, words, value}` and are **not** handed to the orchestrator as a request
(no session starts, no question is answered). No audio is saved in this mode (normal mode saves data/audio/<sha>.webm).
The only record is the audit event `field_dictated {field, words}` with NRIC/FIN masked. Keyterms: none for number and
amount (digits are not helped by names), the customer's payee names for name and note.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Awaitable, Callable, Protocol
from urllib.parse import quote, urlencode, urlsplit

from pydantic import ValidationError

from backend.bank.new_payee import clean_name
from backend.bank.queries import BankView
from backend.pipeline.conversation import CardOpen, ReplyItem
from backend.shared import config
from backend.shared.models import MAX_REPLIES, ReplyItemReq
from backend.shared.numbers import extract_amounts, words_to_digits

NOT_SET_UP = "Voice isn't set up here. Please type your request."
DROPPED = "Voice stopped working. What I heard is in the box; finish it by typing."
NOT_HEARD = "I didn't catch that. Please try again, or type your request."
NOT_TAKEN = "I couldn't use that answer. What I heard is in the box; you can send it by typing."
START_TIMEOUT_S = 10
# Words Deepgram should favour besides the customer's own payees. Open (docs/10): tune with the voice suite.
EXTRA_KEYTERMS = ("PayNow", "VoicePay", "SP Group", "Singtel", "grand")   # "grand" is often heard as "grant"


class SpeechError(Exception):
    """Speech-to-text failed. The message is for logs/tests only and never contains the key."""


class SpeechUnavailable(SpeechError):
    """Voice is not configured (no Deepgram key)."""


@dataclass(frozen=True)
class Caption:
    text: str
    final: bool


class SttStream(Protocol):
    async def send(self, chunk: bytes) -> None: ...
    async def finish(self) -> None: ...          # ask for the last results; captions() then ends
    def captions(self) -> AsyncIterator[Caption]: ...
    async def close(self) -> None: ...


SttFactory = Callable[[list[str]], Awaitable[SttStream]]


# ---------- keyterms and URL ----------

def keyterms_for(bank: BankView, limit: int = config.MAX_KEYTERMS) -> list[str]:
    """The customer's payee names and aliases plus a few fixed words. No digits (no account numbers or
    references), no nicknames (free text from bank data), no duplicates. Order: payee names, the fixed words,
    then aliases, so the limit cuts aliases first."""
    raw = [p.display_name for p in bank.payees] + list(EXTRA_KEYTERMS) + [a for p in bank.payees for a in p.aliases]
    seen: set[str] = set()
    out: list[str] = []
    for term in raw:
        term = " ".join(str(term).split())
        if not term or len(term) > 40 or any(ch.isdigit() for ch in term) or term.lower() in seen:
            continue
        seen.add(term.lower())
        out.append(term)
    return out[:limit]


def listen_url(keyterms: list[str]) -> str:
    """Deepgram streaming URL. webm/opus is a container, so no `encoding`/`sample_rate` (Deepgram docs)."""
    params = [("model", config.DEEPGRAM_MODEL), ("language", "en"), ("interim_results", "true"),
              ("smart_format", "true"), ("punctuate", "true"), ("endpointing", str(config.DEEPGRAM_ENDPOINTING_MS))]
    params += [("keyterm", t) for t in keyterms]          # one parameter per term (commas would boost nothing)
    return f"{config.DEEPGRAM_URL}?{urlencode(params, quote_via=quote)}"


# ---------- Deepgram client ----------

class DeepgramStt:
    """One Deepgram streaming connection (`websockets` client)."""

    def __init__(self, ws):
        self._ws = ws
        self._finishing = False

    @classmethod
    async def open(cls, keyterms: list[str], key: str | None = None) -> "DeepgramStt":
        from websockets.asyncio.client import connect
        key = key if key is not None else config.deepgram_key()
        if not key:
            raise SpeechUnavailable("no DEEPGRAM_API_KEY")
        try:
            ws = await connect(listen_url(keyterms), additional_headers={"Authorization": f"Token {key}"},
                               open_timeout=config.DEEPGRAM_CONNECT_TIMEOUT_S)
        except Exception as e:                            # refused, 401, DNS, timeout: all fail closed
            status = getattr(getattr(e, "response", None), "status_code", None)
            raise SpeechError(f"connect failed: {type(e).__name__}{f' {status}' if status else ''}") from None
        return cls(ws)

    async def send(self, chunk: bytes) -> None:
        try:
            await self._ws.send(chunk)
        except Exception as e:
            raise SpeechError(f"send failed: {type(e).__name__}") from None

    async def finish(self) -> None:
        self._finishing = True
        try:
            await self._ws.send(json.dumps({"type": "CloseStream"}))
        except Exception as e:
            raise SpeechError(f"finish failed: {type(e).__name__}") from None

    async def captions(self) -> AsyncIterator[Caption]:
        try:
            async for raw in self._ws:
                if isinstance(raw, (bytes, bytearray)):
                    continue
                msg = json.loads(raw)
                kind = msg.get("type")
                if kind == "Results":
                    alts = (msg.get("channel") or {}).get("alternatives") or [{}]
                    yield Caption(str(alts[0].get("transcript") or "").strip(), bool(msg.get("is_final")))
                elif kind == "Error":
                    raise SpeechError("Deepgram sent an error")
                # Metadata, UtteranceEnd, SpeechStarted: nothing to show
        except SpeechError:
            raise
        except Exception as e:                            # abnormal close, bad JSON
            raise SpeechError(f"stream failed: {type(e).__name__}") from None
        if not self._finishing:
            raise SpeechError("Deepgram closed the stream early")

    async def close(self) -> None:
        try:
            await self._ws.close()
        except Exception:
            pass


async def open_deepgram(keyterms: list[str]) -> SttStream:
    return await DeepgramStt.open(keyterms)


# ---------- transcript and audio ----------

class Transcript:
    """Final segments in order, plus the latest interim one for the live caption."""

    def __init__(self):
        self.finals: list[str] = []
        self.interim = ""

    def add(self, c: Caption) -> None:
        if c.final:
            if c.text:
                self.finals.append(c.text)
            self.interim = ""
        else:
            self.interim = c.text

    @property
    def text(self) -> str:
        return " ".join(self.finals)

    @property
    def live(self) -> str:
        return " ".join(self.finals + ([self.interim] if self.interim else []))


@dataclass(frozen=True)
class AudioInfo:
    sha256: str
    path: Path
    size: int
    duration_s: float
    created: bool

    def audit_data(self) -> dict:
        """What goes into the audit event: the hash names the file; no local path."""
        return {"audio_sha256": self.sha256, "bytes": self.size, "mime": config.AUDIO_MIME,
                "duration_s": round(self.duration_s, 2), "file": self.path.name}


def save_audio(data: bytes, duration_s: float) -> AudioInfo:
    sha = hashlib.sha256(data).hexdigest()
    folder = config.audio_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sha}.webm"
    created = not path.exists()
    if created:
        tmp = path.with_suffix(".part")
        tmp.write_bytes(data)
        os.replace(tmp, path)
    return AudioInfo(sha, path, len(data), duration_s, created)


# ---------- the WebSocket relay ----------

class _BrowserGone(Exception):
    pass


def same_origin(headers) -> bool:
    """Browsers always send Origin; it must be this host (stops another site using the mic socket).
    No Origin = not a browser (tests, scripts): allowed. Open (docs/10)."""
    origin = headers.get("origin")
    return origin is None or urlsplit(origin).netloc == headers.get("host")


async def _send(ws, frame: dict) -> None:
    try:
        await ws.send_json(frame)
    except Exception:
        raise _BrowserGone() from None


async def _receive(ws, timeout: float) -> dict:
    msg = await asyncio.wait_for(ws.receive(), timeout)
    if msg["type"] == "websocket.disconnect":
        raise _BrowserGone()
    return msg


FIELD_KINDS = ("number", "name", "amount", "note")


def field_value(field: str, words: str) -> str:
    """What the page puts in the field for words heard in field mode (the customer still checks it)."""
    if field == "number":
        return words_to_digits(words)
    if field == "amount":
        found = extract_amounts(words)
        return f"{found[0][0]:.2f}" if found else ""
    if field == "name":
        return clean_name(re.sub(r"[^A-Za-z .'-]", " ", words))
    return " ".join(words.split())


def _parse_taps(start: dict, live: bool) -> list[ReplyItem] | None:
    """The answers tapped before the mic was used. None = not a form the page sends. Whether they fit the open questions is
    checked by Orchestrator.reply(), with the same rules as POST /reply."""
    if "replies" not in start:
        return []
    raw = start["replies"]
    if not live or start.get("session_id") is None or start.get("clarification_id") is not None or start.get("mode") == "field":
        return None
    if not isinstance(raw, list) or len(raw) > MAX_REPLIES:
        return None
    try:
        return [ReplyItem(**ReplyItemReq.model_validate(x).model_dump()) for x in raw]
    except ValidationError:
        return None


def _parse_start(msg: dict, live: bool) -> dict | None:
    if msg.get("text") is None:
        return None                                    # audio before "start"
    try:
        start = json.loads(msg["text"])
    except ValueError:
        return None
    if not isinstance(start, dict) or start.get("type") != "start":
        return None
    taps = _parse_taps(start, live)
    if taps is None:
        return None
    sid, cid = start.get("session_id"), start.get("clarification_id")
    if start.get("mode") == "field":          # dictation into a field: no clarification, at most a session for the audit
        field = start.get("field")
        if cid is not None or field not in FIELD_KINDS or not (sid is None or isinstance(sid, str)):
            return None
        return {"session_id": sid, "clarification_id": None, "mode": "field", "field": field}
    if start.get("mode") not in (None, "request"):
        return None
    alone = live and cid is None                       # live questions have no clarification_id: all are answered together
    if ((sid is None) != (cid is None) and not alone) or not all(isinstance(v, str) for v in (sid, cid) if v is not None):
        return None
    return {"session_id": sid, "clarification_id": cid, "mode": "request", "field": None, "replies": taps}


async def relay(ws, orc, open_stt: SttFactory) -> None:
    """Run one recording. Each WebSocket carries one recording; the page opens a new one per mic click."""
    if not same_origin(ws.headers):
        await ws.close(code=1008)
        return
    await ws.accept()
    try:
        start = _parse_start(await _receive(ws, START_TIMEOUT_S), live=orc.flow is not None)
        if start is None:
            await ws.close(code=1008)
            return
        await _record(ws, orc, open_stt, start)
    except (_BrowserGone, asyncio.TimeoutError):
        return
    try:
        await ws.close()
    except Exception:
        pass


async def _keyterms(orc, session_id: str | None) -> list[str]:
    customer = orc.customer_id
    if session_id:
        s = await asyncio.to_thread(orc.get_session, session_id)
        customer = s.customer_id if s else customer
    return keyterms_for(await asyncio.to_thread(orc.bank, customer))


async def _record(ws, orc, open_stt: SttFactory, start: dict) -> None:
    try:
        terms = [] if start["field"] in ("number", "amount") else await _keyterms(orc, start["session_id"])
        stt = await open_stt(terms)
    except SpeechUnavailable:
        await _send(ws, {"type": "error", "message": NOT_SET_UP, "partial": ""})
        return
    except SpeechError:
        await _send(ws, {"type": "error", "message": DROPPED, "partial": ""})
        return
    audio = bytearray()
    transcript = Transcript()
    try:
        await _send(ws, {"type": "ready"})
    except _BrowserGone:
        await stt.close()
        raise
    began = time.monotonic()

    async def browser_to_stt() -> str:
        while True:
            left = config.VOICE_MAX_S - (time.monotonic() - began)
            if left <= 0:
                return "limit"
            try:
                msg = await _receive(ws, left)
            except asyncio.TimeoutError:
                return "limit"
            chunk = msg.get("bytes")
            if chunk is not None:
                if len(audio) + len(chunk) > config.VOICE_MAX_BYTES:
                    return "limit"
                audio.extend(chunk)
                await stt.send(chunk)
            elif msg.get("text") and _is_stop(msg["text"]):
                return "stop"

    async def stt_to_browser() -> None:
        async for c in stt.captions():
            transcript.add(c)
            await _send(ws, {"type": "caption", "text": transcript.live, "final": c.final})

    listening = asyncio.create_task(stt_to_browser())
    recording = asyncio.create_task(browser_to_stt())
    try:
        done, _ = await asyncio.wait({listening, recording}, return_when=asyncio.FIRST_COMPLETED)
        if listening in done:                          # Deepgram ended before we asked it to
            listening.result()
            raise SpeechError("Deepgram stopped first")
        if recording.result() == "limit":
            await _send(ws, {"type": "stopping", "reason": "limit"})
        await stt.finish()
        await asyncio.wait_for(listening, config.DEEPGRAM_FINALIZE_TIMEOUT_S)
    except (SpeechError, asyncio.TimeoutError):
        await _send(ws, {"type": "error", "message": DROPPED, "partial": transcript.live})
        return
    finally:
        for task in (listening, recording):
            task.cancel()
        await stt.close()
    await _hand_over(ws, orc, start, transcript.text.strip(), bytes(audio), time.monotonic() - began)


def _is_stop(text: str) -> bool:
    try:
        return json.loads(text).get("type") == "stop"
    except (ValueError, AttributeError):
        return False


async def _hand_over(ws, orc, start: dict, text: str, audio: bytes, duration_s: float) -> None:
    """Final transcript -> the typed-text pipeline, with the recording's hash for the audit trail."""
    if not text:
        await _send(ws, {"type": "empty", "message": NOT_HEARD})
        return
    if start["mode"] == "field":                       # F3: back to the page only; no audio file, no request
        sid = start["session_id"]
        s = await asyncio.to_thread(orc.get_session, sid) if sid else None
        known = s is not None and s.customer_id == orc.customer_id
        await asyncio.to_thread(orc.log_field_dictated, sid if known else None, start["field"], text)
        await _send(ws, {"type": "field", "field": start["field"], "words": text, "value": field_value(start["field"], text)})
        return
    info = await asyncio.to_thread(save_audio, audio, duration_s)
    try:
        if start["session_id"] and orc.flow is not None:   # live mode: never answer_text(), which skips the shield agent
            s = await asyncio.to_thread(orc.reply, start["session_id"], start["replies"], text, False, info.audit_data())
        elif start["clarification_id"]:
            s = await asyncio.to_thread(orc.answer_text, start["session_id"], start["clarification_id"], text, False,
                                        info.audit_data())
        else:
            s = await asyncio.to_thread(orc.start, text, False, info.audit_data())
    except Exception as e:                             # question gone, session superseded, anything else
        if info.created:
            info.path.unlink(missing_ok=True)
        await _send(ws, {"type": "error", "message": str(e) if isinstance(e, CardOpen) else NOT_TAKEN, "partial": text})
        return
    await _send(ws, {"type": "final", "transcript": text, "session": s.view()})


# ---------- opt-in live smoke test: python -m backend.speech --smoke <audio file> ----------

async def _smoke(path: Path) -> str:
    stt = await DeepgramStt.open(list(EXTRA_KEYTERMS) + ["Mum", "John Tan", "John Lim"])
    transcript = Transcript()

    async def listen():
        async for c in stt.captions():
            transcript.add(c)

    task = asyncio.create_task(listen())
    data = path.read_bytes()
    for i in range(0, len(data), 8000):
        await stt.send(data[i:i + 8000])
        await asyncio.sleep(0.05)
    await stt.finish()
    await asyncio.wait_for(task, config.DEEPGRAM_FINALIZE_TIMEOUT_S * 2)
    await stt.close()
    return transcript.text


if __name__ == "__main__":
    import sys

    from dotenv import load_dotenv
    load_dotenv(config.ROOT / ".env", override=False)
    if len(sys.argv) != 3 or sys.argv[1] != "--smoke":
        sys.exit("usage: python -m backend.speech --smoke <audio file>")
    print(asyncio.run(_smoke(Path(sys.argv[2]))))
