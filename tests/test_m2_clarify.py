"""M2: payee history, the plausibility rule, and typed clarification answers."""
import dataclasses
import re

import pytest

from dcta import bank as bank_queries
from dcta.bank import _recent_by_payee
from dcta.lookup import get_payee_history, run_tool
from dcta.models import AnswerTurn, ParsedIntent
from dcta.money import fmt
from dcta.orchestrator import Orchestrator
from dcta.parser import RuleParser
from dcta.resolver import resolve


@pytest.fixture
def orc(tmp_path):
    return Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser())


@pytest.fixture
def bank(orc):
    return orc.bank()


def turn(text, field="payee", idx=0, q="Which one?"):
    return AnswerTurn(clarification_id=f"c{idx}-{field}", question=q, text=text, intent_index=idx, field=field)


# ---------- payee history ----------

def test_history_is_this_customers_newest_five(orc, bank):
    rows = [t for t in bank_queries.transactions("CUST-0001", path=orc.db_path) if t["payee_id"] == "P-JOHN-LIM"]
    assert bank.history["P-JOHN-LIM"] == [t["amount_cents"] for t in rows][:5]
    assert bank_queries.load("CUST-0002", orc.db_path).history["P-JOHN-LIM"] != bank.history["P-JOHN-LIM"]


def test_recent_by_payee_keeps_order_and_caps():
    rows = [("A", 1), ("B", 9), ("A", 2), ("A", 3), ("A", 4), ("A", 5), ("A", 6)]
    assert _recent_by_payee(rows, 5) == {"A": [1, 2, 3, 4, 5], "B": [9]}


def test_typical_is_median_of_history_else_usual(bank):
    b = dataclasses.replace(bank, history={"P-JOHN-LIM": [100_000, 900_000, 250_000]})
    assert b.typical_cents("P-JOHN-LIM") == 250_000
    assert bank.typical_cents("P-LANDLORD") == 320_000      # seed never pays the landlord: usual amount


def test_get_payee_history_tool(bank):
    out = run_tool("get_payee_history", {"payee_ref": "P-JOHN-LIM"}, bank)
    assert set(out) == {"payee_ref", "last_amounts", "typical_amount"}
    assert out["last_amounts"] == [fmt(c) for c in bank.history["P-JOHN-LIM"]]
    assert all(re.fullmatch(r"\d+\.\d{2}", a) for a in out["last_amounts"] + [out["typical_amount"]])
    assert out["typical_amount"] == fmt(bank.typical_cents("P-JOHN-LIM"))


@pytest.mark.parametrize("ref", ["P-NOBODY", "A-MULTI", "", "P-JOHN-LIM'; DROP TABLE payees; --"])
def test_get_payee_history_rejects_refs_that_are_not_this_customers_payees(bank, ref):
    assert "error" in get_payee_history(bank, ref)


def test_get_payee_history_bad_arguments(bank):
    assert "error" in run_tool("get_payee_history", {"payee_ref": 42}, bank)
    assert "error" in run_tool("get_payee_history", {}, bank)


def test_tool_exception_becomes_error_result(bank):
    broken = dataclasses.replace(bank, payees=None)   # makes the tool raise
    assert run_tool("get_payee_history", {"payee_ref": "P-MUM"}, broken)["error"].startswith("tool get_payee_history failed")


# ---------- plausibility rule ----------

def _fifty_to(payee_ref, name):
    return ParsedIntent(action="payee_transfer", payee_name=name, payee_ref=payee_ref, amount=50, amount_text="fifty")


def test_plausibility_asks_when_history_is_far_above(bank):
    drafts, qs = resolve([_fifty_to("P-JOHN-LIM", "John Lim")], {}, bank)
    assert not drafts and qs[0].field == "amount" and qs[0].options == ["SGD 50.00", "SGD 50,000.00"]


def test_plausibility_follows_history_not_the_seeded_usual(bank):
    low = dataclasses.replace(bank, history={**bank.history, "P-JOHN-LIM": [4_000, 5_000, 6_000]})
    drafts, qs = resolve([_fifty_to("P-JOHN-LIM", "John Lim")], {}, low)
    assert drafts and not qs


def test_plausibility_ratio_boundary(bank):
    at = dataclasses.replace(bank, history={"P-MARCUS": [100_000]})       # exactly 20 x 50.00
    below = dataclasses.replace(bank, history={"P-MARCUS": [99_999]})
    assert resolve([_fifty_to("P-MARCUS", "Marcus")], {}, at)[1]
    assert not resolve([_fifty_to("P-MARCUS", "Marcus")], {}, below)[1]


def test_plausibility_only_for_bare_words(bank):
    intent = _fifty_to("P-JOHN-LIM", "John Lim").model_copy(update={"amount_text": "$50"})
    assert not resolve([intent], {}, bank)[1]


# ---------- RuleParser typed answers ----------

def test_rule_parser_typed_surname_resolves_the_payee(bank):
    p = RuleParser()
    assert p.parse("Send fifty to John", bank).intents[0].payee_ref is None
    intent = p.parse("Send fifty to John", bank, [turn("Lim")]).intents[0]
    assert intent.payee_ref == "P-JOHN-LIM" and intent.amount == 50 and intent.amount_text == "fifty"


def test_rule_parser_answer_that_matches_nobody_changes_nothing(bank):
    intent = RuleParser().parse("Send fifty to John", bank, [turn("Smith")]).intents[0]
    assert intent.payee_ref is None and intent.payee_name == "john"


def test_rule_parser_typed_amount(bank):
    intent = RuleParser().parse("Pay the landlord", bank, [turn("three thousand two hundred", "amount")]).intents[0]
    assert intent.amount == 3200 and intent.ambiguity is None


def test_rule_parser_typed_source_and_reference(bank):
    p = RuleParser()
    i = p.parse("pay singtel 65", bank, [turn("my savings", "source"), turn("1-77420", "reference")]).intents[0]
    assert i.from_account_ref == "A-SAVE" and i.reference == "1-77420"


def test_rule_parser_answer_for_unknown_intent_is_ignored(bank):
    r = RuleParser().parse("pay singtel 65", bank, [turn("Lim", idx=5)])
    assert len(r.intents) == 1 and r.intents[0].payee_ref == "B-SINGTEL"


def test_rule_parser_paynow_number_answer(bank):
    i = RuleParser().parse("PayNow 50", bank, [turn("9123 4567")]).intents[0]
    assert i.action == "paynow" and i.paynow_proxy == "91234567"
