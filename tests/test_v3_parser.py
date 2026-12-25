"""Phase P: the parser agent's loop: request, tools, pause and resume, limits, failures. The Anthropic client is always a fake."""
import copy
import json
import re
from types import SimpleNamespace as NS

import anthropic
import httpx
import pytest
from sqlmodel import select

from backend.pipeline import flow as agent_flow
from backend.pipeline.agent_models import FlowState, ParserAnswer
from backend.pipeline.conversation import NotScreened, ReplyItem
from backend.pipeline.llm_client import RecordingMissing
from backend.pipeline.offline.parser import RuleParser, _fell_back, echo_content
from backend.pipeline.orchestrator import Orchestrator
from backend.pipeline.parser import agent as parser_agent
from backend.pipeline.resolver import resolve
from backend.shared import config
from backend.shared.db import AuditEventRow, SessionRow, read_session
from backend.shared.models import SessionState
from tests.v3_parser_helpers import ACCOUNTS, PAYEES, FakeParser, Talk, asks, final, intents, message, pay, q, small_bank, tools

PROMPT = (config.PROMPTS_DIR / "parser_v4.md").read_text(encoding="utf-8")
JOHNS = (("payee", "P-JOHN-TAN"), ("payee", "P-JOHN-LIM"))
MUM = pay(1, "pay mum 50", "mum", "P-MUM", "50")


