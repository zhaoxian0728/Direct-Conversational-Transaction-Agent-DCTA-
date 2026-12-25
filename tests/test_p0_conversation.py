"""UI proposal P0: no repeated questions, a useful round-cap message, the "Payment in progress" rows,
and the assistant header (one Cancel, no repeated hint line). Offline: RuleParser, temp database."""
from pathlib import Path

import pytest

from backend.pipeline.clarify import ONE_MORE_TRY, avoid_repeat, missing_summary, progress_rows, rephrase
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator, Session
from backend.pipeline.resolver import ADD_PAYEE_OPTION, PAYNOW_OPTION
from backend.shared import config
from backend.shared.models import Clarification, ParsedIntent, SessionState

PAGE = Path(__file__).resolve().parents[1] / "frontend" / "index.html"


@pytest.fixture
def orc(tmp_path):
    return Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser())


def intent(**kw) -> ParsedIntent:
    base = dict(action="payee_transfer", payee_name="", payee_ref=None, amount=50.0, amount_text="50", currency="SGD")
    return ParsedIntent(**{**base, **kw})


def q(field="payee", text="Who should receive this payment?", options=(), cid=None, idx=0) -> Clarification:
    return Clarification(clarification_id=cid or f"c{idx}-{field}", intent_index=idx, field=field, question=text,
                         options=list(options))


def answer_until_done(orc, s, text, rounds):
    questions = [s.clarifications[0].question]
    for _ in range(rounds):
        if not s.clarifications:
            break
        s = orc.answer_text(s.session_id, s.clarifications[0].clarification_id, text)
        if s.clarifications:
            questions.append(s.clarifications[0].question)
    return s, questions


# ---------- the loop from the proposal ----------

@pytest.mark.parametrize("first", ["send 50", "pay 50"])
def test_typed_unknown_name_reaches_the_unknown_payee_options(orc, first):
    s = orc.start(first)
    assert s.clarifications[0].question == "Who should receive this payment?" and not s.clarifications[0].options
    s = orc.answer_text(s.session_id, "c0-payee", "jayden")
    c = s.clarifications[0]
    assert "jayden" in c.question.lower() and c.question != "Who should receive this payment?"
    assert c.kind == "number_card" and c.alert == "Jayden isn't one of your saved payees."


@pytest.mark.parametrize("first", ["send jayden 50", "send 50"])
def test_no_question_is_asked_twice_in_a_row(orc, first):
    # F3: the number card steps have their own round cap (MAX_CARD_ROUNDS)
    s, questions = answer_until_done(orc, orc.start(first), "jayden", config.MAX_CARD_ROUNDS - 1)
    assert len(questions) == config.MAX_CARD_ROUNDS
    assert all(a != b for a, b in zip(questions, questions[1:])), questions
    assert s.clarifications[0].options == [] and s.clarifications[0].kind == "number_card"     # options never change


def test_third_identical_answer_gets_one_more_try(orc):
    s, questions = answer_until_done(orc, orc.start("send jayden 50"), "jayden", 2)
    assert questions[1].startswith("Choose the type, then type or paste Jayden's number")
    assert questions[2] == ONE_MORE_TRY + questions[1]


def test_rephrased_question_is_what_the_parser_sees_next(orc):
    s, questions = answer_until_done(orc, orc.start("send jayden 50"), "jayden", 2)
    assert [t.question for t in s.turns] == questions[:2]
    assert s.asked["c0-payee"] == questions


def test_clicking_still_resolves_after_a_reworded_question(orc):
    s, _ = answer_until_done(orc, orc.start("send jayden 50"), "jayden", 1)
    s = orc.answer(s.session_id, {"c0-payee": PAYNOW_OPTION})
    assert s.state == SessionState.NEEDS_CLARIFICATION and s.clarifications[0].clarification_id == "c0-proxy"


# ---------- rephrase / avoid_repeat (unit) ----------

def test_avoid_repeat_leaves_new_questions_alone():
    c = q()
    assert avoid_repeat([c], {}, {}, [intent()])[0].question == c.question
    assert avoid_repeat([c], {"c0-payee": ["Something else?"]}, {}, [intent()])[0].question == c.question


def test_rephrase_payee_with_name_and_options():
    c = q(text="I couldn't find 'jayden'...", options=[ADD_PAYEE_OPTION, PAYNOW_OPTION])
    text = rephrase(c, "jayden", intent(payee_name="jayden"))
    assert text.startswith("'Jayden' still doesn't match a saved payee") and PAYNOW_OPTION in text


def test_rephrase_payee_without_name_quotes_what_was_heard():
    text = rephrase(q(), "the guy from work", intent())
    assert "'the guy from work'" in text and "PayNow" in text


