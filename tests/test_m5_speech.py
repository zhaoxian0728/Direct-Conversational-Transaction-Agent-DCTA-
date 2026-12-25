"""M5: speech relay (backend/speech.py, WS /api/voice). Deepgram is always mocked: a fake STT stream for the
relay, and a fake `websockets` connection for the Deepgram client. No test opens a network connection."""
from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import time
from urllib.parse import parse_qsl, urlsplit

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend import speech
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.shared import config
from backend.speech import Caption, DeepgramStt, SpeechError, Transcript, keyterms_for, listen_url

SCRIPT_1_TYPED = "Move a grand to my savings and then pay my SP bill, 182 dollars 40."
# What Deepgram (smart_format) returns for the same words, in two final segments.
SCRIPT_1_SPOKEN = ["Move a grand to my savings", "and then pay my SP bill, $182.40."]
AUDIO = [b"\x1aE\xdf\xa3webm-header", b"opus-chunk-1" * 50, b"opus-chunk-2" * 50]
FAKE_KEY = "dg-test-secret-do-not-leak-123"


# ---------------- fakes ----------------

class FakeStt:
    """Scripted Deepgram stream. Each audio chunk releases the next interim/final caption; finish() releases
    the finals; `drop_at` = chunk number at which the stream breaks; `silent_finish` never ends the stream."""

    def __init__(self, finals=(), per_chunk=(), drop_at=None, silent_finish=False):
        self.finals, self.per_chunk = list(finals), list(per_chunk)
        self.drop_at, self.silent_finish = drop_at, silent_finish
        self.sent, self.chunks, self.finished, self.closed = bytearray(), 0, False, False
        self._q = None

    def _queue(self):
        if self._q is None:
            self._q = asyncio.Queue()
        return self._q

    async def send(self, chunk):
        self.sent += chunk
        self.chunks += 1
        if self.drop_at is not None and self.chunks >= self.drop_at:
            await self._queue().put(SpeechError("dropped"))
        elif self.per_chunk:
            await self._queue().put(self.per_chunk.pop(0))

    async def finish(self):
        self.finished = True
        if self.silent_finish:
            return
        for t in self.finals:
            await self._queue().put(Caption(t, True))
        await self._queue().put(None)

    async def captions(self):
        while True:
            item = await self._queue().get()
            if item is None:
                return
            if isinstance(item, Exception):
                raise item
            yield item

    async def close(self):
        self.closed = True


def factory(stt, seen=None):
    async def open_stt(keyterms):
        if seen is not None:
            seen.append(keyterms)
        return stt
    return open_stt


# ---------------- fixtures and helpers ----------------

@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DCTA_PARSER", "rules")
    monkeypatch.setenv("DCTA_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("DCTA_AUDIO_DIR", str(tmp_path / "audio"))
    monkeypatch.setenv("DEEPGRAM_API_KEY", FAKE_KEY)      # set before app loads .env (override=False keeps it)
    from backend import main as app_module
    importlib.reload(app_module)
    return TestClient(app_module.app), app_module, tmp_path / "audio"


def record(client, chunks=AUDIO, start=None, stop=True):
    """One recording over WS /api/voice; returns every frame the server sent."""
    frames = []
    with client.websocket_connect("/api/voice") as ws:
        ws.send_json(start or {"type": "start"})
        first = ws.receive_json()
        frames.append(first)
        if first["type"] != "ready":
            return frames
        for c in chunks:
            ws.send_bytes(c)
        if stop:
            ws.send_json({"type": "stop"})
        while True:
            try:
                frames.append(ws.receive_json())
            except WebSocketDisconnect:
                break
            if frames[-1]["type"] in ("final", "empty", "error"):
                break
    return frames


def settled(orc, sid, timeout=10):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        s = orc.get_session(sid)
        if s.state.value != "checking":
            return s
        time.sleep(0.05)
    raise AssertionError("run did not finish")


def draft_keys(view):
    return [(d["action"], d["payee_id"], d["amount"], d["source_account_id"], d["rail"]) for d in view["drafts"]]


def audit_types(orc, sid):
    return [e["event"] for e in orc.audit.entries(sid)]


# ---------------- keyterms and URL ----------------

def test_keyterms_are_payee_names_without_numbers_or_duplicates(tmp_path):
    bank = Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser()).bank()
    terms = keyterms_for(bank)
    for name in ("John Tan", "John Lim", "SP Group", "Singtel", "PayNow"):
        assert name in terms
    assert not any(ch.isdigit() for t in terms for ch in t)          # no account numbers or bill references
    assert len({t.lower() for t in terms}) == len(terms)
    assert not any(p.nickname and p.nickname in terms for p in bank.payees if p.nickname)   # free text stays out
    assert len(keyterms_for(bank, limit=3)) == 3


