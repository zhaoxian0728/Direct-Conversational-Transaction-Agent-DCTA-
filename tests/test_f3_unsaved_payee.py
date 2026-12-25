"""F3: an unsaved payee name gets the number card, "Save X for next time?", and (No) a one-time payment.
Covers the resolver paths, the S$500 / 24 h cap on one-time bank accounts, the validator and gateway checks,
the edit form's number field, the lookup warning, field dictation and the page's fixed copy. All offline."""
import importlib
import json
import os
import re
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from starlette.websockets import WebSocketDisconnect

os.environ.setdefault("DCTA_PARSER", "rules")

from backend import speech  # noqa: E402
from backend.bank.gateway import GatewayRejected  # noqa: E402
from backend.bank.new_payee import BANKS, NOT_ON_PAYNOW, account_payee_id, classify_number, name_differs  # noqa: E402
from backend.bank.signing import MockDevice  # noqa: E402
from backend.pipeline.editing import EditRejected  # noqa: E402
from backend.pipeline.offline.blind_check import OfflineBlindChecker, compare  # noqa: E402
from backend.pipeline.offline.parser import RuleParser  # noqa: E402
from backend.pipeline.orchestrator import Orchestrator  # noqa: E402
from backend.pipeline.resolver import SAVE_NO, converted_to_add, resolve, save_yes  # noqa: E402
from backend.pipeline.validation.validator import validate  # noqa: E402
from backend.shared.db import utcnow  # noqa: E402
from backend.shared.models import SessionState  # noqa: E402
from backend.shared.numbers import words_to_digits  # noqa: E402
from tests.test_m5_speech import AUDIO, FakeStt, factory  # noqa: E402

HTML = (Path(__file__).resolve().parent.parent / "frontend" / "index.html").read_text(encoding="utf-8")
NO = SAVE_NO


FOUND = "Registered to JA**** NG. Check this is the right person before you pay."


@pytest.fixture
def orc(tmp_path):
    return Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser())


@pytest.fixture
def bank(orc):
    return orc.bank()


@pytest.fixture
def device(orc):
    d = MockDevice()
    orc.gateway.enrol(d.device_id, d.public_key_b64())
    return d


def pay_once(orc, text="send jayden 50", number="9123 4567", bank_name=None):
    s = orc.start(text)
    answers = {"c0-number": number}
    if bank_name:
        answers["c0-bank"] = bank_name
    s = orc.answer(s.session_id, answers)
    return orc.answer(s.session_id, {"c0-save": NO})


def account(orc, amount="50", number="1234567890"):
    return pay_once(orc, f"send jayden {amount}", number, "Harbour Bank")


def sign(orc, device, s):
    pc = s.payload_canonical
    return orc.gateway.submit({"payload_canonical": pc, "signature": device.sign(pc, True), "device_id": device.device_id})


# ---------- the questions ----------

def test_unknown_name_without_a_number_gets_the_number_card(orc):
    s = orc.start("send jayden 50")
    (c,) = s.clarifications
    assert (c.kind, c.field, c.clarification_id, c.options) == ("number_card", "pay_number", "c0-payee", [])
    assert c.alert == "Jayden isn't one of your saved payees." and c.name == "Jayden"
    assert s.state == SessionState.NEEDS_CLARIFICATION and not s.drafts


def test_near_misses_are_chips_on_the_card(orc):
    (c,) = orc.start("send johnn 50").clarifications
    assert c.kind == "number_card" and c.options == ["John Tan (VoicePay ****1182)", "John Lim (Harbour Bank ****7730)"]


def test_picking_a_chip_pays_the_saved_payee(orc):
    s = orc.start("send johnn 50")
    s = orc.answer(s.session_id, {"c0-payee": "John Tan (VoicePay ****1182)"})
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    assert (s.drafts[0].payee_id, s.drafts[0].one_time) == ("P-JOHN-TAN", False)


def test_spoken_mobile_skips_the_card_and_asks_only_to_save(orc):
    s = orc.start("send jayden 50 to 9123 4567")
    (c,) = s.clarifications
    assert (c.kind, c.clarification_id, c.options) == ("save_choice", "c0-save", [save_yes("Jayden"), SAVE_NO])
    assert c.info == FOUND and c.question == "Do you want to save Jayden for next time?"


