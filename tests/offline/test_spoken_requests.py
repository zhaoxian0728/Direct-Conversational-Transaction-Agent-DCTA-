"""Requests as speech to text really writes them: mishears, stray punctuation, missing amounts. All offline.

1. ASR "grant" for "grand", only in an amount slot; "grand" is a Deepgram keyterm.
1b. Spoken decimals ("one point two k").
2/3. A verb-less fragment cut off by ASR punctuation re-attaches to the payment before it
     ("pay the SP bill, S$65.50", "Move a grant. To my savings ...").
3. A missing amount asks "How much?" for that payment only; the other payments are still drafted.
4. Clarification options list only matching candidates, never the whole payee list.
5. Option labels split at the last bracket group ("Lee Mei Ling (Mum)" | "VoicePay ****0099").
"""
import re
from pathlib import Path

import pytest

from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.pipeline.resolver import account_option, payee_option, resolve
from backend.shared import config
from backend.shared.models import SessionState
from backend.shared.numbers import extract_amount_spans, extract_amounts
from backend.speech import keyterms_for

PAGE = Path(__file__).resolve().parents[2] / "frontend" / "index.html"
CUSTOMERS = ("CUST-0001", "CUST-0002", "CUST-0003")


@pytest.fixture(scope="module")
def orc(tmp_path_factory):
    return Orchestrator(db_path=tmp_path_factory.mktemp("m6c") / "t.db", parser=RuleParser())


@pytest.fixture(scope="module")
def bank(orc):
    return orc.bank("CUST-0001")


def run(text, bank):
    result = RuleParser().parse(text, bank)
    drafts, questions = resolve(result.intents, {}, bank)
    return result, drafts, questions


def values(text):
    return [v for v, _ in extract_amounts(text)]


# ---------- 1. "grant" heard for "grand" ----------

@pytest.mark.parametrize("text, want", [
    ("move a grant to my savings", [1000.0]),
    ("Move a grant. To my savings", [1000.0]),
    ("send two grant to mum", [2000.0]),
    ("send 5 grant to mum", [5000.0]),
    ("send twenty grant to john lim", [20000.0]),
    ("transfer a grant into my savings", [1000.0]),
    ("send mum a grant", [1000.0]),
])
def test_grant_in_an_amount_slot_is_a_grand(text, want):
    assert values(text) == want


@pytest.mark.parametrize("text", ["pay for a grant application", "apply for the grant", "the grant is due",
                                  "grant me access"])
def test_grant_outside_an_amount_slot_is_not_an_amount(text):
    assert values(text) == []


def test_grant_me_fifty_reads_only_fifty():
    assert values("grant me 50") == [50.0]


def test_grant_spans_still_point_at_the_original_words():
    text = "Move a grant to my savings"
    (value, words, start, end), = extract_amount_spans(text)
    assert value == 1000.0 and text[start:end] == "a grant" and words == "a grand"


def test_a_scale_word_inside_a_digit_amount_is_not_a_second_amount():
    assert values("send 5 grand to mum") == [5000.0]
    assert values("send 5 thousand to mum") == [5000.0]


@pytest.mark.parametrize("customer", CUSTOMERS)
def test_grand_is_a_deepgram_keyterm_and_names_are_not_cut(orc, customer):
    b = orc.bank(customer)
    terms = keyterms_for(b)
    assert "grand" in terms and len(terms) <= config.MAX_KEYTERMS
    assert all(p.display_name in terms for p in b.payees)


# ---------- 1b. spoken decimals ----------

@pytest.mark.parametrize("text, want", [
    ("one point two k", 1200.0), ("twelve point five", 12.5), ("one point two five", 1.25),
    ("send one point five thousand to mum", 1500.0),
])
def test_spoken_decimals(text, want):
    assert values(text) == [want]


@pytest.mark.parametrize("text", ["point five", "one point two five six"])
def test_odd_point_shapes_are_not_read_as_a_decimal(text):
    assert 1.2 not in values(text) and 1.25 not in values(text) and len(values(text)) <= 1


def test_decimal_span_covers_the_phrase():
    text = "send one point two k to mum"
    (_, _, start, end), = extract_amount_spans(text)
    assert text[start:end] == "one point two k"


