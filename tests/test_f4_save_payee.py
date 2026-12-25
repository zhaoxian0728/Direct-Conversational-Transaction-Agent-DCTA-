"""F4: the Save payee card (PayNow / Bank / Card / Bill), save + pay in one signed payload, and the gateway rules
around it. All offline."""
import json
import os
import sqlite3

import pytest
from sqlmodel import col, select

os.environ.setdefault("DCTA_PARSER", "rules")

from backend.bank.gateway import GatewayRejected  # noqa: E402
from backend.bank.new_payee import card_field_problems, card_problem, details_problem, luhn_ok, normalise_card_values, payee_fields  # noqa: E402
from backend.bank.queries import load  # noqa: E402
from backend.bank.signing import MockDevice, build_payload, canonical  # noqa: E402
from backend.pipeline.offline.parser import RuleParser  # noqa: E402
from backend.pipeline.orchestrator import Orchestrator  # noqa: E402
from backend.pipeline.resolver import save_yes  # noqa: E402
from backend.pipeline.validation.validator import validate  # noqa: E402
from backend.shared.db import AccountRow, PayeeRow, TransactionRow, read_session, write_session  # noqa: E402
from backend.shared.models import SessionState, TransactionDraft  # noqa: E402
from backend.shared.paynow import mask_deep  # noqa: E402

CARD_NO = "4111111111111111"            # passes Luhn
MOBILE = {"name": "Jayden", "method": "paynow", "proxy": "91234567", "proxy_kind": "mobile"}
BANK = {"name": "Jayden", "method": "bank", "bank": "Harbour Bank", "account": "201-55318-7"}
CARD = {"name": "Visa Jay", "method": "card", "bank": "Harbour Bank", "card_number": "4111 1111 1111 1111"}
BILL = {"name": "Singtel Two", "method": "bill", "biller_id": "BL-SINGTEL", "ref": "1-77420"}


@pytest.fixture
def orc(tmp_path):
    return Orchestrator(db_path=tmp_path / "f4.db", parser=RuleParser())


@pytest.fixture
def device(orc):
    d = MockDevice()
    orc.gateway.enrol(d.device_id, d.public_key_b64())
    return d


@pytest.fixture
def billers(orc):
    return orc.bank().billers


def to_card(orc, text="send jayden 50", number="9123 4567"):
    """Request -> number card -> 'Yes, save': the session now shows the Save payee card."""
    s = orc.start(text)
    if s.clarifications and s.clarifications[0].kind == "number_card":
        s = orc.answer(s.session_id, {"c0-number": number})
    return orc.answer(s.session_id, {"c0-save": save_yes("Jayden")})


def save_and_pay(orc, card, text="send jayden 50", number="9123 4567"):
    s = to_card(orc, text, number)
    assert [c.kind for c in s.clarifications] == ["save_card"]
    return orc.answer(s.session_id, {"c0-savecard": json.dumps(card)})


def submit(orc, device, s, token=None, pc=None):
    pc = pc or s.payload_canonical
    return orc.gateway.submit({"payload_canonical": pc, "signature": device.sign(pc, True),
                               "device_id": device.device_id, "step_up_token": token})


def approve(orc, s, pc=None):
    return orc.gateway.issue_approval(s.session_id, orc.otp.send(s.session_id), pc or s.payload_canonical)


def payee_row(orc, pid):
    with read_session(orc.db_path) as db:
        return db.get(PayeeRow, ("CUST-0001", pid))


def balance(orc, acct="A-MULTI"):
    return orc.balances[acct] if acct in orc.balances else next(iter(orc.balances.values()))


# ---------- directory ----------

def test_biller_directory_is_seeded_with_neutral_names(orc, billers):
    assert {"Singtel", "SP Group", "Town Council"} <= {b["name"] for b in billers.values()} and len(billers) >= 8
    for b in billers.values():
        import re
        assert re.fullmatch(b["ref_format"], b["example"])
    low = " ".join(b["name"].lower() for b in billers.values())
    assert not any(w in low for w in ("dbs", "posb", "digibank", "ocbc", "uob"))


