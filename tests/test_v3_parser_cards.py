"""Phase P: the checked answer in resolve(): drafts without questions, and the live number and save-payee cards."""
import json

import pytest

from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.pipeline.resolver import SAVE_NO, SKIP_OPTION, resolve, save_yes
from backend.shared.models import CheckedIntent, ParsedIntent, ParseResult
from tests.v3_parser_helpers import ACCOUNTS, PAYEES, Talk, asks, final, intents, pay, q, tools

BOTH = tools(PAYEES, ACCOUNTS)
NUM, SPOKEN = "9123 4567", "nine one two three four five six seven"


@pytest.fixture(autouse=True)
def fake_calls_allowed(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the client is a fake: nothing leaves this computer


@pytest.fixture(scope="module")
def orc(tmp_path_factory):
    return Orchestrator(db_path=tmp_path_factory.mktemp("k") / "k.db", parser=RuleParser())


@pytest.fixture(scope="module")
def view(orc):
    return orc.bank("CUST-0001")


def handed(view, text, *payments):
    t = Talk(text, view, BOTH, final(*payments))
    assert t.result is None, t.result
    return intents(t)


def one(view, text, said, amount="50", **kw):
    return handed(view, text, pay(1, text, said, kw.pop("ref", None), amount, **kw))


def card(its, answers, view, i=0):
    drafts, questions = resolve(its, answers, view)
    return next(c for c in questions if c.intent_index == i)


# ---------- drafts ----------

def test_a_checked_payment_becomes_a_draft_without_a_question(view):
    text = "pay john 5k from savings, ref rent"
    t = Talk(text, view, BOTH, asks(q(1, "Which John?", ("payee", "P-JOHN-TAN"), ("payee", "P-JOHN-LIM"))))
    t.reply(1, turns=[final(pay(1, text, "john", "P-JOHN-TAN", "5k", "5000.00", src="savings", src_ref="A-SAVE", reference="rent"))])
    (d,), questions = resolve(intents(t), {}, view)
    assert not questions and (d.payee_id, d.amount, d.source_account_id, d.reference, d.heard_payee, d.heard_amount, d.rail) == (
        "P-JOHN-TAN", 5000, "A-SAVE", "rent", "john", "5k", "Internal")


def test_own_accounts_bills_and_cards(view):
    for text, said, ref, action in (("50 to savings", "savings", "A-SAVE", "own_transfer"), ("50 to my current account", "my current account", "A-MULTI", "own_transfer"),
                                    ("sp bill 50", "sp bill", "B-SP", "bill_payment"), ("my card 50", "my card", "C-VP-VISA", "card_payment")):
        (d,), questions = resolve(one(view, text, said, ref=ref, kind="card" if ref[0] == "C" else None), {}, view)
        assert not questions and (d.action, d.payee_id) == (action, ref) and d.source_account_id != d.payee_id


def test_a_checked_intent_skips_the_questions_the_parser_has_settled(view):
    its = [CheckedIntent(n=1, action="payee_transfer", kind="person", payee_name="john", payee_ref="P-JOHN-LIM", amount=5, amount_text="five")]
    assert resolve(its, {}, view)[1] == []
    plain = [ParsedIntent(action="payee_transfer", payee_name="john", amount=5, amount_text="five")]
    assert len(resolve(plain, {}, view)[1]) == 1                    # an unchecked intent still asks
    assert "checked" not in json.dumps(ParseResult.model_json_schema())          # no model can mark its own answer


# ---------- the number card ----------

def test_someone_new_opens_the_number_card(view):
    its = one(view, "send 35 to Jaya", "Jaya", "35")
    c = card(its, {}, view)
    assert (c.kind, c.field, c.name, c.alert) == ("number_card", "pay_number", "Jaya", "Jaya isn't one of your saved payees.")
    assert c.options == [] and len(c.card["saved_payees"]) == len(view.payees) and c.card["skip"] == "Skip this payment"
    (d,), _ = resolve(its, {"c0-payee": c.card["saved_payees"][2]}, view)               # "Choose a saved payee"
    assert (d.payee_id, d.amount, d.one_time) == (view.payees[2].payee_id, 35, False)
    answers = {"c0-number": NUM}
    assert card(its, answers, view).kind == "save_choice"
    (d,), _ = resolve(its, {**answers, "c0-save": SAVE_NO}, view)
    assert (d.payee_display, d.one_time, d.recipient, d.registered_name) == ("Jaya", True, {"proxy": "91234567"}, "JA**** NG")
    c = card(its, {**answers, "c0-save": save_yes("Jaya")}, view)
    assert c.kind == "save_card" and c.card["with_payment"] and c.card["skip"] and c.card["values"]["proxy"] == "91234567"


def test_no_someone_else_keeps_the_amount_and_opens_the_card(view):
    t = Talk("pay jon 50", view, BOTH, asks(q(1, "Did you mean John Tan?", ("payee", "P-JOHN-TAN"))))
    t.reply("none", turns=[final(pay(1, "pay jon 50", "jon", None, "50"))])
    (it,) = intents(t)
    c = card([it], {}, view)
    assert it.amount == 50 and c.kind == "number_card" and c.name == "Jon" and c.options == []          # no near miss on a live card


def test_skip_keeps_what_the_others_get(view):
    text = "send 200 to nadia, then half of it to mum"
    its = handed(view, text, pay(1, "send 200 to nadia", "nadia", None, "200"), pay(2, "half of it to mum", "mum", "P-MUM", "half of it", of=1, times="1/2"))
    assert card(its, {}, view).card["skip"] == "Skip Nadia. Mum still gets S$100.00."
    drafts, questions = resolve(its, {"c0-other": SKIP_OPTION}, view)
    assert not questions and [(d.payee_id, d.amount) for d in drafts] == [("P-MUM", 100)]


def test_a_spoken_number_opens_the_card_filled_in(view):
    for said in ("Farah", None):
        text = f"50 to {said or ''} {SPOKEN}".replace("  ", " ")
        c = card(one(view, text, said, number=SPOKEN), {}, view)
        assert (c.kind, c.prefill, c.problem) == ("number_card", "91234567", None)
        assert "None" not in c.question and "  " not in c.question


def test_a_spoken_number_that_was_tapped_goes_on(view):
    text = f"mum 50 to {SPOKEN}"
    t = Talk(text, view, BOTH, asks(q(1, "Where should it go?", ("payee", "P-MUM"), ("number", SPOKEN))))
    t.reply(2, turns=[final(pay(1, text, "mum", None, "50", number=SPOKEN))])
    (d,), questions = resolve(intents(t), {}, view)
    assert not questions and d.recipient == {"proxy": "91234567"} and d.one_time


@pytest.mark.parametrize("said", ["Farah", None])
@pytest.mark.parametrize("number,problem", [("8123 0000", "couldn't find this number on PayNow"), ("9123 456", "8 digits and starts with 8 or 9"), ("S1234567A", "check letter")])
def test_a_number_that_cannot_be_used_opens_the_card_with_the_problem(view, said, number, problem):
    text = f"50 to {said or ''} {number}".replace("  ", " ")
    c = card(one(view, text, said, number=number), {}, view)
    assert c.kind == "number_card" and problem in c.problem and c.prefill == number and c.card["skip"]


def test_only_a_number(view):
    (d,), questions = resolve(one(view, "50 to 9123 4567", None, number=NUM), {}, view)
    assert not questions and (d.action, d.payee_id, d.payee_display, d.one_time) == ("paynow", "PN-91234567", "JA**** NG (PayNow)", False)


def test_only_an_account_number_shows_the_masked_account_as_the_name(orc, view):
    text = "50 to Harbour 123-456-7890"
    (d,), questions = resolve(one(view, text, None, number="123-456-7890", bank_said="Harbour"), {}, view)
    assert not questions and (d.payee_display, d.one_time, d.recipient) == ("Harbour Bank ****7890", True, {"bank": "Harbour Bank", "account": "1234567890"})
    assert d.heard_payee == "Harbour Bank ****7890"
    its = one(view, "50 to 123-456-7890", None, number="123-456-7890")
    c = card(its, {}, view)
    assert c.clarification_id == "c0-bank" and c.question == "Which bank is this account with?"
    assert resolve(its, {"c0-bank": "Lion City Bank"}, view)[0][0].payee_display == "Lion City Bank ****7890"
    big = one(view, "600 to Harbour 123-456-7890", None, "600", number="123-456-7890", bank_said="Harbour")
    assert any("S$500" in r for r in orc.risk.assess(resolve(big, {}, view)[0], view).reasons)          # the cap still counts it


# ---------- a saved name with another number ----------

def test_an_exact_saved_name_is_never_saved_again(orc, view):
    before = [p.model_dump() for p in view.payees]
    text = "mum 50 to 9123 4567"
    ask = asks(q(1, "Where should it go?", ("payee", "P-MUM"), ("number", NUM)))
    t = Talk(text, view, BOTH, ask)
    t.reply(2, turns=[final(pay(1, text, "mum", None, "50", number=NUM))])
    (d,), questions = resolve(intents(t), {}, view)
    assert not questions and (d.action, d.payee_id, d.one_time, d.payee_display) == ("paynow", "PN-91234567", True, "Mum")
    risk = orc.risk.assess([d], view)
    farah = resolve(one(view, "Jaya 50 to 9123 4567", "Jaya", number=NUM), {"c0-save": SAVE_NO}, view)[0]
    assert risk.model_dump() == orc.risk.assess(farah, view).model_dump()             # no warning or code of its own
    t = Talk(text, view, BOTH, ask)
    t.reply("none", turns=[final(pay(1, text, "mum", None, "50"))])
    its = intents(t)
    c = card(its, {}, view)
    assert c.kind == "number_card" and c.alert is None                                     # "Mum isn't saved" would be wrong
    drafts, questions = resolve(its, {"c0-number": "9876 5432"}, view)                    # the same when typed in the card
    assert not questions and drafts[0].payee_id == "PN-98765432" and drafts[0].one_time
    after = orc.bank("CUST-0001").payees
    assert [(p.payee_id, p.account_masked, p.paynow_proxy) for p in after] == [(p["payee_id"], p["account_masked"], p["paynow_proxy"]) for p in before]


# ---------- the save-payee card ----------

def test_a_bill_or_card_that_is_not_saved_opens_its_own_option(view):
    c = card(one(view, "pay the water bill 60, ref 410-228-097", "the water bill", "60", kind="bill", reference="410-228-097"), {}, view)
    assert c.kind == "save_card" and c.card["values"] == {"name": "Water Bill", "method": "bill", "ref": "410-228-097"} and c.card["with_payment"]
    its = one(view, "pay the water bill 60, 410-228-097", "the water bill", "60", kind="bill", number="410-228-097")
    c = card(its, {}, view)
    assert c.card["values"]["ref"] == "410-228-097" and c.card["saved_payees"] and c.card["skip"] == "Skip this payment"
    filled = json.dumps({**c.card["values"], "biller_id": "BL-HARBOURWATER"})
    add, d = resolve(its, {"c0-savecard": filled}, view)[0]
    assert (add.action, d.action, d.amount, d.payee_id) == ("add_payee", "bill_payment", 60, add.payee_id)


def test_a_card_number_is_never_filled_in(view):
    text, said = "50 to my new card 4111 1111 1111 1111", "50 to my new card ****1111"
    its = handed(view, text, pay(1, said, "my new card", None, "50", kind="card", number="****1111"))
    c = card(its, {}, view)
    assert c.card["values"] == {"name": "New Card", "method": "card", "bank": ""} and "1111" not in c.model_dump_json()
    c = card(handed(view, text, pay(1, said, "my new card", None, "50", number="****1111")), {}, view)
    assert c.kind == "number_card" and c.prefill is None and c.problem == "A card number can't be used here."


def test_save_someone(view):
    (d,), questions = resolve(one(view, "add Siew as a payee, 9876 5432", "Siew", None, number="9876 5432", action="add_payee"), {}, view)
    assert not questions and (d.action, d.payee_display, d.new_payee["proxy"]) == ("add_payee", "Siew", "98765432")
    text = "add Siew as a payee, 9876 5432, and send her 35"
    add, d = resolve(one(view, text, "Siew", "35", number="9876 5432", action="add_payee"), {}, view)[0]
    assert (add.action, d.action, d.amount, d.payee_id) == ("add_payee", "payee_transfer", 35, add.payee_id)


def test_save_someone_with_something_missing(view):
    c = card(one(view, "add mum as a payee, 9123 4567", "mum", None, number=NUM, action="add_payee"), {}, view)
    assert c.kind == "save_card" and "already have a saved payee called 'Mum'" in c.alert and not c.card["with_payment"] and "skip" not in c.card
    c = card(one(view, f"add Farah as a payee, {SPOKEN}", "Farah", None, number=SPOKEN, action="add_payee"), {}, view)
    assert c.card["values"]["proxy"] == "91234567" and c.card["problems"] == {}
    c = card(one(view, "add Farah as a payee, 8123 0000", "Farah", None, number="8123 0000", action="add_payee"), {}, view)
    assert "couldn't find this number" in c.card["problems"]["proxy"]


def test_offline_cards_have_nothing_new(orc):
    s = orc.start("send 35 to farah")
    (c,) = s.clarifications
    assert c.kind == "number_card" and c.card == {"kind": "mobile", "bank": "", "heard": False}
