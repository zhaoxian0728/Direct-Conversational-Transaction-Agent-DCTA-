"""Bank account numbers are not stored in full: not in the ids, the saved sessions or the audit log (docs/12, required before
deployment). The page and the signed payload keep every digit."""
import json
import os
import sqlite3
import subprocess
import sys

import pytest

from backend.bank.gateway import GatewayRejected
from backend.bank.new_payee import account_payee_id
from backend.bank.signing import MockDevice
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.shared import config
from backend.shared.models import SessionState
from backend.shared.paynow import mask_accounts, mask_accounts_deep
from tests.test_f3_unsaved_payee import account, device, orc, pay_once, sign  # noqa: F401 - fixtures
from tests.test_m3_gateway import signed
from tests.v3_live_helpers import BOTH, Live, blind, heard
from tests.v3_parser_helpers import final, pay

NUMBER, KEY = "1234567890", "k" * 40
PRINT_ID = "from backend.bank.new_payee import account_payee_id; print(account_payee_id('Harbour Bank', '1234567890'))"


def stored(path) -> str:
    """Every row of every table, as text."""
    con = sqlite3.connect(path)
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    text = "\n".join(str(row) for t in tables for row in con.execute(f'SELECT * FROM "{t}"'))
    con.close()
    return text


def nowhere(path, *numbers):
    text = stored(path)
    for n in numbers:
        for written in (n, f"{n[:3]}-{n[3:6]}-{n[6:]}", f"{n[:3]} {n[3:6]} {n[6:]}"):
            assert written not in text, written
    return text


# ---------- the id ----------

def test_the_id_hides_the_number_and_differs_per_account_and_bank():
    ids = {account_payee_id(b, n) for b in ("Harbour Bank", "Lion City Bank") for n in (NUMBER, "2234567890", "1234567891")}
    assert len(ids) == 6 and not any("4567" in i for i in ids)          # two of these numbers end in the same 4 digits
    assert account_payee_id("Harbour Bank", "123-456-7890") == account_payee_id("Harbour Bank", NUMBER)


def test_the_same_key_gives_the_same_id_after_a_restart(monkeypatch):
    """Two new Python processes: nothing in memory is shared."""
    def run(key):
        out = subprocess.run([sys.executable, "-c", PRINT_ID], cwd=config.ROOT, env={**os.environ, "DCTA_ID_KEY": key}, capture_output=True, text=True, check=True)
        assert key not in out.stdout + out.stderr
        return out.stdout.strip()
    monkeypatch.setenv("DCTA_ID_KEY", KEY)
    assert run(KEY) == run(KEY) == account_payee_id("Harbour Bank", NUMBER) != run("x" * 40)


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    monkeypatch.delenv("DCTA_ID_KEY")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    config._id_key_from_file.cache_clear()
    yield tmp_path / "data" / "id_key"
    config._id_key_from_file.cache_clear()


def test_without_the_setting_a_random_key_is_kept_in_the_data_folder(key_file, monkeypatch, capsys):
    first = account_payee_id("Harbour Bank", NUMBER)
    key = key_file.read_text(encoding="utf-8")
    config._id_key_from_file.cache_clear()                               # a restart
    assert account_payee_id("Harbour Bank", NUMBER) == first and len(key) == 64 and key_file.read_text(encoding="utf-8") == key
    ignored = [x for x in (config.ROOT / ".gitignore").read_text(encoding="utf-8").splitlines() if "/data/" in x and x[0] != "#"]
    assert ignored == ["/data/*", "!/data/seed/"]                         # only the made-up demo data may reach Git
    assert key not in "".join(capsys.readouterr())
    key_file.unlink()                                                    # lost: other ids, so the cap starts again (docs/12)
    config._id_key_from_file.cache_clear()
    assert account_payee_id("Harbour Bank", NUMBER) != first
    monkeypatch.setenv("DCTA_ID_KEY", key)                               # the setting wins over the file
    assert account_payee_id("Harbour Bank", NUMBER) == first