# ---------- required fields per method, formats ----------

@pytest.mark.parametrize("values, field", [
    ({"method": "paynow", "proxy": "91234567"}, "name"),
    ({"name": "J", "method": "paynow"}, "proxy"),
    ({"name": "J", "method": "bank", "account": "12345678"}, "bank"),
    ({"name": "J", "method": "bank", "bank": "Harbour Bank"}, "account"),
    ({"name": "J", "method": "card", "card_number": CARD_NO}, "bank"),
    ({"name": "J", "method": "card", "bank": "Harbour Bank"}, "card_number"),
    ({"name": "J", "method": "bill", "ref": "1-77420"}, "biller_id"),
    ({"name": "J", "method": "bill", "biller_id": "BL-SINGTEL"}, "ref"),
    ({"name": "J"}, "method"),
])
def test_each_method_requires_its_own_fields(values, field, billers):
    assert field in card_field_problems(values, billers)


def test_name_and_paynow_mobile_alone_is_valid(billers):
    assert card_field_problems({"name": "Jayden", "method": "paynow", "proxy": "+65 9123 4567"}, billers) == {}


def test_inline_messages_match_the_mockups(billers):
    assert card_field_problems({"name": "", "method": "paynow", "proxy": "91234567"}, billers)["name"] == \
        "Add a name so you can pay them by voice later."
    assert card_field_problems({"name": "J", "method": "paynow", "proxy": "+65 9123 456", "proxy_kind": "mobile"}, billers)["proxy"] == \
        "Singapore mobile numbers have 8 digits and start with 8 or 9."


def test_hidden_methods_fields_are_ignored(billers):
    messy = {**MOBILE, "bank": "Nowhere Bank", "account": "12", "card_number": "1", "biller_id": "x", "ref": "y"}
    np = normalise_card_values(messy)
    assert np == {"name": "Jayden", "method": "paynow", "bank": "PayNow", "proxy": "91234567"}
    assert card_field_problems(messy, billers) == {}


@pytest.mark.parametrize("bad", ["4111 1111 1111 1112", "1234", "abcd 1111 1111 1111", "4111-1111-1111-111"])
def test_luhn_and_shape_rejections(bad):
    assert card_problem(bad)


def test_luhn():
    assert luhn_ok(CARD_NO) and not luhn_ok("4111111111111112")


@pytest.mark.parametrize("proxy", ["S1234567A", "12345678", "9123456", "T00XX000Z"])
def test_paynow_checksum_and_format_rejections(proxy, billers):
    assert card_field_problems({"name": "J", "method": "paynow", "proxy": proxy}, billers).get("proxy")


@pytest.mark.parametrize("ref", ["1-7742", "TC-104882", "abc", "1-77420-1", "1" * 25])
def test_bill_reference_format_per_biller(ref, billers):
    assert card_field_problems({"name": "J", "method": "bill", "biller_id": "BL-SINGTEL", "ref": ref}, billers).get("ref")


def test_gateway_details_rejects_extra_fields_and_unknown_method(billers):
    base = normalise_card_values(BANK)
    assert details_problem(base, billers) is None
    assert "don't belong" in details_problem({**base, "card_number": CARD_NO}, billers)
    assert "unknown method" in details_problem({**base, "method": "crypto"}, billers)
    assert details_problem(normalise_card_values(BILL), None) == "biller directory unavailable"


def test_card_is_stored_as_last_four_only(billers):
    f = payee_fields(normalise_card_values(CARD), billers)
    assert f == {"kind": "card", "bank": "Harbour Bank", "account_masked": "Card ****1111"}
    assert "4111111111111111" not in json.dumps(f)


# ---------- the Save payee card in the flow ----------

def test_yes_shows_the_save_payee_card_prefilled(orc):
    s = to_card(orc)
    (c,) = s.clarifications
    assert (c.kind, c.field, c.clarification_id) == ("save_card", "save_card", "c0-savecard")
    assert c.card["values"]["name"] == "Jayden" and c.card["values"]["method"] == "paynow"
    assert c.card["origins"]["name"] == "said" and c.card["origins"]["proxy"] == "typed" and c.card["with_payment"] is True