def test_listen_url_uses_nova3_and_one_keyterm_parameter_per_term():
    url = listen_url(["John Tan", "SP Group"])
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == config.DEEPGRAM_URL
    q = parse_qsl(parts.query)
    assert ("model", "nova-3") in q and ("interim_results", "true") in q and ("smart_format", "true") in q
    assert [v for k, v in q if k == "keyterm"] == ["John Tan", "SP Group"]
    assert "John%20Tan" in url                                        # multi-word term, URL-encoded
    assert not any(k in ("encoding", "sample_rate") for k, _ in q)    # webm/opus is a container
    assert FAKE_KEY not in url and "token" not in parts.query.lower()


def test_transcript_joins_finals_and_shows_the_interim():
    t = Transcript()
    t.add(Caption("Move a grand", False))
    assert t.live == "Move a grand" and t.text == ""
    t.add(Caption("Move a grand to my savings", True))
    t.add(Caption("and then", False))
    assert t.live == "Move a grand to my savings and then" and t.text == "Move a grand to my savings"


# ---------------- Deepgram client against a fake websockets connection ----------------

class FakeDeepgramSocket:
    def __init__(self, replies, close_error=None):
        self.replies, self.close_error = list(replies), close_error
        self.sent, self.closed = [], False

    async def send(self, data):
        self.sent.append(data)

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        for r in self.replies:
            yield r if isinstance(r, (str, bytes)) else json.dumps(r)
        if self.close_error:
            raise self.close_error

    async def close(self):
        self.closed = True


def results(text, final):
    return {"type": "Results", "is_final": final, "speech_final": final, "start": 0.0, "duration": 1.0,
            "channel": {"alternatives": [{"transcript": text, "confidence": 0.98}]}}


def patch_connect(monkeypatch, sock=None, error=None):
    calls = []

    async def fake_connect(url, **kw):
        calls.append((url, kw))
        if error:
            raise error
        return sock

    import websockets.asyncio.client as wsc
    monkeypatch.setattr(wsc, "connect", fake_connect)
    return calls


def test_deepgram_client_sends_auth_header_audio_and_closestream(monkeypatch):
    sock = FakeDeepgramSocket([results("Move a grand", False), {"type": "SpeechStarted"},
                               results("Move a grand to my savings.", True), {"type": "UtteranceEnd"},
                               {"type": "Metadata", "request_id": "r1"}])
    calls = patch_connect(monkeypatch, sock)

    async def run():
        stt = await DeepgramStt.open(["John Tan"], key=FAKE_KEY)
        await stt.send(b"audio")
        await stt.finish()
        got = [c async for c in stt.captions()]
        await stt.close()
        return got

    got = asyncio.run(run())
    url, kw = calls[0]
    assert kw["additional_headers"] == {"Authorization": f"Token {FAKE_KEY}"} and FAKE_KEY not in url
    assert sock.sent == [b"audio", json.dumps({"type": "CloseStream"})] and sock.closed
    assert got == [Caption("Move a grand", False), Caption("Move a grand to my savings.", True)]


