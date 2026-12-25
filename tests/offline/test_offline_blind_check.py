"""The blind check on the offline path: how the second list is used. The live agent is tested in test_validation_agent.py.

Every failure path freezes; nothing passes by default. The offline stand-in is tested too.
"""
import threading
import time

import pytest

from backend.pipeline.offline.blind_check import FAIL_MESSAGE, BlindItem, BlindResult, BlindRun, BlindUnavailable, OfflineBlindChecker, compare
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.orchestrator import Orchestrator
from backend.shared import config
from backend.shared.models import ParsedIntent, ParseResult, SessionState, TransactionDraft

CALL = {"model": "claude-haiku-5-5", "purpose": "blind", "prompt_version": "x", "stop_reason": "refusal", "input_tokens": 50, "output_tokens": 10,
        "cache_read_tokens": 0, "ms": 1}


# ---------- fakes ----------

class FakeChecker:
    """A second reader that isn't the offline one: it gives the lists (or raises the failures) of the test."""
    mode = "live"

    def __init__(self, responses, delay=0.0, on_call=None):
        self.responses = list(responses)
        self.calls: list[tuple] = []
        self.delay, self.on_call = delay, on_call

    def check(self, transcript, answers=()):
        self.calls.append((transcript, list(answers)))
        if self.on_call:
            self.on_call()
        if self.delay:
            time.sleep(self.delay)
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(r, BaseException):
            raise r
        return r


def item(payee, amount, words="", source=None):
    return BlindItem(payee_words=payee, amount=amount, amount_words=words, source_words=source)


def resp(*items):
    return BlindRun(BlindResult(items=list(items)))


def checker(*responses, **kw):
    fake = FakeChecker(responses, **kw)
    return fake, fake


def orc_with(tmp_path, blind, parser=None):
    return Orchestrator(db_path=tmp_path / "b.db", parser=parser or RuleParser(), blind=blind)


# ---------- failures ----------

@pytest.mark.parametrize("failure", [BlindUnavailable("APITimeoutError"), BlindUnavailable("declined", [CALL]), BlindUnavailable("invalid structured output")])
def test_live_failure_freezes_the_session(tmp_path, failure):
    c, _ = checker(failure)
    o = orc_with(tmp_path, c)
    s = o.start("send mum 800")
    assert s.state == SessionState.FROZEN and s.freeze_reasons == [FAIL_MESSAGE]
    assert s.blind.mode == "live" and not s.blind.passed and s.payload_canonical is None
    events = [e["event"] for e in o.audit.entries(s.session_id)]
    assert "blind_check_failed" in events


def test_refusal_is_still_logged_as_an_llm_call(tmp_path):
    c, _ = checker(BlindUnavailable("declined", [CALL]))
    o = orc_with(tmp_path, c)
    s = o.start("send mum 800")
    calls = [e["data"] for e in o.audit.entries(s.session_id) if e["event"] == "llm_call"]
    assert calls and calls[0]["purpose"] == "blind" and calls[0]["stop_reason"] == "refusal"