def test_card_number_leads_to_the_save_question(orc):
    s = orc.answer(orc.start("send jayden 50").session_id, {"c0-number": "9123 4567"})
    (c,) = s.clarifications
    assert c.kind == "save_choice" and c.info == FOUND


@pytest.mark.parametrize("number, problem", [
    ("91234568", NOT_ON_PAYNOW),              # well formed, not in the directory
    ("S1234567A", "check letter"),                              # wrong NRIC check letter
    ("abc", "Choose the type"),
    ("1234", "8 to 14 digits"),
])
def test_a_number_that_cannot_be_used_asks_the_card_again(orc, number, problem):
    s = orc.answer(orc.start("send jayden 50").session_id, {"c0-number": number})
    (c,) = s.clarifications
    assert c.kind == "number_card" and problem in c.problem and c.prefill and not s.drafts


def test_an_account_number_with_no_bank_asks_for_the_bank(orc):
    s = orc.answer(orc.start("send jayden 50").session_id, {"c0-number": "1234567890"})
    (c,) = s.clarifications
    assert c.clarification_id == "c0-bank" and c.options == list(BANKS)
    s = orc.answer(s.session_id, {"c0-bank": "Harbour Bank"})
    assert s.clarifications[0].kind == "save_choice" and s.clarifications[0].info is None   # no name lookup for accounts


def test_card_steps_have_their_own_round_cap_and_ambiguity_still_has_its_own(orc):
    s = orc.start("send jayden 50")
    s = orc.answer(s.session_id, {"c0-number": "1234567890"})
    s = orc.answer(s.session_id, {"c0-bank": "Harbour Bank"})
    assert s.state == SessionState.NEEDS_CLARIFICATION and s.clarify_rounds == 0 and s.card_rounds == 3


# ---------- Yes and No ----------

def test_yes_opens_the_save_payee_card_prefilled_with_the_typed_number(orc):
    s = orc.answer(orc.start("send jayden 50").session_id, {"c0-number": "9123 4567"})
    s = orc.answer(s.session_id, {"c0-save": save_yes("Jayden")})
    (c,) = s.clarifications                                            # F4: the card, then save + pay in one payload
    assert c.kind == "save_card" and c.card["values"]["proxy"] == "91234567" and c.card["with_payment"] is True


def test_yes_with_a_bank_account_prefills_the_bank_method(orc):
    s = orc.answer(orc.start("send jayden 50").session_id, {"c0-number": "1234567890", "c0-bank": "Lion City Bank"})
    s = orc.answer(s.session_id, {"c0-save": save_yes("Jayden")})
    v = s.clarifications[0].card["values"]
    assert (v["method"], v["bank"], v["account"]) == ("bank", "Lion City Bank", "1234567890")


def test_converted_to_add_is_only_the_add_as_new_payee_option():
    from backend.pipeline.resolver import ADD_PAYEE_OPTION
    from backend.shared.models import ParsedIntent
    it = ParsedIntent(action="payee_transfer", payee_name="jayden", amount=50, amount_text="50")
    assert converted_to_add([it], {"c0-save": save_yes("Jayden")}) == []          # F4: the payment is kept
    assert converted_to_add([it], {"c0-payee": ADD_PAYEE_OPTION}) == ["Jayden"]
    assert converted_to_add([it], {"c0-save": SAVE_NO}) == []


def test_no_pays_once_by_paynow_with_a_masked_registered_name(orc):
    s = pay_once(orc)
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    (d,) = s.drafts
    assert (d.action, d.rail, d.one_time, d.payee_id) == ("paynow", "PayNow", True, "PN-91234567")
    assert d.payee_display == "Jayden" and d.registered_name == "JA**** NG" and d.recipient == {"proxy": "91234567"}
    assert d.payee_account_masked == "+65 9123 4567" and s.risk.level == "low"
    row = s.view()["confirmation"][0]
    assert row["one_time"] is True and row["registered_name"] == "JA**** NG" and row["to"] == "Jayden"
    assert s.validation.passed and s.blind.passed and not any(f for f in s.freeze_reasons)


