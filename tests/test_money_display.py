"""UI P4 (owner): one customer-facing money format, "S$106.43", from backend.shared.money.display()."""
import os
import re
from pathlib import Path

import pytest

from backend.shared.money import display, fmt

os.environ.setdefault("DCTA_PARSER", "rules")
ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("cents, kw, out", [
    (10643, {}, "S$106.43"),
    (5000, {}, "S$50.00"),
    (500000000, {}, "S$5,000,000.00"),
    (1000000, {"whole": True}, "S$10,000"),
    (123456, {"currency": "USD"}, "USD 1,234.56"),
    (0, {}, "S$0.00"),
])
def test_display(cents, kw, out):
    assert display(cents, **kw) == out


def test_payload_format_is_unchanged():
    assert fmt(10643) == "106.43"   # payload amounts stay plain 2-decimal strings


@pytest.mark.parametrize("module", ["clarify", "resolver", "risk", "orchestrator", "validator"])
def test_customer_facing_modules_do_not_build_sgd_strings(module):
    src = next((ROOT / "backend").rglob(f"{module}.py")).read_text(encoding="utf-8")
    assert not re.search(r'f"[^"]*SGD \{', src) and "currency} {d.amount" not in src


@pytest.fixture(scope="module")
def orc(tmp_path_factory):
    from backend.pipeline.offline.parser import RuleParser
    from backend.pipeline.orchestrator import Orchestrator
    return Orchestrator(db_path=tmp_path_factory.mktemp("money") / "t.db", parser=RuleParser())


def test_amount_options_use_the_format_and_round_trip(orc):
    from backend.shared.models import SessionState
    s = orc.start("transfer fifty to john lim")
    q = s.clarifications[0]
    assert q.options == ["S$50.00", "S$50,000.00"] and re.search(r"about S\$[\d,]+\. ", q.question)   # whole dollars
    s = orc.answer(s.session_id, {q.clarification_id: "S$50,000.00"})
    assert s.drafts and s.drafts[0].amount == 50000.0 and s.state != SessionState.NEEDS_CLARIFICATION


def test_confirmation_rows_and_strip_use_the_format(orc):
    s = orc.start("send mum 200")
    assert s.view()["confirmation"][0]["amount"] == "S$200.00"
    s = orc.start("send jayden 50")
    assert s.view()["progress"][0]["amount"] == "S$50.00"