def test_slow_call_past_the_deadline_freezes(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BLIND_TIMEOUT_S", 0.2)
    c, _ = checker(resp(item("mum", "800.00", "800")), delay=1.0)
    s = orc_with(tmp_path, c).start("send mum 800")
    assert s.state == SessionState.FROZEN and s.freeze_reasons == [FAIL_MESSAGE]


def test_matching_list_passes_and_is_shown(tmp_path):
    c, _ = checker(resp(item("mum", "800.00", "800")))
    o = orc_with(tmp_path, c)
    s = o.start("send mum 800")
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    assert s.blind.passed and s.blind.mode == "live" and s.view()["blind"]["items"][0]["amount"] == "800.00"
    report = next(e["data"] for e in o.audit.entries(s.session_id) if e["event"] == "validation_report")
    assert report["blind"]["passed"] is True


def test_blind_failure_alone_freezes_and_gateway_refuses(tmp_path):
    """The rules pass but the blind list disagrees: frozen, and no payload exists to sign."""
    c, _ = checker(resp(item("mum", "80.00", "eighty")))
    s = orc_with(tmp_path, c).start("send mum 800")
    assert s.validation.passed and not s.blind.passed
    assert s.state == SessionState.FROZEN and s.freeze_reasons == ["Amount in draft (800) doesn't match what you said (eighty)."]


# ---------- demo script 4 ----------

def test_demo_script_4_freezes_with_the_field_message_live(tmp_path):
    c, _ = checker(resp(item("John Tan", "50.00", "fifty")))
    o = orc_with(tmp_path, c)
    o.simulate_parser_error = True
    s = o.start("Pay John Tan fifty")
    assert s.state == SessionState.FROZEN
    assert s.freeze_reasons[0] == "Amount in draft (500) doesn't match what you said (fifty)."
    assert s.drafts[0].amount == 500 and s.parse.intents[0].amount_text == "fifty"
    assert "demo_parser_error_injected" in [e["event"] for e in o.audit.entries(s.session_id)]


def test_demo_script_4_offline(tmp_path):
    o = orc_with(tmp_path, OfflineBlindChecker())
    o.simulate_parser_error = True
    s = o.start("Pay John Tan fifty")
    assert s.state == SessionState.FROZEN and s.blind.mode == "offline"
    assert s.freeze_reasons[0] == "Amount in draft (500) doesn't match what you said (fifty)."
    o.simulate_parser_error = False
    s = o.start("Pay John Tan fifty")
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.drafts[0].amount == 50


# ---------- each freeze reason names the field ----------

def test_payee_mismatch(tmp_path):
    c, _ = checker(resp(item("landlord", "800.00", "800")))
    s = orc_with(tmp_path, c).start("send mum 800")
    assert s.freeze_reasons == ["Payee in draft (Lee Mei Ling (Mum)) doesn't match who you named (landlord)."]


def test_source_mismatch(tmp_path):
    c, _ = checker(resp(item("mum", "800.00", "800", source="my savings")))
    s = orc_with(tmp_path, c).start("send mum 800")
    assert s.freeze_reasons == ["Source account in draft (VoicePay Everyday Account) doesn't match what you said (my savings)."]


def test_count_mismatch_more_heard(tmp_path):
    c, _ = checker(resp(item("mum", "800.00", "800"), item("landlord", "9000.00", "9,000")))
    s = orc_with(tmp_path, c).start("send mum 800")
    assert s.freeze_reasons == ["I heard 2 payments but the draft has 1."]


def test_count_mismatch_fewer_heard(tmp_path):
    c, _ = checker(resp())
    s = orc_with(tmp_path, c).start("send mum 800")
    assert s.freeze_reasons == ["I heard 0 payments but the draft has 1."]


# ---------- parallel and re-runs ----------

def test_blind_starts_before_the_parser_returns(tmp_path):
    started = threading.Event()

    class WaitsForBlind(RuleParser):
        def parse(self, transcript, bank, turns=()):
            assert started.wait(5), "blind check did not start while the parser was running"
            return super().parse(transcript, bank, turns)

    c, _ = checker(resp(item("mum", "800.00", "800")), on_call=started.set)
    s = orc_with(tmp_path, c, parser=WaitsForBlind()).start("send mum 800")
    assert s.state == SessionState.AWAITING_CONFIRMATION


def test_reruns_on_all_words_after_each_answer(tmp_path):
    c, fake = checker(resp(item("John Lim", "50.00", "fifty")))
    o = orc_with(tmp_path, c)
    s = o.start("Send fifty to John")
    s = o.answer_text(s.session_id, "c0-payee", "Lim")
    s = o.answer(s.session_id, {"c0-amount": "SGD 50.00"})
    assert s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons
    assert len(fake.calls) == 3                                 # start, typed answer (with parser), click (alone)
    assert fake.calls[-1] == ("Send fifty to John", ["Lim", "SGD 50.00"])


def test_parser_failure_discards_the_blind_run(tmp_path):
    from backend.pipeline.offline.parser import ParserUnavailable

    class Down:
        name, prompt_version = "down", "x"

        def parse(self, *a, **k):
            raise ParserUnavailable("HTTP 529")

    c, _ = checker(resp(item("mum", "800.00", "800")))
    o = orc_with(tmp_path, c, parser=Down())
    s = o.start("send mum 800")
    assert s.state == SessionState.CANCELLED and s.session_id not in o._blind_runs


def test_no_blind_run_never_passes(tmp_path):
    o = orc_with(tmp_path, OfflineBlindChecker())
    s = o.start("send mum 800")
    report = o._collect_blind(s, o.bank())                      # the run was already used
    assert not report.passed and report.reasons == [FAIL_MESSAGE]


# ---------- dropped payments ----------

class TwoThenOne:
    name, prompt_version, last_trace, last_calls = "fake", "fake", [], []

    def parse(self, transcript, bank, turns=()):
        mum = ParsedIntent(action="payee_transfer", payee_name="mum", payee_ref="P-MUM", amount=800, amount_text="800")
        john = ParsedIntent(action="payee_transfer", payee_name="john", amount=50, amount_text="50")
        return ParseResult(intents=[john, mum] if not turns else [mum])


def test_typed_drop_is_allowed_by_the_live_check(tmp_path):
    c, _ = checker(resp(item("john", "50.00", "50"), item("mum", "800.00", "800")))   # Haiku still lists John
    o = orc_with(tmp_path, c, parser=TwoThenOne())
    s = o.start("send john 50 and mum 800")
    s = o.answer_text(s.session_id, "c0-payee", "never mind John")
    assert s.dropped == 1 and s.state == SessionState.AWAITING_CONFIRMATION, s.freeze_reasons


def test_typed_drop_offline(tmp_path):
    o = orc_with(tmp_path, OfflineBlindChecker(), parser=TwoThenOne())
    s = o.start("send john 50 and mum 800")
    s = o.answer_text(s.session_id, "c0-payee", "never mind John")
    assert s.state == SessionState.AWAITING_CONFIRMATION and s.blind.passed


def _draft(payee_id, display, amount):
    return TransactionDraft(draft_id=f"D-{payee_id}", action="payee_transfer", rail="Internal", payee_id=payee_id,
                            payee_display=display, payee_account_masked="****", amount=amount, currency="SGD",
                            source_account_id="A-MULTI", source_account="Everyday", heard_payee=display, heard_amount=str(amount))


def test_drop_allowance_covers_leftover_items_only(tmp_path):
    bank = orc_with(tmp_path, OfflineBlindChecker()).bank()
    items = [item("john tan", "50.00", "50"), item("mum", "800.00", "800")]
    mum = _draft("P-MUM", "Mum", 800)
    assert compare(items, [mum], bank, dropped=0) == ["I heard 2 payments but the draft has 1."]
    assert compare(items, [mum], bank, dropped=1) == []
    landlord = _draft("P-LANDLORD", "Landlord", 9000)                  # a drop never excuses an extra draft
    assert compare(items, [mum, landlord], bank, dropped=1) == ["Payment in draft (SGD 9,000 to Landlord) isn't in what you said."]


def test_amount_difference_of_a_cent_freezes(tmp_path):
    bank = orc_with(tmp_path, OfflineBlindChecker()).bank()
    assert compare([item("mum", "800.01", "800.01")], [_draft("P-MUM", "Mum", 800)], bank) == \
        ["Amount in draft (800) doesn't match what you said (800.01)."]


def test_unparseable_blind_amount_freezes(tmp_path):
    bank = orc_with(tmp_path, OfflineBlindChecker()).bank()
    assert compare([item("mum", "eight hundred", "eight hundred")], [_draft("P-MUM", "Mum", 800)], bank) == \
        ["Amount in draft (800) doesn't match what you said (eight hundred)."]


# ---------- offline stand-in ----------

@pytest.mark.parametrize("transcript, answers, expected", [
    ("send mum 800", [], [("mum", "800.00", None)]),
    ("Send fifty to John", ["Lim", "SGD 50.00"], [("john lim", "50.00", None)]),
    ("Transfer fifty to John Lim", ["SGD 50,000.00"], [("john lim", "50000.00", None)]),
    ("Pay the landlord", ["3,200"], [("landlord", "3200.00", None)]),
    ("pay my credit card 1,400 and pay singtel 65 reference 1-77420", [], [("my credit card", "1400.00", None), ("singtel", "65.00", None)]),
    ("move a grand to savings and pay my Singtel bill, 65 dollars", [], [("savings", "1000.00", None), ("my singtel bill", "65.00", None)]),
    ("transfer 2,000 from my savings to my current account", [], [("my current account", "2000.00", "my savings")]),
    ("Pay John fifty", ["John Tan (VoicePay ****1182)"], [("john john tan", "50.00", None)]),
    ("pay john 50 and mum 800", ["Drop this payment"], [("john", "50.00", None), ("mum", "800.00", None)]),
    ("send one hundred and fifty to mum", [], [("mum", "150.00", None)]),
])
def test_offline_folding(transcript, answers, expected):
    items = OfflineBlindChecker().check(transcript, answers).result.items
    assert [(i.payee_words, i.amount, i.source_words) for i in items] == expected


def test_offline_amount_answer_with_several_items_fails_closed():
    items = OfflineBlindChecker().check("pay john 50 and mum 800", ["60"]).result.items
    assert len(items) == 3                                     # unattributed amount becomes an extra item


def test_offline_stub_does_not_import_the_parser():
    import ast
    from pathlib import Path
    tree = ast.parse((Path(config.ROOT) / "backend" / "pipeline" / "offline" / "blind_check.py").read_text(encoding="utf-8"))
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert "parser" not in mods and "resolver" not in mods
