"""The number reader reads a whole amount or none (docs/10, 2026-12-24). Found with "send ashleigh 5.30dollars": it read 5, so the
customer was asked if they meant S$5.30 or S$530.00. All offline; the agents are fakes."""
import pytest

from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.shared.models import SessionState
from backend.shared.numbers import extract_amounts
from tests.v3_live_helpers import BOTH, Live, blind, heard
from tests.v3_parser_helpers import asks, final, pay, q

SAID = "send ashleigh 5.30dollars"


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the clients are fakes: nothing leaves this computer
    return Live(tmp_path / "l.db")


@pytest.fixture
def offline(tmp_path):
    return Orchestrator(db_path=tmp_path / "o.db", parser=RuleParser())


# ---------- the reader ----------

@pytest.mark.parametrize("text,amounts", [
    ("5.30", [5.3]), ("530", [530]), ("1,200.50", [1200.5]), ("S$5.30", [5.3]),
    # a unit joined to the number
    ("5.30dollars", [5.3]), ("5.30sgd", [5.3]), ("5.30bucks", [5.3]), ("1,200.50sgd", [1200.5]), ("530dollars", [530]),
    # cents
    ("30 cents", [0.3]), ("30cents", [0.3]), ("150 cents", [1.5]), ("thirty cents", [0.3]), ("twenty-five cents", [0.25]),
    # dollars and cents are one amount
    ("5 dollars 30 cents", [5.3]), ("5 dollars and 30 cents", [5.3]), ("5dollars 30cents", [5.3]),
    ("five dollars thirty cents", [5.3]), ("five dollars and thirty cents", [5.3]),
    # punctuation after the amount
    ("send ashleigh 5.30.", [5.3]), ("5.30, thanks", [5.3]),
    # still two amounts
    ("5.30 to mum, 30 to john", [5.3, 30]), ("5, 30", [5, 30]), ("five dollars to mum and thirty cents to john", [5, 0.3]),
    ("five dollars, thirty cents", [5, 0.3]),
    # as before
    ("2k", [2000]), ("1.2k", [1200]), ("5 thousand", [5000]), ("five thirty", [35]), ("two fifty", [52]), ("5 dollars 30", [5.3]),
])
def test_whole_amounts(text, amounts):
    assert [v for v, _ in extract_amounts(text)] == pytest.approx(amounts)


@pytest.mark.parametrize("text", ["5.305", "5,30", "12,34,567", "5.30x", "5.30 cents", "5 hundred", "5.305 thousand", "5 thousand cents",
                                  "five thirty cents", "one point five cents"])
def test_never_part_of_a_number(text):
    assert extract_amounts(text) == []


# ---------- live mode, with fake agents ----------

def test_a_joined_unit_is_not_asked_about(live):
    s = live.start(SAID, [BOTH, final(pay(1, SAID, "ashleigh", None, "5.30dollars", "5.30"))], blind(heard(1, SAID, "ashleigh", "5.30dollars", "5.30")))
    assert s.flow.conversation.questions == [] and [c.kind for c in s.clarifications] == ["number_card"]      # Ashleigh is not saved
    s = live.card(c0_number="123-456-7890", c0_bank="Harbour Bank", c0_save="No, just this once")
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.validation.passed
    assert [d.amount for d in s.drafts] == [5.3] and '"5.30"' in s.payload_canonical


def test_a_real_disagreement_still_asks(live):
    s = live.start(SAID, [BOTH, final(pay(1, SAID, "ashleigh", None, "5.30dollars", "5.30")),
                          asks(q(1, "Which amount did you mean?", ("amount", "5.30"), ("amount", "530.00")))],
                   blind(heard(1, SAID, "ashleigh", "5.30dollars", "530.00")))
    assert s.state == SessionState.NEEDS_CLARIFICATION and s.drafts == []
    assert live.told == ["Payment 1: the amount can be read as 5.30 or 530.00. Ask the customer which, offering both."]
    assert [o["text"] for o in s.view()["questions"][0]["options"]] == ["S$5.30", "S$530.00"]


# ---------- offline ----------

def test_offline_the_unsaved_payee_gets_the_whole_amount(offline):
    s = offline.start(SAID)
    assert [c.kind for c in s.clarifications] == ["number_card"] and s.parse.intents[0].payee_name == "ashleigh"
    s = offline.answer(s.session_id, {"c0-number": "123-456-7890", "c0-bank": "Harbour Bank", "c0-save": "No, just this once"})
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.validation.passed and [d.amount for d in s.drafts] == [5.3]


@pytest.mark.parametrize("words,amount", [
    ("5.30dollars", 5.3), ("30 cents", 0.3), ("30cents", 0.3), ("thirty cents", 0.3), ("5 dollars 30 cents", 5.3),
    ("five dollars thirty cents", 5.3), ("five dollars and thirty cents", 5.3), ("5.30.", 5.3), ("5.30, thanks", 5.3),
])
def test_offline_drafts_the_whole_amount(offline, words, amount):
    s = offline.start(f"send mum {words}")
    assert s.state == SessionState.AWAITING_CONFIRMATION and [d.amount for d in s.drafts] == [amount], (s.state, s.message)


def test_offline_asks_when_it_cannot_read_the_whole_amount(offline):
    s = offline.start("send mum 5.305")
    assert s.state == SessionState.NEEDS_CLARIFICATION and s.drafts == [] and [c.field for c in s.clarifications] == ["amount"]


def test_offline_two_payments_stay_two(offline):
    s = offline.start("send 5.30 to mum and 30 to john tan")
    assert [d.amount for d in s.drafts] == [5.3, 30]
