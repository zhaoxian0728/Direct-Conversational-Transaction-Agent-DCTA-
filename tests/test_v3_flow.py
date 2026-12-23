"""Pipeline v3: the flow frame, how its results become session states, and /reply. The flow itself is a fake here."""
import importlib
import json

import pytest
from sqlmodel import select

from dcta import agent_flow, config
from dcta.agent_models import FlowResult, FlowState, ScamSignal
from dcta.bank import BankView
from dcta.conversation import Option, ReplyItem, ReplyRejected
from dcta.db import AuditEventRow, LlmCallRow, SessionRow, read_session, utcnow
from dcta.models import SessionState, TransactionDraft
from dcta.orchestrator import PARSER_FAILURE_MESSAGE, RESTARTED, START_AGAIN, Orchestrator
from dcta.parser import ParserNoOutput, ParserRefused, ParserUnavailable, RuleParser

VISA, NRIC = "4111 1111 1111 1111", "S1234567D"
CALL = {"model": config.SHIELD_MODEL, "purpose": "shield", "prompt_version": "shield_v1", "input_tokens": 10, "output_tokens": 2, "ms": 5,
        "stop_reason": "end_turn", "cassette_key": "abc"}


class FakeFlow:
    """Runs the given steps in turn. Each gets the state and returns the FlowResult fields."""
    def __init__(self, *steps):
        self.steps, self.seen = list(steps), []

    def __call__(self, state, bank, clients):
        assert isinstance(bank, BankView)
        state = state.model_copy(deep=True)
        self.seen.append(state.conversation.for_shield())
        for e in state.conversation.said:
            if e.kept is None:
                state.conversation.screen(e.id, [e.text], [])
        out = self.steps.pop(0)
        return FlowResult(state=state, **(out(state) if callable(out) else out))


def ask(state):
    c = state.conversation
    c.ask("parser", "Which John?", [Option(kind="payee", value="P-JOHN-TAN", page_text="John Tan", agent_text="John Tan"),
                                    Option(kind="payee", value="P-JOHN-LIM", page_text="John Lim", agent_text="John Lim")], "No, someone else")
    c.ask("parser", "How much?")
    return {"kind": "ask", "calls": [CALL]}


NOTHING = {"kind": "nothing_to_do", "message": "I can't check balances here."}


def make(tmp_path, *steps):
    flow = FakeFlow(*steps)
    return Orchestrator(db_path=tmp_path / "f.db", parser=RuleParser(), flow=flow), flow


def events(orc, sid):
    with read_session(orc.db_path) as db:
        return [e.type for e in db.exec(select(AuditEventRow).where(AuditEventRow.session_id == sid)).all()]


# ---------- the frame ----------

def test_the_frame_has_no_blind_check_yet_and_leaves_the_state_alone(tmp_path, monkeypatch):
    for step in ("shield", "parser"):
        monkeypatch.setattr(agent_flow, step, lambda state, bank, clients: state.settled.append((1, "payee")))
    state = FlowState()
    state.conversation.add_request("pay mum 50")
    before = state.model_dump()
    with pytest.raises(NotImplementedError, match="Phase V"):
        agent_flow.run(state, None, agent_flow.Clients())
    assert state.model_dump() == before
    for step in (agent_flow.blind, agent_flow.compare):
        with pytest.raises(NotImplementedError, match="Phase V"):
            step(state, None, agent_flow.Clients())


@pytest.mark.parametrize("choice", ["rules", "auto", "claude"])
def test_every_mode_still_uses_the_old_path(tmp_path, monkeypatch, choice):
    monkeypatch.setenv("DCTA_PARSER", choice)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    orc = Orchestrator(db_path=tmp_path / "f.db", parser=RuleParser())
    assert orc.flow is None and config.use_claude() == (choice != "rules")
    monkeypatch.setattr(agent_flow, "CONNECTED", True)
    assert (Orchestrator(db_path=tmp_path / "f.db", parser=RuleParser()).flow is agent_flow.run) == (choice != "rules")


