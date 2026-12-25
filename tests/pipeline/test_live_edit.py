"""Edits on the confirmation screen in live mode. No agent call; what was not edited stays exactly as first confirmed."""
import json

import pytest

from backend.bank.signing import MockDevice
from backend.pipeline.editing import EditRejected
from backend.shared.models import SessionState
from tests.bank.test_gateway import rejects, set_balance, signed
from tests.helpers.live import BOTH, blind, heard
from tests.helpers.parser import final, pay
from tests.pipeline.test_live_requests import GRAND, again, events, hadi, live  # noqa: F401 - live is a fixture


@pytest.fixture(autouse=True)
def fake_calls_allowed(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")              # the clients are fakes: nothing leaves this computer


def grand(live):  # noqa: F811
    s = live.start(GRAND, [BOTH, final(pay(1, "move a grand to savings", "savings", "A-SAVE", "a grand", "1000.00"),
                                       pay(2, "pay half of it to mum", "mum", "P-MUM", "half of it", of=1, times="1/2", src="half of it", src_ref="A-SAVE"))],
                   blind(heard(1, "move a grand to savings", "savings", "a grand", "1000.00"), heard(2, "pay half of it to mum", "mum", "half of it", of=1, times="1/2", come=1)))
    assert s.state == SessionState.AWAITING_CONFIRMATION
    live.order.clear()
    return s


def amounts(s):
    return [d["amount"] for d in json.loads(s.payload_canonical)["drafts"]]


def test_half_of_it_follows_an_edited_amount(live):  # noqa: F811
    s = grand(live)
    old = s.payload_canonical
    s = live.orc.edit_draft(s.session_id, 0, amount="800")
    assert amounts(s) == ["800.00", "400.00"] and live.order == [] and s.payload_canonical != old
    assert [r["amount"] for r in s.view()["confirmation"]] == ["S$800.00", "S$400.00"] and [d.edited for d in s.drafts] == [["amount"], []]
    assert s.message == "Please review and confirm. Lee Mei Ling (Mum) now gets S$400.00."
    assert events(live, "draft_recalculated") == [{"draft_id": s.drafts[1].draft_id, "before": "500.00", "after": "400.00"}]
    assert {c.name: c.source for c in s.validation.checks if c.name == "amount_proof"} == {"amount_proof": "calculated"}
    device = MockDevice()
    live.orc.gateway.enrol(device.device_id, device.public_key_b64())
    rejects(live.orc, signed(device, s, payload=old), "NOT_VALIDATED")
    assert live.orc.gateway.submit(signed(device, s))["accepted"]


def test_an_amount_edited_itself_does_not_follow(live):  # noqa: F811
    s = grand(live)
    s = live.orc.edit_draft(s.session_id, 1, amount="300")
    assert amounts(s) == ["1000.00", "300.00"]
    s = live.orc.edit_draft(s.session_id, 0, amount="800")
    assert amounts(s) == ["800.00", "300.00"] and s.message == "Please review and confirm."
    s = live.orc.edit_draft(s.session_id, 1, note="lunch", note_given=True)
    assert amounts(s) == ["800.00", "300.00"] and s.drafts[1].reference == "lunch"


def test_an_edit_that_makes_a_sum_impossible_is_refused(live):  # noqa: F811
    said = "600 altogether, 250 to mum and the rest to priya"
    s = live.start(said, [BOTH, final(pay(1, "250 to mum", "mum", "P-MUM", "250"), pay(2, "the rest to priya", "priya", "P-PRIYA", "600", "600.00", minus=[1]))],
                   blind(heard(1, "250 to mum", "mum", "250"), heard(2, "the rest to priya", "priya", "600", minus=[1])))
    before = s.payload_canonical
    with pytest.raises(EditRejected) as e:
        live.orc.edit_draft(s.session_id, 0, amount="600")
    assert e.value.field == "amount" and s.payload_canonical == before and amounts(s) == ["250.00", "350.00"] and s.edit_count == 0
    assert amounts(live.orc.edit_draft(s.session_id, 0, amount="100")) == ["100.00", "500.00"]


@pytest.mark.parametrize("fields", [{"payee_id": "P-PRIYA"}, {"amount": 501.0}, {"source_account_id": "A-MULTI"}, {"reference": "x"}, {"payee_display": "Someone"},
                                    {"rail": "FAST"}, {"currency": "USD"}])
def test_a_field_nobody_edited_must_be_the_first_one(live, fields):  # noqa: F811
    s = grand(live)
    s.drafts[1] = s.drafts[1].model_copy(update=fields)
    before = s.payload_canonical
    if "amount" in fields:                                      # a wrong calculated amount is put right, never kept
        assert amounts(live.orc.edit_draft(s.session_id, 0, note="rent", note_given=True)) == ["1000.00", "500.00"]
        return
    with pytest.raises(EditRejected):
        live.orc.edit_draft(s.session_id, 0, note="rent", note_given=True)
    assert s.payload_canonical == before and events(live)[-1] == "draft_edit_rejected"


def test_not_enough_money_after_an_edit_is_refused_without_a_question(live):  # noqa: F811
    s = grand(live)
    set_balance(live.orc, "A-MULTI", 100_000)
    with pytest.raises(EditRejected, match="balance"):
        live.orc.edit_draft(s.session_id, 0, amount="1000.01")
    assert live.order == [] and s.state == SessionState.AWAITING_CONFIRMATION and amounts(s) == ["1000.00", "500.00"]


def test_from_and_note(live):  # noqa: F811
    s = live.start("pay mum 50", [BOTH, final(pay(1, "pay mum 50", "mum", "P-MUM", "50"))], blind(heard(1, "pay mum 50", "mum", "50")))
    s = live.orc.edit_draft(s.session_id, 0, source_account="A-SAVE", note="lunch", note_given=True)
    assert s.drafts[0].source_account_id == "A-SAVE" and {c.name: c.source for c in s.validation.checks if c.name in ("source_proof", "reference_proof")} == {
        "source_proof": "edit", "reference_proof": "edit"}


def test_the_number_of_a_one_time_payee(live):  # noqa: F811
    s = hadi(live, {"c0_number": "123-456-7890"}, {"c0_bank": "Harbour Bank"}, {"c0_save": "No, just this once"})
    s = live.orc.edit_draft(s.session_id, 0, recipient="223-456-7899", recipient_bank="Lion City Bank")
    assert s.view()["confirmation"][0]["account_number"] == "2234567899" and s.drafts[0].payee_display == "Hadi"
    assert {c.name: c.source for c in s.validation.checks if c.name in ("number_proof", "bank_proof")} == {"number_proof": "edit", "bank_proof": "edit"}


def test_a_nameless_account_shows_the_new_number_after_an_edit(live):  # noqa: F811
    said = "20 to harbour bank 123-456-7890"
    s = live.start(said, [final(pay(1, said, None, None, "20", number="123-456-7890", bank_said="harbour bank"))],
                   blind(heard(1, said, None, "20", number="123-456-7890", bank="harbour bank")))
    s = live.orc.edit_draft(s.session_id, 0, recipient="223-456-7899")
    assert s.drafts[0].payee_display == s.drafts[0].payee_account_masked and s.drafts[0].payee_display.endswith("7899")


def test_an_nric_payment_can_be_sent_but_not_edited_after_a_restart(live):  # noqa: F811
    """The saved conversation holds the NRIC masked, so the proof is gone: the edit fails closed."""
    said = "20 to S1234567D"
    s = live.start(said, [final(pay(1, said, None, None, "20", number="S1234567D"))], blind(heard(1, said, None, "20", number="S1234567D")))
    assert s.state == SessionState.AWAITING_CONFIRMATION
    after = again(live)
    before = after.s.payload_canonical
    with pytest.raises(EditRejected, match="can't be changed"):
        after.orc.edit_draft(after.s.session_id, 0, amount="25")
    assert after.s.payload_canonical == before == s.payload_canonical
    device = MockDevice()
    after.orc.gateway.enrol(device.device_id, device.public_key_b64())
    assert after.orc.gateway.submit(signed(device, after.s))["accepted"]
