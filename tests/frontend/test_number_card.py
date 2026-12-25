"""The number card, both modes: an account number may be typed with dashes and spaces, and only the last number counts."""
import json
import re

import pytest

from backend.bank.new_payee import plain_account
from backend.shared.models import SessionState
from tests.bank.test_unsaved_payee import NO, device, orc, sign  # noqa: F401 - fixtures
from tests.pipeline.test_live_requests import hadi, live  # noqa: F401 - live is a fixture

ACCOUNT = {"bank": "Harbour Bank", "account": "1234567890"}
MOBILE = {"proxy": "91234567"}
FORMS = ["1234567890", "123-456-7890", "123 456 7890", "123 - 456 - 7890", " 123-456 7890 "]
WRONG = ["12", "500", "9123 456", "1-2", "123-45", "8000 0000"]          # the last one is well formed but not registered with PayNow
BOTH_WAYS = pytest.mark.parametrize("way", ["card", "message"])


@pytest.fixture(autouse=True)
def fake_calls_allowed(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the clients are fakes: nothing leaves this computer


def give(orc, s, number, way, i=0):  # noqa: F811
    """On the card itself, or typed (or spoken) as a message while the card is open."""
    return orc.answer(s.session_id, {f"c{i}-number": number}) if way == "card" else orc.answer_text(s.session_id, f"c{i}-payee", number)


def finish(orc, s):  # noqa: F811
    """The bank and "just this once", for every payment that asks."""
    for _ in range(4):
        answers = {c.clarification_id: "Harbour Bank" if c.clarification_id.endswith("-bank") else NO for c in s.clarifications if c.kind != "number_card"}
        if s.state != SessionState.NEEDS_CLARIFICATION or not answers:
            break
        s = orc.answer(s.session_id, answers)
    return s


def ready(s, *recipients, amounts=(50,)):
    assert (s.state, s.freeze_reasons) == (SessionState.AWAITING_CONFIRMATION, [])
    assert [d.recipient for d in s.drafts] == list(recipients) and [d.amount for d in s.drafts] == list(amounts)
    assert s.payload_canonical


# ---------- offline ----------

@BOTH_WAYS
@pytest.mark.parametrize("number", FORMS)
def test_dashes_and_spaces_are_accepted(orc, device, number, way):  # noqa: F811
    s = finish(orc, give(orc, orc.start("send jayden 50"), number, way))
    ready(s, ACCOUNT)
    assert sign(orc, device, s)["accepted"]


@BOTH_WAYS
@pytest.mark.parametrize("wrong", WRONG)
@pytest.mark.parametrize("right,recipient", [("1234567890", ACCOUNT), ("123-456-7890", ACCOUNT), ("9123 4567", MOBILE)])
def test_a_wrong_number_and_then_the_right_one(orc, wrong, right, recipient, way):  # noqa: F811
    s = give(orc, orc.start("send jayden 50"), wrong, way)
    assert s.state == SessionState.NEEDS_CLARIFICATION and s.clarifications[0].kind == "number_card"
    assert way == "message" or s.clarifications[0].problem
    s = finish(orc, give(orc, s, right, way))
    ready(s, recipient)
    assert wrong not in s.user_words and len(s.user_words) <= 4                      # request, number, bank, "just this once"


@pytest.mark.parametrize("ways", [("card", "message"), ("message", "card")])
def test_the_last_number_counts_whichever_way_it_was_given(orc, ways):  # noqa: F811
    s = give(orc, orc.start("send jayden 50"), "12", ways[0])
    ready(finish(orc, give(orc, s, "123-456-7890", ways[1])), ACCOUNT)


@BOTH_WAYS
def test_several_wrong_numbers(orc, way):  # noqa: F811
    s = orc.start("send jayden 50")
    for wrong in ("12", "12", "34"):
        s = give(orc, s, wrong, way)
    ready(finish(orc, give(orc, s, "1234567890", way)), ACCOUNT)


def test_a_sentence_with_the_right_number(orc):  # noqa: F811
    s = give(orc, orc.start("send jayden 50"), "12", "message")
    ready(finish(orc, give(orc, s, "sorry, it's 123-456-7890", "message")), ACCOUNT)


def test_only_that_payments_number_is_replaced(orc):  # noqa: F811
    s = orc.start("send jayden 50 and send siew 60")
    assert [c.kind for c in s.clarifications] == ["number_card"] * 2
    s = orc.answer(s.session_id, {"c0-number": "12", "c1-number": "9876 5432"})
    s = orc.answer(s.session_id, {"c0-number": "123-456-7890"})
    assert "9876 5432" in s.user_words and "12" not in s.user_words
    ready(finish(orc, s), ACCOUNT, {"proxy": "98765432"}, amounts=(50, 60))


def test_the_audit_log_still_has_every_answer(orc):  # noqa: F811
    s = give(orc, give(orc, orc.start("send jayden 50"), "12", "card"), "123-456-7890", "card")
    given = [e["data"]["answers"] for e in orc.audit.entries(s.session_id) if e["event"] == "clarification_answered"]
    assert given == [{"c0-number": "12"}, {"c0-number": "****7890"}]


def test_words_that_are_more_than_a_number_are_not_forgotten(orc):  # noqa: F811
    """The amount said at the card still counts for the blind check, so a draft that ignores it is frozen, as before."""
    s = give(orc, orc.start("send jayden 50"), "make it 60", "message")
    s = finish(orc, give(orc, s, "1234567890", "card"))
    assert s.state == SessionState.FROZEN and "make it 60" in s.user_words


@pytest.mark.parametrize("text,out", [
    *[(f, "1234567890") for f in FORMS], ("it's 123-456-7890, thanks", "it's 1234567890, thanks"),
    ("9123-4567", None), ("+65 9123 4567", None), ("S1234567D", None), ("202233871M", None), ("12", None), ("123-45", None), ("alice.wong@vpay", None), ("make it 60", None), ("", None)])
def test_only_a_bank_account_number_is_rewritten(text, out):
    assert plain_account(text) == (text if out is None else out)


# ---------- live ----------

@pytest.mark.parametrize("number", FORMS)
def test_live_dashes_and_spaces_are_accepted(live, number):  # noqa: F811
    s = finish(live.orc, give(live.orc, hadi(live), number, "card"))
    ready(s, ACCOUNT, amounts=(80,))
    assert all(c.passed for c in s.validation.checks)


@pytest.mark.parametrize("wrong", WRONG)
@pytest.mark.parametrize("right,recipient", [("123-456-7890", ACCOUNT), ("8666 7777", {"proxy": "86667777"})])
def test_live_a_wrong_number_and_then_the_right_one(live, wrong, right, recipient):  # noqa: F811
    s = give(live.orc, hadi(live), wrong, "card")
    assert s.state == SessionState.NEEDS_CLARIFICATION and s.clarifications[0].problem
    ready(finish(live.orc, give(live.orc, s, right, "card")), recipient, amounts=(80,))


# ---------- the save-payee card ----------

@pytest.mark.parametrize("mode", ["offline", "live"])
def test_the_save_payee_card_takes_both_too(orc, live, mode):  # noqa: F811
    o = orc if mode == "offline" else live.orc
    s = o.start("send 80 to hadi") if mode == "offline" else hadi(live)
    s = o.answer(s.session_id, {"c0-number": "8666 7777"})
    s = o.answer(s.session_id, {"c0-save": next(x for x in s.clarifications[0].options if re.match("Yes", x))})
    for account in ("12", "123-456-7890"):
        s = o.answer(s.session_id, {"c0-savecard": json.dumps({"name": "Hadi", "method": "bank", "bank": "Harbour Bank", "account": account})})
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.drafts[0].new_payee["account"] == "1234567890"