def test_no_pays_once_to_a_bank_account_on_the_fast_rail(orc):
    s = account(orc)
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    (d,) = s.drafts
    assert (d.action, d.rail, d.one_time) == ("account_transfer", "FAST", True)
    assert d.payee_id == account_payee_id("Harbour Bank", "1234567890") and re.fullmatch("AC-HB-[0-9a-f]{16}-7890", d.payee_id)
    assert d.payee_account_masked == "Harbour Bank ****7890" and d.payee_display == "Jayden"
    assert d.recipient == {"bank": "Harbour Bank", "account": "1234567890"} and d.registered_name is None
    assert "1234567890" not in json.dumps(s.view()["confirmation"])
    assert s.validation.passed and s.blind.passed


def test_the_name_is_not_a_filler_word_after_the_number(orc):
    # regression: "send a grand to 9123 4567 by PayNow" must not read "by" as a person's name
    s = orc.start("send a grand to 9123 4567 by PayNow")
    assert s.state == SessionState.AWAITING_CONFIRMATION and not s.drafts[0].one_time and s.drafts[0].action == "paynow"


def test_a_voicepay_account_is_on_the_internal_rail(orc):
    s = pay_once(orc, number="1234567890", bank_name="VoicePay")
    assert s.drafts[0].rail == "Internal" and s.drafts[0].payee_account_masked == "VoicePay ****7890"


def test_a_spoken_account_in_the_request_is_kept_with_the_name(orc):
    s = orc.start("send jayden 50 to harbour bank 1234567890")
    (c,) = s.clarifications
    assert c.kind == "save_choice"
    s = orc.answer(s.session_id, {"c0-save": NO})
    assert s.drafts[0].recipient == {"bank": "Harbour Bank", "account": "1234567890"} and s.drafts[0].amount == 50.0


def test_the_one_time_payment_executes_and_is_in_the_ledger(orc, device):
    s = account(orc, "120")
    before = orc.balances
    r = sign(orc, device, s)
    assert r["accepted"] and r["receipts"][0]["payee"] == "Jayden" and r["receipts"][0]["to"] == "Harbour Bank ****7890"
    assert orc.balances["A-MULTI"] == pytest.approx(before["A-MULTI"] - 120)
    assert all(p.display_name != "Jayden" for p in orc.bank().payees)        # nothing is saved


# ---------- the S$500 / 24 h cap per account number ----------

def test_one_cent_below_the_cap_passes(orc):
    assert account(orc, "499.99").state == SessionState.AWAITING_CONFIRMATION


def test_500_exactly_passes_and_one_cent_more_is_blocked(orc):
    assert account(orc, "500").state == SessionState.AWAITING_CONFIRMATION
    s = account(orc, "500.01")
    assert s.state == SessionState.BLOCKED
    assert "A one-time payment account can receive up to S$500 in 24 hours; this would be S$500.01" in s.freeze_reasons[0]


def test_a_second_payment_within_24_hours_counts(orc, device):
    sign(orc, device, account(orc, "300"))
    assert account(orc, "200").state == SessionState.AWAITING_CONFIRMATION        # 500.00 in total
    s = account(orc, "200.01")
    assert s.state == SessionState.BLOCKED and "S$500.01" in s.freeze_reasons[0]


def test_a_payment_older_than_24_hours_does_not_count(orc, device, tmp_path):
    sign(orc, device, account(orc, "300"))
    old = (utcnow() - timedelta(hours=25)).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")
    con = sqlite3.connect(tmp_path / "t.db")
    con.execute("UPDATE transactions SET created_at = ? WHERE payee_id = ?", (old, account_payee_id("Harbour Bank", "1234567890")))
    con.commit()
    con.close()
    assert account(orc, "500").state == SessionState.AWAITING_CONFIRMATION


def test_the_cap_is_per_account_number(orc, device):
    sign(orc, device, account(orc, "500"))
    assert account(orc, "500", "1234567891").state == SessionState.AWAITING_CONFIRMATION
    assert account(orc, "1", "1234567890").state == SessionState.BLOCKED