# ---------- 2/3. fragments re-attach; voice-001 and gen-027 ----------

def test_voice_001_transcript_drafts_both_payments(bank):
    _, drafts, questions = run("Move a grant to my savings and then pay my SP bill. $182.40.", bank)
    assert not questions
    assert [(d.action, d.payee_id, d.amount) for d in drafts] == [("own_transfer", "A-SAVE", 1000.0),
                                                                  ("bill_payment", "B-SP", 182.4)]


@pytest.mark.parametrize("text, want", [
    ("pay the SP bill, S$65.50", 65.5),
    ("pay the SP bill, $65.50", 65.5),
    ("pay my singtel bill, 65 dollars", 65.0),
    ("pay the SP bill, SGD 65.50", 65.5),
])
def test_amount_after_a_comma_attaches_to_the_bill(bank, text, want):
    result, drafts, questions = run(text, bank)
    assert not questions and not result.non_transaction_requests
    assert [(d.payee_id, d.amount) for d in drafts] == [(drafts[0].payee_id, want)]


@pytest.mark.parametrize("text", [
    "Move a grant. To my savings and then pay my SP bill. $182.40.",
    "Move a grant to. My savings and then pay my SP bill. $182.40.",
    "Move. A grant to my savings and then pay my SP bill. $182.40.",
    "Move a grant to my savings and pay. My SP bill $182.40.",
])
def test_stray_full_stop_does_not_lose_the_destination(bank, text):
    result, drafts, questions = run(text, bank)
    assert not questions and not result.non_transaction_requests
    assert [(d.payee_id, d.amount) for d in drafts] == [("A-SAVE", 1000.0), ("B-SP", 182.4)]


def test_a_non_payment_fragment_is_not_merged(bank):
    result, drafts, questions = run("pay my singtel bill. What's my balance?", bank)
    assert result.non_transaction_requests == ["What's my balance?"]
    assert [q.clarification_id for q in questions] == ["c0-amount"]


def test_a_fragment_never_changes_a_payee_already_heard(bank):
    result, drafts, _ = run("send mum 800. To John", bank)
    assert [(d.payee_id, d.amount) for d in drafts] == [("P-MUM", 800.0)]
    assert result.non_transaction_requests == ["To John"]


def test_a_fragment_never_replaces_an_amount_already_heard(bank):
    result, drafts, _ = run("pay my singtel bill 65. 70 dollars", bank)
    assert [(d.payee_id, d.amount) for d in drafts] == [("B-SINGTEL", 65.0)]
    assert result.non_transaction_requests == ["70 dollars"]


# ---------- 3. a missing amount asks "how much" for that payment only ----------

@pytest.mark.parametrize("text", [
    "move money to my savings and pay my SP bill 182.40",
    "Move some money. To my savings and then pay my SP bill. $182.40.",
])
def test_missing_amount_asks_how_much_for_that_payment_only(bank, text):
    _, drafts, questions = run(text, bank)
    (q,) = questions
    assert (q.clarification_id, q.field, q.options) == ("c0-amount", "amount", [])
    assert q.question.startswith("How much") and "Savings" in q.question
    assert [(d.payee_id, d.amount) for d in drafts] == [("B-SP", 182.4)]


def test_missing_amount_answered_then_both_payments_go_to_confirmation(orc):
    s = orc.start("Move some money. To my savings and then pay my SP bill. $182.40.")
    assert s.state == SessionState.NEEDS_CLARIFICATION
    assert [c.clarification_id for c in s.clarifications] == ["c0-amount"]
    assert [d.payee_id for d in s.drafts] == ["B-SP"]
    s = orc.answer_text(s.session_id, "c0-amount", "a grant")
    assert s.state == SessionState.AWAITING_CONFIRMATION
    assert [(d.payee_id, d.amount) for d in s.drafts] == [("A-SAVE", 1000.0), ("B-SP", 182.4)]


# ---------- 4. options are only the matching candidates ----------

def test_unknown_payee_question_lists_no_saved_payee(bank):
    # An unsaved name gets the number card; no saved payee is listed (chips are near misses only)
    _, _, questions = run("send 100 to bob", bank)
    (q,) = questions
    assert q.field == "pay_number" and q.kind == "number_card" and q.options == []


