"""Balances are counted payment by payment, in order, in the validator and in the gateway (both modes; docs/11)."""
import pytest

from backend.bank.gateway import GatewayRejected, MockGateway
from backend.bank.signing import MockDevice
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.pipeline.validation.validator import validate
from backend.shared.db import AccountRow, write_session
from backend.shared.models import TransactionDraft
from backend.shared.money import to_cents


@pytest.fixture
def orc(tmp_path):
    return Orchestrator(db_path=tmp_path / "b.db", parser=RuleParser())


def set_balance(orc, **cents):
    with write_session("seed", orc.db_path) as w:
        for acc, c in cents.items():
            w.get(AccountRow, ("CUST-0001", acc.replace("_", "-"))).balance_cents = c


def pay(amount, source="A-MULTI", to="P-MUM", action="payee_transfer", n=1):
    return TransactionDraft(draft_id=f"D-{n}", action=action, rail="Internal", payee_id=to, payee_display=to, payee_account_masked="****1",
                            amount=amount, currency="SGD", source_account_id=source, source_account=source, heard_payee="", heard_amount="")


def move(amount, source="A-MULTI", to="A-SAVE"):
    return pay(amount, source, to, "own_transfer")


def both(orc, drafts) -> list[str | None]:
    """The refusal text of the validator's rule and of the gateway's check (None = it passes)."""
    checks = [c for c in validate(["x"], drafts, orc.bank()).checks if c.name == "within_balance"]
    failed = [c.detail for c in checks if not c.passed]
    assert checks and len(failed) <= 1
    try:
        with write_session("gateway", orc.db_path) as s:
            MockGateway._check_funds(s, "CUST-0001", drafts, [to_cents(d.amount) for d in drafts])
        gateway = None
    except GatewayRejected as e:
        assert e.code == "INSUFFICIENT_FUNDS"
        gateway = e.message
    assert (gateway is None) == (not failed)                     # the two always agree
    return [failed[0] if failed else None, gateway]


IN, OUT = move(2000), pay(1000, "A-SAVE")


def test_money_moved_in_can_be_used_by_a_later_payment(orc):
    set_balance(orc, A_MULTI=2_000_00, A_SAVE=100_00)
    assert both(orc, [IN, OUT]) == [None, None]


def test_the_same_two_in_the_wrong_order_fail(orc):
    set_balance(orc, A_MULTI=2_000_00, A_SAVE=100_00)
    assert both(orc, [OUT, IN]) == ["Total from VoicePay Savings Account (S$1,000.00) is more than its balance (S$100.00).",
                                    "A-SAVE: needs 1,000.00, balance 100.00"]


def test_one_cent_over_fails(orc):
    set_balance(orc, A_MULTI=800_00)
    assert both(orc, [pay(800)]) == [None, None]
    assert both(orc, [pay(800.01)]) == ["Total from VoicePay Everyday Account (S$800.01) is more than its balance (S$800.00).",
                                        "A-MULTI: needs 800.01, balance 800.00"]


def test_total_debits_from_one_account_still_fail(orc):
    set_balance(orc, A_MULTI=1_450_00)
    assert both(orc, [pay(1400), pay(65)]) == ["Total from VoicePay Everyday Account (S$1,465.00) is more than its balance (S$1,450.00).",
                                               "A-MULTI: needs 1,465.00, balance 1,450.00"]


def test_moved_money_is_spent_only_once_and_to_the_cent(orc):
    set_balance(orc, A_MULTI=2_000_00, A_SAVE=100_00)
    assert both(orc, [IN, OUT, pay(1100, "A-SAVE")]) == [None, None]
    assert both(orc, [IN, OUT, pay(1100.01, "A-SAVE")])[1] == "A-SAVE: needs 2,100.01, balance 2,100.00"


def test_only_an_own_transfer_adds_money(orc):
    set_balance(orc, A_MULTI=2_000_00, A_SAVE=100_00)
    assert None not in both(orc, [pay(2000, to="A-SAVE", action="account_transfer"), OUT])


def test_the_gateway_executes_a_chain_and_money_adds_up(orc):
    set_balance(orc, A_MULTI=2_000_00, A_SAVE=100_00)
    device = MockDevice()
    orc.gateway.enrol(device.device_id, device.public_key_b64())
    s = orc.start("move 2000 to my savings, then send mum 1000 from my savings")
    assert s.state.value == "awaiting_confirmation", s.freeze_reasons
    assert orc.gateway.submit({"payload_canonical": s.payload_canonical, "signature": device.sign(s.payload_canonical, True),
                               "device_id": device.device_id})["accepted"]
    assert orc.balances["A-MULTI"] == 0 and orc.balances["A-SAVE"] == 1100
