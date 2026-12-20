"""M8: PayNow proxy types (mobile, NRIC/FIN, UEN, VPA) with format checks and a mock directory, NRIC/FIN masked in
the UI and audit log; the add_payee intent (step-up always, gateway inserts the payee, S$500 first-24 h cap); the
unknown-payee prompt ("Add as new payee" / "Pay by PayNow") and near-miss names ("Did you mean ...?")."""
import json
from types import SimpleNamespace as NS

import pytest
from sqlmodel import select

from dcta import paynow
from dcta.blind_check import BlindItem, OfflineBlindChecker, compare
from dcta.db import PayeeRow, read_session, write_session
from dcta.gateway import GatewayRejected
from dcta.lookup import lookup_paynow
from dcta.models import ParsedIntent, ParseResult, SessionState
from dcta.newpayee import edit_distance, near_distance
from dcta.orchestrator import Orchestrator
from dcta.parser import ClaudeParser, RuleParser
from dcta.resolver import ADD_PAYEE_OPTION, PAYNOW_OPTION, resolve
from dcta.seed import SeedPaynow, load_seed
from dcta.signing import MockDevice, canonical
from dcta.validator import validate


@pytest.fixture
def orc(tmp_path):
    return Orchestrator(db_path=tmp_path / "m8.db", parser=RuleParser())


@pytest.fixture
def bank(orc):
    return orc.bank()


@pytest.fixture
def device(orc):
    d = MockDevice()
    orc.gateway.enrol(d.device_id, d.public_key_b64())
    return d


def parse(text, bank, answers=None):
    r = RuleParser().parse(text, bank)
    return r, *resolve(r.intents, answers or {}, bank)


def submit(orc, device, s, token=None, payload=None):
    pc = payload or s.payload_canonical
    return orc.gateway.submit({"payload_canonical": pc, "signature": device.sign(pc, True),
                               "device_id": device.device_id, "step_up_token": token})


def approve(orc, s, payload=None):
    """Enter the one-time code for this session's (or the given) payload; returns the approval token."""
    code = orc.otp.send(s.session_id)
    return orc.gateway.issue_approval(s.session_id, code, payload or s.payload_canonical)


def add_alice(orc, device):
    """Save Alice Wong (Harbour Bank 123-456-7890) through the assistant; returns the executed session."""
    s = orc.start("Add Alice Wong, Harbour Bank 123-456-7890, as a new payee")
    assert s.state == SessionState.AWAITING_CONFIRMATION, (s.freeze_reasons, s.clarifications)
    submit(orc, device, s, approve(orc, s))
    return orc.get_session(s.session_id)


# ---------- 1. proxy formats ----------

@pytest.mark.parametrize("nric", ["S1234567D", "S8823415D", "T0312847J", "F2287461Q", "G5501239W", "M3345120W"])
def test_valid_nric_fin_pass_the_checksum(nric):
    assert paynow.classify(nric) == "nric" and paynow.nric_valid(nric) and paynow.format_problem(nric) is None


@pytest.mark.parametrize("nric", ["S1234567A", "T0312847D", "F2287461X", "G5501239K", "M3345120K"])
def test_wrong_check_letter_fails_for_every_prefix(nric):
    assert paynow.classify(nric) == "nric" and paynow.format_problem(nric) == paynow.PROBLEM["nric"]


@pytest.mark.parametrize("proxy, kind, ok", [
    ("91234567", "mobile", True), ("81112222", "mobile", True),
    ("201912345K", "uen", True), ("53348812W", "uen", True), ("T09LL0001B", "uen", True),
    ("189912345K", "uen", False),                        # local company UEN from before 1900
    ("alice.wong@vpay", "vpa", True), ("kopicorner@harbour", "vpa", True),
    ("bob@fakebank", "vpa", False), ("a@vpay", "vpa", False),
    ("71234567", None, False), ("12345", None, False),
])
def test_proxy_types_and_format_checks(proxy, kind, ok):
    assert paynow.classify(proxy) == kind
    assert (paynow.format_problem(proxy) is None) is ok