def test_card_with_problems_asks_again_with_messages(orc):
    s = to_card(orc)
    s = orc.answer(s.session_id, {"c0-savecard": json.dumps({**MOBILE, "name": ""})})
    assert s.state == SessionState.NEEDS_CLARIFICATION
    assert s.clarifications[0].card["problems"]["name"] == "Add a name so you can pay them by voice later."


def test_unregistered_paynow_number_on_the_card_is_refused(orc):
    s = to_card(orc)
    s = orc.answer(s.session_id, {"c0-savecard": json.dumps({**MOBILE, "proxy": "91234568"})})
    assert "couldn't find this number on PayNow" in s.clarifications[0].card["problems"]["proxy"]


def test_saved_name_is_refused_on_the_card(orc):
    s = to_card(orc)
    s = orc.answer(s.session_id, {"c0-savecard": json.dumps({**MOBILE, "name": "John Tan"})})
    assert "already have a saved payee" in s.clarifications[0].card["problems"]["name"]


def test_save_and_pay_makes_one_payload_with_two_drafts_in_order(orc):
    s = save_and_pay(orc, MOBILE)
    assert s.state == SessionState.AWAITING_CONFIRMATION, (s.freeze_reasons, s.failed_checks)
    add, pay = s.drafts
    assert (add.action, pay.action, pay.rail, pay.amount) == ("add_payee", "payee_transfer", "PayNow", 50.0)
    assert add.payee_id == pay.payee_id and add.payee_id.startswith("P-N-")
    assert pay.payee_account_masked == add.payee_account_masked == "+65 9123 4567"
    assert s.risk.level == "step_up"
    drafts = json.loads(s.payload_canonical)["drafts"]
    assert [d["action"] for d in drafts] == ["add_payee", "payee_transfer"]
    assert [d["amount"] for d in drafts] == ["0.00", "50.00"]


@pytest.mark.parametrize("card, kind, action, rail, masked", [
    (MOBILE, "person", "payee_transfer", "PayNow", "+65 9123 4567"),
    (BANK, "person", "payee_transfer", "FAST", "Harbour Bank ****3187"),
    ({**BANK, "bank": "VoicePay"}, "person", "payee_transfer", "Internal", "VoicePay ****3187"),
    (CARD, "card", "card_payment", "Card payment", "Harbour Bank card ****1111"),
    (BILL, "biller", "bill_payment", "Bill payment", "Acct 1-77420"),
])
def test_every_method_saves_and_pays_end_to_end(orc, device, card, kind, action, rail, masked):
    before = sum(orc.balances.values())
    s = save_and_pay(orc, card)
    assert s.state == SessionState.AWAITING_CONFIRMATION, (s.freeze_reasons, s.failed_checks)
    assert s.drafts[1].action == action and s.drafts[1].rail == rail and s.drafts[1].payee_account_masked == masked
    out = submit(orc, device, s, approve(orc, s))
    assert out["accepted"]
    row = payee_row(orc, s.drafts[0].payee_id)
    assert row.kind == kind and row.added_by == "assistant" and row.display_name == card["name"].title() or row.display_name
    assert sum(orc.balances.values()) == before - 5000 / 100
    with read_session(orc.db_path) as db:
        t = db.exec(select(TransactionRow).where(col(TransactionRow.payee_id) == row.id)).one()
    assert t.amount_cents == 5000 and t.rail == rail


def test_card_number_is_never_stored_or_shown(orc, device):
    s = save_and_pay(orc, CARD)
    shown = json.dumps(s.view())
    assert CARD_NO not in mask_deep(shown) and "****1111" in shown
    assert CARD_NO in s.payload_canonical                       # the signed bytes keep it: the gateway re-checks Luhn
    submit(orc, device, s, approve(orc, s))
    con = sqlite3.connect(orc.db_path)
    try:
        for (table,) in con.execute("select name from sqlite_master where type='table'"):
            for row in con.execute(f"select * from {table}"):
                assert CARD_NO not in json.dumps(row, default=str), table
    finally:
        con.close()