def test_the_gateway_enforces_the_cap_too(orc, device, tmp_path):
    s = account(orc, "300")
    con = sqlite3.connect(tmp_path / "t.db")     # another payment to the same account lands after this draft was made
    con.execute("INSERT INTO transactions (id, customer_id, source_account_id, payee_id, payee_display, payee_account_masked,"
                " amount_cents, currency, rail, reference, session_id, created_at) VALUES ('TXN-X', 'CUST-0001', 'A-MULTI',"
                " ?, 'Jayden', 'Harbour Bank ****7890', 30000, 'SGD', 'FAST', NULL, 'S-OTHER', ?)",
                (account_payee_id("Harbour Bank", "1234567890"), utcnow().replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")))
    con.commit()
    con.close()
    with pytest.raises(GatewayRejected) as e:
        sign(orc, device, s)
    assert e.value.code == "BLOCKED"


def test_one_time_paynow_has_no_cap(orc):
    assert pay_once(orc, "send jayden 900").state == SessionState.AWAITING_CONFIRMATION     # owner scoped the cap to accounts


# ---------- validator, blind check and gateway ----------

def test_a_one_time_number_the_customer_never_gave_freezes(orc, bank):
    s = account(orc)
    report = validate(["send jayden 50"], s.drafts, bank)            # the number and bank were not in these words
    failed = {c.name for c in report.checks if not c.passed}
    assert {"payee_grounded", "bank_grounded"} <= failed
    paynow = pay_once(orc)
    assert "payee_grounded" in {c.name for c in validate(["send jayden 50"], paynow.drafts, bank).checks if not c.passed}


def test_a_one_time_name_the_customer_never_said_freezes(orc, bank):
    s = pay_once(orc)
    failed = {c.name for c in validate(["send 50 to 9123 4567"], s.drafts, bank).checks if not c.passed}
    assert "one_time_name_grounded" in failed


def test_a_wrong_account_id_fails_validation(orc, bank):
    s = account(orc)
    d = s.drafts[0].model_copy(update={"payee_id": account_payee_id("Harbour Bank", "9999999999")})
    assert "account_id_matches" in {c.name for c in validate(s.user_words, [d], bank).checks if not c.passed}


def test_blind_compare_needs_the_name_the_number_and_the_bank(orc, bank):
    s = account(orc)
    items = OfflineBlindChecker().check(s.user_words[0], s.user_words[1:]).result.items
    assert len(items) == 1 and items[0].amount == "50.00"                  # the account number is not an amount
    assert compare(items, s.drafts, bank) == []
    other = s.drafts[0].model_copy(update={"recipient": {"bank": "Harbour Bank", "account": "5555555555"}})
    assert compare(items, [other], bank)
    wrong_bank = s.drafts[0].model_copy(update={"recipient": {"bank": "Lion City Bank", "account": "1234567890"}})
    assert compare(items, [wrong_bank], bank)


def test_blind_offline_reads_save_yes_as_an_add_and_no_as_nothing():
    chk = OfflineBlindChecker()
    no = chk.check("send jayden 50", ["9123 4567", NO]).result.items
    assert [(i.kind, i.amount) for i in no] == [("payment", "50.00")] and "91234567" in no[0].payee_words.replace(" ", "")
    yes = chk.check("send jayden 50", ["9123 4567", save_yes("Jayden"), "Payee details - Jayden: PayNow 91234567"]).result.items
    assert [(i.kind, i.amount) for i in yes] == [("payment", "50.00"), ("add_payee", None)]     # F4: save and pay


@pytest.mark.parametrize("change", [
    {"recipient": {"bank": "Nowhere Bank", "account": "1234567890"}},
    {"recipient": {"bank": "Harbour Bank", "account": "123"}},
    {"payee_account_masked": "Harbour Bank ****0000"},
    {"rail": "Internal"},
    {"one_time": False},
])
def test_gateway_refuses_a_tampered_account_recipient(orc, bank, change):
    d = account(orc).drafts[0].model_copy(update=change)
    with pytest.raises(GatewayRejected) as e:
        orc.gateway._check_one_time([d], bank)
    assert e.value.code == "BAD_RECIPIENT"


def test_gateway_refuses_a_paynow_recipient_that_does_not_match(orc, bank):
    d = pay_once(orc).drafts[0].model_copy(update={"recipient": {"proxy": "98765432"}})
    with pytest.raises(GatewayRejected) as e:
        orc.gateway._check_one_time([d], bank)
    assert e.value.code == "BAD_RECIPIENT"


def test_a_signed_payload_with_a_tampered_recipient_is_not_accepted(orc, device):
    s = account(orc)
    p = json.loads(s.payload_canonical)
    p["drafts"][0]["recipient"]["account"] = "5555555555"
    from backend.bank.signing import canonical
    pc = canonical(p)
    with pytest.raises(GatewayRejected) as e:
        orc.gateway.submit({"payload_canonical": pc, "signature": device.sign(pc, True), "device_id": device.device_id})
    assert e.value.code == "NOT_VALIDATED"


# ---------- the edit form: the number of a one-time recipient ----------

def test_editing_the_paynow_number_looks_it_up_again_and_makes_a_fresh_payload(orc, device):
    s = pay_once(orc)
    old = json.loads(s.payload_canonical)
    with pytest.raises(EditRejected, match="registered to SI") as e:               # another name: refused until they tick the warning
        orc.edit_draft(s.session_id, 0, recipient="9876 5432", name_ok="9123 4567")
    assert e.value.field == "name_ok"
    s = orc.edit_draft(s.session_id, 0, recipient="9876 5432", name_ok="9876 5432")
    p = json.loads(s.payload_canonical)
    d = p["drafts"][0]
    assert d["payee_id"] == "PN-98765432" and d["recipient"] == {"proxy": "98765432"} and d["registered_name"] == "SI** WE* LI"
    assert d["payee_display"] == "Jayden" and "recipient" in d["edited"] and p["nonce"] != old["nonce"] and s.view()["tries_left"] == 3
    c = next(c for c in s.validation.checks if c.name == "payee_grounded")
    assert c.passed and c.source == "edit"
    assert [e["data"]["field"] for e in orc.audit.entries(s.session_id) if e["event"] == "draft_edited"] == ["recipient"]
    assert sign(orc, device, s)["accepted"]


def test_editing_to_an_unregistered_or_malformed_number_is_refused_and_changes_nothing(orc):
    s = pay_once(orc)
    for value in ("91234568", "S1234567A", "1234"):
        with pytest.raises(EditRejected) as e:
            orc.edit_draft(s.session_id, 0, recipient=value)
        assert e.value.field == "recipient"
    assert orc.get_session(s.session_id).payload_canonical == s.payload_canonical


def test_the_kind_of_number_cannot_change_in_the_form(orc):
    s = pay_once(orc)
    with pytest.raises(EditRejected, match="bank account number"):
        orc.edit_draft(s.session_id, 0, recipient="1234567890", recipient_bank="Harbour Bank")
    a = account(orc)
    with pytest.raises(EditRejected, match="PayNow number"):
        orc.edit_draft(a.session_id, 0, recipient="91234567")


def test_editing_an_account_number_or_bank_changes_the_id_rail_and_cap_key(orc):
    s = account(orc)
    s = orc.edit_draft(s.session_id, 0, recipient="1234567899", recipient_bank="VoicePay")
    d = s.drafts[0]
    assert (d.payee_id, d.rail, d.payee_account_masked) == (account_payee_id("VoicePay", "1234567899"), "Internal", "VoicePay ****7899")
    assert s.validation.passed


def test_the_cap_message_shows_in_the_edit_form_for_a_one_time_account(orc):
    s = account(orc, "100")
    with pytest.raises(EditRejected) as e:
        orc.edit_draft(s.session_id, 0, amount="800")
    assert e.value.field == "amount" and "limit is S$500" in e.value.message and "Jayden" in e.value.message


def test_only_a_one_time_recipient_can_be_edited(orc):
    s = orc.start("send mum 200")
    with pytest.raises(EditRejected, match="one-time"):
        orc.edit_draft(s.session_id, 0, recipient="91234567")


# ---------- number classification, heard digits, the lookup endpoint ----------

@pytest.mark.parametrize("text, kind, ok", [
    ("9123 4567", "mobile", True), ("+65 9123 4567", "mobile", True), ("12345678", "account", True),
    ("123-456-7890", "account", True), ("S1234567D", "nric", True), ("S1234567A", "nric", False),
    ("201912345K", "uen", True), ("alice@vpay", "vpa", True), ("1234", None, False), ("", None, False), ("hello", None, False),
])
def test_classify_number(text, kind, ok):
    r = classify_number(text)
    assert r["type"] == kind and (r["problem"] is None) == ok


@pytest.mark.parametrize("words, digits", [
    ("nine one two three, four five six seven", "91234567"),
    ("nine double two three four five six seven", "92234567"),
    ("triple eight one two three four five", "88812345"),
    ("oh nine one", "091"), ("plus six five nine one two three four five six seven", "+6591234567"),
    ("9123 4567", "91234567"), ("S one two three four five six seven D", "S1234567D"), ("", ""),
])
def test_words_to_digits(words, digits):
    assert words_to_digits(words) == digits


def test_a_name_is_compared_on_the_letters_that_show():
    assert not name_differs("Jayden", "TAN JA**** H**") and name_differs("Jayden", "LIM S** K**")
    assert not name_differs("Wei Ming", "TAN W** M**") and not name_differs("", "TAN J**")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("DCTA_PARSER", "rules")
    monkeypatch.setenv("DCTA_DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("DCTA_AUDIO_DIR", str(tmp_path / "audio"))
    monkeypatch.setenv("DEEPGRAM_API_KEY", "dg-test-key-0000")
    from backend import main as app_module
    importlib.reload(app_module)
    from fastapi.testclient import TestClient
    return TestClient(app_module.app), app_module, tmp_path / "audio"


def check(client, value, name=None):
    return client.post("/api/number/check", json={"value": value, **({"name": name} if name else {})}).json()


def test_number_check_endpoint_looks_the_name_up_and_warns_when_it_does_not_fit(env):
    client, _, _ = env
    ok = check(client, "9123 4567", "Jayden")
    assert ok["ok"] and ok["type"] == "mobile" and ok["registered_name"] == "JA**** NG" and ok["name_warning"] is None
    assert ok["display"] == "+65 9123 4567"
    other = check(client, "98765432", "Jayden")                   # registered to "SI** WE* LI"
    assert other["ok"] and "SI** WE* LI, not Jayden" in other["name_warning"]
    assert not check(client, "91234568")["ok"] and check(client, "91234568")["problem"] == NOT_ON_PAYNOW
    acct = check(client, "1234567890")
    assert acct["ok"] and acct["type"] == "account" and acct["registered_name"] is None and acct["display"] == "Bank account ****7890"
    assert not check(client, "12")["ok"]


def test_number_check_masks_an_nric(env):
    client, _, _ = env
    r = check(client, "S1234567D")
    assert "S1234567D" not in json.dumps(r) and r["type"] == "nric"


def test_edit_endpoint_takes_a_recipient(env):
    client, _, _ = env
    s = client.post("/api/sessions", json={"text": "send jayden 50 to 9123 4567"}).json()
    s = client.post(f"/api/sessions/{s['session_id']}/answer", json={"answers": {"c0-save": NO}, "wait": True}).json()
    assert s["state"] == "awaiting_confirmation"
    r = client.post(f"/api/sessions/{s['session_id']}/edit", json={"draft_index": 0, "recipient": "91234568"})
    assert r.status_code == 422 and r.json()["detail"]["field"] == "recipient"
    r = client.post(f"/api/sessions/{s['session_id']}/edit", json={"draft_index": 0, "recipient": "98765432", "name_ok": "98765432"})
    assert r.status_code == 200 and r.json()["drafts"][0]["payee_id"] == "PN-98765432"


# ---------- field dictation ----------

def record_field(client, chunks=AUDIO, start=None):
    frames = []
    with client.websocket_connect("/api/voice") as ws:
        ws.send_json(start)
        first = ws.receive_json()
        frames.append(first)
        if first["type"] != "ready":
            return frames
        for c in chunks:
            ws.send_bytes(c)
        ws.send_json({"type": "stop"})
        while True:
            try:
                frames.append(ws.receive_json())
            except WebSocketDisconnect:
                break
            if frames[-1]["type"] in ("field", "final", "empty", "error"):
                break
    return frames


def test_field_mode_returns_digits_and_words_and_starts_nothing(env):
    client, app_module, audio_dir = env
    seen = []
    app_module.app.state.stt_factory = factory(FakeStt(finals=["nine one two three, four five six seven"]), seen)
    frames = record_field(client, start={"type": "start", "mode": "field", "field": "number"})
    assert frames[-1] == {"type": "field", "field": "number", "words": "nine one two three, four five six seven", "value": "91234567"}
    assert seen == [[]]                                                 # no keyterms for a number
    assert app_module.orc.recent_sessions(10) == []                      # no request, no session
    assert not audio_dir.exists()                                        # and no recording is kept


def test_field_mode_audits_the_words_with_the_nric_masked(env):
    client, app_module, _ = env
    app_module.app.state.stt_factory = factory(FakeStt(finals=["S1234567D"]))
    frames = record_field(client, start={"type": "start", "mode": "field", "field": "number"})
    assert frames[-1]["value"] == "S1234567D"                            # the page needs it to check the digits
    ev = [e for e in app_module.orc.audit.entries("FIELD") if e["event"] == "field_dictated"]
    assert ev and ev[-1]["data"] == {"field": "number", "words": "S****567D"}
    assert app_module.orc.audit.verify()["ok"]


def test_field_mode_audits_under_the_session_it_was_for(env):
    client, app_module, _ = env
    s = client.post("/api/sessions", json={"text": "send jayden 50"}).json()
    app_module.app.state.stt_factory = factory(FakeStt(finals=["nine one two three four five six seven"]))
    record_field(client, start={"type": "start", "mode": "field", "field": "number", "session_id": s["session_id"]})
    assert [e["data"]["field"] for e in app_module.orc.audit.entries(s["session_id"]) if e["event"] == "field_dictated"] == ["number"]


def test_field_mode_name_and_amount_values(env):
    client, app_module, _ = env
    seen = []
    app_module.app.state.stt_factory = factory(FakeStt(finals=["jayden lim"]), seen)
    assert record_field(client, start={"type": "start", "mode": "field", "field": "name"})[-1]["value"] == "Jayden Lim"
    assert seen[0]                                                       # payee names help a name
    app_module.app.state.stt_factory = factory(FakeStt(finals=["one hundred and fifty"]))
    assert record_field(client, start={"type": "start", "mode": "field", "field": "amount"})[-1]["value"] == "150.00"


@pytest.mark.parametrize("start", [
    {"type": "start", "mode": "field", "field": "number", "clarification_id": "c0-payee", "session_id": "S-1"},
    {"type": "start", "mode": "field", "field": "pin"},
    {"type": "start", "mode": "field"},
    {"type": "start", "mode": "other"},
])
def test_field_mode_refuses_a_bad_start_frame(env, start):
    client, app_module, _ = env
    stt = FakeStt(finals=["nine"])
    app_module.app.state.stt_factory = factory(stt)
    with client.websocket_connect("/api/voice") as ws:
        ws.send_json(start)
        with pytest.raises(WebSocketDisconnect) as e:
            ws.receive_json()
    assert e.value.code == 1008 and not stt.sent


def test_field_mode_with_nothing_heard_is_empty(env):
    client, app_module, audio_dir = env
    app_module.app.state.stt_factory = factory(FakeStt(finals=[""]))
    assert record_field(client, start={"type": "start", "mode": "field", "field": "number"})[-1]["type"] == "empty"
    assert not audio_dir.exists()


# ---------- the page's fixed copy ----------

@pytest.mark.parametrize("copy", [
    "e.g. 9123 4567", "Typing or pasting numbers is safest. If you say them, we&#39;ll show what we heard"
    if False else "Typing or pasting numbers is safest. If you say them, we'll show what we heard so you can check.",
    "Heard, please check", "You typed this", "From what you said", "Edit any digit that's wrong.", "Or did you mean",
    "How should we pay", "Use this number" if False else "Continue", "Pay by name next time", "Pay now without saving",
    "limit for 24 hours", "This time only", "Registered name:", "EDIT_MIC = true", "/api/number/check", "mode: \"field\"",
    "Use Mobile", "Pay by bank account instead", "I've checked, this is the right person",
])
def test_page_has_the_f3_copy(copy):
    assert copy in HTML


def test_page_never_renders_llm_text_in_the_card():
    # the card's alert, question and chips come from the backend's fixed fields, escaped
    assert "esc(c.alert" in HTML and "esc(c.question)" in HTML


# ---------- the resolver keeps working on its own ----------

def test_resolve_with_all_answers_builds_the_one_time_draft_without_the_session(orc, bank):
    from backend.shared.models import ParsedIntent
    it = ParsedIntent(action="payee_transfer", payee_name="jayden", amount=50, amount_text="50", currency="SGD")
    drafts, questions = resolve([it], {"c0-number": "1234567890", "c0-bank": "Harbour Bank", "c0-save": SAVE_NO}, bank)
    assert not questions and drafts[0].action == "account_transfer" and drafts[0].one_time
    drafts, questions = resolve([it], {"c0-number": "91234567", "c0-save": SAVE_NO}, bank)
    assert not questions and drafts[0].action == "paynow" and drafts[0].registered_name == "JA**** NG"
