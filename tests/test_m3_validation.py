"""M3: every Validation Agent rule has a failing case, and failed checks name the field.

Drafts are built by hand (as a misbehaving parser/resolver could produce them) and checked against the
seeded bank data with `validate()` directly.
"""
import pytest

from backend.bank import queries as bank_queries
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.pipeline.validation.validator import validate
from backend.shared.models import TransactionDraft
from backend.shared.numbers import extract_amount_spans, extract_amounts

RAIL = {"own_transfer": "Internal", "payee_transfer": "Internal", "paynow": "PayNow",
        "bill_payment": "Bill payment", "card_payment": "Card payment"}


@pytest.fixture(scope="module")
def orc(tmp_path_factory):
    return Orchestrator(db_path=tmp_path_factory.mktemp("m3v") / "t.db", parser=RuleParser())


@pytest.fixture(scope="module")
def bank(orc):
    return orc.bank()


def draft(bank, action, payee_id, amount, source="A-MULTI", rail=None, currency="SGD"):
    if action == "own_transfer":
        a = bank.account_by_id(payee_id)
        name, masked = a.name, a.masked
    elif action == "paynow":
        name, masked = "PayNow", payee_id.removeprefix("PN-")
    else:
        p = bank.payee_by_id(payee_id)
        name, masked = p.display_name, p.account_masked
    return TransactionDraft(draft_id=f"D-{payee_id}-{amount}", action=action, rail=rail or RAIL[action], payee_id=payee_id,
                            payee_display=name, payee_account_masked=masked, amount=amount, currency=currency,
                            source_account_id=source, source_account=bank.account_by_id(source).name,
                            heard_payee=name, heard_amount=str(amount))


def failed(report):
    return {c.name: c.detail for c in report.checks if not c.passed}


def test_a_grounded_draft_passes_every_rule(bank):
    r = validate(["send mum 800"], [draft(bank, "payee_transfer", "P-MUM", 800)], bank)
    assert r.passed and failed(r) == {}


def test_kyc_fails_for_pending_customer(orc):
    pending = bank_queries.load("CUST-0002", orc.db_path)
    r = validate(["send mum 800"], [draft(pending, "payee_transfer", "P-MUM", 800)], pending)
    assert not r.passed and "Pending" in failed(r)["kyc"]


def test_has_drafts_fails_with_nothing_to_check(bank):
    r = validate(["send mum 800"], [], bank)
    assert failed(r) == {"has_drafts": "There is no payment draft to check."}


@pytest.mark.parametrize("words, make, rule, message", [
    ("send mum 800", lambda b: draft(b, "payee_transfer", "P-MUM", 8000),
     "amount_grounded", "Amount in draft (8,000) doesn't appear in what you said."),
    ("send mum 800", lambda b: draft(b, "payee_transfer", "P-LANDLORD", 800),
     "payee_grounded", "Payee in draft (Ahmad Rahman (Landlord)) wasn't named in what you said."),
    ("PayNow 50 to 9123 4567", lambda b: draft(b, "paynow", "PN-98765432", 50),
     "payee_grounded", "PayNow number in draft (98765432) wasn't said by you."),
    ("move 500 to my savings", lambda b: draft(b, "own_transfer", "A-SAVE", 500, source="A-SAVE"),
     "own_accounts_differ", "From and to accounts in draft are the same (VoicePay Savings Account)."),
    ("pay my sp bill 80", lambda b: draft(b, "payee_transfer", "B-SP", 80),
     "action_matches_payee", "Payment type in draft (payee_transfer) doesn't fit SP Group, a saved biller."),
    ("send mum 800", lambda b: draft(b, "payee_transfer", "P-MUM", 800, rail="PayNow"),
     "rail_matches_action", "Rail in draft (PayNow) doesn't fit a payee_transfer."),
    ("send mum 800", lambda b: draft(b, "payee_transfer", "P-MUM", 800, source="A-SAVE"),
     "source_grounded", "Source account in draft (VoicePay Savings Account) wasn't chosen by you."),
    ("send mum 800", lambda b: draft(b, "payee_transfer", "P-MUM", 800, currency="USD"),
     "currency_grounded", "Currency in draft (USD) wasn't said by you."),
    ("send mum 30,000", lambda b: draft(b, "payee_transfer", "P-MUM", 30000),
     "within_balance", "Total from VoicePay Everyday Account (S$30,000.00) is more than its balance (S$28,450.00)."),
])
def test_each_rule_fails_and_names_the_field(bank, words, make, rule, message):
    r = validate([words], [make(bank)], bank)
    assert not r.passed and failed(r)[rule] == message


def test_no_extra_drafts_fails_for_a_duplicated_payment(bank):
    d = draft(bank, "payee_transfer", "P-MUM", 800)
    r = validate(["send mum 800"], [d, d.model_copy(update={"draft_id": "D-2"})], bank)
    assert failed(r) == {"no_extra_drafts": "Amount 800 is used by 2 drafts but you said it 1 time."}