def test_bill_payee_keeps_its_reference_and_format(orc, device):
    s = save_and_pay(orc, BILL)
    submit(orc, device, s, approve(orc, s))
    row = payee_row(orc, s.drafts[0].payee_id)
    assert (row.kind, row.bank, row.bill_ref, row.bill_ref_format) == ("biller", "Biller", "1-77420", r"^\d-\d{5}$")


def test_explicit_add_only_request_still_works_without_a_payment(orc, device):
    s = orc.start("add jayden as a payee 9123 4567")
    assert s.state == SessionState.AWAITING_CONFIRMATION, (s.message, s.freeze_reasons)
    assert [d.action for d in s.drafts] == ["add_payee"] and s.drafts[0].new_payee["method"] == "paynow"
    assert submit(orc, device, s, approve(orc, s))["accepted"]


def test_explicit_add_with_missing_details_uses_the_same_card_without_payment(orc, device):
    s = orc.start("add jayden as a payee")
    (c,) = s.clarifications
    assert c.kind == "save_card" and c.card["with_payment"] is False and c.card["values"]["name"] == "Jayden"
    s = orc.answer(s.session_id, {"c0-savecard": json.dumps(BANK)})
    assert s.state == SessionState.AWAITING_CONFIRMATION, (s.message, s.freeze_reasons, s.failed_checks)
    assert [d.action for d in s.drafts] == ["add_payee"]
    assert submit(orc, device, s, approve(orc, s))["accepted"]


# ---------- gateway ----------

def crafted(orc, device, drafts, token="auto", session_id="ses_craft"):
    """Sign an arbitrary draft list (validation is bypassed to reach the gateway's own checks)."""
    orc.gateway.is_validated = lambda pc: True
    pc = canonical(build_payload(session_id, "CUST-0001", [d if isinstance(d, dict) else d.model_dump() for d in drafts], True))
    if token == "auto":
        token = orc.gateway.issue_approval(session_id, orc.otp.send(session_id), pc)
    return pc, token


def base_drafts(orc):
    s = save_and_pay(orc, MOBILE)
    return [d.model_dump() for d in s.drafts], s


def go(orc, device, pc, token):
    return orc.gateway.submit({"payload_canonical": pc, "signature": device.sign(pc, True), "device_id": device.device_id,
                               "step_up_token": token})


def test_gateway_rejects_payment_to_new_payee_without_add_draft(orc, device):
    drafts, _ = base_drafts(orc)
    pc, tok = crafted(orc, device, [drafts[1]])
    with pytest.raises(GatewayRejected) as e:
        go(orc, device, pc, tok)
    assert e.value.code == "BAD_PAYEE" and "isn't saved" in e.value.message


def test_gateway_rejects_payment_before_its_add_draft(orc, device):
    drafts, _ = base_drafts(orc)
    pc, tok = crafted(orc, device, [drafts[1], drafts[0]])
    with pytest.raises(GatewayRejected) as e:
        go(orc, device, pc, tok)
    assert e.value.code == "BAD_PAYEE"


def test_gateway_rejects_pay_to_new_payee_without_step_up(orc, device):
    drafts, _ = base_drafts(orc)
    pc, _tok = crafted(orc, device, drafts, token=None)
    with pytest.raises(GatewayRejected) as e:
        go(orc, device, pc, None)
    assert e.value.code == "STEP_UP_REQUIRED"
    assert payee_row(orc, drafts[0]["payee_id"]) is None


def test_gateway_rejects_wrong_rail_action_or_details_for_the_new_payee(orc, device):
    drafts, _ = base_drafts(orc)
    for change in ({"rail": "FAST"}, {"action": "bill_payment", "rail": "Bill payment"},
                   {"payee_account_masked": "+65 9999 9999"}, {"payee_display": "Someone Else"}):
        pay = {**drafts[1], **change}
        pc, tok = crafted(orc, device, [drafts[0], pay], session_id=f"ses_{len(str(change))}")
        with pytest.raises(GatewayRejected) as e:
            go(orc, device, pc, tok)
        assert e.value.code == "BAD_PAYEE", change


