"""Paying someone who isn't a saved payee (docs/10): a mobile number is never called a bank account number, the customer
picks the type, the PayNow directory says who a number belongs to, and the gateway refuses a number that is not in it."""
import importlib
import json
import re
import sqlite3
from pathlib import Path

import pytest
import yaml

from backend.bank import queries as bank_queries
from backend.bank.gateway import GatewayRejected, MockGateway
from backend.bank.new_payee import (
    MOBILE_AS_ACCOUNT,
    NOT_ON_PAYNOW,
    RELATIONSHIPS,
    account_problem,
    card_field_problems,
    classify_number,
    kind_for,
    name_differs,
    name_warning,
)
from backend.pipeline.editing import EditRejected, edit_recipient
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import UNREGISTERED_EXAMPLE, Orchestrator
from backend.pipeline.resolver import number_warning, resolve
from backend.seed import SeedPaynow, ensure_seeded, load_seed, rebuild
from backend.shared import config
from backend.shared.db import PayeeRow, dispose, read_session, utcnow, write_session
from backend.shared.models import SessionState, TransactionDraft
from backend.shared.numbers import extract_amounts, extract_proxies, normalise_proxy, said_numbers
from backend.shared.paynow import classify
from tests.bank.test_unsaved_payee import NO, device, orc, sign  # noqa: F401 - fixtures
from tests.frontend.test_page_layout import HTML
from tests.frontend.test_screen_sizes_and_progress import js
from tests.helpers.parser import Talk, asks, intents, q
from tests.pipeline.test_live_requests import BOTH, blind, final, heard, live, pay  # noqa: F401 - live is a fixture

ASHLEIGH, NOBODY = "82223333", "81234000"                    # in the directory, saved by nobody | not in the directory
FORMS = ["{a}{b}", "{a} {b}", "{a}-{b}", "+65{a}{b}", "+65 {a} {b}", "+65-{a}-{b}", "65{a}{b}", "65 {a} {b}", "(+65) {a} {b}", "{a}\u00a0{b}", "{a}\u2013{b}",
         "{a2} {a3} {b2} {b3}", "{a1}-{a4}{b}", "+65 {a2} {a3} {b2} {b3}", "{c}"]


def written(number: str) -> list[str]:
    a, b = number[:4], number[4:]
    parts = dict(a=a, b=b, a2=a[:2], a3=a[2:], b2=b[:2], b3=b[2:], a1=a[:3], a4=a[3:], c=" ".join(number))
    return [f.format(**parts) for f in FORMS]


def everything_shown(s) -> str:
    """All the text the customer can see for this session."""
    v = s.view()
    return json.dumps([v.get("message"), v["clarifications"], v.get("questions"), v.get("progress"), v["freeze_reasons"]]).lower()