@pytest.mark.parametrize("bad", ["", "short-key"])
def test_a_damaged_or_short_key_stops_the_start_and_is_not_shown(key_file, tmp_path, monkeypatch, bad):
    key_file.parent.mkdir()
    key_file.write_text(bad, encoding="utf-8")
    with pytest.raises(ValueError) as e:
        Orchestrator(db_path=tmp_path / "k.db", parser=RuleParser())
    assert "short-key" not in str(e.value) and key_file.read_text(encoding="utf-8") == bad
    monkeypatch.setenv("DCTA_ID_KEY", "short-key")
    with pytest.raises(ValueError) as e:
        config.id_key()
    assert "short-key" not in str(e.value)


# ---------- the text rule ----------

@pytest.mark.parametrize("text,out", [
    ("send 50 to 123-456-7890", "send 50 to ****7890"), ("1234567890", "****7890"), ("123 456 7890, thanks.", "****7890, thanks."), ("acct 12345678", "acct ****5678"),
    ('{"account": "91234567"}', '{"account": "****4567"}'), ("50 123-456-7890", "****7890"), ("12345678901234", "****1234"),
    # these stay
    ("pay 9123 4567", None), ("+65 9123 4567", None), ("6591234567", None), ("PN-91234567", None), ("S$1,234,567.00", None), ("12345678.50", None), ("2026-12-24", None),
    ("2026-12-24T04:00:00.123456+00:00", None), ("2026-12-24 03:54", None), ("S-1234567890", None), ("AC-HB-1234567812345678-7890", None), ("Acct 604411872", None),
    ("Harbour Bank ****7890", None), ("201912345K", None), ("a1b2c3d412345678", None), ("410 228", None)])
def test_which_numbers_are_masked(text, out):
    assert mask_accounts(text) == (out or text)


def test_whole_account_fields_and_biller_references():
    row = {"recipient": {"bank": "Harbour Bank", "account": "91234567"}, "new_payee": {"method": "bill", "ref": "604411872"}, "amount": 1234567890, "n": None}
    assert mask_accounts_deep([row])[0] == {**row, "recipient": {"bank": "Harbour Bank", "account": "****4567"}}


# ---------- what is stored ----------

def test_a_one_time_payment_offline(orc, device, tmp_path):  # noqa: F811
    s = account(orc)
    assert s.payload_canonical.count(NUMBER) == 1 and s.drafts[0].recipient["account"] == NUMBER         # in memory: every digit
    assert sign(orc, device, s)["accepted"]
    text = nowhere(tmp_path / "t.db", NUMBER)
    assert "Harbour Bank ****7890" in text and orc.audit.verify()["ok"]


def test_an_edited_and_a_cancelled_payment_offline(orc, tmp_path):  # noqa: F811
    s = account(orc)
    orc.edit_draft(s.session_id, 0, recipient="223-456-7899", recipient_bank="Lion City Bank")
    orc.cancel(s.session_id)
    nowhere(tmp_path / "t.db", NUMBER, "2234567899")


def test_a_saved_new_payee_offline(orc, device, tmp_path):  # noqa: F811
    s = orc.start("send jayden 50")
    s = orc.answer(s.session_id, {"c0-number": NUMBER, "c0-bank": "Harbour Bank"})
    s = orc.answer(s.session_id, {"c0-save": s.clarifications[0].options[0]})
    s = orc.answer(s.session_id, {"c0-savecard": json.dumps({"name": "Jayden", "method": "bank", "bank": "Harbour Bank", "account": "123-456-7890"})})
    s = orc.verify_step_up(s.session_id, s.demo_otp)
    assert orc.gateway.submit(signed(device, s))["accepted"]
    nowhere(tmp_path / "t.db", NUMBER)