def test_gateway_rejects_extra_fields_on_the_new_payee(orc, device):
    drafts, _ = base_drafts(orc)
    add = {**drafts[0], "new_payee": {**drafts[0]["new_payee"], "card_number": CARD_NO}}
    pc, tok = crafted(orc, device, [add, drafts[1]])
    with pytest.raises(GatewayRejected) as e:
        go(orc, device, pc, tok)
    assert e.value.code == "BAD_PAYEE" and "don't belong" in e.value.message


@pytest.mark.parametrize("amount, ok", [("500.00", True), ("500.01", False)])
def test_cap_on_the_new_payee_in_the_same_payload(orc, device, amount, ok):
    drafts, _ = base_drafts(orc)
    pay = {**drafts[1], "amount": amount}
    pc, tok = crafted(orc, device, [drafts[0], pay], session_id=f"ses_cap{amount}")
    if ok:
        assert go(orc, device, pc, tok)["accepted"]
    else:
        with pytest.raises(GatewayRejected) as e:
            go(orc, device, pc, tok)
        assert e.value.code == "BLOCKED" and "new payee" in e.value.message
        assert payee_row(orc, drafts[0]["payee_id"]) is None


def test_failure_after_the_insert_rolls_back_both(orc, device, monkeypatch):
    s = save_and_pay(orc, MOBILE)
    tok = approve(orc, s)
    before = orc.balances
    from backend.bank import gateway as gw

    def boom(*a, **k):
        raise RuntimeError("payment step failed")
    monkeypatch.setattr(gw, "TransactionRow", boom)
    with pytest.raises(RuntimeError):
        submit(orc, device, s, tok)
    monkeypatch.undo()
    assert payee_row(orc, s.drafts[0].payee_id) is None and orc.balances == before
    with read_session(orc.db_path) as db:
        assert db.exec(select(TransactionRow).where(col(TransactionRow.session_id).is_not(None))).all() == []


def test_replay_of_the_signed_pair_is_refused(orc, device):
    s = save_and_pay(orc, MOBILE)
    tok = approve(orc, s)
    submit(orc, device, s, tok)
    with pytest.raises(GatewayRejected) as e:
        submit(orc, device, s, tok)
    assert e.value.code == "REPLAY"


def test_insufficient_funds_leaves_no_payee(orc, device):
    s = save_and_pay(orc, MOBILE)
    drafts = [d.model_dump() for d in s.drafts]
    with write_session("seed", orc.db_path) as db:
        a = db.get(AccountRow, ("CUST-0001", drafts[1]["source_account_id"]))
        a.balance_cents = 100
    tok = approve(orc, s)
    with pytest.raises(GatewayRejected) as e:
        submit(orc, device, s, tok)
    assert e.value.code == "INSUFFICIENT_FUNDS" and payee_row(orc, drafts[0]["payee_id"]) is None


# ---------- validator ----------

def test_validator_needs_the_add_before_the_payment_and_the_words(orc):
    s = save_and_pay(orc, MOBILE)
    bank = orc.bank()
    ok = validate(s.user_words, s.drafts, bank)
    assert ok.passed, [c.detail for c in ok.checks if not c.passed]
    swapped = validate(s.user_words, [s.drafts[1], s.drafts[0]], bank)
    assert not swapped.passed and "pay_to_new_payee_has_add" in [c.name for c in swapped.checks if not c.passed]
    nowords = validate(["send jayden 50"], s.drafts, bank)
    assert {"new_payee_account_grounded"} <= {c.name for c in nowords.checks if not c.passed}


@pytest.mark.parametrize("card, check", [
    (CARD, "new_payee_account_grounded"), (BILL, "new_payee_biller_grounded"), (BANK, "new_payee_bank_grounded")])