def _captions_fail(monkeypatch, sock, finish=True):
    patch_connect(monkeypatch, sock)

    async def run():
        stt = await DeepgramStt.open([], key=FAKE_KEY)
        if finish:
            await stt.finish()
        return [c async for c in stt.captions()]

    with pytest.raises(SpeechError):
        asyncio.run(run())


def test_deepgram_error_message_fails(monkeypatch):
    _captions_fail(monkeypatch, FakeDeepgramSocket([{"type": "Error", "description": "bad audio"}]))


def test_deepgram_abnormal_close_fails(monkeypatch):
    from websockets.exceptions import ConnectionClosedError
    _captions_fail(monkeypatch, FakeDeepgramSocket([results("Move", False)], close_error=ConnectionClosedError(None, None)))


def test_deepgram_closing_before_we_finish_fails(monkeypatch):
    _captions_fail(monkeypatch, FakeDeepgramSocket([results("Move a grand", True)]), finish=False)


def test_deepgram_refused_connect_fails_without_leaking_the_key(monkeypatch):
    patch_connect(monkeypatch, error=OSError(f"refused {FAKE_KEY}"))
    with pytest.raises(SpeechError) as e:
        asyncio.run(DeepgramStt.open([], key=FAKE_KEY))
    assert FAKE_KEY not in str(e.value)


def test_no_key_means_voice_unavailable(monkeypatch):
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    with pytest.raises(speech.SpeechUnavailable):
        asyncio.run(DeepgramStt.open([]))


# ---------------- WS /api/voice ----------------

def test_spoken_script_1_drafts_the_same_as_typed(env):
    client, app_module, audio_dir = env
    stt, seen = FakeStt(finals=SCRIPT_1_SPOKEN, per_chunk=[Caption("Move a grand", False)]), []
    app_module.app.state.stt_factory = factory(stt, seen)
    frames = record(client)
    assert [f["type"] for f in frames] == ["ready", "caption", "caption", "caption", "final"]
    assert frames[1] == {"type": "caption", "text": "Move a grand", "final": False}
    assert frames[3] == {"type": "caption", "text": " ".join(SCRIPT_1_SPOKEN), "final": True}
    final = frames[-1]
    assert final["transcript"] == " ".join(SCRIPT_1_SPOKEN) and stt.finished and stt.closed
    assert "John Tan" in seen[0]                                     # keyterms = this customer's payees
    assert bytes(stt.sent) == b"".join(AUDIO)

    orc = app_module.orc
    spoken = settled(orc, final["session"]["session_id"]).view()
    typed = client.post("/api/sessions", json={"text": SCRIPT_1_TYPED}).json()
    assert spoken["state"] == typed["state"] == "awaiting_confirmation"
    assert draft_keys(spoken) == draft_keys(typed) == [("own_transfer", "A-SAVE", 1000.0, "A-MULTI", "Internal"),
                                                       ("bill_payment", "B-SP", 182.4, "A-MULTI", "Bill payment")]


def test_audio_is_saved_by_sha256_and_audited_before_the_transcript(env):
    client, app_module, audio_dir = env
    app_module.app.state.stt_factory = factory(FakeStt(finals=SCRIPT_1_SPOKEN))
    final = record(client)[-1]
    sid = final["session"]["session_id"]
    sha = hashlib.sha256(b"".join(AUDIO)).hexdigest()
    assert (audio_dir / f"{sha}.webm").read_bytes() == b"".join(AUDIO)
    orc = app_module.orc
    settled(orc, sid)
    entries = orc.audit.entries(sid)
    types = [e["event"] for e in entries]
    assert types[:2] == ["audio_received", "transcript_received"]
    audio_ev, transcript_ev = entries[0]["data"], entries[1]["data"]
    assert audio_ev["audio_sha256"] == sha and audio_ev["bytes"] == len(b"".join(AUDIO))
    assert audio_ev["file"] == f"{sha}.webm" and str(audio_dir) not in json.dumps(audio_ev)
    assert transcript_ev["input_mode"] == "voice" and transcript_ev["audio_sha256"] == sha
    assert transcript_ev["text_sha256"] == hashlib.sha256(final["transcript"].encode()).hexdigest()
    assert orc.audit.verify()["ok"]