def test_display_masks_nric_and_labels_each_type():
    assert paynow.display_proxy("91234567") == "+65 9123 4567"
    assert paynow.display_proxy("S1234567D") == "NRIC/FIN S****567D"
    assert paynow.display_proxy("201912345K") == "UEN 201912345K"
    assert paynow.display_proxy("alice.wong@vpay") == "VPA alice.wong@vpay"


def test_mask_nric_in_text_and_nested_data():
    assert paynow.mask_nric("paynow 20 to s1234567d, then S 1234567 D") == "paynow 20 to S****567D, then S****567D"
    assert paynow.mask_nric("ref XS1234567DD and 91234567") == "ref XS1234567DD and 91234567"
    data = {"a": ["PN-S1234567D", {"b": "T0312847J"}], "n": 5, "PN-S1234567D": "key kept"}
    assert paynow.mask_deep(data) == {"a": ["PN-S****567D", {"b": "T****847J"}], "n": 5, "PN-S1234567D": "key kept"}


def test_every_seeded_proxy_is_well_formed_and_each_type_is_present():
    proxies = [p.proxy for p in load_seed().paynow]
    assert all(paynow.format_problem(p) is None for p in proxies)
    assert {paynow.classify(p) for p in proxies} == {"mobile", "nric", "uen", "vpa"}
    flagged = {paynow.classify(p.proxy) for p in load_seed().paynow if p.scam_flag}
    assert {"nric", "vpa", "mobile", "uen"} <= flagged


def test_seed_refuses_a_malformed_proxy():
    with pytest.raises(ValueError, match="check letter"):
        SeedPaynow(proxy="S1234567A", masked_name="X", scam_flag=False)


def test_lookup_returns_type_format_and_masked_data_only(bank):
    out = lookup_paynow(bank, "S1234567D")
    assert out == {"proxy": "S****567D", "proxy_type": "nric", "valid_format": True, "registered": True,
                   "registered_name": "LO** SI** YI*"}
    bad = lookup_paynow(bank, "S1234567A")
    assert bad["valid_format"] is False and bad["registered"] is False and "S1234567A" not in json.dumps(bad)
    assert lookup_paynow(bank, "Alice.Wong@VPAY")["registered"] is True          # VPAs are case-insensitive


# ---------- 2. PayNow through the pipeline ----------

@pytest.mark.parametrize("text, masked, name", [
    ("PayNow 20 to S1234567D", "NRIC/FIN S****567D", "LO** SI** YI*"),
    ("paynow 15 to 53348812W", "UEN 53348812W", "KOPI CORNER (SOLE PROP.)"),
    ("paynow 30 to alice.wong@vpay", "VPA alice.wong@vpay", "AL*** WO**"),
    ("paynow 12 to G5501239W", "NRIC/FIN G****239W", "HE** JO*****"),
])
def test_each_proxy_type_drafts_with_masked_registered_name(orc, text, masked, name):
    s = orc.start(text)
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    (d,) = s.drafts
    assert (d.action, d.rail, d.payee_account_masked, d.payee_display) == ("paynow", "PayNow", masked, f"{name} (PayNow)")
    assert s.view()["confirmation"][0]["to_account"] == masked


def test_bad_checksum_asks_again_and_drafts_nothing(bank):
    _, drafts, (q,) = parse("paynow 20 to S1234567A", bank)
    assert not drafts and q.field == "payee" and "check letter" in q.question and q.options == []


def test_unregistered_vpa_and_bad_vpa_bank_are_asked_again(bank):
    _, _, (q,) = parse("paynow 20 to nobody@vpay", bank)
    assert "isn't registered" in q.question and "VPA nobody@vpay" in q.question
    _, _, (q,) = parse("paynow 20 to bob@fakebank", bank)
    assert q.question == paynow.PROBLEM["vpa"]


