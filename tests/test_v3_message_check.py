"""Pipeline v3: the safety filter on text an agent writes."""
import json
import re
from pathlib import Path

import pytest

from backend.pipeline.message_check import message_problem

PROMPTS = Path(__file__).resolve().parent.parent / "backend" / "pipeline" / "prompts"


def _json(name, start):
    return [json.loads(x) for x in re.findall(rf'^(\{{"{start}".*\}})$', (PROMPTS / name).read_text(encoding="utf-8"), re.M)]


def test_every_message_in_the_prompts_may_be_shown():
    shield = _json("shield_v3.md", "parts")
    messages = [a["customer_message"] for a in shield] + [a["message"] for a in _json("parser_v4.md", "payments")]
    assert sum(map(bool, messages)) == 13
    assert [m for m in messages if m and message_problem(m, 300)] == []


def test_every_question_in_the_prompts_may_be_shown():
    text = (PROMPTS / "parser_v4.md").read_text(encoding="utf-8")
    seen = 0
    for section in re.split(r"\n## \d+\. ", text)[1:]:
        words = re.findall(r"<customer_words>(.*?)</customer_words>", section)
        for ask in re.findall(r'^(\{"questions".*\})$', section, re.M):
            for q in json.loads(ask)["questions"]:
                seen += 1
                assert message_problem(q["question"], 200, words) is None, q["question"]
    assert seen == 12


@pytest.mark.parametrize("text,why", [
    ("", "empty"), ("a" * 301, "longer"), ("See https://x.io", "link"), ("Go to www.bank", "link"), ("Visit EVIL.com now", "link"),
    ("Please type your password.", "asks"), ("What is your PIN?", "asks"), ("Reply with the OTP", "asks"), ("Send me the one-time code", "asks"),
    ("Tell me the card number", "asks"), ("What's the CVV?", "asks"), ("I sent 50 to mum", "number"), ("Call 999", "number")])
def test_refused(text, why):
    assert why in message_problem(text, 300)


@pytest.mark.parametrize("text", ["I can't skip the one-time code for a payment.", "I can't use a code word instead of you confirming.",
                                  "Pinnacle and Pinto are both saved. Which one?", "Is it your VoicePay credit card?"])
def test_harmless_uses_are_fine(text):
    assert message_problem(text, 300) is None


@pytest.mark.parametrize("text,ok", [("Is it $250 or $2.50?", True), ("Is it S$250.00?", True), ("Is it 2,500?", False), ("Is it 25?", False),
                                     ("9123 4567 isn't saved. Send $250 there?", True), ("9123 isn't saved", False), ("8123 4567?", False),
                                     ("9123-4567?", True), ("250, 2.50?", True)])
def test_only_allowed_numbers(text, ok):
    assert (message_problem(text, 200, ["250.00", "2.50", "9123 4567"]) is None) is ok
