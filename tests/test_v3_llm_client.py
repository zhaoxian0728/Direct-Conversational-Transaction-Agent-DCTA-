"""Pipeline v3: record, replay and usage. No test here can reach the API: `send` is always a fake."""
import json

import pytest
from anthropic.types.beta import BetaMessage

from backend.pipeline.agent_models import BlindAnswer, ShieldAnswer
from backend.pipeline.llm_client import LlmRequest, RecordingMissing, call, request_key
from backend.shared import config

BODY = {"model": "claude-haiku-5-5", "max_tokens": 1500, "messages": [{"role": "user", "content": "hello"}], "output_format": ShieldAnswer,
        "output_config": {"effort": "low"}, "timeout": 5}


def message(**kw):
    return BetaMessage.model_validate({
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "stop_reason": "end_turn", "stop_sequence": None,
        "content": [{"type": "thinking", "thinking": "hm", "signature": "sig"}, {"type": "text", "text": "{}"},
                    {"type": "tool_use", "id": "t1", "name": "list_my_accounts", "input": {}}],
        "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 3}, **kw})


class Send:
    def __init__(self, result=None):
        self.result, self.calls = result or message(), []

    def __call__(self, body):
        self.calls.append(body)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


@pytest.fixture(autouse=True)
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CASSETTE_DIR", tmp_path / "cassettes")
    return tmp_path / "cassettes"


def req(version="shield_v1", **change):
    return LlmRequest(version, {**BODY, **change})


def test_tests_replay_by_default_and_a_miss_raises():
    send = Send()
    assert config.claude_mode() == "replay"
    with pytest.raises(RecordingMissing):
        call("shield", req(), send)
    assert send.calls == []


def test_record_then_replay_gives_the_same_message(folder, monkeypatch):
    send = Send()
    monkeypatch.setenv("CLAUDE_MODE", "record")
    first = call("shield", req(api_key="sk-secret", extra_headers={"x-api-key": "sk-secret"}), send)
    (path,) = folder.rglob("*.json")
    saved = path.read_text(encoding="utf-8")
    assert path.parent.name == "shield" and path.stem == request_key("shield", req())
    assert "sk-secret" not in saved and "hello" not in saved and "header" not in saved
    monkeypatch.setenv("CLAUDE_MODE", "replay")
    again = call("shield", req(), send)
    assert len(send.calls) == 1 and again.response == first.response and isinstance(again.response, BetaMessage)
    assert again.usage == {**first.usage, "replayed": True}


def test_record_missing_calls_only_once(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "record-missing")
    send = Send()
    call("blind", req(), send)
    call("blind", req(), send)
    assert len(send.calls) == 1
    call("shield", req(), send)                                       # another agent is another recording
    assert len(send.calls) == 2


def test_live_writes_nothing_and_errors_are_not_recorded(folder, monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")
    call("shield", req(), Send())
    monkeypatch.setenv("CLAUDE_MODE", "record")
    with pytest.raises(TimeoutError):
        call("shield", req(), Send(TimeoutError()))
    assert not folder.exists()


def test_usage_has_the_shape_the_orchestrator_saves(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")
    u = call("shield", req(), Send()).usage
    assert isinstance(u.pop("ms"), int) and u.pop("cassette_key") == request_key("shield", req())
    assert u == {"model": "claude-haiku-5-5", "purpose": "shield", "prompt_version": "shield_v1", "stop_reason": "end_turn", "input_tokens": 100,
                 "output_tokens": 20, "cache_read_tokens": 7, "cache_creation_tokens": 3, "fell_back": False}


# A fixed value: if it changes, every recording on disk stops matching.
def test_the_key_is_stable():
    body = {"model": "m", "messages": [{"role": "user", "content": "h\u00e9"}], "output_config": {"effort": "low", "format": {"type": "json_schema"}}}
    assert request_key("shield", LlmRequest("v1", body)) == KEY
    assert request_key("shield", LlmRequest("v1", dict(reversed(body.items())))) == KEY
    assert request_key("shield", LlmRequest("v1", {**body, "timeout": 9})) == KEY          # the time left differs on every run


KEY = "8f23a16c359f0713f254f7baa778f07d1eb581cf29c5814b2f48e6079340177b"


def test_everything_that_decides_the_answer_changes_the_key():
    keys = {request_key("shield", req()), request_key("blind", req()), request_key("shield", req("shield_v2")),
            request_key("shield", req(model="claude-opus-5-5")), request_key("shield", req(output_config={"effort": "high"})),
            request_key("shield", req(tools=[{"name": "x"}])), request_key("shield", req(output_format=BlindAnswer)),
            request_key("shield", req(messages=[{"role": "user", "content": "hello!"}])), request_key("shield", req(max_tokens=99)),
            request_key("shield", req(system="another prompt")), request_key("shield", req(fallbacks="default"))}
    assert len(keys) == 11


def test_a_changed_prompt_needs_a_new_recording_even_under_the_same_name(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "record")
    call("shield", req(system=[{"type": "text", "text": "Label each part."}]), Send())
    monkeypatch.setenv("CLAUDE_MODE", "replay")
    assert call("shield", req(system=[{"type": "text", "text": "Label each part."}]), Send()).usage["replayed"]
    with pytest.raises(RecordingMissing):
        call("shield", req(system=[{"type": "text", "text": "Label every part."}]), Send())


def test_an_agents_retry_is_a_new_call_and_replaces_the_bad_answer(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "record-missing")
    bad, good = Send(message(id="bad")), Send(message(id="good"))
    call("shield", req(), bad)
    assert call("shield", req(), good).response.id == "bad" and not good.calls             # a first try uses what is saved
    assert call("shield", req(), good, retry=True).response.id == "good" and len(good.calls) == 1
    monkeypatch.setenv("CLAUDE_MODE", "replay")
    assert call("shield", req(), bad).response.id == call("shield", req(), bad, retry=True).response.id == "good"


def test_sdk_blocks_and_their_json_give_the_same_key():
    block = message().content[2]
    one = req(messages=[{"role": "assistant", "content": [block]}])
    two = req(messages=[{"role": "assistant", "content": [block.model_dump(mode="json", exclude_none=True)]}])
    assert request_key("parser", one) == request_key("parser", two)
    with pytest.raises(TypeError):
        request_key("parser", req(messages=[object()]))                # never a key that depends on a memory address


def test_an_unknown_mode_raises(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "reply")
    with pytest.raises(ValueError, match="CLAUDE_MODE"):
        call("shield", req(), Send())


@pytest.mark.parametrize("raw", ["five", "0", "-1", "1.5"])
def test_a_bad_number_setting_raises(raw, monkeypatch):
    monkeypatch.setenv("SHIELD_TIMEOUT_S", raw)
    with pytest.raises(ValueError, match="SHIELD_TIMEOUT_S"):
        config._env_int("SHIELD_TIMEOUT_S", 5)


def test_env_example_lists_the_real_defaults():
    lines = (config.ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    shown = dict(x[1:].split("=", 1) for x in lines if x.startswith("#") and "=" in x and x[1:].split("=")[0].isupper())
    assert shown.pop("CLAUDE_MODE") == "live" and len(shown) == 14
    assert {k: str(getattr(config, k)) for k in shown} == shown
    assert json.dumps(shown).count("sk-") == 0