@pytest.mark.parametrize("text", ["paynow 20 to prize.claims@vpay", "paynow 20 to S7742019C", "paynow 20 to 202233871M"])
def test_scam_flagged_proxies_of_every_type_are_blocked(orc, text):
    s = orc.start(text)
    assert s.state == SessionState.BLOCKED and "flagged in scam reports" in s.freeze_reasons[0]


def test_validator_proxy_format_rule_fails_on_a_bad_checksum(orc, bank):
    s = orc.start("PayNow 20 to S1234567D")
    bad = s.drafts[0].model_copy(update={"payee_id": "PN-S1234567A"})
    r = validate(["PayNow 20 to S1234567A"], [bad], bank)
    assert any(c.name == "proxy_format" and not c.passed for c in r.checks)


# ---------- 3. NRIC/FIN masking ----------

def test_nric_never_appears_in_the_audit_log_view_or_events(orc):
    s = orc.start("PayNow 20 to S1234567D")
    assert s.state == SessionState.AWAITING_CONFIRMATION
    assert "S1234567D" not in json.dumps(orc.audit.entries())
    assert orc.audit.verify()["ok"]
    view = s.view()
    assert "S1234567D" in view["payload_canonical"]              # the signed bytes stay exact
    rest = {k: v for k, v in view.items() if k != "payload_canonical"}
    assert "S1234567D" not in json.dumps(rest) and "S****567D" in view["transcript"]
    events = orc.events.events_after(s.session_id, 0)
    assert any(e["event"] == "drafts_ready" for e in events)
    for e in events:
        data = {k: v for k, v in e["data"].items() if k != "payload_canonical"}
        assert "S1234567D" not in json.dumps(data), e["event"]


def test_gateway_still_executes_the_unmasked_payload(orc, device):
    s = orc.start("PayNow 20 to S1234567D")
    result = submit(orc, device, s)
    assert result["accepted"] and result["receipts"][0]["to"] == "NRIC/FIN S****567D"


# ---------- 4. unknown payee: Add as new payee / Pay by PayNow ----------

def test_unknown_person_gets_the_number_card(bank):
    _, _, (q,) = parse("send 300 to alice wong", bank)
    assert q.clarification_id == "c0-payee" and q.kind == "number_card" and q.options == []
    assert "Alice Wong" in q.question and q.alert == "Alice Wong isn't one of your saved payees."


def test_pay_by_paynow_then_typed_proxy_drafts_a_paynow(orc):
    s = orc.start("send 40 to bob")
    s = orc.answer(s.session_id, {"c0-payee": PAYNOW_OPTION})
    (q,) = s.clarifications
    assert q.clarification_id == "c0-proxy" and "VPA" in q.question
    s = orc.answer_text(s.session_id, "c0-proxy", "S1234567D")
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    (d,) = s.drafts
    assert (d.action, d.payee_id, d.amount) == ("paynow", "PN-S1234567D", 40.0)


def test_pay_by_paynow_with_a_bad_proxy_asks_again(orc):
    s = orc.start("send 40 to bob")
    s = orc.answer(s.session_id, {"c0-payee": PAYNOW_OPTION})
    s = orc.answer_text(s.session_id, "c0-proxy", "S1234567A")
    assert s.state == SessionState.NEEDS_CLARIFICATION and "check letter" in s.clarifications[0].question