def test_no_extra_drafts_is_silent_for_an_amount_never_said(bank):
    r = validate(["send mum 800"], [draft(bank, "payee_transfer", "P-MUM", 8000)], bank)
    assert set(failed(r)) == {"amount_grounded"}


# ---------- pairing ----------

def test_pairing_fails_when_amounts_are_swapped(bank):
    words = ["pay john tan 50 and pay mum 500"]
    swapped = [draft(bank, "payee_transfer", "P-JOHN-TAN", 500), draft(bank, "payee_transfer", "P-MUM", 50)]
    r = validate(words, swapped, bank)
    assert not r.passed
    details = [c.detail for c in r.checks if c.name == "pairing" and not c.passed]
    assert details == ["Amount 500 is next to Lee Mei Ling (Mum) in what you said, not John Tan.",
                       "Amount 50 is next to John Tan in what you said, not Lee Mei Ling (Mum)."]


def test_pairing_passes_for_the_right_pairs(bank):
    words = ["pay john tan 50 and pay mum 500"]
    r = validate(words, [draft(bank, "payee_transfer", "P-JOHN-TAN", 50), draft(bank, "payee_transfer", "P-MUM", 500)], bank)
    assert r.passed and [c.passed for c in r.checks if c.name == "pairing"] == [True, True]


def test_pairing_amount_before_payee_in_its_own_clause(bank):
    words = ["50 to John Tan and 500 to Mum"]
    good = [draft(bank, "payee_transfer", "P-JOHN-TAN", 50), draft(bank, "payee_transfer", "P-MUM", 500)]
    bad = [draft(bank, "payee_transfer", "P-JOHN-TAN", 500), draft(bank, "payee_transfer", "P-MUM", 50)]
    assert validate(words, good, bank).passed
    assert "pairing" in failed(validate(words, bad, bank))


def test_pairing_shorter_alias_inside_a_longer_name_does_not_count(bank):
    """'john' (an alias of John Tan too) inside 'john lim' must not pair John Tan with John Lim's amount."""
    words = ["send 50 to john tan and 500 to john lim"]
    good = [draft(bank, "payee_transfer", "P-JOHN-TAN", 50), draft(bank, "payee_transfer", "P-JOHN-LIM", 500)]
    bad = [draft(bank, "payee_transfer", "P-JOHN-TAN", 500), draft(bank, "payee_transfer", "P-JOHN-LIM", 50)]
    assert validate(words, good, bank).passed
    assert "pairing" in failed(validate(words, bad, bank))


def test_pairing_same_amount_twice_passes(bank):
    words = ["pay john tan 50 and pay mum 50"]
    r = validate(words, [draft(bank, "payee_transfer", "P-JOHN-TAN", 50), draft(bank, "payee_transfer", "P-MUM", 50)], bank)
    assert r.passed


def test_pairing_with_an_own_transfer_and_a_bill(bank):
    words = ["Pay John Tan fifty and transfer 2,000 from my savings to my current account, also pay my SP bill of $80"]
    drafts = [draft(bank, "payee_transfer", "P-JOHN-TAN", 50), draft(bank, "own_transfer", "A-MULTI", 2000, source="A-SAVE"),
              draft(bank, "bill_payment", "B-SP", 80)]
    r = validate(words, drafts, bank)
    assert r.passed, failed(r)
    swapped = [drafts[0].model_copy(update={"amount": 80}), drafts[1], drafts[2].model_copy(update={"amount": 50})]
    assert "pairing" in failed(validate(words, swapped, bank))


def test_pairing_skips_a_single_draft_and_answer_only_payees(bank):
    r = validate(["send fifty to john", "Lim"], [draft(bank, "payee_transfer", "P-JOHN-LIM", 50)], bank)
    assert not [c for c in r.checks if c.name == "pairing"]


def test_pairing_with_paynow_numbers(bank):
    words = ["PayNow 50 to 9123 4567 and pay mum 800"]
    good = [draft(bank, "paynow", "PN-91234567", 50), draft(bank, "payee_transfer", "P-MUM", 800)]
    bad = [draft(bank, "paynow", "PN-91234567", 800), draft(bank, "payee_transfer", "P-MUM", 50)]
    assert validate(words, good, bank).passed
    assert "pairing" in failed(validate(words, bad, bank))


# ---------- positional amounts ----------

@pytest.mark.parametrize("text", ["Pay John fifty and transfer 2,000, also SP $80", "PayNow 50 to 9123 4567",
                                  "one hundred and fifty to mum", "5k to savings", "182 dollars 40"])
def test_amount_spans_point_at_the_words_and_match_extract_amounts(text):
    spans = extract_amount_spans(text)
    assert [(v, w) for v, w, _, _ in spans] == extract_amounts(text)
    for _, words, a, b in spans:
        assert text[a:b].lower() == words
