"""Phase U: the answers tapped before the mic was used go with the spoken words, and are checked like `POST /reply` (docs/12)."""
import json

import pytest

from backend.speech import _parse_start
from tests.test_m5_speech import FakeStt, env, factory, record, settled  # noqa: F401 - env is a fixture
from tests.v3_live_helpers import BOTH, Live, blind, heard
from tests.v3_parser_helpers import asks, final, pay, q

SAID = "pay john 50 and send 20 to sarah or marcus"
JOHNS = q(1, "Which John?", ("payee", "P-JOHN-TAN"), ("payee", "P-JOHN-LIM"))
SECOND = q(2, "Is the S$20 for Sarah or Marcus?", ("payee", "P-SARAH"), ("payee", "P-MARCUS"))


@pytest.fixture
def mic(env, monkeypatch):  # noqa: F811
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the clients are fakes: nothing leaves this computer
    client, app_module, audio_dir = env
    live = Live(None, app_module.orc)
    live.start(SAID, [BOTH, asks(JOHNS, SECOND)], blind(heard(1, "pay john 50", "john", "50"), heard(2, "send 20 to sarah or marcus", "sarah or marcus", "20")))
    ids = [x["question_id"] for x in live.s.view()["questions"]]
    assert len(ids) == 2

    def speak(words, replies=None, **more):
        app_module.app.state.stt_factory = factory(FakeStt(finals=[words]))
        start = {"type": "start", "session_id": live.s.session_id, **({} if replies is None else {"replies": replies}), **more}
        return record(client, start=start)[-1]
    return live, ids, speak, audio_dir


def test_tap_one_and_speak_the_other_both_are_kept(mic):
    live, (john, second), speak, audio_dir = mic
    live.parser.turns = [final(pay(1, "pay john 50", "john", "P-JOHN-LIM", "50"), pay(2, "send 20 to sarah or marcus", "marcus", "P-MARCUS", "20"))]
    live.blind.turns = [blind(heard(1, "pay john 50", "john", "50", pick=(john, 2)), heard(2, "send 20 to sarah or marcus", "marcus", "20", pick=(second, 2)))]
    live.order.clear()
    last = speak("Marcus.", [{"question_id": john, "option": 2}])
    assert last["type"] == "final" and last["transcript"] == "Marcus."
    s = settled(live.orc, live.s.session_id)
    assert [(d.payee_id, d.amount) for d in s.drafts] == [("P-JOHN-LIM", 50), ("P-MARCUS", 20)], s.message
    assert live.order[0] == "shield"                                         # the spoken words are screened first
    answered = [e["data"] for e in live.orc.audit.entries(s.session_id) if e["event"] == "clarification_answered"][-1]
    assert [r["option"] for r in answered["replies"]] == [2] and answered["text"] == "Marcus."
    assert len(list(audio_dir.glob("*.webm"))) == 1


@pytest.mark.parametrize("replies", [
    lambda a, b: [{"question_id": a, "option": 9}],                                       # no such button
    lambda a, b: [{"question_id": 99, "option": 1}],                                      # no such question
    lambda a, b: [{"question_id": a, "option": 1}, {"question_id": a, "option": 2}],      # answered twice
    lambda a, b: [{"question_id": a, "option": 1}, {"question_id": b, "option": 1}],      # nothing left for the words
])
def test_taps_that_reply_would_refuse_change_nothing_and_give_the_words_back(mic, replies):
    live, ids, speak, audio_dir = mic
    before = live.orc.get_session(live.s.session_id).model_dump()
    last = speak("Marcus.", replies(*ids))
    assert last["type"] == "error" and last["partial"] == "Marcus." and not list(audio_dir.glob("*.webm"))
    assert live.orc.get_session(live.s.session_id).model_dump() == before


@pytest.mark.parametrize("bad", [
    {"replies": "x"}, {"replies": [1]}, {"replies": [{"question_id": "1", "option": 1}]}, {"replies": [{"question_id": 1, "option": True}]},
    {"replies": [{"question_id": 1, "option": 1, "ref": "P-MUM"}]}, {"replies": [{"question_id": 1, "text": "x" * 501}]},
    {"replies": [{"question_id": 1, "option": 1}] * 21}, {"replies": [], "clarification_id": "c0-payee"}, {"replies": None},
    {"replies": [], "session_id": None}, {"replies": [], "mode": "field", "field": "number"},
])
def test_a_wrong_form_is_refused_at_the_start(bad):
    good = {"type": "start", "session_id": "S-1"}
    assert _parse_start({"text": json.dumps({**good, "replies": [{"question_id": 1, "option": "none"}]})}, live=True)["replies"][0].option == "none"
    assert _parse_start({"text": json.dumps({**good, **bad})}, live=True) is None


def test_offline_the_start_message_is_as_before():
    assert _parse_start({"text": json.dumps({"type": "start", "session_id": "S-1", "replies": []})}, live=False) is None
    start = _parse_start({"text": json.dumps({"type": "start", "session_id": "S-1", "clarification_id": "c0-payee"})}, live=False)
    assert start["clarification_id"] == "c0-payee" and start["replies"] == []
