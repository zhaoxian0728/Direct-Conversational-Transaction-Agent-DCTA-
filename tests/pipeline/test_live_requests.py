"""Live mode through the real orchestrator with fake clients: text to receipt, the cards, not enough money, restarts, logs, the mic."""
import json

import pytest
from sqlmodel import select

from backend.bank.signing import MockDevice
from backend.pipeline import flow as agent_flow
from backend.pipeline.conversation import CardOpen
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.pipeline.resolver import payee_option
from backend.shared import config
from backend.shared.audit import AuditLog
from backend.shared.db import AuditEventRow, LlmCallRow, read_session
from backend.shared.models import SessionState
from tests.bank.test_gateway import ledger_state, rejects, set_balance, signed
from tests.helpers.live import BOTH, Live, blind, heard
from tests.helpers.parser import asks, final, pay, q
from tests.pipeline.test_speech import FakeStt, env, factory, record  # noqa: F401 - env is a fixture

ACCOUNT = "123-456-7890"
CARD_TEXT = "Please finish or cancel this card first."


@pytest.fixture(autouse=True)
def fake_calls_allowed(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the clients are fakes: nothing leaves this computer


@pytest.fixture
def live(tmp_path):
    return Live(tmp_path / "l.db")


@pytest.fixture
def device(live):
    d = MockDevice()
    live.orc.gateway.enrol(d.device_id, d.public_key_b64())
    return d


def send(live, device):
    s = live.s
    if s.risk.level == "step_up":
        s = live.orc.verify_step_up(s.session_id, s.demo_otp)
    decision = live.orc.gateway.submit(signed(device, s))
    assert decision["accepted"] and live.orc.get_session(s.session_id).state == SessionState.EXECUTED
    return decision["receipts"]


def events(live, name=None):
    with read_session(live.orc.db_path) as db:
        rows = [e for e in db.exec(select(AuditEventRow)).all() if e.session_id == live.s.session_id]
    return [e.type for e in rows] if name is None else [e.data for e in rows if e.type == name]


# ---------- text to receipt ----------

GRAND = "move a grand to savings, then pay half of it to mum"


def test_from_text_to_a_gateway_receipt(live, device):
    s = live.start(GRAND, [BOTH, final(pay(1, "move a grand to savings", "savings", "A-SAVE", "a grand", "1000.00"),
                                       pay(2, "pay half of it to mum", "mum", "P-MUM", "half of it", of=1, times="1/2", src="half of it", src_ref="A-SAVE"))],
                   blind(heard(1, "move a grand to savings", "savings", "a grand", "1000.00"),
                         heard(2, "pay half of it to mum", "mum", "half of it", of=1, times="1/2", come=1)))
    assert s.state == SessionState.AWAITING_CONFIRMATION and live.order[0] == "shield" and sorted(live.order[1:]) == ["blind", "parser", "parser"]
    assert [(d["payee_id"], d["amount"], d["source_account_id"]) for d in json.loads(s.payload_canonical)["drafts"]] == [
        ("A-SAVE", "1000.00", "A-MULTI"), ("P-MUM", "500.00", "A-SAVE")]
    before = ledger_state(live.orc)[2]
    assert [(r["payee"], float(r["amount"])) for r in send(live, device)] == [("VoicePay Savings Account", 1000), ("Lee Mei Ling (Mum)", 500)]
    after = ledger_state(live.orc)[2]
    assert after["A-MULTI"] == before["A-MULTI"] - 100_000 and after["A-SAVE"] == before["A-SAVE"] + 50_000
    names = events(live)
    assert names.count("confirmation_shown") == 1 and "drafts_resolved" in names and "validation_report" in names and live.orc.audit.verify()["ok"]
    with read_session(live.orc.db_path) as db:
        assert sorted(c.purpose for c in db.exec(select(LlmCallRow)).all()) == ["blind", "parser", "parser", "shield"]


MUM = final(pay(1, "pay mum 50", "mum", "P-MUM", "50"))
HMUM = heard(1, "pay mum 50", "mum", "50")


def test_what_the_shield_found_still_asks_for_the_code(live):
    live.shield.signals = [("urgency", "pay mum 50")]
    s = live.start("pay mum 50", [BOTH, MUM], blind(HMUM))
    assert s.risk.level == "step_up" and s.demo_otp and len(s.scam_warnings) == 1


def test_the_note_about_what_was_left_out_is_with_the_confirmation(live):
    said = "pay mum 50 and check my balance"
    s = live.start(said, [BOTH, final(pay(1, "pay mum 50", "mum", "P-MUM", "50"), left_out=[("check my balance", "not_supported")], message_="I can't check balances.")],
                   blind(HMUM))
    assert s.message == "Please review and confirm. I can't check balances."


def test_kyc_blocks_as_today(live):
    live.orc.switch_customer("CUST-0002")
    s = live.start("pay mum 50000", [BOTH, final(pay(1, "pay mum 50000", "mum", "P-MUM", "50000"))], blind(heard(1, "pay mum 50000", "mum", "50000")))
    assert s.state == SessionState.BLOCKED and s.payload_canonical is None            # no question about money first


# ---------- order after typed replies ----------

def test_a_typed_reply_goes_shield_then_parser_and_blind_check(live):
    live.start("pay john 50", [BOTH, asks(q(1, "Which John?", ("payee", "P-JOHN-TAN"), ("payee", "P-JOHN-LIM")))], blind(heard(1, "pay john 50", "john", "50")))
    s = live.type("the first", [final(pay(1, "pay john 50", "john", "P-JOHN-TAN", "50"))], [blind(heard(1, "pay john 50", "john", "50", pick=(1, 1)))])
    assert live.order[0] == "shield" and sorted(live.order[1:]) == ["blind", "parser"] and s.drafts[0].payee_id == "P-JOHN-TAN"
    assert {c.name: c.source for c in s.validation.checks}["payee_proof"] == "reply"


# ---------- a difference ----------

def unclear(live):
    return live.start("pay mum 120", [BOTH, final(pay(1, "pay mum 120", "mum", "P-MUM", "120")), asks(q(1, "How much is it?", ("amount", "120.00"), ("amount", "12.00")))],
                      blind(heard(1, "pay mum 120", "mum", "120", "12.00")))


def test_a_second_difference_stops_in_plain_words(live):
    s = unclear(live)
    assert s.state == SessionState.NEEDS_CLARIFICATION and live.told == ["Payment 1: the amount can be read as 120.00 or 12.00. Ask the customer which, offering both."]
    s = live.type("the big one", [final(pay(1, "pay mum 120", "mum", "P-MUM", "120"))], [blind(heard(1, "pay mum 120", "mum", "120", "12.00"))])
    v = s.view()
    assert (s.state, v["stop_reason"], v["restore_text"]) == (SessionState.CANCELLED, "still_unclear", "pay mum 120") and s.payload_canonical is None
    assert s.message == "I'm still not sure how much to send to Lee Mei Ling (Mum). Nothing was sent. You can change your message and send it again."


def test_nothing_the_customer_can_open_says_that_two_readings_disagreed(live):
    unclear(live)
    s = live.type("the big one", [final(pay(1, "pay mum 120", "mum", "P-MUM", "120"))], [blind(heard(1, "pay mum 120", "mum", "120", "12.00"))])
    page = json.dumps(s.view()) + json.dumps(live.orc.events.events_after(s.session_id)) + json.dumps([events(live, n) for n in set(events(live))]) + str(events(live))
    assert not any(w in page.lower() for w in ("differ", "disagree", "mismatch", "readings", "two readers", "check_result", "blind_failed"))


# ---------- the cards ----------

HADI = "send 80 to hadi"
P_HADI, H_HADI = pay(1, HADI, "hadi", None, "80"), heard(1, HADI, "hadi", "80")


def hadi(live, *more):
    s = live.start(HADI, [BOTH, final(P_HADI)], blind(H_HADI))
    assert s.state == SessionState.NEEDS_CLARIFICATION and s.clarifications[0].kind == "number_card" and s.view()["questions"] == []
    for values in more:
        s = live.card(**values)
    return s


def test_a_new_person_paid_once(live, device):
    s = hadi(live, {"c0_number": ACCOUNT}, {"c0_bank": "Harbour Bank"}, {"c0_save": "No, just this once"})
    assert s.state == SessionState.AWAITING_CONFIRMATION
    (row,) = s.view()["confirmation"]
    assert row["account_number"] == "1234567890" and row["to_account"].endswith("7890") and "1234567890" not in row["to_account"]
    assert live.orc.events.events_after(s.session_id)[-1]["data"]["confirmation"][0]["account_number"] == "1234567890"
    assert "account_number" not in json.dumps(events(live, "confirmation_shown"))
    assert {c.name: c.source for c in s.validation.checks if c.name.endswith("_proof")} == {
        "payee_proof": "words", "number_proof": "card", "bank_proof": "card", "amount_proof": "words", "source_proof": "default"}
    assert send(live, device)


def test_no_card_value_reaches_an_agent(live):
    s = hadi(live, {"c0_number": ACCOUNT, "c0_bank": "Harbour Bank", "c0_save": "No, just this once"})
    set_balance(live.orc, "A-MULTI", 5_000)                       # a funds question makes the agents read everything again
    live.orc.cancel(s.session_id)
    hadi(live)
    s = live._play([asks(q(1, "That account is short. How much instead?"))], [], lambda: live.orc.answer(live.s.session_id, {
        "c0-number": ACCOUNT, "c0-bank": "Harbour Bank", "c0-save": "No, just this once"}))
    assert s.state == SessionState.NEEDS_CLARIFICATION and live.order == ["parser"]
    s = live.type("make it 40", [final(pay(1, HADI, "hadi", None, "40"))], [blind({**H_HADI, "amount": {**H_HADI["amount"], "said": "40", "value": "40.00"}})])
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.drafts[0].recipient == {"bank": "Harbour Bank", "account": "1234567890"}      # kept
    seen = json.dumps([b["messages"] for a in (live.shield, live.blind) for b in a.bodies]) + str([b["messages"] for b in live.parser.bodies])
    assert "7890" not in seen and "Harbour" not in "".join(str(b["messages"]) for b in live.blind.bodies)


def test_saving_a_new_person_and_paying_them(live, device):
    s = hadi(live, {"c0_number": ACCOUNT}, {"c0_bank": "Harbour Bank"}, {"c0_save": "Yes, save Hadi"})
    assert s.clarifications[0].kind == "save_card"
    s = live.card(c0_savecard=json.dumps({"name": "Hadi", "method": "bank", "bank": "Harbour Bank", "account": ACCOUNT}))
    assert [d.action for d in s.drafts] == ["add_payee", "payee_transfer"] and s.state == SessionState.AWAITING_CONFIRMATION
    assert [r["account_number"] for r in s.view()["confirmation"]] == ["1234567890", None]
    s = live._play([], [], lambda: live.orc.edit_new_payee(s.session_id, {"name": "Hadi B", "method": "bank", "bank": "Harbour Bank", "account": "2234567890"}))
    assert live.order == [] and s.drafts[0].new_payee["account"] == "2234567890" and s.state == SessionState.AWAITING_CONFIRMATION
    assert send(live, device)


def test_a_saved_payee_from_the_card(live):
    s = hadi(live, {"c0_payee": payee_option(live.orc.bank().payee_by_id("P-MARCUS"))})
    assert s.drafts[0].payee_id == "P-MARCUS" and {c.name: c.source for c in s.validation.checks}["payee_proof"] == "tap"


TWO = "send 80 to hadi and the same to mum"


def test_skipping_one_keeps_the_amount_of_the_other(live):
    live.start(TWO, [BOTH, final(pay(1, "send 80 to hadi", "hadi", None, "80"), pay(2, "the same to mum", "mum", "P-MUM", "the same", of=1))],
               blind(heard(1, "send 80 to hadi", "hadi", "80"), heard(2, "the same to mum", "mum", "the same", of=1)))
    s = live.card(c0_other="Drop this payment")
    assert [(d.payee_id, d.amount) for d in s.drafts] == [("P-MUM", 80)] and s.state == SessionState.AWAITING_CONFIRMATION
    s = hadi(live, {"c0_other": "Drop this payment"})
    assert (s.state, s.message) == (SessionState.CANCELLED, "Cancelled. Nothing was sent.")


@pytest.mark.parametrize("answers", [{}, {"c1-payee": "Priya Nair (Lion City Bank ****4417)"}, {"c0-amount": "900"}, {"c0-source": "x"}, {"c9-number": "1"}])
def test_only_the_open_card_can_be_answered(live, answers):
    live.start(TWO, [BOTH, final(pay(1, "send 80 to hadi", "hadi", None, "80"), pay(2, "the same to mum", "mum", "P-MUM", "the same", of=1))],
               blind(heard(1, "send 80 to hadi", "hadi", "80"), heard(2, "the same to mum", "mum", "the same", of=1)))
    with pytest.raises(ValueError):
        live.orc.answer(live.s.session_id, answers)
    assert live.s.answers == {} and live.s.state == SessionState.NEEDS_CLARIFICATION


def test_too_many_card_rounds_stop_and_give_the_words_back(live):
    s = hadi(live)
    for _ in range(6):
        s = live.card(c0_number="12")
    assert (s.state, s.view()["stop_reason"], s.view()["restore_text"]) == (SessionState.CANCELLED, "clarification_limit", HADI)


# ---------- words while a card is open ----------

def test_text_at_a_card_changes_nothing(live):
    s = hadi(live)
    before = s.model_dump()
    for act in (lambda: live.orc.answer_text(s.session_id, "c0-payee", "pay marcus"), lambda: live.orc.reply(s.session_id, [], "pay marcus")):
        with pytest.raises(CardOpen, match=CARD_TEXT):
            act()
    assert s.model_dump() == before and live.card(c0_number="9123 4567").state != SessionState.CANCELLED
    live.orc.cancel(s.session_id)                               # then the words are a request of their own
    assert live.start("pay mum 50", [BOTH, MUM], blind(HMUM)).state == SessionState.AWAITING_CONFIRMATION


def test_text_and_speech_at_a_card_over_http(env, tmp_path):  # noqa: F811
    client, app_module, audio_dir = env
    live = Live(None, app_module.orc)
    s = hadi(live)
    for path, body in (("answer", {"clarification_id": "c0-payee", "text": "pay marcus"}), ("reply", {"text": "pay marcus"})):
        r = client.post(f"/api/sessions/{s.session_id}/{path}", json=body)
        assert (r.status_code, r.json()["detail"]) == (409, CARD_TEXT)
    app_module.app.state.stt_factory = factory(FakeStt(finals=["Pay Marcus."]))
    last = record(client, start={"type": "start", "session_id": s.session_id, "clarification_id": "c0-payee"})[-1]
    assert last == {"type": "error", "message": CARD_TEXT, "partial": "Pay Marcus."} and not list(audio_dir.glob("*.webm"))
    assert live.orc.get_session(s.session_id).state == SessionState.NEEDS_CLARIFICATION


def test_the_page_keeps_the_words_in_the_box():
    page = (config.ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    typed = page.split("async function answerTyped")[1].split("\n}")[0]
    assert typed.index(CARD_TEXT) < typed.index('$("#text").value = ""')              # it returns before the box is emptied
    cancel = page.split("async function newRequest")[1].split("function foldCancelled")[0]
    assert '$("#text")' not in cancel


# ---------- not enough money ----------

BIG = "send 900 to priya from savings"
P_BIG = pay(1, BIG, "priya", "P-PRIYA", "900", src="savings", src_ref="A-SAVE")
H_BIG = heard(1, BIG, "priya", "900", src="savings")


def short(live):
    set_balance(live.orc, "A-SAVE", 10_000)
    s = live.start(BIG, [BOTH, final(P_BIG), asks(q(1, "Savings is short. How much, or from where?", ("account", "A-MULTI")))], blind(H_BIG))
    assert s.state == SessionState.NEEDS_CLARIFICATION and s.drafts == [] and s.validation is None and s.payload_canonical is None
    assert live.told == ["Payment 1: the account does not have enough money. Ask for a smaller amount or another account."]
    return s


def test_not_enough_money_is_asked_once(live):
    short(live)
    s = live.tap(1, turns=[final({**P_BIG, "source": {"said": None, "ref": "A-MULTI"}})], answers=[blind({**H_BIG, "source": {"said": None, "chosen": {"question": 1, "option": 1}, "from_payment": None}})])
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.drafts[0].source_account_id == "A-MULTI"
    assert {c.name: c.source for c in s.validation.checks}["source_proof"] == "tap"


def test_a_second_shortage_stops(live):
    short(live)
    smaller = {**P_BIG, "amount": {**P_BIG["amount"], "said": "500", "value": "500.00"}}
    s = live.type("then 500", [final(smaller)], [blind({**H_BIG, "amount": {**H_BIG["amount"], "said": "500", "value": "500.00"}})])
    assert (s.state, s.stop_reason) == (SessionState.CANCELLED, "not_enough_money") and s.payload_canonical is None
    assert s.message == "VoicePay Savings Account doesn't have enough for S$500.00 to Priya Nair. Nothing was sent."


def test_money_an_earlier_payment_moved_in_counts(live):
    set_balance(live.orc, "A-SAVE", 0)
    turns = [BOTH, final(pay(1, "move a grand to savings", "savings", "A-SAVE", "a grand", "1000.00"),
                         pay(2, "pay half of it to mum", "mum", "P-MUM", "half of it", of=1, times="1/2", src="half of it", src_ref="A-SAVE"))]
    s = live.start(GRAND, turns, blind(heard(1, "move a grand to savings", "savings", "a grand", "1000.00"),
                                       heard(2, "pay half of it to mum", "mum", "half of it", of=1, times="1/2", come=1)))
    assert s.state == SessionState.AWAITING_CONFIRMATION


# ---------- an account they do not have ----------

def test_dropped_payments_leave_after_compare_and_the_rest_goes_on(live):
    said = "3k from my wedding fund to savings, then a quarter of it to mum"
    ask = asks(q(1, "Which account should it come from?", ("account", "A-MULTI")))
    row = [heard(1, "3k from my wedding fund to savings", "savings", "3k", "3000.00", src="my wedding fund"), heard(2, "a quarter of it to mum", "mum", "a quarter of it", of=1, times="1/4", come=1)]
    live.start(said, [BOTH, ask], blind(*row))
    live.type("the big day one", [ask], [blind(*row)])
    mine = [pay(1, "3k from my wedding fund to savings", "savings", "A-SAVE", "3k", "3000.00", src="my wedding fund"),
            pay(2, "a quarter of it to mum", "mum", "P-MUM", "a quarter of it", of=1, times="1/4", src="a quarter of it", src_ref="A-SAVE")]
    s = live.type("my ring money", [final(*mine, message_="You don't have that account, so I left that out.")], [blind(*row)])
    assert [(d.payee_id, d.amount, d.source_account_id) for d in s.drafts] == [("P-MUM", 750, "A-SAVE")] and s.state == SessionState.AWAITING_CONFIRMATION
    assert s.message.endswith("You don't have that account, so I left that out.")


# ---------- a restart ----------

def again(live):
    """The app starts again on the same database, with the same fakes."""
    old = live.s.session_id
    new = Live(live.orc.db_path)
    new.s = new.orc.get_session(old)
    return new


def test_a_card_goes_on_after_a_restart_but_a_shortage_then_stops(live):
    hadi(live)
    after = again(live)
    assert after.s.state == SessionState.NEEDS_CLARIFICATION
    s = after.card(c0_number=ACCOUNT, c0_bank="Harbour Bank", c0_save="No, just this once")
    assert s.state == SessionState.AWAITING_CONFIRMATION
    hadi(live)
    after = again(live)
    set_balance(after.orc, "A-MULTI", 5_000)
    s = after.card(c0_number=ACCOUNT, c0_bank="Harbour Bank", c0_save="No, just this once")
    assert (s.state, s.stop_reason) == (SessionState.CANCELLED, "not_enough_money")


# ---------- failures ----------

def test_the_calls_of_a_crashed_run_are_not_lost(live, monkeypatch):
    def boom(*a):
        raise ZeroDivisionError("a bug")
    monkeypatch.setattr(agent_flow, "compare", boom)
    s = live.start("pay mum 50", [BOTH, MUM], blind(HMUM))
    assert s.state == SessionState.FROZEN and s.freeze_reasons == ["Internal error: ZeroDivisionError"] and s.failed_checks == ["internal_error"]
    with read_session(live.orc.db_path) as db:
        assert sorted(c.purpose for c in db.exec(select(LlmCallRow)).all()) == ["blind", "parser", "parser", "shield"]
    names = events(live)
    assert {"shield_verdict", "parser_answer", "blind_answer"} <= set(names) and names[-1] == "frozen" and AuditLog(live.orc.db_path).verify()["ok"]


def test_a_crash_in_the_parser_still_counts_the_blind_check(live):
    s = live.start("pay mum 50", [ZeroDivisionError("a bug")], blind(HMUM))
    assert s.state == SessionState.FROZEN and events(live).count("llm_call") == 2


def test_the_blind_check_failing_twice_stops(live):
    s = live.start("pay mum 50", [BOTH, MUM], {"payments": [{}]}, {"payments": [{}]})
    assert (s.state, s.stop_reason, s.view()["restore_text"]) == (SessionState.CANCELLED, "blind_failed", "pay mum 50") and s.blind is None


def test_an_unconfirmed_or_stopped_request_cannot_be_sent(live, device):
    unclear(live)
    payload = Orchestrator(db_path=live.orc.db_path, parser=RuleParser()).latest_payload()
    assert payload is None and live.s.payload_canonical is None
    s = live.orc.cancel(live.s.session_id)
    live.start("pay mum 50", [BOTH, MUM], blind(HMUM))
    good = live.s.payload_canonical
    live.s.blind = None                                         # no agreement on record: the gateway refuses
    rejects(live.orc, signed(device, live.s, payload=good), "NOT_VALIDATED")
    assert s.state == SessionState.CANCELLED