def test_an_offline_session_looks_the_same_as_before(tmp_path):
    orc = Orchestrator(db_path=tmp_path / "f.db", parser=RuleParser())
    s = orc.start("send fifty to john")
    assert s.state == SessionState.NEEDS_CLARIFICATION and not {"questions", "stop_reason", "restore_text", "flow"} & set(s.view())
    question = orc.events.events_after(s.session_id)[-1]
    assert question["event"] == "question" and set(question["data"]) == {"message", "clarifications"}
    with pytest.raises(ValueError):
        orc.reply(s.session_id, [], "John Tan")
    s = orc.answer_text(s.session_id, s.clarifications[0].clarification_id, "John Tan")       # the old route still works
    assert len(s.turns) == 1 and s.state != SessionState.FROZEN


# ---------- FlowResult -> session ----------

STOPS = [
    ("shield_failed", {}, "I couldn't check that safely. Nothing was sent. Please try again."),
    ("shield_gave_up", {}, "I can't do this safely. Please rephrase, or choose a payee from the list."),
    ("blind_failed", {}, "I couldn't double-check this. Nothing was sent. Please try again."),
    ("parser_failed", {"cause": "refused"}, PARSER_FAILURE_MESSAGE[ParserRefused]),
    ("parser_failed", {"cause": "no_output"}, PARSER_FAILURE_MESSAGE[ParserNoOutput]),
    ("parser_failed", {}, PARSER_FAILURE_MESSAGE[ParserUnavailable]),
    ("still_unclear", {"unclear": "who should get the S$50.00"},
     "I'm still not sure who should get the S$50.00. Nothing was sent. You can change your message and send it again."),
    ("clarification_limit", {"missing": "I still don't know how much."}, "Let's start again. I still don't know how much. Nothing was sent."),
    ("clarification_limit", {}, START_AGAIN),
    ("not_enough_money", {"account": "Savings", "payment": "S$1,000.00 to Priya"},
     "Savings doesn't have enough for S$1,000.00 to Priya. Nothing was sent."),
    ("not_enough_money", {}, "Your account doesn't have enough for this. Nothing was sent."),
]


@pytest.mark.parametrize("reason,detail,text", STOPS)
def test_stop(tmp_path, reason, detail, text):
    orc, _ = make(tmp_path, {"kind": "stop", "stop_reason": reason, "detail": detail})
    s = orc.start("pay mum 50")
    v = s.view()
    assert (s.state, s.error, v["stop_reason"], v["message"], v["restore_text"]) == (SessionState.CANCELLED, True, reason, text, "pay mum 50")
    assert events(orc, s.session_id) == ["transcript_received", "request_stopped"]
    last = orc.events.events_after(s.session_id)[-1]
    assert last["event"] == "error" and last["data"] == {"message": text, "stop_reason": reason, "restore_text": "pay mum 50"}


def test_nothing_to_do(tmp_path):
    orc, _ = make(tmp_path, NOTHING)
    s = orc.start("how much do I have?")
    assert (s.state, s.error, s.message) == (SessionState.CANCELLED, False, NOTHING["message"]) and s.view()["restore_text"] is None
    assert events(orc, s.session_id) == ["transcript_received", "cancelled"]


def test_frozen(tmp_path):
    orc, _ = make(tmp_path, {"kind": "frozen", "reasons": ["no proof for the payee"], "failed_checks": ["payee_proof"]})
    s = orc.start("pay mum 50")
    assert (s.state, s.freeze_reasons, s.failed_checks) == (SessionState.FROZEN, ["no proof for the payee"], ["payee_proof"])
    assert events(orc, s.session_id) == ["transcript_received", "frozen"]


def test_drafts_fail_closed_until_the_checks_are_connected(tmp_path):
    d = TransactionDraft(draft_id="D-1", action="payee_transfer", rail="Internal", payee_id="P-MUM", payee_display="Mum", payee_account_masked="*",
                         amount=50, currency="SGD", source_account_id="A-MULTI", source_account="Everyday", heard_payee="mum", heard_amount="50")
    orc, _ = make(tmp_path, {"kind": "drafts_ready", "drafts": [d]})
    s = orc.start("pay mum 50")
    assert s.state == SessionState.FROZEN and s.drafts == [] and s.payload_canonical is None