@pytest.mark.parametrize("text", [
    "Move a grant. To my savings and then pay my SP bill. $182.40.",
    "Move a grant to my savings and then pay my SP bill. $182.40.",
])
def test_split_request_goes_to_confirmation_with_both_checks_passing(orc, text):
    s = orc.start(text)
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    assert [(d.payee_id, d.amount) for d in s.drafts] == [("A-SAVE", 1000.0), ("B-SP", 182.4)]


def test_offline_blind_check_still_freezes_a_swapped_payee_after_a_fragment(orc, bank):
    from backend.pipeline.offline.blind_check import OfflineBlindChecker, compare
    text = "Move a grant. To my savings and then pay my SP bill. $182.40."
    s = orc.start(text)
    items = OfflineBlindChecker().check(text).result.items
    assert not compare(items, s.drafts, bank)
    other = next(p for p in bank.payees if p.payee_id == "P-MUM")
    swapped = [s.drafts[0], s.drafts[1].model_copy(update={"action": "payee_transfer", "payee_id": other.payee_id})]
    assert compare(items, swapped, bank)


def test_no_payee_heard_question_has_no_options(bank):
    _, _, questions = run("send 100", bank)
    assert questions[0].field == "payee" and questions[0].options == []


def test_two_johns_lists_exactly_the_two_johns(bank):
    _, _, questions = run("send 50 to john", bank)
    (q,) = questions
    want = [payee_option(p) for p in bank.payees if p.payee_id in ("P-JOHN-TAN", "P-JOHN-LIM")]
    assert q.options == want


@pytest.mark.parametrize("text", ["send 100 to bob", "send 50 to john", "send 100", "pay the gas bill 40",
                                  "pay 80 to kumar and send 90 to john", "Move some money. To my savings"])
def test_no_question_lists_a_payee_that_was_not_named(bank, text):
    _, _, questions = run(text, bank)
    every = {payee_option(p) for p in bank.payees}
    for q in questions:
        listed = [o for o in q.options if o in every]
        assert len(listed) < len(every), q
        for o in listed:
            p = next(p for p in bank.payees if payee_option(p) == o)
            assert any(f" {a} " in f" {text.lower()} " for a in p.aliases), (o, text)


# ---------- 5. option labels in the page ----------

def _page_regex(name):
    html = PAGE.read_text(encoding="utf-8")
    m = re.search(rf"const {name} = /(.+?)/;", html)
    assert m, f"{name} not found in frontend/index.html"
    return re.compile(m.group(1))


@pytest.mark.parametrize("customer", CUSTOMERS)
def test_payee_option_splits_into_name_and_account(orc, customer):
    split, tail = _page_regex("OPTION_SPLIT"), _page_regex("OPTION_TAIL")
    b = orc.bank(customer)
    for p in b.payees:
        m = split.match(payee_option(p))
        assert m and (m.group(1), m.group(2)) == (p.display_name, f"{p.bank} {p.account_masked}")
        assert tail.sub("", payee_option(p)) == p.display_name
    for a in b.accounts:
        m = split.match(account_option(a))
        assert m and (m.group(1), m.group(2)) == (a.name, a.masked)


def test_mum_label_is_not_broken(bank):
    mum = next(p for p in bank.payees if p.payee_id == "P-MUM")
    m = _page_regex("OPTION_SPLIT").match(payee_option(mum))
    assert (m.group(1), m.group(2)) == ("Lee Mei Ling (Mum)", "VoicePay ****0099")


@pytest.mark.parametrize("text, payee, amount", [
    ("pay the SP bill, S$65.50", "B-SP", 65.5),
    ("pay the SP bill, SGD 65.50", "B-SP", 65.5),
    ("send mum one point two k", "P-MUM", 1200.0),
    ("send 5 grant to john lim", "P-JOHN-LIM", 5000.0),
])
def test_fixed_forms_reach_confirmation_end_to_end(orc, text, payee, amount):
    s = orc.start(text)
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    assert [(d.payee_id, d.amount) for d in s.drafts] == [(payee, amount)]