def test_add_as_new_payee_turns_the_payment_into_an_add_only(orc, device):
    s = orc.start("send 300 to alice wong")
    s = orc.answer(s.session_id, {"c0-payee": ADD_PAYEE_OPTION})
    (q,) = s.clarifications                                          # F4: the Save payee card, with nothing to pay yet
    assert q.clarification_id == "c0-savecard" and q.kind == "save_card" and q.name == "Alice Wong" and q.card["with_payment"] is False
    card = json.dumps({"name": "Alice Wong", "method": "bank", "bank": "Harbour Bank", "account": "123-456-7890"})
    s = orc.answer(s.session_id, {"c0-savecard": card})
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    (d,) = s.drafts                                                  # no payment: add only (owner decision)
    assert (d.action, d.amount, d.rail) == ("add_payee", 0.0, "Payee setup")
    assert d.new_payee == {"name": "Alice Wong", "method": "bank", "bank": "Harbour Bank", "account": "1234567890"}
    assert "Nothing will be paid to Alice Wong" in s.message
    assert s.risk.level == "step_up" and json.loads(s.payload_canonical)["drafts"][0]["amount"] == "0.00"


def test_the_card_asks_for_the_bank_when_it_is_missing(orc):
    s = orc.start("send 300 to alice wong")
    s = orc.answer(s.session_id, {"c0-payee": ADD_PAYEE_OPTION})
    card = {"name": "Alice Wong", "method": "bank", "account": "1234567890"}
    s = orc.answer(s.session_id, {"c0-savecard": json.dumps(card)})
    assert s.clarifications[0].card["problems"] == {"bank": "Choose a bank."}
    s = orc.answer(s.session_id, {"c0-savecard": json.dumps({**card, "bank": "Lion City Bank"})})
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    assert s.drafts[0].new_payee["bank"] == "Lion City Bank"


# ---------- 5. near-miss names ----------

def test_edit_distance():
    assert edit_distance("jaden", "jayden") == 1 and edit_distance("jhon", "john") == 2 and edit_distance("", "abc") == 3
    assert near_distance("jaden", ["jayden"]) == 1
    assert near_distance("bob", ["bobby"]) is None                       # too short to guess
    assert near_distance("priya", ["priya"]) is None                     # exact is not a near miss
    assert near_distance("alexander", ["priya nair"]) is None


@pytest.mark.parametrize("text, name, option", [
    ("send 50 to priyah", "Priya Nair", "Priya Nair (Lion City Bank ****4417)"),
    ("send 45 to markus", "Marcus Ong", "Marcus Ong (VoicePay ****2864)"),
    ("pay sara chua 200", "Sarah Chua", "Sarah Chua (Harbour Bank ****9031)"),
])
def test_near_miss_is_a_chip_on_the_number_card(bank, text, name, option):
    _, drafts, (q,) = parse(text, bank)
    assert not drafts and q.field == "pay_number" and q.kind == "number_card" and "isn't one of your saved payees" in q.alert
    assert q.options == [option]


def test_near_miss_bill_offers_the_biller_but_not_add_payee(bank):
    _, _, (q,) = parse("pay the singtle bill 65", bank)
    assert "Did you mean Singtel?" in q.question and q.options == ["Singtel (Biller Acct 1-77420)"]


def test_picking_the_suggestion_drafts_to_that_payee_and_passes_both_checks(orc):
    s = orc.start("send 50 to priyah")
    s = orc.answer(s.session_id, {"c0-payee": s.clarifications[0].options[0]})
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    assert (s.drafts[0].payee_id, s.drafts[0].amount) == ("P-PRIYA", 50.0)


def test_near_miss_can_still_add_a_new_payee(orc):
    s = orc.start("send 50 to priyah")
    s = orc.answer(s.session_id, {"c0-payee": ADD_PAYEE_OPTION})
    assert s.clarifications[0].clarification_id == "c0-savecard" and s.clarifications[0].name == "Priyah"


def test_no_near_miss_for_an_unrelated_name(bank):
    _, _, (q,) = parse("send 100 to bartholomew", bank)
    assert "Did you mean" not in q.question and q.options == [] and q.kind == "number_card"


# ---------- 6. add_payee: parse, resolve, validate ----------