def test_rephrase_payee_choice_between_saved_payees():
    c = q(text="You have 2 saved payees called 'John'. Which one?", options=["John Tan (x)", "John Lim (y)"])
    assert "pick one below" in rephrase(c, "Smith", intent(payee_name="John"))


def test_rephrase_amount():
    text = rephrase(q("amount", "How much should I send to Mum?"), "lots", intent(payee_name="mum", amount=None))
    assert "'lots'" in text and "to Mum" in text and text != "How much should I send to Mum?"


def test_rephrase_other_field_keeps_the_question():
    c = q("source", "Which account should I pay from?")
    assert rephrase(c, "the blue one", intent()) == "Sorry, I didn't get that from 'the blue one'. Which account should I pay from?"


def test_rephrase_quotes_are_shortened():
    assert "…" in rephrase(q(), "x" * 200, intent())


def test_avoid_repeat_never_matches_the_previous_text():
    c, i = q(), [intent()]
    asked: dict[str, list[str]] = {}
    for _ in range(5):
        shown = avoid_repeat([c], asked, {"c0-payee": "zzz"}, i)[0].question
        assert not asked.get("c0-payee") or asked["c0-payee"][-1] != shown
        asked.setdefault("c0-payee", []).append(shown)


def test_avoid_repeat_keeps_ids_and_options():
    c = q(options=[ADD_PAYEE_OPTION, PAYNOW_OPTION])
    out = avoid_repeat([c], {"c0-payee": [c.question]}, {}, [intent(payee_name="jayden")])[0]
    assert (out.clarification_id, out.options, out.field, out.intent_index) == (c.clarification_id, c.options, "payee", 0)


# ---------- the round-cap message ----------

def test_cap_message_names_the_missing_payee(orc):
    s, _ = answer_until_done(orc, orc.start("send jayden 50"), "jayden", config.MAX_CARD_ROUNDS)
    assert s.state == SessionState.CANCELLED
    assert s.message == "Let's start again. I still don't know who 'Jayden' is for the S$50.00 payment. Nothing was sent."
    ev = [e for e in orc.audit.entries(s.session_id) if e["event"] == "clarification_limit"]
    assert ev and ev[-1]["data"]["missing"] == ["pay_number"]


def test_cap_message_names_the_missing_amount(orc):
    s, _ = answer_until_done(orc, orc.start("send mum some money"), "lots", config.MAX_CLARIFY_ROUNDS)
    assert s.state == SessionState.CANCELLED and "how much to send to Mum" in s.message
    assert s.message.startswith("Let's start again.") and s.message.endswith("Nothing was sent.")


def test_missing_summary_unit():
    qs = [q(), q("amount", "How much?", idx=1), q("source", "Which?", idx=1)]
    text = missing_summary(qs, [intent(), intent(payee_name="priya", amount=None)])
    assert text == ("I still don't know who should receive the S$50.00 payment; how much to send to Priya; "
                    "which account to pay this payment from.")
    assert missing_summary([], []) == ""


# ---------- "Payment in progress" rows ----------

def test_progress_missing_payee(orc):
    s = orc.start("send jayden 50")
    row, = s.view()["progress"]
    assert row["amount"] == "S$50.00" and row["to"] == "Jayden" and row["missing"] == ["to"] and row["from"]


def test_progress_missing_amount(orc):
    s = orc.start("send mum some money")
    row, = s.view()["progress"]
    assert row["amount"] is None and row["missing"] == ["amount"] and row["to"] == "Mum"


def test_progress_no_payee_heard(orc):
    row, = orc.start("send 50").view()["progress"]
    assert row["to"] is None and row["missing"] == ["to"]


def test_progress_empty_once_drafts_are_ready_or_cancelled(orc):
    assert orc.start("send mum 800").view()["progress"] == []
    s = orc.start("send jayden 50")
    assert orc.cancel(s.session_id).view()["progress"] == []


def test_progress_rows_one_per_payment(orc):
    b = orc.bank()
    rows = progress_rows([intent(payee_name="mum"), intent(payee_name="jayden", amount=None)],
                         [q("amount", "How much?", idx=1)], b)
    assert [r["missing"] for r in rows] == [[], ["amount"]]


def test_old_snapshot_without_new_fields_still_loads():
    s = Session.model_validate({"session_id": "S-old", "customer_id": "CUST-0001"})
    assert s.asked == {} and s.progress == []


# ---------- page ----------

def test_page_has_one_header_cancel_and_the_strip():
    html = PAGE.read_text(encoding="utf-8")
    assert html.count('id="headCancel"') == 1 and 'id="progressStrip"' in html
    assert "Answer by clicking" not in html and "Cancel request" not in html