def test_typed_requests_record_text_sha256_and_text_mode(env):
    client, app_module, _ = env
    s = client.post("/api/sessions", json={"text": "send mum 800"}).json()
    ev = app_module.orc.audit.entries(s["session_id"])[0]
    assert ev["event"] == "transcript_received" and ev["data"]["input_mode"] == "text"
    assert ev["data"]["text_sha256"] == hashlib.sha256(b"send mum 800").hexdigest() and "audio_sha256" not in ev["data"]


def test_voice_answers_an_open_question(env):
    client, app_module, audio_dir = env
    q = client.post("/api/sessions", json={"text": "Send fifty to John"}).json()
    assert q["state"] == "needs_clarification"
    cid = q["clarifications"][0]["clarification_id"]
    app_module.app.state.stt_factory = factory(FakeStt(finals=["Lim."]))
    final = record(client, start={"type": "start", "session_id": q["session_id"], "clarification_id": cid})[-1]
    assert final["type"] == "final" and final["session"]["session_id"] == q["session_id"]
    orc = app_module.orc
    s = settled(orc, q["session_id"])
    assert s.state.value != "needs_clarification" or s.clarifications[0].clarification_id != cid   # John answered
    entries = orc.audit.entries(q["session_id"])
    answered = [e["data"] for e in entries if e["event"] == "clarification_answered"]
    assert answered[-1]["mode"] == "voice" and answered[-1]["text"] == "Lim."
    assert answered[-1]["audio_sha256"] == hashlib.sha256(b"".join(AUDIO)).hexdigest()
    assert "audio_received" in [e["event"] for e in entries]


def test_voice_answer_to_a_closed_question_is_refused_and_keeps_the_words(env):
    client, app_module, audio_dir = env
    q = client.post("/api/sessions", json={"text": "Send fifty to John"}).json()
    client.post(f"/api/sessions/{q['session_id']}/cancel")
    app_module.app.state.stt_factory = factory(FakeStt(finals=["Lim."]))
    frames = record(client, start={"type": "start", "session_id": q["session_id"],
                                   "clarification_id": q["clarifications"][0]["clarification_id"]})
    assert frames[-1] == {"type": "error", "message": speech.NOT_TAKEN, "partial": "Lim."}
    assert not list(audio_dir.glob("*.webm"))                         # nothing kept for a refused answer


def test_deepgram_dropping_keeps_the_partial_and_starts_nothing(env):
    client, app_module, audio_dir = env
    orc = app_module.orc
    before = len(orc.audit.entries())
    app_module.app.state.stt_factory = factory(FakeStt(per_chunk=[Caption("Move a grand to my savings", True)], drop_at=2))
    frames = record(client)
    assert frames[-1] == {"type": "error", "message": speech.DROPPED, "partial": "Move a grand to my savings"}
    assert "final" not in [f["type"] for f in frames]
    assert len(orc.audit.entries()) == before and orc.recent_sessions(10) == []
    assert not audio_dir.exists() or not list(audio_dir.iterdir())
    # typing still works afterwards
    assert client.post("/api/sessions", json={"text": SCRIPT_1_TYPED}).json()["state"] == "awaiting_confirmation"


def test_deepgram_slow_to_finish_fails_closed(env, monkeypatch):
    client, app_module, _ = env
    monkeypatch.setattr(config, "DEEPGRAM_FINALIZE_TIMEOUT_S", 0.2)
    app_module.app.state.stt_factory = factory(FakeStt(per_chunk=[Caption("Pay my SP bill", True)], silent_finish=True))
    frames = record(client)
    assert frames[-1] == {"type": "error", "message": speech.DROPPED, "partial": "Pay my SP bill"}
    assert app_module.orc.recent_sessions(10) == []