@pytest.mark.parametrize("text, new", [
    ("Add Alice Wong, Harbour Bank 123-456-7890, as a new payee", {"name": "Alice Wong", "method": "bank", "bank": "Harbour Bank", "account": "1234567890"}),
    ("add a new payee called mei tan with paynow 9123 4567", {"name": "Mei Tan", "method": "paynow", "bank": "PayNow", "proxy": "91234567"}),
    ("save kopi corner as a payee, UEN 53348812W", {"name": "Kopi Corner", "method": "paynow", "bank": "PayNow", "proxy": "53348812W"}),
    ("add rahul kumar as a payee by paynow T0312847J", {"name": "Rahul Kumar", "method": "paynow", "bank": "PayNow", "proxy": "T0312847J"}),
])
def test_add_payee_drafts(bank, text, new):
    r, drafts, questions = parse(text, bank)
    assert not questions, questions
    (d,) = drafts
    assert d.action == "add_payee" and d.new_payee == new and d.payee_id.startswith("P-N-") and d.amount == 0
    assert "S1234567D" not in d.payee_account_masked


def test_add_payee_with_nric_is_masked_on_screen(bank):
    _, (d,), _ = parse("add rahul kumar as a payee by paynow T0312847J", bank)
    assert d.payee_account_masked == "NRIC/FIN T****847J"


@pytest.mark.parametrize("text, words", [
    ("add alice wong as a payee", "Which bank and account number"),
    ("add alice wong as a payee, harbour bank 12345", "8 to 14 digits"),
    ("add mum as a new payee, lion city 12345678", "already have a saved payee"),
    ("add bob as a payee by paynow S1234567A", "check letter"),
    ("add bob as a payee by paynow nobody@vpay", "isn't registered"),
])
def test_add_payee_asks_for_what_is_missing_or_wrong(bank, text, words):
    _, drafts, (q,) = parse(text, bank)                      # F4: the Save payee card, with the reason above it
    assert not drafts and q.clarification_id == "c0-savecard" and q.kind == "save_card" and words in (q.alert or "")


def test_add_and_pay_in_one_request_adds_and_pays_others_only(orc):
    s = orc.start("Add Alice Wong, Harbour Bank 123-456-7890, as a new payee. Then pay mum 50")
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    assert [d.action for d in s.drafts] == ["add_payee", "payee_transfer"] and s.risk.level == "step_up"


def _add_draft(orc, text="Add Alice Wong, Harbour Bank 123-456-7890, as a new payee"):
    s = orc.start(text)
    return s, s.drafts[0]


@pytest.mark.parametrize("change, rule", [
    (lambda d: {"new_payee": {**d.new_payee, "name": "Mallory Tan"}, "payee_display": "Mallory Tan"}, "new_payee_name_grounded"),
    (lambda d: {"new_payee": {**d.new_payee, "account": "9999999999"}}, "new_payee_account_grounded"),
    (lambda d: {"new_payee": {**d.new_payee, "bank": "Lion City Bank"}}, "new_payee_bank_grounded"),
    (lambda d: {"new_payee": {**d.new_payee, "bank": "Big Bank"}}, "new_payee_format"),
    (lambda d: {"amount": 500.0}, "new_payee_moves_no_money"),
    (lambda d: {"new_payee": {**d.new_payee, "name": "John Tan"}, "payee_display": "John Tan"}, "new_payee_is_new"),
    (lambda d: {"rail": "FAST"}, "rail_matches_action"),
])
def test_each_new_payee_rule_fails(orc, bank, change, rule):
    s, d = _add_draft(orc)
    r = validate(s.user_words, [d.model_copy(update=change(d))], bank)
    assert not r.passed and any(c.name == rule and not c.passed for c in r.checks), r.checks


def test_new_payee_by_proxy_must_be_said(orc, bank):
    s, d = _add_draft(orc, "add a new payee called mei tan with paynow 9123 4567")
    r = validate(s.user_words, [d.model_copy(update={"new_payee": {**d.new_payee, "proxy": "98765432"}})], bank)
    assert any(c.name == "new_payee_account_grounded" and not c.passed for c in r.checks)