def test_a_live_payment(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")                            # the clients are fakes: nothing leaves this computer
    live = Live(tmp_path / "l.db")
    said = "20 to hadi, harbour bank 123-456-7890"
    s = live.start(said, [BOTH, final(pay(1, said, "hadi", None, "20", number="123-456-7890", bank_said="harbour bank"))],
                   blind(heard(1, said, "hadi", "20", number="123-456-7890", bank="harbour bank")))
    s = live.card(c0_save="No, just this once")
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.view()["confirmation"][0]["account_number"] == NUMBER
    d = MockDevice()
    live.orc.gateway.enrol(d.device_id, d.public_key_b64())
    assert sign(live.orc, d, s)["accepted"]
    nowhere(tmp_path / "l.db", NUMBER)
    assert NUMBER in json.dumps(s.view())                                # the page still has it


# ---------- the cap ----------

def test_the_cap_still_counts_per_account(orc, device, tmp_path):  # noqa: F811
    assert sign(orc, device, account(orc, "300"))["accepted"]
    again = Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser())  # also after a restart
    assert account(again, "300").state == SessionState.BLOCKED
    assert account(again, "300", "2234567890").state == SessionState.AWAITING_CONFIRMATION             # same last 4 digits, another account
    assert account(again, "200").state == SessionState.AWAITING_CONFIRMATION


# ---------- a restart ----------

def test_a_waiting_payment_to_an_account_must_be_asked_for_again_after_a_restart(orc, device, tmp_path):  # noqa: F811
    s = account(orc)
    payload = s.payload_canonical
    after = Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser())
    old = after.get_session(s.session_id)
    assert (old.state, old.message, old.payload_canonical) == (SessionState.CANCELLED, "Please send that again. Nothing was sent.", None)
    with pytest.raises(GatewayRejected) as e:
        after.gateway.submit({"payload_canonical": payload, "signature": device.sign(payload, True), "device_id": device.device_id})
    assert e.value.code == "NOT_VALIDATED"
    ends = [x for x in after.audit.entries(s.session_id) if x["event"] == "cancelled"]
    assert [x["data"] for x in ends] == [{"reason": "app_restarted"}]


@pytest.mark.parametrize("text,number", [("send mum 50", None), ("send jayden 50", "9123 4567")])
def test_other_waiting_payments_go_on_after_a_restart(orc, device, tmp_path, text, number):  # noqa: F811
    s = pay_once(orc, text, number) if number else orc.start(text)
    after = Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser())
    old = after.get_session(s.session_id)
    assert old.state == SessionState.AWAITING_CONFIRMATION and old.payload_canonical == s.payload_canonical and sign(after, device, old)["accepted"]


def test_an_open_card_with_a_number_ends_after_a_restart_and_one_without_goes_on(orc, tmp_path):  # noqa: F811
    with_number = orc.start("send jayden 50").session_id
    orc.answer(with_number, {"c0-number": NUMBER})
    after = Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser())
    s = after.get_session(with_number)
    assert (s.state, s.message, s.clarifications) == (SessionState.CANCELLED, "Please send that again. Nothing was sent.", [])
    s = after.start("send jayden 50")
    again = Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser())
    s = again.answer(s.session_id, {"c0-number": NUMBER, "c0-bank": "Harbour Bank"})
    assert again.answer(s.session_id, {"c0-save": "No, just this once"}).payload_canonical.count(NUMBER) == 1


def test_the_customers_own_accounts_stay_so_their_buttons_still_work_after_a_restart(orc, tmp_path):  # noqa: F811
    s = orc.start("transfer 50 from savings to jayden")
    own = {a.masked for a in orc.bank().accounts}
    assert mask_accounts("from (120-45678-1)", frozenset(["120456781"])) == "from (120-45678-1)" and own
    orc.answer(s.session_id, {"c0-number": "9123 4567"})
    after = Orchestrator(db_path=tmp_path / "t.db", parser=RuleParser())
    s = after.answer(s.session_id, {"c0-save": "No, just this once"})
    assert s.drafts[0].source_account_id == "A-SAVE" and "190-12345-0" in s.drafts[0].source_account
    assert "120-45678-1" not in json.dumps(after.audit.entries()) and "190-12345-0" not in json.dumps(after.audit.entries())


def test_the_presenter_can_still_send_the_waiting_payload_unsigned(orc):  # noqa: F811
    assert orc.latest_payload() is None
    assert account(orc).payload_canonical == orc.latest_payload()
