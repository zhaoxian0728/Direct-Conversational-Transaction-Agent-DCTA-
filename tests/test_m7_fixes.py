"""M7 parser gap: a second payment joined by "and" with no verb (voice-002). All offline.

"Move a grant to my savings and SP bill $182.40" used to stay one clause: Savings got one of the two amounts and the
SP bill was lost. The RuleParser now splits at "and" when both sides name a different destination and each has an amount.
"""
import pytest

from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.pipeline.resolver import resolve
from backend.shared.models import SessionState
from evals.cases import voice_cases

VOICE_002 = "Move a grant to my savings and SP bill $182.40"


@pytest.fixture(scope="module")
def orc(tmp_path_factory):
    return Orchestrator(db_path=tmp_path_factory.mktemp("m7") / "t.db", parser=RuleParser())


@pytest.fixture(scope="module")
def bank(orc):
    return orc.bank("CUST-0001")


def run(text, bank):
    result = RuleParser().parse(text, bank)
    drafts, questions = resolve(result.intents, {}, bank)
    return result, drafts, questions


def test_voice_002_drafts_savings_and_sp_bill(bank):
    result, drafts, questions = run(VOICE_002, bank)
    assert not questions and not result.non_transaction_requests
    assert [(d.action, d.payee_id, d.amount) for d in drafts] == [("own_transfer", "A-SAVE", 1000.0),
                                                                  ("bill_payment", "B-SP", 182.4)]


def test_voice_002_reaches_confirmation_with_every_check_passing(orc):
    s = orc.start(VOICE_002)
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    assert [(d.payee_id, d.amount) for d in s.drafts] == [("A-SAVE", 1000.0), ("B-SP", 182.4)]


def test_voice_002_is_in_the_voice_suite():
    case = next(c for c in voice_cases() if c.id == "voice-002")
    assert case.say == VOICE_002


@pytest.mark.parametrize("text, want", [
    ("Move a grand to my savings and SP bill $182.40.", [("A-SAVE", 1000.0), ("B-SP", 182.4)]),
    ("send mum 800 and john lim 300", [("P-MUM", 800.0), ("P-JOHN-LIM", 300.0)]),
    ("pay my SP bill 182.40 and my singtel bill 65", [("B-SP", 182.4), ("B-SINGTEL", 65.0)]),
])
def test_verbless_second_payment_is_split(bank, text, want):
    result, drafts, questions = run(text, bank)
    assert not questions and not result.non_transaction_requests
    assert [(d.payee_id, d.amount) for d in drafts] == want


def test_and_inside_a_spoken_number_is_not_a_split(bank):
    _, drafts, questions = run("send one hundred and fifty to mum", bank)
    assert not questions and [(d.payee_id, d.amount) for d in drafts] == [("P-MUM", 150.0)]


@pytest.mark.parametrize("text", ["pay John Tan and John Lim 50", "send 50 to mum and dad 20"])
def test_no_split_without_a_destination_and_amount_on_both_sides(bank, text):
    result = RuleParser().parse(text, bank)
    assert len(result.intents) == 1


def test_one_amount_for_two_payees_never_reaches_confirmation(orc):
    s = orc.start("pay John Tan and John Lim 50")
    assert s.state != SessionState.AWAITING_CONFIRMATION