# ---------- 7. blind check ----------

def test_offline_blind_lists_add_payee_items(bank):
    items = OfflineBlindChecker().check("Add Alice Wong, Harbour Bank 123-456-7890, as a new payee").result.items
    assert [(i.kind, i.amount) for i in items] == [("add_payee", None)]
    assert "alice wong" in items[0].payee_words and "1234567890" in items[0].account_words


def test_blind_compare_matches_add_drafts_and_catches_a_changed_account(orc, bank):
    text = "Add Alice Wong, Harbour Bank 123-456-7890, as a new payee"
    s, d = _add_draft(orc, text)
    items = OfflineBlindChecker().check(text).result.items
    assert compare(items, [d], bank) == []
    other = d.model_copy(update={"new_payee": {**d.new_payee, "account": "5555555555"}})
    assert compare(items, [other], bank)


def test_blind_payment_item_never_matches_an_add_draft(orc, bank):
    s, d = _add_draft(orc)
    pay = BlindItem(payee_words="alice wong", amount="300.00", amount_words="300", source_words=None,
                    account_words="1234567890")
    assert compare([pay], [d], bank)


def test_offline_blind_folds_add_option_and_details(bank):
    run = OfflineBlindChecker().check("send 300 to alice wong", [ADD_PAYEE_OPTION, "Harbour Bank 123-456-7890"])
    (item,) = run.result.items
    assert (item.kind, item.amount, item.account_words) == ("add_payee", None, "1234567890")


def test_offline_blind_cannot_tell_which_of_two_payments_to_convert_so_it_freezes(bank):
    run = OfflineBlindChecker().check("send mum 50 and send 300 to alice wong", [ADD_PAYEE_OPTION])
    assert [i.kind for i in run.result.items] == ["payment", "payment", "add_payee"]


def test_vpa_survives_the_offline_blind_split(bank):
    (item,) = OfflineBlindChecker().check("paynow 30 to alice.wong@vpay").result.items
    assert "alice.wong@vpay" in item.payee_words


# ---------- 8. risk and gateway ----------

def test_add_payee_needs_step_up_and_inserts_the_payee(orc, device):
    s = orc.start("Add Alice Wong, Harbour Bank 123-456-7890, as a new payee")
    assert s.risk.level == "step_up" and "needs a one-time code" in s.risk.reasons[0]
    with pytest.raises(GatewayRejected) as e:
        submit(orc, device, s)
    assert e.value.code == "STEP_UP_REQUIRED"
    with read_session(orc.db_path) as db:
        assert not db.exec(select(PayeeRow).where(PayeeRow.added_by == "assistant")).all()
    result = submit(orc, device, s, approve(orc, s))
    (r,) = result["receipts"]
    assert r["status"] == "PAYEE_ADDED" and r["to"] == "Harbour Bank ****7890" and r["amount"] == 0.0
    p = next(p for p in orc.bank().payees if p.added_by == "assistant")
    assert (p.display_name, p.bank, p.account_masked, p.aliases) == ("Alice Wong", "Harbour Bank", "****7890", ["alice wong", "alice"])
    assert orc.get_session(s.session_id).state == SessionState.EXECUTED
    assert orc.customer_view()["payees"][-1]["new"] is True


def test_add_payee_by_paynow_saves_a_payee_paid_on_the_paynow_rail(orc, device):
    s = orc.start("add a new payee called mei tan with paynow 9123 4567")
    submit(orc, device, s, approve(orc, s))
    s = orc.start("send mei tan 20")
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    (d,) = s.drafts
    assert (d.action, d.rail, d.payee_account_masked) == ("payee_transfer", "PayNow", "+65 9123 4567")