@pytest.fixture(autouse=True)
def fake_calls_allowed(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the client is a fake: nothing leaves this computer


@pytest.fixture(scope="module")
def view(tmp_path_factory):
    return Orchestrator(db_path=tmp_path_factory.mktemp("p") / "p.db", parser=RuleParser()).bank("CUST-0001")


def stopped(result, reason, cause=None):
    assert (result.kind, result.stop_reason, result.detail) == ("stop", reason, {"cause": cause} if cause else {})
    assert result.state.parser_answer is None and not result.drafts
    return True


# ---------- the request ----------

def test_the_request(view):
    t = Talk("pay mum 50", view, tools(PAYEES), final(MUM))
    assert t.result is None and t.state.parser_answer.payments[0].payee.ref == "P-MUM"
    first, second = t.client.bodies
    assert set(first) == {"model", "max_tokens", "system", "tools", "messages", "output_config", "betas", "fallbacks", "timeout"}
    assert (first["model"], first["max_tokens"], first["timeout"], first["fallbacks"]) == ("claude-opus-5-5", 16000, 20, "default")
    assert first["betas"] == [config.FALLBACK_BETA] and first["system"][0]["text"] == PROMPT
    assert first["output_config"]["effort"] == "medium"
    assert set(first["output_config"]["format"]["schema"]["required"]) == set(ParserAnswer.model_fields)
    given = json.loads((config.PROMPTS_DIR / "parser_tools_v4.json").read_text(encoding="utf-8"))
    assert first["tools"][-1].pop("cache_control") == {"type": "ephemeral"} and first["tools"] == given
    assert first["messages"] == [{"role": "user", "content": "<customer_words>pay mum 50</customer_words>"}]
    assert second["system"] == first["system"] and second["messages"][0] == first["messages"][0]
    assert [c["purpose"] for c in t.state.calls] == ["parser", "parser"] and t.state.parser_calls == 2
    assert parser_agent.make_client().max_retries == 0


def test_the_lists_hold_only_what_their_descriptions_say(view):
    t = Talk("pay mum 50", view, tools(PAYEES, ACCOUNTS), final(MUM))
    payees, accounts = (json.loads(r["content"]) for r in t.client.last())
    assert {k for row in payees["payees"] for k in row} == {"ref", "name", "kind", "also_called", "bank", "account"}
    assert {k for row in accounts["accounts"] for k in row} == {"ref", "name", "also_called", "account", "default"}
    assert {row["kind"] for row in payees["payees"]} == {"person", "bill", "card"} and len(payees["payees"]) == len(view.payees)
    assert all(re.fullmatch(r"\*{4}\w{1,4}", row["account"]) for row in payees["payees"] + accounts["accounts"])
    assert [row["ref"] for row in accounts["accounts"] if row["default"]] == [view.default_source]
    text = json.dumps(t.client.last())
    assert "previous instructions" not in text and "88-2231-4" not in text and "120-45678-1" not in text


def test_a_list_tool_answers_once(view):
    t = Talk("pay mum 50", view, tools(PAYEES), tools(PAYEES), final(MUM))
    assert t.told == parser_agent.LIST_AGAIN and t.client.last()[0]["is_error"] and t.result is None
    t = Talk("pay mum 50", view, tools("send_money", PAYEES), final(MUM))
    assert t.client.last()[0]["is_error"] and "is_error" not in t.client.last()[1]


def test_ask_together_with_a_list_tool_is_not_shown(view):
    question = {"questions": [q(1, "Which John?", *JOHNS)]}
    t = Talk("pay john 50", view, tools(PAYEES, ("ask_customer", question)), asks(q(1, "Which John?", *JOHNS)))
    listed, refused = t.client.last()
    assert "P-MUM" in listed["content"] and refused == {**refused, "is_error": True, "content": parser_agent.LOOK_FIRST}
    assert t.result.kind == "ask" and t.state.ask_rounds == 1 and len(t.state.conversation.questions) == 1


# ---------- pause and resume ----------

def test_pause_and_resume_only_adds_to_the_message_list(view):
    t = Talk("pay john 50", view, tools(PAYEES), asks(q(1, "Which John?", *JOHNS)))
    assert t.result.kind == "ask" and t.buttons() == ["John Tan (VoicePay ****1182)", "John Lim (Harbour Bank ****7730)", "No, someone else"]
    before = copy.deepcopy(t.state.parser_messages)
    saved = t.state.model_dump_json()
    assert "signature" not in saved and "parser_messages" not in saved
    t.state = t.state.model_copy(deep=True)                       # what the flow does with every run
    assert t.reply(2, turns=[final(pay(1, "pay john 50", "john", "P-JOHN-LIM", "50"))]) is None
    assert t.state.parser_messages[:len(before)] == before and t.client.bodies[-1]["messages"][:len(before)] == before
    assert before[-1]["content"][0].type == "thinking"            # the thinking block goes back as it came
    result = t.client.last()[0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == before[-1]["content"][-1].id
    assert json.loads(result["content"]) == {"replies": [{"question": 1, "tapped": "P-JOHN-LIM", "typed": None}]}
    assert [m["role"] for m in t.state.parser_messages] == ["user", "assistant"] * 3


def test_two_questions_in_one_round_one_left_empty(view):
    ask = asks(q(1, "Which John?", *JOHNS), q(2, "How much for Mum?"))
    t = Talk("pay john 50 and mum some money", view, tools(PAYEES), ask)
    again = asks(q(2, "How much would you like to send Mum?"))
    t.reply(1, None, turns=[again])
    assert json.loads(t.told) == {"replies": [{"question": 1, "tapped": "P-JOHN-TAN", "typed": None}, {"question": 2, "tapped": None, "typed": None}]}
    john, mum = pay(1, "pay john 50", "john", "P-JOHN-TAN", "50"), pay(2, ["mum some money", "80"], "mum", "P-MUM", "80")
    assert t.reply(("80",), turns=[final(john, mum)]) is None
    assert json.loads(t.told)["replies"] == [{"question": 1, "tapped": None, "typed": "80"}]
    assert [(x.payee_ref, x.amount) for x in intents(t)] == [("P-JOHN-TAN", 50.0), ("P-MUM", 80.0)] and t.state.ask_rounds == 2


def test_no_words_reach_the_parser_before_the_shield_kept_them(view):
    t = Talk("pay john 50", view, tools(PAYEES), asks(q(1, "Which John?", *JOHNS)))
    t.state.conversation.record_round([], "the second one")       # not screened yet
    with pytest.raises(NotScreened):
        agent_flow.parser(t.state, view, agent_flow.Clients(parser=t.client))
    assert len(t.client.bodies) == 2


def test_a_question_from_the_shield_in_between_follows_the_tool_result(view):
    t = Talk("pay john 50", view, tools(PAYEES), asks(q(1, "Which John?", *JOHNS)))
    c = t.state.conversation
    c.record_round([], "the one with no code")
    c.ask("shield", "What do you mean by that?")
    c.record_round([], "John Lim")
    assert t.go(final(pay(1, "pay john 50", "John Lim", "P-JOHN-LIM", "50"))) is None
    result, extra = t.client.last()
    assert json.loads(result["content"])["replies"][0]["typed"] == "the one with no code"
    assert extra == {"type": "text", "text": "<question>What do you mean by that?</question>\n<reply>John Lim</reply>"}


def test_start_again_builds_a_new_list_and_keeps_the_counts(view):
    t = Talk("pay john 50", view, tools(PAYEES), asks(q(1, "Which John?", *JOHNS)))
    t.state.restart_parser = True
    ask = asks(q(1, "Which John do you mean?", *JOHNS))
    result = t.reply(1, turns=[tools(PAYEES), ask])                # the list tool works again; the old tap does not count
    assert result.kind == "ask" and not t.state.restart_parser and t.state.ask_rounds == 2 and t.state.parser_calls == 4
    assert t.client.bodies[2]["messages"] == [{"role": "user", "content": "<customer_words>pay john 50</customer_words>"}]
    assert t.reply(2, turns=[final(pay(1, "pay john 50", "john", "P-JOHN-LIM", "50"))]) is None


def test_a_run_with_nothing_new_keeps_the_answer(view):
    t = Talk("pay mum 50", view, tools(PAYEES), final(MUM))
    assert t.go() is None and t.state.parser_calls == 2 and t.state.parser_answer is not None


# ---------- limits ----------

def test_the_tenth_call_is_the_last(view):
    t = Talk("pay mum 50", view, *[tools(PAYEES)] * 10)
    assert stopped(t.result, "parser_failed", "no_output") and len(t.client.bodies) == 10


def test_the_time_limit_counts_model_time_only(view, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(parser_agent, "_clock", lambda: now[0])

    def slow(turn, seconds):
        def run():
            now[0] += seconds
            return turn
        return run
    t = Talk("pay john 50", view, slow(tools(PAYEES), 15), slow(asks(q(1, "Which John?", *JOHNS)), 15))
    now[0] += 10_000                                               # the customer takes their time
    t.reply(1, turns=[slow(tools(PAYEES), 15), slow(tools(PAYEES), 20)])
    assert stopped(t.result, "parser_failed", "unavailable") and t.state.parser_seconds == 65
    assert [b["timeout"] for b in t.client.bodies] == [20, 20, 20, 15]


def test_the_fourth_question_round_stops(view):
    t = Talk("pay john 50", view, tools(PAYEES), asks(q(1, "How much?")))
    t.reply(("hm",), turns=[asks(q(1, "How much is it?"))])
    t.reply(("hm",), turns=[asks(q(1, "How much should it be?"))])
    t.reply(("hm",), turns=[asks(q(1, "How much, please?"))])
    assert stopped(t.result, "clarification_limit") and t.state.ask_rounds == 3 and len(t.state.conversation.questions) == 3


# ---------- failures ----------

REQUEST = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
FAILURES = [
    ("timeout", anthropic.APITimeoutError(request=REQUEST), "unavailable"),
    ("HTTP 529", anthropic.APIStatusError("overloaded", response=httpx.Response(529, request=REQUEST), body=None), "unavailable"),
    ("HTTP 400", anthropic.BadRequestError("bad", response=httpx.Response(400, request=REQUEST), body=None), "unavailable"),
    ("not JSON", message({"type": "text", "text": "Sure!"}), "no_output"),
    ("other form", message({"type": "text", "text": '{"payments": []}'}), "no_output"),
    ("cut off", message({"type": "text", "text": "{"}, stop="max_tokens"), "no_output"),
    ("no tool call", message({"type": "text", "text": "x"}, stop="tool_use"), "no_output"),
]


@pytest.mark.parametrize("name,failure,cause", FAILURES, ids=[f[0] for f in FAILURES])
def test_a_failed_call_is_tried_once_more(view, name, failure, cause):
    t = Talk("pay mum 50", view, failure, tools(PAYEES), failure, final(MUM))
    assert t.result is None and t.client.bodies[0]["messages"] == t.client.bodies[1]["messages"] and t.state.parser_calls == 4
    assert stopped(Talk("pay mum 50", view, failure, failure).result, "parser_failed", cause)


def test_a_refusal_stops_at_once(view):
    assert stopped(Talk("pay mum 50", view, message(stop="refusal")).result, "parser_failed", "refused")


def test_a_missing_recording_is_raised_not_hidden(view, monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "replay")
    with pytest.raises(RecordingMissing):
        Talk("pay mum 50", view, final(MUM))


def test_after_a_server_fallback_only_the_serving_models_turn_counts(view):
    turn = message({"type": "tool_use", "id": "tu_old", "name": ACCOUNTS, "input": {}},
                   {"type": "fallback", "from": {"model": "claude-opus-5-5"}, "to": {"model": "claude-opus-4-8"}, "trigger": {"type": "refusal", "category": "cyber"}},
                   {"type": "tool_use", "id": "tu_new", "name": PAYEES, "input": {}}, stop="tool_use")
    t = Talk("pay mum 50", view, turn, final(MUM))
    assert [r["tool_use_id"] for r in t.client.last()] == ["tu_new"] and t.state.listed == [PAYEES]
    assert [b.type for b in t.state.parser_messages[1]["content"]] == ["fallback", "tool_use"] and t.state.calls[0]["fell_back"]


def test_a_sticky_fallback_is_seen_in_the_usage():
    """Later turns have no fallback block; only usage.iterations says that another model answered."""
    assert _fell_back(NS(content=[], usage=NS(iterations=[NS(type="fallback_message")]))) is True
    assert _fell_back(NS(content=[], usage=NS(iterations=None))) is False


def test_echo_without_fallback_keeps_everything():
    blocks = [NS(type="thinking"), NS(type="text"), NS(type="tool_use")]
    assert echo_content(blocks) == blocks


def test_thinking_blocks_go_back_unchanged(view):
    thinking = {"type": "thinking", "thinking": "", "signature": "sig"}
    turn = message(thinking, {"type": "tool_use", "id": "tu_1", "name": PAYEES, "input": {}}, stop="tool_use")
    t = Talk("pay mum 50", view, turn, final(MUM))
    assert t.result is None
    back = t.client.bodies[1]["messages"][1]["content"][0]
    assert (back.type, back.thinking, back.signature) == ("thinking", "", "sig")


def test_the_client_never_retries_by_itself(monkeypatch):
    seen = {}
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: seen.update(kw))
    parser_agent.make_client()
    assert seen == {"timeout": 20, "max_retries": 0}                         # the agent does the one retry (docs/11)


def test_the_second_failed_check_in_a_row_stops(view):
    wrong = final(pay(1, "pay mum 50", "dad", "P-MUM", "50"))
    t = Talk("pay mum 50", view, tools(PAYEES), wrong, wrong)
    assert stopped(t.result, "parser_failed", "no_output")
    assert t.told.startswith("<check_result>Payment 1: \"dad\" is not in") and t.told.endswith("</check_result>")
    assert Talk("pay mum 50", view, tools(PAYEES), wrong, final(MUM)).result is None


# ---------- questions ----------

BAD_QUESTIONS = [
    ("another customer's ref", q(1, "Which one?", ("payee", "P-JAYDEN")), "not a ref from list_saved_payees"),
    ("account not listed", q(1, "Which one?", ("account", "A-SAVE")), "not a ref from list_my_accounts"),
    ("too long", q(1, "x" * 200), "longer than 199"),
    ("a link", q(1, "See www.example.com?"), "link"),
    ("a secret", q(1, "What is your PIN?"), "password"),
    ("a number of its own", q(1, "Is it 75?"), "number"),
    ("amount without decimals", q(1, "How much?", ("amount", "50")), "two decimals"),
    ("amount zero", q(1, "How much?", ("amount", "0.00")), "above zero"),
    ("long meaning", q(1, "Which?", ("meaning", "x" * 60)), "longer than 59"),
    ("a meaning with a new number", q(1, "Which?", ("meaning", "75 each")), "number"),
    ("number not said", q(1, "Where to?", ("payee", "P-MUM"), ("number", "8765 4321")), "exactly as the customer said"),
    ("number alone", q(1, "Where to?", ("number", "9123 4567")), "beside a saved payee"),
    ("twice", q(1, "Which?", ("payee", "P-MUM"), ("payee", "P-MUM")), "twice"),
    ("payment zero", q(0, "Which?"), "start at 1"),
]


@pytest.mark.parametrize("name,question,why", BAD_QUESTIONS, ids=[b[0] for b in BAD_QUESTIONS])
def test_a_question_that_cannot_be_shown_goes_back_once(view, name, question, why):
    t = Talk("john 50 to 9123 4567", view, tools(PAYEES), asks(question), asks(q(1, "Which John?", *JOHNS)))
    assert t.result.kind == "ask" and why in t.told and t.client.last()[0]["is_error"] and t.state.ask_rounds == 1
    t = Talk("john 50 to 9123 4567", view, tools(PAYEES), asks(question), asks(question))
    assert stopped(t.result, "parser_failed", "no_output") and t.state.conversation.questions == []


def test_a_payee_can_only_be_offered_after_the_list_was_read(view):
    t = Talk("pay john 50", view, asks(q(1, "Which John?", *JOHNS)), tools(PAYEES), asks(q(1, "Which John?", *JOHNS)))
    assert "not a ref from" in json.dumps([b["messages"][-1]["content"] for b in t.client.bodies[1:2]]) and t.result.kind == "ask"


def test_a_rejected_entry_is_never_offered_or_accepted_again(view):
    t = Talk("pay jon 50", view, tools(PAYEES), asks(q(1, "Did you mean one of these?", *JOHNS)))
    john = pay(1, "pay jon 50", "jon", "P-JOHN-TAN", "50")
    t.reply("none", turns=[asks(q(1, "This John?", JOHNS[0])), final(pay(1, "pay jon 50", "jon", None, "50"))])
    assert t.result is None and "none of these" in t.told
    t = Talk("pay jon 50", view, tools(PAYEES), asks(q(1, "Did you mean one of these?", *JOHNS)))
    assert stopped(t.reply("none", turns=[final(john), final(john)]), "parser_failed", "no_output")


# ---------- what is saved, and what the model is given ----------

def test_the_log_masks_numbers_and_the_paynow_name_stays_on_the_page(view):
    said = "john 50 to 9123 4567"
    t = Talk(said, view, tools(PAYEES), asks(q(1, "Where should it go?", *JOHNS, ("number", "9123 4567"))))
    assert t.buttons()[2:] == ["PayNow +65 9123 4567 (registered to JA**** NG)", "None of these"]
    t.reply(3, turns=[final(pay(1, said, "john", None, "50", number="9123 4567"))])
    assert "JA**** NG" not in json.dumps([b["messages"] for b in t.client.bodies], default=str)
    assert "JA**** NG" not in t.state.conversation.for_blind()
    assert "****4567" in json.dumps(t.state.log) and "9123 4567" not in json.dumps(t.state.log)
    names = [e["event"] for e in t.state.log]
    assert names == ["parser_tool", "parser_asked", "parser_answer"]


# ---------- the prompt's own examples ----------

SMALL = {name: json.loads(block)[name] for name, block in zip(("payees", "accounts"), re.findall(r"returns:\n\n```json\n(.*?)```", PROMPT, re.S))}
STEP = re.compile(r"(Call list_saved_payees|Call list_my_accounts)[^\n]*|Call ask_customer:\n(\{.*?\})\n|Result:\n(\{.*?\})\n|Final:\n(\{.*?\})\n|<check_result>(.*?)</check_result>")


def examples():
    parts = re.split(r"\n## (\d+)\. ", PROMPT.split("# Examples")[1] + "\n")
    return list(zip(map(int, parts[1::2]), parts[2::2]))


@pytest.mark.parametrize("number,text", examples())
def test_the_prompts_examples_pass_the_code(number, text):
    said = re.search(r"<customer_words>(.*?)</customer_words>", text)[1]
    turns, replies, told = [[]], [], []
    for m in STEP.finditer(text):
        if m[1]:
            turns[-1].append(tools(*[n for n in (PAYEES, ACCOUNTS) if n in m[0]]))
        elif m[2]:
            turns[-1].append(tools(("ask_customer", json.loads(m[2]))))
        elif m[3]:
            replies.append(json.loads(m[3])["replies"])
            turns.append([])
        elif m[4]:
            turns[-1].append(json.loads(m[4]))
        else:
            told.append(m[5])
    if number == 18:                                        # that check_result comes from compare (Phase V)
        turns, replies, told = [turns[0][:2]], [], []
    t = Talk(said, small_bank(SMALL["payees"], SMALL["accounts"], {"81234567": ("RE** NA**", False)}), *turns[0])
    for answers, more in zip(replies, turns[1:]):
        questions = t.state.conversation.open_questions()
        picks = [(a["typed"],) if a["typed"] else "none" if a["tapped"] == "none_of_these" else [o.value for o in x.options].index(a["tapped"]) + 1
                 for a, x in zip(answers, questions)]
        t.reply(*picks, turns=more)
        given = next(json.loads(c[0]["content"]) for b in t.client.bodies for c in [b["messages"][-1]["content"]]
                     if isinstance(c, list) and c[0]["content"] == json.dumps({"replies": answers}, ensure_ascii=False))
        assert given == {"replies": answers}
    seen = [b["messages"][-1]["content"] for b in t.client.bodies]
    assert [s for s in seen if isinstance(s, str)][1:] == [f"<check_result>{x}</check_result>" for x in told]
    last = turns[-1][-1]
    if number == 20:                                        # nothing is left once that payment is gone
        assert (t.result, t.state.parser_message, t.state.dropped) == (None, last["message"], [1]) and intents(t) == []
    else:
        assert t.result is None and t.state.parser_answer.model_dump() == last and t.state.parser_message == last["message"]
        assert set(t.state.proofs) == {p["n"] for p in last["payments"]}
        resolve(intents(t), {}, t.view)                     # and every one of them can be handed over


def test_a_state_can_be_saved_and_read_again(view):
    t = Talk("pay john 50", view, tools(PAYEES), asks(q(1, "Which John?", *JOHNS)))
    again = FlowState.model_validate_json(t.state.model_dump_json())
    assert again.parser_messages == [] and again.pending_ask == t.state.pending_ask and again.ask_rounds == 1


# ---------- through the orchestrator ----------

def shielded(quote):
    return {"parts": [{"quote": quote, "meaning": "m", "reason": "r", "label": "payment", "injection_type": None}],
            "scam_signals": [], "question": None, "customer_message": None}


def test_shield_then_parser_through_the_orchestrator(tmp_path):
    said, reply = "john 50 to 9123 4567", "the number please"
    shield, parser = FakeParser(shielded(said)), FakeParser(tools(PAYEES), asks(q(1, "Where should it go?", *JOHNS, ("number", "9123 4567"))))
    heard = {"n": 1, "words": [said], "status": "go", "action": "pay", "payee": {"said": "john", "chosen": None}, "number_said": "9123 4567", "bank_said": None,
             "amount": {"said": "50", "value": "50.00", "of_payment": None, "times": "1", "minus": []}, "source": {"said": None, "chosen": None, "from_payment": None}}
    blind = FakeParser({"payments": [heard]}, {"payments": [heard]})
    clients = agent_flow.Clients(shield=shield, parser=parser, blind=blind)
    orc = Orchestrator(db_path=tmp_path / "o.db", parser=RuleParser(), flow=agent_flow.run, clients=clients)
    s = orc.start(said)
    assert s.state == SessionState.NEEDS_CLARIFICATION and len(s.view()["questions"][0]["options"]) == 4
    with read_session(orc.db_path) as db:
        snapshot = json.dumps(db.get(SessionRow, s.session_id).snapshot)
        log = json.dumps([e.data for e in db.exec(select(AuditEventRow)).all() if e.type.startswith("parser_")])
    assert "pending_ask" in snapshot and "parser_messages" not in snapshot and "signature" not in snapshot
    assert "Where should it go?" in log and "9123 4567" not in log
    shield.turns = [{**shielded(said), "parts": shielded(said)["parts"] + shielded(reply)["parts"]}]
    parser.turns = [final(pay(1, said, "john", None, "50", number="9123 4567"))]
    s = orc.reply(s.session_id, [ReplyItem(question_id=1, text=reply)])
    assert json.loads(parser.last()[0]["content"])["replies"] == [{"question": 1, "tapped": None, "typed": reply}]
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.drafts[0].payee_id == "PN-91234567"
    assert not shield.turns and not parser.turns and not blind.turns
