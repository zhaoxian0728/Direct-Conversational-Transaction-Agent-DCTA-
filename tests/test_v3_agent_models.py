"""Pipeline v3: the strict forms match the prompts and the tool file."""
import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from backend.pipeline.agent_models import AskCustomer, BlindAnswer, FlowResult, FlowState, ParserAnswer, ShieldAnswer

PROMPTS = Path(__file__).resolve().parent.parent / "backend" / "pipeline" / "prompts"


def _lines(name: str, start: str) -> list[str]:
    text = (PROMPTS / name).read_text(encoding="utf-8")
    return re.findall(rf'^(\{{"{start}".*\}})$', text, re.M)


EXAMPLES = ([(ShieldAnswer, x) for x in _lines("shield_v3.md", "parts")] + [(ParserAnswer, x) for x in _lines("parser_v4.md", "payments")]
            + [(AskCustomer, x) for x in _lines("parser_v4.md", "questions")] + [(BlindAnswer, x) for x in _lines("blind_v6.md", "payments")]
            + [(BlindAnswer, '{"payments": []}')])


def test_every_example_is_found():
    count = {form: sum(f is form for f, _ in EXAMPLES) for form in (ShieldAnswer, ParserAnswer, AskCustomer, BlindAnswer)}
    assert count == {ShieldAnswer: 20, ParserAnswer: 22, AskCustomer: 10, BlindAnswer: 12}


@pytest.mark.parametrize("form,text", EXAMPLES)
def test_every_example_answer_validates_and_keeps_every_field(form, text):
    assert form.model_validate_json(text).model_dump() == json.loads(text)


def _paths(obj, path=()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield path, k
            yield from _paths(v, (*path, k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _paths(v, (*path, i))


def _at(obj, path):
    for p in path:
        obj = obj[p]
    return obj


@pytest.mark.parametrize("form,text", [next(e for e in EXAMPLES if e[0] is f) for f in (ShieldAnswer, ParserAnswer, AskCustomer, BlindAnswer)],
                         ids=["shield", "parser", "ask", "blind"])
def test_missing_and_extra_fields_are_refused_everywhere(form, text):
    for path, key in list(_paths(json.loads(text))):
        missing, extra = json.loads(text), json.loads(text)
        del _at(missing, path)[key]
        _at(extra, path)["approved"] = True
        for bad in (missing, extra):
            with pytest.raises(ValidationError):
                form.model_validate(bad)


def test_values_are_not_converted():
    good = json.loads(_lines("parser_v4.md", "payments")[0])
    for change in ({"n": "1"}, {"action": "send_now"}, {"words": "sned"}):
        bad = {**good, "payments": [{**good["payments"][0], **change}]}
        with pytest.raises(ValidationError):
            ParserAnswer.model_validate(bad)


def _nullable(schema: dict) -> int:
    props = [p for s in [schema, *schema.get("$defs", {}).values()] for p in s.get("properties", {}).values()]
    return sum("anyOf" in p for p in props)


@pytest.mark.parametrize("form", [ShieldAnswer, ParserAnswer, BlindAnswer])
def test_forms_stay_within_the_api_limits(form):
    """Claude 5.5 models take at most 16 nullable fields, and every field must be required (structured outputs docs)."""
    schema = form.model_json_schema()
    assert _nullable(schema) <= 16
    for s in [schema, *schema.get("$defs", {}).values()]:
        if s.get("type") == "object":
            assert s["additionalProperties"] is False and set(s["required"]) == set(s["properties"])


def test_ask_customer_matches_the_tool_file():
    tool = next(t for t in json.loads((PROMPTS / "parser_tools_v4.json").read_text(encoding="utf-8")) if t["name"] == "ask_customer")
    item = tool["input_schema"]["properties"]["questions"]["items"]
    defs = AskCustomer.model_json_schema()["$defs"]
    option = item["properties"]["options"]["items"]["properties"]
    assert set(defs["AskQuestion"]["properties"]) == set(item["properties"]) and set(defs["AskOption"]["properties"]) == set(option)
    assert defs["AskOption"]["properties"]["kind"]["enum"] == option["kind"]["enum"]


@pytest.mark.parametrize("bad", [{"kind": "stop"}, {"kind": "ask"}, {"kind": "drafts_ready"}, {"kind": "frozen", "stop_reason": "parser_failed"},
                                 {"kind": "stop", "stop_reason": "bored"}])
def test_an_incomplete_flow_result_is_refused(bad):
    with pytest.raises(ValidationError):
        FlowResult(state=FlowState(), **bad)