def test_scam_flagged_proxy_cannot_be_saved(orc):
    s = orc.start("add a new payee called mei tan with paynow 81112222")
    assert s.state == SessionState.BLOCKED and "can't save it as a payee" in s.freeze_reasons[0]


@pytest.mark.parametrize("amount, state", [("500", SessionState.AWAITING_CONFIRMATION), ("500.01", SessionState.BLOCKED)])
def test_new_payee_cap_at_the_limit_and_one_cent_above(orc, device, amount, state):
    add_alice(orc, device)
    s = orc.start(f"send {amount} to alice wong")
    assert s.state == state, (s.freeze_reasons, s.clarifications)
    if state == SessionState.BLOCKED:
        assert "up to S$500 in their first 24 hours" in s.freeze_reasons[0]
    else:
        assert s.risk.level == "low"          # the seeded-payee >1,000 step-up rule doesn't apply on top


def test_new_payee_cap_counts_what_was_already_paid(orc, device):
    add_alice(orc, device)
    s = orc.start("send 300 to alice wong")
    submit(orc, device, s)
    assert orc.start("send 200 to alice wong").state == SessionState.AWAITING_CONFIRMATION
    assert orc.start("send 200.01 to alice wong").state == SessionState.BLOCKED


def test_new_payee_cap_ends_after_24_hours(orc, device):
    add_alice(orc, device)
    from datetime import timedelta
    with write_session("seed", orc.db_path) as w:
        row = w.exec(select(PayeeRow).where(PayeeRow.added_by == "assistant")).one()
        row.added_at = row.added_at - timedelta(hours=25)
    assert orc.start("send 900 to alice wong").state == SessionState.AWAITING_CONFIRMATION


def test_gateway_re_checks_the_cap_against_the_ledger(orc, device):
    """A payload that was fine when drafted (500.00) is refused if the ledger moved on before it was sent."""
    from dcta.db import TransactionRow, utcnow
    added = add_alice(orc, device)
    pid = added.drafts[0].payee_id
    s = orc.start("send 500 to alice wong")
    assert s.state == SessionState.AWAITING_CONFIRMATION
    with write_session("seed", orc.db_path) as w:      # e.g. another channel paid Alice 1 cent meanwhile
        w.add(TransactionRow(id="TXN-ELSEWHERE", customer_id="CUST-0001", source_account_id="A-MULTI", payee_id=pid,
                             payee_display="Alice Wong", payee_account_masked="Harbour Bank ****7890", amount_cents=1,
                             rail="FAST", session_id="S-other", created_at=utcnow()))
    with pytest.raises(GatewayRejected) as e:
        submit(orc, device, s)
    assert e.value.code == "BLOCKED" and "first 24 hours" in e.value.message


def _forged_add(orc, s, **change):
    """Re-sign the session's payload with a changed add_payee draft (gateway check 10 is what must catch it)."""
    p = json.loads(s.payload_canonical)
    p["drafts"][0].update(change)
    if "new_payee" in change:
        p["drafts"][0]["payee_account_masked"] = change.get("payee_account_masked", p["drafts"][0]["payee_account_masked"])
    return canonical(p)


@pytest.mark.parametrize("change", [
    {"payee_id": "P-MUM"},                                                  # not a new id (and exists)
    {"new_payee": {"name": "Alice Wong", "bank": "Big Bank", "account": "1234567890"}},
    {"new_payee": {"name": "Alice Wong", "bank": "Harbour Bank", "account": "12"}},
    {"new_payee": {"name": "John Tan", "bank": "Harbour Bank", "account": "1234567890"}, "payee_display": "John Tan"},
    {"payee_account_masked": "Harbour Bank ****0000"},                     # shown details differ from what is saved
])
def test_gateway_rejects_bad_new_payees(orc, device, change):
    s = orc.start("Add Alice Wong, Harbour Bank 123-456-7890, as a new payee")
    pc = _forged_add(orc, s, **change)
    orc.gateway.is_validated = lambda _pc: True            # isolate check 10 from check 7
    with pytest.raises(GatewayRejected) as e:
        submit(orc, device, s, approve(orc, s, pc), payload=pc)
    assert e.value.code == "BAD_PAYEE", e.value
    with read_session(orc.db_path) as db:
        assert not db.exec(select(PayeeRow).where(PayeeRow.added_by == "assistant")).all()