def test_deepgram_unreachable_sends_error(env):
    client, app_module, _ = env

    async def broken(keyterms):
        raise SpeechError("connect failed")
    app_module.app.state.stt_factory = broken
    assert record(client) == [{"type": "error", "message": speech.DROPPED, "partial": ""}]


def test_no_key_says_voice_is_not_set_up(env, monkeypatch):
    client, app_module, _ = env
    monkeypatch.delenv("DEEPGRAM_API_KEY")
    assert app_module.app.state.stt_factory is speech.open_deepgram     # the real client, which never connects without a key
    assert client.get("/api/info").json()["voice"] == "off"
    assert record(client) == [{"type": "error", "message": speech.NOT_SET_UP, "partial": ""}]


def test_info_reports_voice_on_with_a_key(env):
    client, _, _ = env
    assert client.get("/api/info").json()["voice"] == "deepgram"


def test_nothing_heard_starts_nothing(env):
    client, app_module, audio_dir = env
    app_module.app.state.stt_factory = factory(FakeStt(finals=[""]))
    assert record(client)[-1] == {"type": "empty", "message": speech.NOT_HEARD}
    assert app_module.orc.recent_sessions(10) == [] and not audio_dir.exists()


def test_byte_cap_stops_the_recording(env, monkeypatch):
    client, app_module, _ = env
    monkeypatch.setattr(config, "VOICE_MAX_BYTES", len(AUDIO[0]) + len(AUDIO[1]))
    stt = FakeStt(finals=["Pay my SP bill 80"])
    app_module.app.state.stt_factory = factory(stt)
    frames = record(client, stop=False)
    assert {"type": "stopping", "reason": "limit"} in frames and frames[-1]["type"] == "final"
    assert bytes(stt.sent) == AUDIO[0] + AUDIO[1]                     # the chunk past the cap was not relayed


def test_time_cap_stops_the_recording(env, monkeypatch):
    client, app_module, _ = env
    monkeypatch.setattr(config, "VOICE_MAX_S", 0.3)
    app_module.app.state.stt_factory = factory(FakeStt(finals=["Pay my SP bill 80"]))
    frames = record(client, chunks=AUDIO[:1], stop=False)
    assert {"type": "stopping", "reason": "limit"} in frames and frames[-1]["type"] == "final"


@pytest.mark.parametrize("first", [b"audio-before-start", {"type": "stop"}, {"type": "start", "session_id": "S-1"},
                                   {"type": "start", "session_id": 5, "clarification_id": "c"}])
def test_bad_first_frame_closes_the_socket(env, first):
    client, app_module, _ = env
    stt = FakeStt(finals=["Pay my SP bill 80"])
    app_module.app.state.stt_factory = factory(stt)
    with client.websocket_connect("/api/voice") as ws:
        ws.send_bytes(first) if isinstance(first, bytes) else ws.send_json(first)
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == 1008 and not stt.sent


def test_other_origin_is_refused(env):
    client, app_module, _ = env
    app_module.app.state.stt_factory = factory(FakeStt(finals=["Pay my SP bill 80"]))
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/voice", headers={"origin": "https://evil.example"}) as ws:
            ws.receive_json()
    with client.websocket_connect("/api/voice", headers={"origin": "http://testserver"}) as ws:   # same host: fine
        ws.send_json({"type": "start"})
        assert ws.receive_json() == {"type": "ready"}


def test_key_never_reaches_the_browser_or_the_audit_log(env):
    client, app_module, _ = env
    app_module.app.state.stt_factory = factory(FakeStt(finals=SCRIPT_1_SPOKEN))
    frames = record(client)
    settled(app_module.orc, frames[-1]["session"]["session_id"])
    assert FAKE_KEY not in json.dumps(frames)
    assert FAKE_KEY not in json.dumps(client.get("/api/audit").json())
    assert FAKE_KEY not in client.get("/api/info").text
    assert FAKE_KEY not in client.get("/").text