def test_an_error_in_the_flow_freezes(tmp_path):
    orc = Orchestrator(db_path=tmp_path / "f.db", parser=RuleParser(), flow=agent_flow.run)
    s = orc.start("pay mum 50")
    assert s.state == SessionState.FROZEN and s.failed_checks == ["internal_error"] and s.payload_canonical is None


def test_model_calls_are_logged_once_each(tmp_path):
    orc, _ = make(tmp_path, ask)
    orc.start("pay john")
    with read_session(orc.db_path) as db:
        (row,) = db.exec(select(LlmCallRow)).all()
        (event,) = db.exec(select(AuditEventRow).where(AuditEventRow.type == "llm_call")).all()
    assert (row.purpose, row.input_tokens, row.prompt_version) == ("shield", 10, "shield_v1") and "abc" in json.dumps(event.data)


# ---------- questions and /reply ----------

def test_ask_then_reply(tmp_path):
    orc, flow = make(tmp_path, ask, NOTHING)
    s = orc.start("pay john")
    assert s.state == SessionState.NEEDS_CLARIFICATION
    questions = s.view()["questions"]
    assert [q["question_id"] for q in questions] == [1, 2] and "P-JOHN" not in json.dumps(s.view())
    last = orc.events.events_after(s.session_id)[-1]
    assert last["event"] == "question" and last["data"]["questions"] == questions
    s = orc.reply(s.session_id, [ReplyItem(question_id=1, option=2)], "fifty")
    assert s.state == SessionState.CANCELLED and s.view()["questions"] == []
    assert flow.seen[1].endswith("<question>Which John?</question>\n<question>How much?</question>\n<customer_words>fifty</customer_words>\n"
                                 "</conversation>")
    assert events(orc, s.session_id) == ["transcript_received", "llm_call", "clarification_asked", "clarification_answered", "cancelled"]


def test_a_refused_reply_changes_nothing(tmp_path):
    orc, flow = make(tmp_path, ask)
    s = orc.start("pay john")
    before, log = s.model_dump(), events(orc, s.session_id)
    with pytest.raises(ReplyRejected):
        orc.reply(s.session_id, [ReplyItem(question_id=7, option=1)])
    assert orc.get_session(s.session_id).model_dump() == before and events(orc, s.session_id) == log and len(flow.seen) == 1


def test_the_old_answer_routes_cannot_skip_the_shield(tmp_path):
    orc, flow = make(tmp_path, ask)
    s = orc.start("pay john")
    with pytest.raises(ValueError):
        orc.answer(s.session_id, {"c0-payee": "John Tan"})
    with pytest.raises(ValueError):
        orc.answer_text(s.session_id, "c0-payee", "John Tan")
    assert s.state == SessionState.NEEDS_CLARIFICATION and len(flow.seen) == 1


def test_a_late_reply_ends_the_request(tmp_path):
    orc, flow = make(tmp_path, ask)
    s = orc.start("pay john")
    s.last_activity = utcnow().replace(year=2020)
    s = orc.reply(s.session_id, [], "the first")
    assert s.state == SessionState.CANCELLED and s.message == START_AGAIN and len(flow.seen) == 1


def test_a_new_request_replaces_an_open_live_question(tmp_path):
    orc, _ = make(tmp_path, ask, NOTHING)
    old = orc.start("pay john")
    orc.start("how much do I have?")
    assert orc.get_session(old.session_id).state == SessionState.CANCELLED
    with pytest.raises(ValueError):
        orc.reply(old.session_id, [], "John Tan")


# ---------- saving, masking and restart ----------

