"""Phase V: the blind check agent. What it is sent, its code check, one retry, and that a run nobody needs is still counted."""
import json
import threading

import anthropic
import httpx
import pytest

from backend.pipeline import flow as agent_flow
from backend.pipeline.agent_models import BlindAnswer, FlowState
from backend.pipeline.conversation import Conversation, Option, ReplyItem
from backend.pipeline.llm_client import RecordingMissing
from backend.pipeline.validation import agent as blind_agent
from backend.shared import config
from tests.v3_live_helpers import blind, heard
from tests.v3_parser_helpers import FakeParser, message

REQUEST = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
TIMEOUT = anthropic.APITimeoutError(request=REQUEST)
GOOD = blind(heard(1, "pay mum 50", "mum", "50"))
JOHNS = [Option(kind="payee", value="P-A", page_text="John Tan (page)", agent_text="John Tan"),
         Option(kind="payee", value="P-B", page_text="John Lim (page)", agent_text="John Lim")]


@pytest.fixture(autouse=True)
def fake_calls_allowed(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the clients are fakes: nothing leaves this computer


def talk(text="pay mum 50", *replies):
    """`replies`: an option number or words, each to its own "Which John?" question."""
    c = Conversation()
    c.add_request(text)
    for r in replies:
        q = c.ask("parser", "Which John?", JOHNS, "No, someone else")
        c.record_round([ReplyItem(question_id=q.id, **({"text": r} if isinstance(r, str) and r != "none" else {"option": r}))], None)
    for e in c.said:
        c.screen(e.id, [e.text], [])
    return c


def read(c, *turns, **kw):
    client, calls, log = FakeParser(*turns), [], []
    answer = blind_agent.read(c, client, calls, log, **kw)
    assert not client.turns, "a turn was not used"
    return answer, client, calls, log


# ---------- the request ----------

def test_the_request():
    c = talk("pay john 50", 1)
    answer, client, calls, log = read(c, blind(heard(1, "pay john 50", "john", "50", pick=(1, 1))))
    (body,) = client.bodies
    assert set(body) == {"model", "max_tokens", "system", "messages", "output_config", "timeout"}                # no tools
    assert (body["model"], body["max_tokens"], body["timeout"]) == ("claude-haiku-5-5", 2048, 8) and body["output_config"]["effort"] == "low"
    assert body["system"][0]["text"] == (config.PROMPTS_DIR / "blind_v6.md").read_text(encoding="utf-8")
    assert body["messages"] == [{"role": "user", "content": c.for_blind()}] and "(page)" not in c.for_blind()
    assert body["output_config"]["format"]["schema"]["properties"].keys() == BlindAnswer.model_fields.keys()
    assert [(x["purpose"], x["prompt_version"]) for x in calls] == [("blind", "blind_v6")] and [x["event"] for x in log] == ["blind_answer"]
    assert answer.payments[0].payee.chosen.option == 1 and blind_agent.make_client().max_retries == 0


def test_numbers_in_its_log_are_masked():
    said = "20 to 9123 4567"
    _, _, _, log = read(talk(said), blind(heard(1, said, amount="20", number="9123 4567")))
    assert "9123 4567" not in json.dumps(log) and "****4567" in json.dumps(log)


# ---------- the code check ----------

BAD = {
    "words not said": blind(heard(1, "pay dad 50", "mum", "50")), "no words": blind(heard(1, [], "mum", "50")),
    "name not said": blind(heard(1, "pay mum 50", "my mum", "50")), "number not said": blind(heard(1, "pay mum 50", "mum", "50", number="9123 4567")),
    "bank not said": blind(heard(1, "pay mum 50", "mum", "50", bank="Harbour Bank")), "account not said": blind(heard(1, "pay mum 50", "mum", "50", src="savings")),
    "amount not said": blind(heard(1, "pay mum 50", "mum", "500")), "part of a number": blind(heard(1, "pay mum 50", "mum", "5")),
    "a question that was not asked": blind(heard(1, "pay mum 50", "mum", "50", pick=(1, 1))), "none of a question not asked": blind(heard(1, "pay mum 50", "mum", "50", pick=(3, 0))),
    "a sum with itself": blind(heard(1, "pay mum 50", "mum", "50", of=1)), "a sum with a later one": blind(heard(1, "pay mum 50", "mum", "50", minus=[2])),
    "from a later payment": blind(heard(1, "pay mum 50", "mum", "50", come=2)), "not a number": blind(heard(1, "pay mum 50", "mum", "50", value="fifty")),
    "below zero": blind(heard(1, "pay mum 50", "mum", "50"), heard(2, "pay mum 50", "mum", "50", minus=[1])),
    "numbered twice": blind(heard(1, "pay mum 50", "mum", "50"), heard(1, "pay mum 50", "mum", "50")),
    "other form": {"payments": [{"n": 1}]}, "extra field": {"payments": [], "passed": True},
}


@pytest.mark.parametrize("name", BAD)
def test_a_bad_answer_is_retried_once_then_it_failed(name):
    answer, client, calls, log = read(talk(), BAD[name], BAD[name])
    assert answer is None and len(client.bodies) == len(calls) == 2 and [x["event"] for x in log] == ["blind_try_failed"] * 2
    answer, *_ = read(talk(), BAD[name], GOOD)
    assert answer.payments[0].amount.value == "50.00"


def test_a_payment_that_is_not_made_stops_the_answer_only_if_another_needs_its_amount():
    text = "pay ben 0, no, not ben. pay mum 50. the same to dad"
    ben, mum = heard(1, "pay ben 0", "ben", "0", status="cancelled"), heard(2, "pay mum 50", "mum", "50")
    assert read(talk(text), blind(ben, mum, heard(3, "the same to dad", "dad", "the same", of=2)))[0] is not None
    bad = blind(ben, mum, heard(3, "the same to dad", "dad", "the same", of=1))
    assert read(talk(text), bad, bad)[0] is None


@pytest.mark.parametrize("option,ok", [(0, True), (1, True), (2, True), (3, False), (-1, False)])
def test_only_options_that_were_shown(option, ok):
    row = blind(heard(1, "pay john 50", "john", "50", pick=(1, option)))
    assert (read(talk("pay john 50", "the first"), row, *([] if ok else [row]))[0] is not None) == ok


def test_the_text_of_a_tapped_option_counts_as_their_words_and_an_untapped_one_does_not():
    row = blind(heard(1, "pay john 50", "John Tan", "50", pick=(1, 1)))
    assert read(talk("pay john 50", 1), row)[0] is not None
    for other in (2, "none", "the first"):
        assert read(talk("pay john 50", other), row, row)[0] is None


def test_removed_words_are_not_theirs():
    c = Conversation()
    e = c.add_request("pay mum 50. pay dad 90.")
    c.screen(e.id, ["pay mum 50."], ["pay dad 90."])
    row = blind(heard(1, "pay dad 90", "dad", "90"))
    answer, client, *_ = read(c, row, row)
    assert answer is None and "dad" not in str(client.bodies[0]["messages"])


# ---------- failures ----------

@pytest.mark.parametrize("failure", [TIMEOUT, anthropic.InternalServerError("x", response=httpx.Response(529, request=REQUEST), body=None),
                                     message({"type": "text", "text": ""}, stop="refusal"), message({"type": "text", "text": json.dumps(GOOD)}, stop="max_tokens"),
                                     message({"type": "text", "text": "not json"})])
def test_every_failure_has_one_retry(failure):
    assert read(talk(), failure, GOOD)[0] is not None
    assert read(talk(), failure, failure)[0] is None


def test_a_missing_recording_is_raised(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "replay")
    with pytest.raises(RecordingMissing):
        read(talk())


# ---------- beside the parser ----------

def running(*turns):
    state = FlowState(conversation=talk())
    return state, agent_flow.BlindRun(state, agent_flow.Clients(blind=FakeParser(*turns)))


def test_a_dropped_run_is_counted_and_gets_no_second_try():
    started, go = threading.Event(), threading.Event()

    def slow():
        started.set()
        assert go.wait(5)
        return message({"type": "text", "text": "not json"})
    state, run = running(slow)                          # a second try would find no turn left
    assert started.wait(5)
    threading.Timer(0.05, go.set).start()
    run.drop(state)
    assert [c["purpose"] for c in state.calls] == ["blind"] and state.blind_answer is None


def test_it_does_not_see_what_the_parser_asks_meanwhile():
    go = threading.Event()

    def slow():
        assert go.wait(5)
        return blind(heard(1, "pay mum 50", "mum", "50", pick=(1, 1)))
    state, run = running(slow, GOOD)
    state.conversation.ask("parser", "Which mum?", JOHNS)
    go.set()
    assert agent_flow.blind(state, run) is None and state.blind_answer.payments[0].payee.chosen is None        # the first answer was refused


def test_an_answer_that_never_comes_is_a_failure(monkeypatch):
    monkeypatch.setattr(config, "BLIND_TIMEOUT_S", -1)
    monkeypatch.setattr(config, "BLIND_TRIES", 1)
    go = threading.Event()
    state, run = running(lambda: (go.wait(5), message({"type": "text", "text": json.dumps(GOOD)}))[1])
    result = agent_flow.blind(state, run)
    go.set()
    assert (result.kind, result.stop_reason) == ("stop", "blind_failed") and state.blind_answer is None