def test_gateway_rejects_a_reused_new_payee_id(orc, device):
    done = add_alice(orc, device)
    used = done.drafts[0].payee_id
    s = orc.start("Add Bob Lee, Lion City Bank 9876543210, as a new payee")
    pc = _forged_add(orc, s, payee_id=used)
    orc.gateway.is_validated = lambda _pc: True
    with pytest.raises(GatewayRejected) as e:
        submit(orc, device, s, approve(orc, s, pc), payload=pc)
    assert e.value.code == "BAD_PAYEE"


@pytest.mark.parametrize("action, amount", [("add_payee", "5.00"), ("payee_transfer", "0.00")])
def test_gateway_amount_must_be_zero_exactly_for_add_payee(orc, device, action, amount):
    s = orc.start("Add Alice Wong, Harbour Bank 123-456-7890, as a new payee")
    p = json.loads(s.payload_canonical)
    p["drafts"][0].update(action=action, amount=amount)
    with pytest.raises(GatewayRejected) as e:
        submit(orc, device, s, payload=canonical(p))
    assert e.value.code == "MALFORMED"


def test_gateway_cannot_update_or_delete_payees(orc):
    from sqlalchemy.exc import DatabaseError
    with pytest.raises(DatabaseError):
        with write_session("gateway", orc.db_path) as w:
            w.exec(select(PayeeRow)).first().display_name = "Hacked"
    with pytest.raises(DatabaseError):
        with write_session("gateway", orc.db_path) as w:
            w.delete(w.exec(select(PayeeRow)).first())


# ---------- 9. Claude parser path (mocked) ----------

def test_claude_parser_add_payee_output_reaches_confirmation(tmp_path):
    result = ParseResult(intents=[ParsedIntent(action="add_payee", payee_name="Alice Wong", amount=None, amount_text="",
                                               new_payee_bank="Harbour Bank", new_payee_account="123-456-7890")])
    final = NS(stop_reason="end_turn", content=[NS(type="text", text=result.model_dump_json())], parsed_output=result,
               model="claude-opus-5-5", stop_details=None,
               usage=NS(input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0, iterations=None))
    client = NS(beta=NS(messages=NS(parse=lambda **kw: final)))
    orc = Orchestrator(db_path=tmp_path / "c.db", parser=ClaudeParser(client=client))
    s = orc.start("Add Alice Wong, Harbour Bank 123-456-7890, as a new payee")
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    assert s.drafts[0].new_payee == {"name": "Alice Wong", "method": "bank", "bank": "Harbour Bank", "account": "1234567890"}


def test_claude_parser_cannot_invent_an_account(tmp_path):
    result = ParseResult(intents=[ParsedIntent(action="add_payee", payee_name="Alice Wong", amount=None, amount_text="",
                                               new_payee_bank="Harbour Bank", new_payee_account="555-000-1111")])
    final = NS(stop_reason="end_turn", content=[], parsed_output=result, model="claude-opus-5-5", stop_details=None,
               usage=NS(input_tokens=1, output_tokens=1, cache_read_input_tokens=0, cache_creation_input_tokens=0, iterations=None))
    orc = Orchestrator(db_path=tmp_path / "c.db", parser=ClaudeParser(client=NS(beta=NS(messages=NS(parse=lambda **kw: final)))))
    s = orc.start("Add Alice Wong, Harbour Bank 123-456-7890, as a new payee")
    assert s.state == SessionState.FROZEN and "new_payee_account_grounded" in s.failed_checks
