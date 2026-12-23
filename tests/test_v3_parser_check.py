"""Phase P: the code check of the parser's answer (docs/11 section 3.2, checks 1 to 11). A fake client plays the model."""
import json
import re
from pathlib import Path

import pytest
import yaml

from dcta.orchestrator import Orchestrator
from dcta.parser import RuleParser
from dcta.parser_check import (ACCOUNT_ASK, ACCOUNT_STOP, AMOUNT_TWO, AMOUNT_UNSURE, NO_ACCOUNT_MESSAGE, NUMBER_ASK)
from dcta.parser_questions import in_words
from tests.v3_parser_helpers import ACCOUNTS, PAYEES, Talk, asks, final, intents, pay, q, small_bank, tools

NAMES = yaml.safe_load((Path(__file__).parents[1] / "evals/data/name_matching.yaml").read_text(encoding="utf-8"))
BOTH = tools(PAYEES, ACCOUNTS)
JOHNS = (("payee", "P-JOHN-TAN"), ("payee", "P-JOHN-LIM"))
OWN = (("account", "A-MULTI"), ("account", "A-SAVE"))


@pytest.fixture(autouse=True)
def fake_calls_allowed(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the client is a fake: nothing leaves this computer


@pytest.fixture(scope="module")
def orc(tmp_path_factory):
    return Orchestrator(db_path=tmp_path_factory.mktemp("c") / "c.db", parser=RuleParser())


@pytest.fixture(scope="module")
def view(orc):
    return orc.bank("CUST-0001")


def told(*texts):
    return "<check_result>" + "\n".join(texts) + "</check_result>"


def refused(text, view, answer, why, first=BOTH):
    """The answer goes back once with this reason, and the second time the request stops."""
    t = Talk(text, view, first, answer, answer)
    assert t.result.stop_reason == "parser_failed" and t.state.parser_answer is None
    assert why in t.told, t.told
    return True


def proofs(t, n=1):
    return {p.field: p.source for p in t.state.proofs[n]}


# ---------- names (checks 2 and 3) ----------

ENTRIES = {e["ref"]: e.get("kind", "own_account") for e in NAMES["payees"] + NAMES["accounts"]}


def names_bank():
    return small_bank(NAMES["payees"], NAMES["accounts"])


@pytest.mark.parametrize("case", NAMES["cases"], ids=lambda c: c["id"])
def test_the_62_name_cases(case):
    assert len(NAMES["cases"]) == 62
    said, small, refs = case["said"], names_bank(), case.get("refs") or []
    text = f"pay {said} 50"

    def answer(ref):
        return final(pay(1, text, said, ref, "50", kind=ENTRIES[ref]))
    if case["expect"] == "use":
        t = Talk(text, small, BOTH, answer(refs[0]))
        assert t.result is None and intents(t)[0].payee_ref == refs[0] and t.state.ask_rounds == 0
    for ref in ENTRIES:                                     # no other entry may be used without the customer's choice
        if case["expect"] != "use" or ref != refs[0]:
            assert refused(text, small, answer(ref), "Ask the customer who they mean")
    if case["expect"] != "use":
        ref = refs[0] if refs else NAMES["payees"][0]["ref"]
        kind = "account" if ENTRIES[ref] == "own_account" else "payee"
        t = Talk(text, small, BOTH, asks(q(1, "Who do you mean?", (kind, ref))))
        assert t.reply(1, turns=[answer(ref)]) is None and intents(t)[0].payee_ref == ref and proofs(t)["payee"] == "tap"


@pytest.mark.parametrize("text,said,ref,amount,value", [
    ("SEND MUM 50", "MUM", "P-MUM", "50", "50.00"), ("Send MUM 50", "MUM", "P-MUM", "50", "50.00"), ("send mum 50", "mum", "P-MUM", "50", "50.00"),
    ("MOVE A GRAND TO MY SAVINGS", "MY SAVINGS", "A-SAVE", "A GRAND", "1000.00"),
    ("move a grand to my savings", "my savings", "A-SAVE", "a grand", "1000.00")])
def test_capitals_make_no_difference(view, text, said, ref, amount, value):
    t = Talk(text, view, BOTH, final(pay(1, text, said, ref, amount, value)))
    (it,) = intents(t)
    assert t.result is None and (it.payee_ref, it.amount) == (ref, float(value)) and t.state.ask_rounds == 0


def test_capitals_do_not_settle_who(view):
    assert refused("PAY JOHN 5K", view, final(pay(1, "PAY JOHN 5K", "JOHN", "P-JOHN-LIM", "5K", "5000.00")), "Ask the customer who they mean")


def test_a_ref_must_come_from_a_list_in_this_request(view):
    mum = final(pay(1, "pay mum 50", "mum", "P-MUM", "50"))
    assert refused("pay mum 50", view, mum, "P-MUM did not come from a list tool", tools(ACCOUNTS))
    small = names_bank()                                    # P-MUM belongs to somebody else
    assert refused("pay mum 50", small, mum, "P-MUM did not come from a list tool")
    assert refused("50 to savings", view, final(pay(1, "50 to savings", "savings", "A-SAVE", "50")), "A-SAVE did not come from", tools(PAYEES))
    assert refused("pay mum 50", view, final(pay(1, "pay mum 50", "mum", "P-MUM", "50", kind="bill")), "P-MUM is not a bill")


def test_an_exact_name_needs_its_ref_or_a_question(view):
    assert refused("pay mum 50", view, final(pay(1, "pay mum 50", "mum", None, "50")), "exactly a saved name")
    assert refused("50 to savings", view, final(pay(1, "50 to savings", "savings", None, "50", kind="own_account")), "exactly one of their accounts")


def test_the_tapped_option_is_the_only_one_accepted(view):
    t = Talk("pay john 50", view, BOTH, asks(q(1, "Which John?", *JOHNS)))
    lim = final(pay(1, "pay john 50", "john", "P-JOHN-LIM", "50"))
    tan = final(pay(1, "pay john 50", "john", "P-JOHN-TAN", "50"))
    assert t.reply(1, turns=[lim, tan]) is None and "tapped another option" in t.told
    assert intents(t)[0].payee_ref == "P-JOHN-TAN" and proofs(t) == {"payee": "tap", "amount": "words", "source": "default"}


def test_a_typed_reply_may_choose_any_offered_entry_but_no_other(view):
    t = Talk("pay john 50", view, BOTH, asks(q(1, "Which John?", *JOHNS)))
    assert t.reply(("the second one",), turns=[final(pay(1, "pay john 50", "john", "P-JOHN-LIM", "50"))]) is None and proofs(t)["payee"] == "reply"
    t = Talk("pay john 50", view, BOTH, asks(q(1, "Which John?", *JOHNS)))
    mum = final(pay(1, "pay john 50", "john", "P-MUM", "50"))
    assert t.reply(("the second one",), turns=[mum, mum]).stop_reason == "parser_failed"


def test_words_in_the_same_round_may_change_a_tap(view):
    t = Talk("pay john 50", view, BOTH, asks(q(1, "Which John?", *JOHNS), q(1, "Is it 50?")))
    swapped = final(pay(1, "pay john 50", "john", "P-JOHN-LIM", "50"))
    assert t.reply(1, ("yes, but the other John",), turns=[swapped]) is None


def test_an_answer_about_one_john_counts_for_the_next_payment_to_john(view):
    say = "john 50 and john 20"
    t = Talk(say, view, BOTH, asks(q(1, "Which John?", *JOHNS)))
    two = final(pay(1, "john 50", "john", "P-JOHN-TAN", "50"), pay(2, "john 20", "john", "P-JOHN-TAN", "20"))
    assert t.reply(1, turns=[two]) is None and [x.payee_ref for x in intents(t)] == ["P-JOHN-TAN"] * 2


# ---------- the customer's words (check 1) ----------

@pytest.mark.parametrize("change,why", [
    ({"words": "send mum fifty"}, '"send mum fifty" is not in'), ({"said": "mummy"}, '"mummy" is not in'), ({"amount": "5", "value": "5.00"}, '"5" is not in'),
    ({"number": "9123 4567"}, '"9123 4567" is not in'), ({"bank_said": "Harbour"}, '"Harbour" is not in'), ({"src": "savings", "src_ref": "A-SAVE"}, '"savings" is not in'),
    ({"reference": "rent"}, '"rent" is not in')])
def test_every_quote_must_be_the_customers_own(view, change, why):
    args = {"words": "pay mum 50", "said": "mum", "ref": "P-MUM", "amount": "50", **change}
    assert refused("pay mum 50", view, final(pay(1, **args)), why)


def test_quotes_are_whole_words():
    assert in_words("PAY  mum", ["pay mum 50"]) and in_words("$50", ["it's $50."]) and in_words("50", ["mum 50, john 20"])
    for part in ("5", "0", "m 50"):
        assert not in_words(part, ["pay mum 50"])
    assert not in_words("1", ["1,000"]) and not in_words("50", ["2.50"]) and not in_words("2", ["2.50"]) and not in_words("", ["x"])


def test_left_out_and_typo_fixes_are_quotes_too(view):
    mum = pay(1, "pay mum 50", "mum", "P-MUM", "50")
    assert refused("pay mum 50", view, final(mum, typo_fixes=[("pya", "pay")]), '"pya" is not in')
    assert refused("pay mum 50", view, final(mum, left_out=[("buy shares", "not_supported")], message_="No."), '"buy shares" is not in')


# ---------- amounts (checks 4, 5 and 9) ----------

def test_two_fifty_is_confirmed(view):
    text = "send sarah two fifty"
    answer = final(pay(1, text, "sarah", "P-SARAH", "two fifty", "250.00"))
    ask = asks(q(1, "Which amount did you mean?", ("amount", "250.00"), ("amount", "2.50")))
    t = Talk(text, view, BOTH, answer, ask)
    assert t.told == told(AMOUNT_UNSURE.format(n=1)) and t.buttons() == ["S$250.00", "S$2.50"] and t.state.failed_checks == 0
    assert t.reply(1, turns=[answer]) is None and intents(t)[0].amount == 250 and proofs(t)["amount"] == "tap"
    t = Talk(text, view, BOTH, answer, ask)
    assert t.reply(2, turns=[answer, answer]).stop_reason == "parser_failed"            # the other amount was tapped
    assert Talk(text, view, BOTH, answer, answer, answer).result.stop_reason == "parser_failed"          # told to ask, did not


def test_fifty_or_fifty_thousand(view):
    small = small_bank([{"ref": "P-1", "name": "Ann", "also_called": [], "kind": "person"}])
    small.payees[0].typical_amount = 48000.0
    answer = final(pay(1, "send ann fifty", "ann", "P-1", "fifty", "50.00"))
    ask = asks(q(1, "50 or 50,000?".replace("50 or 50,000", "Which amount"), ("amount", "50.00"), ("amount", "50000.00")))
    t = Talk("send ann fifty", small, tools(PAYEES), answer, ask)
    assert t.told == told(AMOUNT_TWO.format(n=1, a="50.00", b="50000.00"))
    assert t.reply(2, turns=[final(pay(1, "send ann fifty", "ann", "P-1", "fifty", "50000.00"))]) is None and intents(t)[0].amount == 50000
    t = Talk("send ann fifty", small, tools(PAYEES), answer, ask)
    assert t.reply(1, turns=[answer]) is None and intents(t)[0].amount == 50
    assert Talk("send ann 50", small, tools(PAYEES), final(pay(1, "send ann 50", "ann", "P-1", "50"))).result is None      # digits are clear


def test_sums_are_worked_out_by_code(view):
    text = "2k to savings, then half of it to mum and the rest to sarah"
    t = Talk(text, view, BOTH, final(
        pay(1, "2k to savings", "savings", "A-SAVE", "2k", "2000.00"),
        pay(2, "half of it to mum", "mum", "P-MUM", "half of it", of=1, times="1/2", src="half of it", src_ref="A-SAVE"),
        pay(3, "the rest to sarah", "sarah", "P-SARAH", "the rest", of=1, minus=[2], src="the rest", src_ref="A-SAVE")))
    assert t.result is None and [x.amount for x in intents(t)] == [2000, 1000, 1000] and [x.depends_on for x in intents(t)] == [[], [1], [1, 2]]
    assert proofs(t, 2) == {"payee": "words", "amount": "calculated", "source": "calculated"}
    t = Talk("50 each to mum and sarah", view, BOTH, final(*[pay(n, "50 each to mum and sarah", s, r, "50 each", "50.00")
                                                             for n, s, r in ((1, "mum", "P-MUM"), (2, "sarah", "P-SARAH"))]))
    assert t.result is None and [x.amount for x in intents(t)] == [50, 50]


@pytest.mark.parametrize("change,why", [
    ({"value": "50.00", "of": 1}, "can't be worked out"), ({"of": 3}, "can't be worked out"), ({"of": 2}, "can't be worked out"),
    ({"of": 1, "minus": [1]}, "can't be worked out"), ({"of": 1, "times": "half"}, "can't be worked out")])
def test_a_bad_sum_goes_back(view, change, why):
    text = "50 to mum and 50 to sarah"
    second = pay(2, "50 to sarah", "sarah", "P-SARAH", "50", **change)
    assert refused(text, view, final(pay(1, "50 to mum", "mum", "P-MUM", "50"), second), why)


def test_an_amount_may_be_missing_only_when_saving(view):
    assert refused("pay mum", view, final(pay(1, "pay mum", "mum", "P-MUM")), "there is no amount")
    t = Talk("add Farah as a payee", view, BOTH, final(pay(1, "add Farah as a payee", "Farah", action="add_payee")))
    assert t.result is None and intents(t)[0].amount is None and proofs(t)["new_payee"] == "words"


# ---------- which account ----------

def test_the_source_account(view):
    text = "pay mum 50 from my savings"
    t = Talk(text, view, BOTH, final(pay(1, text, "mum", "P-MUM", "50", src="my savings", src_ref="A-SAVE")))
    assert t.result is None and intents(t)[0].from_account_ref == "A-SAVE" and proofs(t)["source"] == "words"
    assert refused("pay mum 50", view, final(pay(1, "pay mum 50", "mum", "P-MUM", "50", src_ref="A-SAVE")), "did not name an account")
    same = "50 from savings to savings"
    assert refused(same, view, final(pay(1, same, "savings", "A-SAVE", "50", src="savings", src_ref="A-SAVE")), "can't come from the account it goes to")


# ---------- an account they do not have (check 10) ----------

HOLIDAY = "pay mum 25 from my holiday account and sarah 30"
SARAH = pay(2, "sarah 30", "sarah", "P-SARAH", "30")
NO_REF = pay(1, "pay mum 25 from my holiday account", "mum", "P-MUM", "25", src="my holiday account")
MESSAGE = "You don't have a holiday account, so I haven't prepared the payment to Mum. The one to Sarah goes ahead."
ASK_ACCOUNT = asks(q(1, "Which of your accounts should it come from?", *OWN))


def holiday(view, *turns):
    """Asked twice, and both replies still name no account of theirs."""
    t = Talk(HOLIDAY, view, BOTH, ASK_ACCOUNT)
    t.reply(("the holiday one",), turns=[final(NO_REF, SARAH), ASK_ACCOUNT])
    assert t.told == told(ACCOUNT_ASK.format(n=1)) and t.state.account_tries == 2
    t.reply(("holiday!",), turns=turns)
    return t


def test_a_missing_account_is_asked_twice_then_only_that_payment_goes(view):
    t = holiday(view, final(NO_REF, SARAH, message_=MESSAGE))
    assert t.result is None and t.state.dropped == [1] and t.state.parser_message == MESSAGE
    assert [(x.payee_ref, x.amount) for x in intents(t)] == [("P-SARAH", 30)] and set(t.state.proofs) == {2}


def test_a_real_account_on_the_second_try_is_used(view):
    for reply in (2, ("savings",)):
        t = Talk(HOLIDAY, view, BOTH, ASK_ACCOUNT)
        t.reply(("the holiday one",), turns=[ASK_ACCOUNT])
        said = "my holiday account" if reply == 2 else "savings"
        t.reply(reply, turns=[final(pay(1, "pay mum 25 from my holiday account", "mum", "P-MUM", "25", src=said, src_ref="A-SAVE"), SARAH)])
        assert t.result is None and t.state.dropped == [] and intents(t)[0].from_account_ref == "A-SAVE"
        assert proofs(t)["source"] == ("tap" if reply == 2 else "reply")


def test_a_third_account_question_is_refused(view):
    t = holiday(view, ASK_ACCOUNT, final(NO_REF, SARAH, message_=MESSAGE))
    assert t.told == ACCOUNT_STOP.format(n=1) and t.result is None and t.state.dropped == [1] and t.state.ask_rounds == 2


@pytest.mark.parametrize("second,shown", [(MESSAGE, MESSAGE), (None, NO_ACCOUNT_MESSAGE), ("Send 25 again at www.x.com", NO_ACCOUNT_MESSAGE)])
def test_the_message_is_asked_for_once_then_code_writes_it(view, second, shown):
    t = holiday(view, final(NO_REF, SARAH), final(NO_REF, SARAH, message_=second))
    assert t.told == told(ACCOUNT_STOP.format(n=1)) and t.result is None and t.state.parser_message == shown and t.state.dropped == [1]


def test_with_no_round_left_it_is_dropped_too(view):
    t = Talk(HOLIDAY, view, BOTH, asks(q(1, "How much for Mum?")))
    t.reply(("25",), turns=[asks(q(2, "How much for Sarah?"))])
    t.reply(("30",), turns=[ASK_ACCOUNT])
    assert t.reply(("holiday",), turns=[final(NO_REF, SARAH, message_=MESSAGE)]) is None and t.state.dropped == [1] and t.state.account_tries == 1


def test_a_missing_account_as_payee(view):
    text = "put 40 in my holiday account and pay sarah 30"
    gone = pay(1, "put 40 in my holiday account", "my holiday account", None, "40", kind="own_account")
    ask = asks(q(1, "Which of your accounts should get it?", *OWN))
    t = Talk(text, view, BOTH, gone_answer := final(gone, pay(2, "pay sarah 30", "sarah", "P-SARAH", "30")), ask)
    assert t.told == told(ACCOUNT_ASK.format(n=1))
    t.reply(("holiday",), turns=[ask])
    t.reply(("holiday",), turns=[{**gone_answer, "message": MESSAGE}])
    assert t.result is None and t.state.dropped == [1] and [x.payee_ref for x in intents(t)] == ["P-SARAH"]


def test_what_was_worked_out_from_a_dropped_payment_stays(view):
    text = "2k from my holiday account to savings, then half of it to mum"
    ask = asks(q(1, "Which of your accounts should it come from?", *OWN))
    t = Talk(text, view, BOTH, ask)
    t.reply(("holiday",), turns=[ask])
    t.reply(("holiday",), turns=[final(
        pay(1, "2k from my holiday account to savings", "savings", "A-SAVE", "2k", "2000.00", src="my holiday account"),
        pay(2, "half of it to mum", "mum", "P-MUM", "half of it", of=1, times="1/2", src="half of it", src_ref="A-SAVE"), message_=MESSAGE)])
    (mum,) = intents(t)
    assert t.result is None and (mum.payee_ref, mum.amount, mum.from_account_ref) == ("P-MUM", 1000, "A-SAVE")


def test_money_that_would_come_out_of_the_missing_account_goes_with_it(view):
    text = "put 2k in my holiday account, then half of it to mum"
    ask = asks(q(1, "Which of your accounts should get it?", *OWN))
    both = [pay(1, "put 2k in my holiday account", "my holiday account", None, "2k", "2000.00", kind="own_account"),
            pay(2, "half of it to mum", "mum", "P-MUM", "half of it", of=1, times="1/2", src="half of it")]
    t = Talk(text, view, BOTH, final(*both), ask)
    assert t.told == told(ACCOUNT_ASK.format(n=1))                 # one question, about the first
    t.reply(("holiday",), turns=[ask])
    result = t.reply(("holiday",), turns=[final(*both, message_="You don't have a holiday account, so I left both out.")])
    assert (result.kind, result.message, t.state.dropped) == ("nothing_to_do", "You don't have a holiday account, so I left both out.", [1, 2])


def test_saving_and_paying_from_a_missing_account_never_uses_the_default(view):
    text = "add Farah as a payee, 9876 5432, and send her 35 from my holiday account"
    t = Talk(text, view, BOTH, final(pay(1, text, "Farah", None, "35", number="9876 5432", src="my holiday account", action="add_payee")), ASK_ACCOUNT)
    assert t.told == told(ACCOUNT_ASK.format(n=1))


# ---------- messages (check 6) ----------

def test_the_message_rules(view):
    mum, out = pay(1, "pay mum 50", "mum", "P-MUM", "50"), [("buy shares", "not_supported")]
    text = "pay mum 50 and buy shares"
    assert Talk(text, view, BOTH, final(mum, left_out=out, message_="I can't buy shares here.")).state.parser_message == "I can't buy shares here."
    assert refused(text, view, final(mum, left_out=out), "message is null")
    assert refused(text, view, final(mum, left_out=out, message_="Call 1800 for that."), "number that is not allowed")
    assert refused(text, view, final(mum, left_out=out, message_="x" * 301), "longer than 300")
    assert refused(text, view, final(mum, message_="All done."), "message must be null")
    assert Talk(text, view, BOTH, final(mum, left_out=[("buy shares", "cancelled")])).result is None
    t = Talk("how much do I have?", view, final(left_out=[("how much do I have?", "not_a_payment")], message_="I can't check balances here."))
    assert t.result is None and intents(t) == [] and t.state.parser_message == "I can't check balances here."


# ---------- a saved name with another number (check 11) ----------

NUM = "9123 4567"


def second_number(view, text="mum 50 to 9123 4567", said="mum", ref="P-MUM", options=(("payee", "P-MUM"), ("number", NUM))):
    answer = final(pay(1, text, said, ref, "50", number=NUM))
    t = Talk(text, view, BOTH, answer, asks(q(1, "That isn't the number saved. Where should it go?", *options)))
    assert t.told == told(NUMBER_ASK.format(n=1))
    return t


def test_the_saved_payee_the_number_or_neither(view):
    text = "mum 50 to 9123 4567"
    t = second_number(view)
    assert t.buttons() == ["Lee Mei Ling (Mum) (VoicePay ****0099)", "PayNow +65 9123 4567 (registered to JA**** NG)", "Neither"]
    both = final(pay(1, text, "mum", "P-MUM", "50", number=NUM))
    assert t.reply(1, turns=[both, final(pay(1, text, "mum", "P-MUM", "50"))]) is None         # both set is an error
    assert intents(t)[0].payee_ref == "P-MUM" and t.state.settled == [(1, "payee")]
    t = second_number(view)
    assert t.reply(2, turns=[final(pay(1, text, "mum", None, "50", number=NUM))]) is None
    (it,) = intents(t)
    assert (it.payee_ref, it.paynow_proxy, it.payee_name, it.action) == (None, "91234567", "mum", "paynow") and t.state.settled == [(1, "payee")]
    assert proofs(t) == {"payee": "tap", "number": "words", "amount": "words", "source": "default"}
    t = second_number(view)
    assert t.reply("none", turns=[both, final(pay(1, text, "mum", None, "50"))]) is None
    assert intents(t)[0].paynow_proxy is None and intents(t)[0].number_prefill is None


def test_a_third_number_typed_in_the_reply(view):
    t = second_number(view)
    assert t.reply(("no, 9876 5432",), turns=[final(pay(1, "mum 50 to 9123 4567", "mum", None, "50", number="9876 5432"))]) is None
    assert intents(t)[0].paynow_proxy == "98765432"


def test_a_shared_name_offers_everyone_and_the_number(view):
    text = "john 50 to 9123 4567"
    chosen = final(pay(1, text, "john", None, "50", number=NUM))
    one = asks(q(1, "Where should it go?", JOHNS[0], ("number", NUM)))
    t = Talk(text, view, BOTH, chosen, one)
    assert t.told == told(NUMBER_ASK.format(n=1))
    t.reply(("hm",), turns=[chosen, asks(q(1, "Where should it go now?", *JOHNS, ("number", NUM)))])          # one John was not enough
    assert t.buttons()[-1] == "None of these" and len(t.buttons()) == 4 and t.reply(3, turns=[chosen]) is None


@pytest.mark.parametrize("said,ref,number,bank_said,asked", [
    ("mum", "P-MUM", "123-450-0099", None, False), ("mum", "P-MUM", "123-450-0099", "VoicePay", False),
    ("mum", "P-MUM", "123-450-0099", "Harbour", True), ("mum", "P-MUM", "123-450-0098", None, True),
    ("sp bill", "B-SP", "88-2231-4", None, False), ("sp bill", "B-SP", "88-2231-5", None, True)])
def test_the_entrys_own_number_is_not_asked(view, said, ref, number, bank_said, asked):
    text = f"{said} 50 to {bank_said or ''} {number}"
    answer = final(pay(1, text.replace("  ", " "), said, ref, "50", number=number, bank_said=bank_said))
    if asked:
        t = Talk(text, view, BOTH, answer, asks(q(1, "Where should it go?", ("payee", ref), ("number", number))))
        assert t.told == told(NUMBER_ASK.format(n=1))
    else:
        t = Talk(text, view, BOTH, answer)
        assert t.result is None and intents(t)[0].payee_ref == ref


def test_the_saved_paynow_number_is_the_entrys_own():
    small = small_bank([{"ref": "P-1", "name": "Ann", "also_called": [], "kind": "person", "bank": "PayNow", "account": "+65 9123 4567"}],
                       paynow={"91234567": ("AN*", False), "98765432": ("X*", False)})
    small.payees[0].paynow_proxy = "91234567"
    ok = Talk("ann 50 to +65 9123 4567", small, tools(PAYEES), final(pay(1, "ann 50 to +65 9123 4567", "ann", "P-1", "50", number="+65 9123 4567")))
    assert ok.result is None and intents(ok)[0].payee_ref == "P-1"
    t = Talk("ann 50 to 9876 5432", small, tools(PAYEES), final(pay(1, "ann 50 to 9876 5432", "ann", "P-1", "50", number="9876 5432")),
             asks(q(1, "Where should it go?", ("payee", "P-1"), ("number", "9876 5432"))))
    assert t.told == told(NUMBER_ASK.format(n=1))


@pytest.mark.parametrize("number,button,why", [
    ("8123 0000", "PayNow +65 8123 0000", "isn't registered with PayNow"), ("9123 456", "9123 456", "doesn't look right"),
    ("S1234567A", "S****567A", "check letter"), ("4111 1111 1111 1111", "****1111", "card number can't be used")])
def test_a_number_that_cannot_be_used_is_greyed_out(view, number, button, why):
    said = "****1111" if number.startswith("4111") else number
    t = Talk(f"mum 50 to {number}", view, BOTH, asks(q(1, "Where should it go?", ("payee", "P-MUM"), ("number", said))))
    option = t.state.conversation.questions_view()[0]["options"][1]
    assert option["text"] == button or option["text"] == f"PayNow NRIC/FIN {button}", option
    assert why in option["disabled_reason"]
    with pytest.raises(ValueError):
        t.reply(2)


def test_the_number_button_in_other_shapes(view):
    def button(text, number):
        t = Talk(text, view, BOTH, asks(q(1, "Where should it go?", ("payee", "P-MUM"), ("number", number))))
        return t.buttons()[1]
    spoken = "nine one two three four five six seven"
    assert button(f"mum 50 to {spoken}", spoken) == "PayNow +65 9123 4567 (registered to JA**** NG)"
    assert button("mum 50 to Harbour 123-456-7890", "123-456-7890") == "Harbour Bank 123-456-7890"
    assert button("mum 50 to 123-456-7890", "123-456-7890") == "Bank account 123-456-7890"
    assert button("mum 50 to S1234567D", "S1234567D") == "PayNow NRIC/FIN S****567D (registered to LO** SI** YI*)"


def test_saving_a_payee_never_gets_the_number_question(view):
    text = "add mum as a payee, 9123 4567"
    t = Talk(text, view, BOTH, final(pay(1, text, "mum", number=NUM, action="add_payee")))
    assert t.result is None and intents(t)[0].action == "add_payee"
    assert refused(text, view, final(pay(1, text, "mum", "P-MUM", number=NUM, action="add_payee")), "ref must be null")


def test_a_masked_card_number_is_never_handed_over(view):
    # The second text is not masked today: an amount right after the number hides it from mask_card() (docs/12, Phase V).
    for text, number in (("50 to my new card 4111 1111 1111 1111", "****1111"), ("to my new card 4111 1111 1111 1111 50", "4111 1111 1111 1111")):
        t = Talk(text, view, BOTH, final(pay(1, "to my new card", "my new card", None, "50", kind="card", number=number)))
        (it,) = intents(t)
        assert t.result is None and (it.number_said, it.number_prefill, it.paynow_proxy, it.new_payee_account) == (None, None, None, None)


def test_the_answer_itself_is_not_changed(view):
    answer = final(NO_REF, SARAH, message_=MESSAGE)
    t = holiday(view, answer)
    assert t.state.parser_answer.model_dump() == json.loads(json.dumps(answer))
    assert not re.search(r"holiday", json.dumps([x.model_dump() for x in intents(t)]))