def test_validator_grounds_each_method_in_the_card_words(orc, card, check):
    s = save_and_pay(orc, card)
    assert s.state == SessionState.AWAITING_CONFIRMATION
    rep = validate(s.user_words, s.drafts, orc.bank())
    assert check in [c.name for c in rep.checks] and rep.passed
    other = [w for w in s.user_words if not w.startswith("Payee details")]
    assert not validate(other, s.drafts, orc.bank()).passed


# ---------- edit, risk, page copy ----------

def test_edit_amount_over_cap_shows_the_cap_message(orc):
    from backend.pipeline.editing import EditRejected
    s = save_and_pay(orc, MOBILE)
    with pytest.raises(EditRejected) as e:
        orc.edit_draft(s.session_id, 1, amount="800.00")
    assert "S$500.00" in str(e.value.message) or "S$500.00" in str(e.value)


def test_edit_keeps_the_pair_and_makes_a_new_payload(orc, device):
    s = save_and_pay(orc, MOBILE)
    old = s.payload_canonical
    s = orc.edit_draft(s.session_id, 1, amount="75.00")
    assert s.payload_canonical != old and [d.action for d in s.drafts] == ["add_payee", "payee_transfer"]
    assert s.drafts[1].payee_id == s.drafts[0].payee_id and s.drafts[1].amount == 75.0
    assert submit(orc, device, s, approve(orc, s))["accepted"]


def test_page_has_the_f4_copy():
    from pathlib import Path
    html = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
    for text in ("Save payee", "Only a name and one way to pay", "How do you pay them?", "From what you said", "You typed this",
                 "Heard, please check", "limit for 24 hours", "Is this the right person?", "Check the new payee before we save it.",
                 "One verification saves", "New payee", "Sent, and", "is saved", "Next time just say"):
        assert text in html, text


# ---------- edit from the payee check, API ----------

def test_edit_new_payee_rebuilds_the_pair_and_resets_the_tries(orc, device):
    s = save_and_pay(orc, MOBILE)
    old = s.payload_canonical
    orc.record_biometric(s.session_id, False, device.device_id)
    s = orc.edit_new_payee(s.session_id, {**MOBILE, "name": "Jay Ng"})
    assert s.state == SessionState.AWAITING_CONFIRMATION, (s.message, s.freeze_reasons, s.failed_checks)
    assert s.payload_canonical != old and s.bio_failures == 0
    assert [d.payee_display for d in s.drafts] == ["Jay Ng", "Jay Ng"] and s.drafts[0].payee_id == s.drafts[1].payee_id
    with pytest.raises(GatewayRejected) as e:
        submit(orc, device, s, approve(orc, s), pc=old)
    assert e.value.code in ("NOT_VALIDATED", "STEP_UP_REQUIRED", "BAD_SIGNATURE")
    assert submit(orc, device, s, approve(orc, s))["accepted"]


def test_edit_new_payee_refuses_bad_values_and_changes_nothing(orc):
    from backend.pipeline.editing import EditRejected
    s = save_and_pay(orc, MOBILE)
    pc = s.payload_canonical
    with pytest.raises(EditRejected):
        orc.edit_new_payee(s.session_id, {**MOBILE, "proxy": "+65 9123 456"})
    assert orc.get_session(s.session_id).payload_canonical == pc


def test_payee_check_api(orc):
    from fastapi.testclient import TestClient

    from backend import main as app_module
    app_module.orc = orc
    c = TestClient(app_module.app)
    r = c.post("/api/payee/check", json={"values": {"name": "Jay", "method": "paynow", "proxy": "91234567"}}).json()
    assert r["ok"] and r["registered_name"] and r["display"] == "+65 9123 4567"
    r = c.post("/api/payee/check", json={"values": {"name": "", "method": "card", "bank": "Harbour Bank", "card_number": "4111 1111 1111 1112"}}).json()
    assert not r["ok"] and set(r["problems"]) == {"name", "card_number"}
    assert "4111" not in json.dumps(r)
    me = c.get("/api/customer").json()
    assert "Singtel" in [b["name"] for b in me["billers"]] and "Harbour Bank" in me["banks"]