@pytest.fixture(autouse=True)
def fake_calls_allowed(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the clients are fakes: nothing leaves this computer


@pytest.fixture
def view(orc):  # noqa: F811
    return orc.bank()


# ---------- 1. one rule for a mobile number ----------

@pytest.mark.parametrize("text", written(NOBODY))
def test_every_way_to_write_a_mobile(text):
    assert classify_number(text) == {"type": "mobile", "value": NOBODY, "problem": None} and kind_for(text) == "mobile"
    assert extract_proxies(f"send ashleigh 50 to {text}") == [NOBODY] and extract_amounts(f"send ashleigh 50 to {text}") == [(50.0, "50")]
    assert account_problem(text) and classify_number(text, "account")["problem"] == MOBILE_AS_ACCOUNT
    assert "account" in card_field_problems({"name": "Ann", "method": "bank", "bank": "Harbour Bank", "account": text})


@pytest.mark.parametrize("text, number, amounts", [
    ("paynow 8123 4000 50", NOBODY, [50]), ("paynow 8123 4000 1200", NOBODY, [1200]), ("paynow 81234000 50", NOBODY, [50]), ("paynow 8123-4000 50", NOBODY, [50]),
    ("paynow +65 8123 4000 50", NOBODY, [50]), ("paynow 8123 4000 $1,200", NOBODY, [1200]), ("send ann 50 8123 4000", NOBODY, [50])])
def test_a_separate_amount_beside_a_normal_mobile(text, number, amounts):
    assert extract_proxies(text) == [number] and [a for a, _ in extract_amounts(text)] == amounts


@pytest.mark.parametrize("text", ["812-34000-1", "123-81234-000", "123-8123-4000", "8123-4000-50", "1 81 23 40 00", "81 23 40 00 5", "81 23 40 00 50"])
def test_part_of_a_longer_number_is_no_mobile(text):
    assert extract_proxies(text) == [] and extract_proxies(f"send ann 50 to {text}") == []


def test_amounts_never_join_into_a_number():
    for text, amounts in (("send 80 to mum and 50 to john", [80, 50]), ("80, 50, 20, 10", [80, 50, 20, 10]), ("$80 50 20 10", [80, 50, 20, 10]), ("80.50 20 10 11", [80.5, 20, 10, 11])):
        assert extract_proxies(text) == [] and [a for a, _ in extract_amounts(text)] == amounts, text
    assert extract_proxies("80 50 20 10") == ["80502010"]          # the same shape as "81 23 40 00": read as a mobile number


def test_a_double_country_code_is_dropped():
    assert normalise_proxy("+65 +65 8123 4000") == normalise_proxy("+656581234000") == NOBODY and normalise_proxy("6512345678") == "6512345678"


@pytest.mark.parametrize("text", ["8123400", "+65 8123 400", "812340001", "8123 4000 1"])
def test_a_digit_too_few_or_too_many_names_no_account(text):
    got = classify_number(text)
    assert got["type"] is None and "account" not in got["problem"] and "8 digits" in got["problem"] and kind_for(text) == "mobile"


def test_an_account_number_is_still_an_account_number():
    for text in ("1234567890", "123-456-7890", "120-45678-1", "812-34000-1"):
        assert classify_number(text)["type"] == "account" and account_problem(text) is None
    assert classify_number("812345678", "account")["problem"] is None                        # when they pick the type


def test_no_number_in_the_seed_data_is_refused():
    """No saved payee, own account, card, biller or past payment has a number that the mobile rule turns away."""
    for name in ("accounts", "payees", "billers", "customers", "history"):
        texts = re.findall(r'"((?:[^"\\]|\\.)*)"', (config.SEED_DIR / f"{name}.json").read_text(encoding="utf-8"))
        assert not [t for t in texts if classify(normalise_proxy(t)) == "mobile" or extract_proxies(t)], name
    for b in load_seed().billers:
        assert not re.fullmatch(b.ref_format, NOBODY) and not re.fullmatch(b.ref_format, f"65{NOBODY}")


def test_the_eval_sentences_never_have_a_number_read_as_an_account_and_a_mobile():
    for f in (Path(__file__).resolve().parents[2] / "evals" / "data").glob("*.yaml"):
        for number in extract_proxies(json.dumps(yaml.safe_load(f.read_text(encoding="utf-8")))):
            assert classify(number) != "mobile" or account_problem(number)


# ---------- never "bank account number", through every way in ----------

@pytest.mark.parametrize("text", written(NOBODY))
@pytest.mark.parametrize("say", ["send ashleigh 50 to {}", "paynow 50 to {}"])
def test_offline_request(orc, say, text):  # noqa: F811
    s = orc.start(say.format(text))
    (c,) = s.clarifications
    assert (c.kind, c.card["kind"], c.problem) == ("number_card", "mobile", NOT_ON_PAYNOW) and normalise_proxy(c.prefill) == NOBODY
    assert "account number" not in everything_shown(s) and not s.drafts


@pytest.mark.parametrize("text", written(NOBODY))
def test_offline_card_and_message(orc, text):  # noqa: F811
    first = orc.start("send ashleigh 50")
    assert first.clarifications[0].card["kind"] == "mobile" and "account" not in first.clarifications[0].question
    s = orc.answer(first.session_id, {"c0-number": text, "c0-kind": "mobile"})
    assert s.clarifications[0].problem == NOT_ON_PAYNOW and "account number" not in everything_shown(s)
    s = orc.answer_text(orc.start("send ashleigh 50").session_id, "c0-payee", text)
    assert s.clarifications[0].problem == NOT_ON_PAYNOW and "account number" not in everything_shown(s)


@pytest.mark.parametrize("text", [f for f in written(NOBODY) if f.isascii()])
def test_live_request(live, text):  # noqa: F811
    said = f"20 to ashleigh {text}"
    s = live.start(said, [final(pay(1, said, "ashleigh", None, "20", number=text))], blind(heard(1, said, "ashleigh", "20", number=text)))
    (c,) = s.clarifications
    assert (c.kind, c.card["kind"], c.problem) == ("number_card", "mobile", NOT_ON_PAYNOW) and "account number" not in everything_shown(s)


def test_said_digit_by_digit(orc, device):  # noqa: F811
    s = orc.start("send ashleigh fifty to eight two two two, three three three three")
    (c,) = s.clarifications
    assert (c.kind, c.prefill, c.problem, c.card["kind"], c.card["heard"]) == ("number_card", ASHLEIGH, None, "mobile", True) and s.progress[0]["amount"] == "S$50.00"
    s = orc.answer(s.session_id, {"c0-number": "8222 3333", "c0-kind": "mobile"})
    s = orc.answer(s.session_id, {"c0-save": NO})
    assert (s.state, s.freeze_reasons) == (SessionState.AWAITING_CONFIRMATION, []) and sign(orc, device, s)["accepted"]
    assert [(d.recipient, d.amount) for d in s.drafts] == [({"proxy": ASHLEIGH}, 50)]


def test_a_said_number_is_no_amount_and_an_amount_is_no_number():
    assert extract_amounts("eight two two two three three three three") == [] and said_numbers("fifty five dollars") == [] == said_numbers("one two three")
    assert extract_amounts("two hundred and fifty")[0][0] == 250


# ---------- 2. the type the customer picked ----------

def test_the_type_goes_with_its_number(orc):  # noqa: F811
    s = orc.start("send ashleigh 50")
    s = orc.answer(s.session_id, {"c0-number": "8222 3333", "c0-kind": "account", "c0-bank": "Harbour Bank"})
    assert s.clarifications[0].problem == MOBILE_AS_ACCOUNT and s.clarifications[0].card["kind"] == "account" and not s.drafts      # never switched
    s = orc.answer(s.session_id, {"c0-number": "8222 3333", "c0-kind": "mobile"})
    assert s.clarifications[0].kind == "save_choice"
    assert "account" not in s.user_words and "mobile" not in s.user_words          # a button is not something the customer said


def test_an_unknown_type_or_an_order_of_answers_changes_nothing(orc):  # noqa: F811
    for answers in ({"c0-kind": "mobile", "c0-number": "8222 3333"}, {"c0-number": "8222 3333", "c0-kind": "<b>"}):
        s = orc.answer(orc.start("send ashleigh 50").session_id, answers)
        assert s.clarifications[0].kind == "save_choice", answers


def test_an_old_type_does_not_stay_for_a_new_number(orc):  # noqa: F811
    s = orc.answer(orc.start("send ashleigh 50").session_id, {"c0-number": "12", "c0-kind": "account"})
    assert orc.answer_text(s.session_id, "c0-payee", "8222 3333").clarifications[0].kind == "save_choice"


def test_a_number_the_customer_gave_opens_its_own_type(orc):  # noqa: F811
    for said, kind in (("S1234567A", "nric"), ("8123400", "mobile"), ("nobody@vpay", "vpa")):
        s = orc.answer(orc.start("send ashleigh 50").session_id, {"c0-number": said})
        assert s.clarifications[0].card["kind"] == kind, said


# ---------- 3. the directory ----------

def test_the_directory(view):
    mobiles = {p: n for p, (n, _) in view.paynow.items() if classify(p) == "mobile"}
    assert len(mobiles) == 18 and UNREGISTERED_EXAMPLE not in view.paynow
    old = {"91234567": "JA**** NG", "98765432": "SI** WE* LI", "87654321": "TA* KI* HO**", "81112222": "QU*** PR*** RE****", "93348821": "NU* AI*** BI** RA***", "85507713": "DE**** LO*"}
    assert old.items() <= mobiles.items() and mobiles[ASHLEIGH] == "AS****** TA*" and mobiles["83334444"] == "JA*** LI*"


def test_a_seed_name_must_fit_its_mask():
    SeedPaynow(proxy=ASHLEIGH, masked_name="AS****** TA*", scam_flag=False, name="Ashleigh Tan")
    for name in ("Ashley Tan", None):
        with pytest.raises(ValueError):
            SeedPaynow(proxy=ASHLEIGH, masked_name="AS****** TA*", scam_flag=False, name=name)


def test_the_checks_and_the_agents_never_get_a_full_name(view):
    assert "Ashleigh" not in repr(view.paynow) and "ASHLEIGH" not in repr(view.paynow)


def test_an_older_database_gets_the_new_numbers_and_keeps_its_payments(tmp_path):
    db = tmp_path / "old.db"
    rebuild(db)
    with write_session("seed", db) as s:
        s.add(PayeeRow(customer_id="CUST-0001", id="P-N-1", display_name="Kept", aliases=["kept"], kind="person", bank="PayNow", account_masked="x", usual_amount_cents=0, added_at=utcnow()))
    dispose(db)
    con = sqlite3.connect(db)
    con.execute("DELETE FROM paynow_directory WHERE proxy = ?", (ASHLEIGH,))
    con.execute("ALTER TABLE paynow_directory DROP COLUMN name")
    con.commit()
    con.close()
    assert ensure_seeded(db) is False
    rows = {r["proxy"]: r["name"] for r in bank_queries.paynow_directory(db)}
    assert rows[ASHLEIGH] == "Ashleigh Tan" and rows["91234567"] == "Jayden Ng" and len(rows) == 33
    assert any(p.display_name == "Kept" for p in bank_queries.load("CUST-0001", db).payees)


def test_found_shows_who_it_is(orc):  # noqa: F811
    s = orc.start("send ashleigh 50 to 8222 3333")
    assert s.clarifications[0].kind == "save_choice" and s.clarifications[0].info == "Registered to AS****** TA*. Check this is the right person before you pay."


def test_not_found_and_then_a_bank_account(orc, device):  # noqa: F811
    assert NOT_ON_PAYNOW == "We couldn't find this number on PayNow. Check it, or pay by bank account instead."
    s = orc.start("paynow 50 to 8123 4000")                                          # a number and no name
    assert not s.drafts and s.clarifications[0].prefill == NOBODY
    s = orc.answer(s.session_id, {"c0-number": "123-456-7890", "c0-kind": "account", "c0-bank": "Harbour Bank"})
    assert (s.state, s.freeze_reasons) == (SessionState.AWAITING_CONFIRMATION, [])
    (d,) = s.drafts
    assert (d.payee_display, d.recipient, d.one_time) == ("Harbour Bank ****7890", {"bank": "Harbour Bank", "account": "1234567890"}, True) and sign(orc, device, s)["accepted"]


def test_not_found_on_every_paynow_type(orc):  # noqa: F811
    for number in ("201912346K", "nobody@vpay"):
        assert orc.start(f"send ashleigh 50 to {number}").clarifications[0].problem == NOT_ON_PAYNOW, number


# ---------- the name rule ----------

@pytest.mark.parametrize("name, registered, differs", [
    ("Ashleigh", "AS****** TA*", False), ("Ash", "AS****** TA*", False), ("Tan Ashleigh", "AS****** TA*", False), ("Ashleigh Lim", "AS****** TA*", True),
    ("Jaden Lim", "JA**** NG", True), ("James", "JA**** NG", False), ("Farah", "JA**** NG", True), ("", "JA**** NG", False), (None, "JA**** NG", False),
    ("Mum", "JA**** NG", False), ("my landlord", "JA**** NG", False), ("Mum's", "JA**** NG", False), ("Auntie Bee", "JA**** NG", False), ("Mr Ng", "JA**** NG", False),
    ("Sis", "JA**** NG", False), ("Sisi", "JA**** NG", True), ("Bossa", "JA**** NG", True), ("Dadi", "JA**** NG", True), ("Ma", "JA**** NG", False), ("Ma Wei", "JA**** NG", True),
    ("Kopi Corner", "KOPI CORNER (SOLE PROP.)", False), ("Happy Bakery", "KOPI CORNER (SOLE PROP.)", True)])
def test_the_name_rule(name, registered, differs):
    assert name_differs(name, registered) is differs and bool(name_warning(name, registered)) is differs


def test_no_name_in_the_directory_is_a_relationship_word():
    names = {w for p in load_seed().paynow if p.name for w in p.name.lower().split()}
    assert not names & RELATIONSHIPS


def test_another_name_must_be_ticked_and_the_tick_is_for_that_number(orc, device):  # noqa: F811
    s = orc.start("send farah 50 to 8222 3333")
    (c,) = s.clarifications
    assert (c.kind, c.prefill, c.problem) == ("number_card", ASHLEIGH, None) and not s.drafts
    assert c.card["name_warning"] == "This number is registered to AS****** TA*, not Farah. Check with them before you pay."
    for tick in ({}, {"c0-nameok": "yes"}, {"c0-nameok": "9123 4567"}, {"c0-nameok": ""}):
        s = orc.answer(s.session_id, {"c0-number": "8222 3333", "c0-kind": "mobile", **tick})
        assert s.clarifications[0].card["name_warning"] and not s.drafts, tick
    s = orc.answer(s.session_id, {"c0-number": "8222 3333", "c0-kind": "mobile", "c0-nameok": "8222 3333"})
    assert s.clarifications[0].kind == "save_choice"
    s = orc.answer(s.session_id, {"c0-save": NO})
    assert (s.state, s.freeze_reasons) == (SessionState.AWAITING_CONFIRMATION, []) and s.drafts[0].registered_name == "AS****** TA*"
    assert sum(w == "8222 3333" for w in s.user_words) == 1                               # the tick is not something they said
    assert any("c0-nameok" in e["data"].get("answers", {}) for e in orc.audit.entries(s.session_id)) and sign(orc, device, s)["accepted"]


def test_the_tick_does_not_stay_for_another_number(orc):  # noqa: F811
    s = orc.start("send farah 50")
    s = orc.answer(s.session_id, {"c0-number": "8222 3333", "c0-kind": "mobile", "c0-nameok": "9123 4567"})
    s = orc.answer(s.session_id, {"c0-number": "9123 4567", "c0-kind": "mobile"})
    assert "JA**** NG, not Farah" in s.clarifications[0].card["name_warning"]


def test_live_a_saved_name_with_a_new_number_has_no_second_warning(view):
    """The question already shows who the number is registered to (docs/11 check 11). On it, typed in the reply, or on the card after "Neither"."""
    text = "john tan 50 to 9123 4567"
    ask = lambda: Talk(text, view, BOTH, asks(q(1, "Where should it go?", ("payee", "P-JOHN-TAN"), ("number", "9123 4567"))))      # noqa: E731
    chosen = lambda **kw: [final(pay(1, text, "john tan", None, "50", **kw))]      # noqa: E731
    t = ask()
    assert t.buttons()[1] == "PayNow +65 9123 4567 (registered to JA**** NG)" and name_differs("John Tan", "JA**** NG")
    third, neither = ask(), ask()
    assert t.reply(2, turns=chosen(number="9123 4567")) is None and third.reply(("no, 8222 3333",), turns=chosen(number="8222 3333")) is None
    assert neither.reply("none", turns=chosen()) is None
    for talk, answers, proxy in ((t, {}, "91234567"), (third, {}, ASHLEIGH), (neither, {"c0-number": "8222 3333", "c0-kind": "mobile"}, ASHLEIGH)):
        (d,), questions = resolve(intents(talk), answers, view)
        assert not questions and (d.payee_display, d.recipient, d.registered_name) == ("John Tan", {"proxy": proxy}, view.paynow[proxy][0])


def test_offline_a_saved_name_with_a_new_number_has_no_warning(orc):  # noqa: F811
    s = orc.start("paynow john tan 50 to 8222 3333")
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.drafts[0].payee_display == "AS****** TA* (PayNow)"       # the registered name is the payee shown


def test_one_rule_for_the_resolver_the_page_and_the_edit_form(client, view):
    ask = lambda name: client.post("/api/number/check", json={"value": "8222 3333", "kind": "mobile", "name": name}).json()["name_warning"]      # noqa: E731
    for name, warns in (("John Tan", False), ("john", False), ("Mum", False), ("AS****** TA* (PayNow)", False), ("", False), ("Ashleigh", False),
                        ("Farah", True), ("John Tanaka", True), ("Johnny", True)):
        assert bool(number_warning(name, ASHLEIGH, view)) is bool(ask(name)) is warns, name
        d = draft(one_time=True, payee_display=name, recipient={"proxy": "91234567"}, payee_id="PN-91234567")
        if warns:
            with pytest.raises(EditRejected, match="registered to AS"):
                edit_recipient(d, view, "8222 3333", None)
        else:
            assert edit_recipient(d, view, "8222 3333", None)[0]["recipient"] == {"proxy": ASHLEIGH}


def test_mum_is_no_mismatch(orc):  # noqa: F811
    assert orc.start("paynow mum 50 to 8222 3333").state == SessionState.AWAITING_CONFIRMATION                       # Mum is no mismatch


def test_live_needs_the_tick(live):  # noqa: F811
    said = "20 to farah 8222 3333"
    s = live.start(said, [final(pay(1, said, "farah", None, "20", number="8222 3333"))], blind(heard(1, said, "farah", "20", number="8222 3333")))
    assert "not Farah" in s.clarifications[0].card["name_warning"]
    s = live.orc.answer(s.session_id, {"c0-number": "8222 3333", "c0-kind": "mobile", "c0-nameok": "8222 3333"})
    s = live.orc.answer(s.session_id, {"c0-save": NO})
    assert s.state == SessionState.AWAITING_CONFIRMATION and all(c.passed for c in s.validation.checks)


def test_the_save_payee_card_needs_the_tick(orc, device):  # noqa: F811
    card = {"name": "Farah", "method": "paynow", "proxy": "8222 3333", "proxy_kind": "mobile"}
    s = orc.start("add farah as a new payee paynow 8222 3333")
    assert s.clarifications[0].kind == "save_card" and s.clarifications[0].card["name_warning"]
    s = orc.answer(s.session_id, {"c0-savecard": json.dumps(card)})
    assert s.clarifications[0].card["name_warning"] and not s.drafts
    s = orc.answer(s.session_id, {"c0-savecard": json.dumps({**card, "name_ok": "8222 3333"})})
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    assert set(s.drafts[0].new_payee) == {"name", "method", "bank", "proxy"}                      # the tick is not in the signed payload


def test_a_tick_on_the_number_card_counts_on_the_save_card(orc):  # noqa: F811
    s = orc.start("send farah 50 to 8222 3333")
    s = orc.answer(s.session_id, {"c0-number": "8222 3333", "c0-kind": "mobile", "c0-nameok": "8222 3333"})
    s = orc.answer(s.session_id, {"c0-save": "Yes, save Farah"})
    values = s.clarifications[0].card["values"]
    assert values["name_ok"] == ASHLEIGH
    assert orc.answer(s.session_id, {"c0-savecard": json.dumps(values)}).state == SessionState.AWAITING_CONFIRMATION


def test_a_scam_number_is_blocked_with_or_without_a_tick(orc):  # noqa: F811
    s = orc.answer(orc.start("send farah 50 to 8111 2222").session_id, {"c0-save": NO})
    assert s.state == SessionState.BLOCKED


def test_the_edit_form_keeps_the_rule(orc):  # noqa: F811
    s = orc.answer(orc.start("send ashleigh 50 to 8222 3333").session_id, {"c0-save": NO})
    for number, field in (("8123 4000", "recipient"), ("9123 4567", "name_ok")):
        with pytest.raises(EditRejected) as e:
            orc.edit_draft(s.session_id, 0, recipient=number)
        assert e.value.field == field


# ---------- 4. the gateway ----------

def draft(**kw) -> TransactionDraft:
    base = dict(draft_id="D-1", action="paynow", rail="PayNow", payee_id=f"PN-{NOBODY}", payee_display="X", payee_account_masked="+65 8123 4000", amount=5, currency="SGD",
                source_account_id="A-MULTI", source_account="Multi", heard_payee="x", heard_amount="5")
    return TransactionDraft(**{**base, **kw})


def test_the_gateway_checks_the_directory_for_every_paynow_payment(view):
    new = {"name": "X", "method": "paynow", "bank": "PayNow", "proxy": NOBODY}
    saved = view.payees[0].model_copy(update={"payee_id": "P-OLD", "paynow_proxy": NOBODY})
    more = view.model_copy(update={"payees": [*view.payees, saved]}) if hasattr(view, "model_copy") else __import__("dataclasses").replace(view, payees=[*view.payees, saved])
    for d, code in ((draft(), "BAD_RECIPIENT"), (draft(one_time=True, recipient={"proxy": NOBODY}), "BAD_RECIPIENT"), (draft(action="payee_transfer", payee_id="P-OLD"), "BAD_RECIPIENT"),
                    (draft(action="add_payee", rail="Payee setup", payee_id="P-N-1", amount=0, new_payee=new), "BAD_PAYEE")):
        with pytest.raises(GatewayRejected) as e:
            MockGateway._check_directory([d], more)
        assert e.value.code == code
    MockGateway._check_directory([draft(payee_id=f"PN-{ASHLEIGH}"), draft(action="payee_transfer", payee_id="P-MUM"), draft(action="own_transfer", payee_id="A-SAVE"),
                                  draft(action="add_payee", payee_id="P-N-1", amount=0, new_payee={**new, "proxy": ASHLEIGH})], view)


@pytest.mark.parametrize("say, code", [("paynow 50 to 8222 3333", "BAD_RECIPIENT"), ("send ashleigh 50 to 8222 3333", "BAD_RECIPIENT")])
def test_a_signed_payment_to_a_number_that_left_the_directory_is_refused(orc, device, say, code):  # noqa: F811
    s = orc.start(say)
    if s.clarifications:
        s = orc.answer(s.session_id, {"c0-save": NO})
    before = orc.balances
    con = sqlite3.connect(orc.db_path)
    con.execute("DELETE FROM paynow_directory WHERE proxy = ?", (ASHLEIGH,))
    con.commit()
    con.close()
    with pytest.raises(GatewayRejected) as e:
        sign(orc, device, s)
    assert e.value.code == code and orc.balances == before


# ---------- 5. behind the scenes ----------

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DCTA_PARSER", "rules")
    monkeypatch.setenv("DCTA_DB_PATH", str(tmp_path / "t.db"))
    from backend import main as app_module
    importlib.reload(app_module)
    from fastapi.testclient import TestClient
    return TestClient(app_module.app)


def test_the_list_of_test_numbers(client):
    r = client.get("/api/demo/paynow").json()
    saved = {n["name"] for n in r["numbers"] if n["saved"]}
    assert len(r["numbers"]) == 18 and r["not_registered"] == "+65 8999 0000" and [n["name"] for n in r["numbers"] if n["scam"]] == ["Quick Prize Reward"]
    assert saved == {"John Tan", "John Lim", "Priya Nair", "Marcus Ong", "Sarah Chua", "Kumar Plumbing"}
    client.post("/api/customer/switch", json={"customer_id": "CUST-0003"})
    assert {n["name"] for n in client.get("/api/demo/paynow").json()["numbers"] if n["saved"]} == saved


def test_saving_someone_marks_the_number_as_saved(tmp_path, device):  # noqa: F811
    o = Orchestrator(db_path=tmp_path / "s.db", parser=RuleParser())
    with write_session("seed", o.db_path) as s:
        s.add(PayeeRow(customer_id="CUST-0001", id="P-N-1", display_name="Ash", aliases=["ash"], kind="person", bank="PayNow", account_masked="x", paynow_proxy=ASHLEIGH, usual_amount_cents=0, added_at=utcnow()))
    rows = {n["name"]: n["saved"] for n in o.paynow_test_numbers()["numbers"]}
    assert rows["Ashleigh Tan"] and not rows["Jaden Lim"]
    o.switch_customer("CUST-0002")
    assert not {n["name"]: n["saved"] for n in o.paynow_test_numbers()["numbers"]}["Ashleigh Tan"]


def test_the_check_the_page_asks(client):
    ask = lambda **kw: client.post("/api/number/check", json=kw).json()      # noqa: E731
    r = ask(value="8222 3333", kind="account")
    assert not r["ok"] and r["problem"] == MOBILE_AS_ACCOUNT and r["fits"] == "mobile"
    assert ask(value="8222 3333", kind="mobile", name="Farah")["name_warning"] and ask(value="123-456-7890", kind="mobile")["fits"] == "account"
    assert ask(value="8123 4000", kind="mobile")["problem"] == NOT_ON_PAYNOW and ask(value="8123400", kind="mobile")["fits"] is None
    card = lambda **v: client.post("/api/payee/check", json={"values": {"name": "Farah", **v}}).json()      # noqa: E731
    assert card(method="bank", bank="Harbour Bank", account="82223333")["fits"] == "mobile" and card(method="paynow", proxy_kind="mobile", proxy="82223333")["name_warning"]


# ---------- the page ----------

@pytest.mark.parametrize("text, left", [("+65 8123 4000", "8123 4000"), ("+6581234000", "81234000"), ("6581234000", "81234000"), ("+65 +65 8123 4000", "8123 4000"), ("(+65) 8123 4000", "8123 4000"),
                                         ("65 8123 4000", "8123 4000"), ("8123 4000", "8123 4000"), ("+65", ""), ("+6", "+6"), ("65", "65"), ("8123", "8123")])
def test_the_box_never_doubles_the_country_code(text, left):
    assert js("localMobile(text)", "localMobile", text=text) == left


def test_the_types_are_radio_buttons_and_the_warning_is_an_alert_with_a_linked_tick():
    assert 'type="radio"' in HTML and 'box.setAttribute("role", "radiogroup")' in HTML and ".kinds input:focus-visible + span" in HTML
    html = js('WARN_HTML("w")', "WARN_HTML")
    assert re.search(r'<div class="namewarn" id="w" role="alert"></div>', html)                       # there, and empty, before the text comes
    assert re.search(r'<label class="tickrow" id="wRow" hidden><input type="checkbox" id="wTick" aria-describedby="w"><span>I\'ve checked, this is the right person</span>', html)
    assert js("MAIN_KINDS.map(k => NUM_KINDS[k].tab)", "MAIN_KINDS", "NUM_KINDS") == ["Mobile", "Bank account", "NRIC/FIN", "UEN"]


def test_the_page_uses_the_same_words_as_the_backend():
    assert js("NOT_FOUND.test(text)", "NOT_FOUND", text=NOT_ON_PAYNOW) is True
    for text in ("Pay by bank account instead", "Bill or card instead", "BAD_RECIPIENT:", "PayNow test numbers"):
        assert text in HTML


def test_no_function_that_draws_in_the_chat_hides_the_add_function():
    """After "save and pay" the page said "Payment not sent" although the money had moved: a local `add` hid add()."""
    for body in re.split(r"\n(?=(?:async )?function )", HTML):
        assert not (re.search(r"(?:const|let|,)\s*add\s*=(?!=)", body) and re.search(r"[^.\w]add\(", body)), body[:60]