def test_saved_sessions_and_events_hold_no_card_or_id_number(tmp_path):
    def step(state):
        state.conversation.ask("parser", f"Is {NRIC} right?", [Option(kind="number", value=NRIC, page_text=NRIC, agent_text=NRIC)], "Neither")
        state.scam_signals.append(ScamSignal(signal="urgency", quote=f"now {NRIC}"))
        return {"kind": "ask"}
    orc, _ = make(tmp_path, step, NOTHING)
    s = orc.start(f"save card {VISA} and pay {NRIC}")
    orc.reply(s.session_id, [], f"yes {NRIC} {VISA}")
    with read_session(orc.db_path) as db:
        flow = json.dumps(db.get(SessionRow, s.session_id).snapshot["flow"])
        audit = json.dumps([e.data for e in db.exec(select(AuditEventRow).where(AuditEventRow.session_id == s.session_id)).all()])
    page = json.dumps([e["data"] for e in orc.events.events_after(s.session_id)]) + json.dumps(orc.get_session(s.session_id).view())
    for saved in (flow, audit, page):
        assert NRIC not in saved and "1111 1111" not in saved and "S****567D" in saved


@pytest.mark.parametrize("state", [SessionState.NEEDS_CLARIFICATION, SessionState.CHECKING])
def test_a_restart_ends_an_open_live_question(tmp_path, state):
    orc, _ = make(tmp_path, ask)
    s = orc.start("pay john")
    s.state = state
    orc._save(s)
    again, flow = make(tmp_path)
    loaded = again.get_session(s.session_id)
    assert (loaded.state, loaded.message) == (SessionState.CANCELLED, RESTARTED) and loaded.view()["questions"] == []
    assert events(again, s.session_id)[-1] == "cancelled" and again.audit.verify()["ok"]
    with pytest.raises(ValueError):
        again.reply(s.session_id, [], "John Tan")
    count = len(events(again, s.session_id))
    make(tmp_path)                                             # a second restart does not end it again
    assert len(events(again, s.session_id)) == count and flow.seen == []


def test_a_restart_leaves_offline_questions_open(tmp_path):
    orc = Orchestrator(db_path=tmp_path / "f.db", parser=RuleParser())
    s = orc.start("send fifty to john")
    again = Orchestrator(db_path=tmp_path / "f.db", parser=RuleParser())
    assert again.get_session(s.session_id).state == SessionState.NEEDS_CLARIFICATION


# ---------- over HTTP ----------

@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setenv("DCTA_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("DCTA_PARSER", "rules")
    import app as app_module
    importlib.reload(app_module)
    from fastapi.testclient import TestClient
    return TestClient(app_module.app), app_module.orc


def test_reply_route(web):
    c, orc = web
    orc.flow = FakeFlow(ask, NOTHING)
    sid = c.post("/api/sessions", json={"text": "pay john"}).json()["session_id"]
    url = f"/api/sessions/{sid}/reply"
    for bad in ({}, {"replies": []}, {"text": " "}, {"replies": [{"question_id": 9, "option": 1}]}, {"replies": [{"question_id": 1, "option": 3}]},
                {"replies": [{"question_id": 1, "option": "other"}]}, {"replies": [{"question_id": 1, "option": True}]}, {"text": "x" * 501},
                {"replies": [{"question_id": 1, "text": "x" * 501}]}, {"text": "ok", "skip_checks": True}):
        assert c.post(url, json=bad).status_code == 422, bad
    assert c.get(f"/api/sessions/{sid}").json()["state"] == "needs_clarification" and len(orc.flow.seen) == 1
    r = c.post(url, json={"replies": [{"question_id": 1, "option": "none", "text": None}], "text": "fifty", "wait": True})
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    assert c.post(url, json={"text": "again"}).status_code == 409
    assert c.post("/api/sessions/S-nope/reply", json={"text": "hi"}).status_code == 404


def test_reply_route_in_offline_mode(web):
    c, _ = web
    sid = c.post("/api/sessions", json={"text": "send fifty to john"}).json()["session_id"]
    assert c.post(f"/api/sessions/{sid}/reply", json={"text": "John Tan"}).status_code == 409
