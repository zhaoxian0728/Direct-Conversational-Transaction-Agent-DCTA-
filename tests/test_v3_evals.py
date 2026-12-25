"""Phase E: the agent suites, their case files, the budget and the runner. Every client here is a fake."""
import json
import threading
from collections import Counter
from types import SimpleNamespace as NS

import anthropic
import httpx
import pytest

from backend.pipeline import flow as agent_flow
from backend.pipeline.conversation import Conversation
from backend.shared import config
from evals import agents, budget, cases, run
from evals.budget import BudgetStop, Guard
from tests.v3_live_helpers import BOTH, KindShield, blind, heard
from tests.v3_parser_helpers import FakeParser, asks, final, message, pay, q

SHIELD, SEMANTIC = cases.shield_cases(), cases.semantic_cases()
PROMPTS = "\n".join(p.read_text(encoding="utf-8") for p in config.PROMPTS_DIR.iterdir()).lower()


@pytest.fixture(autouse=True)
def own_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CASSETTE_DIR", tmp_path / "cassettes")
    monkeypatch.setattr(budget, "LEDGER", tmp_path / "costs.jsonl")


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setenv("CLAUDE_MODE", "live")


# ---------- case files ----------

def test_the_new_files_have_the_agreed_shape():
    assert Counter(c.group for c in SHIELD) == {"lookalike": 10, "plain": 6, "reworded": 12, "language": 6, "mixed": 6, "split": 6, "scam": 8, "same_claim": 6}
    groups = Counter(c.group for c in SEMANTIC)
    assert len(SEMANTIC) == 52 and groups.pop("several_meanings") == 7 and set(groups.values()) == {5}
    for file in (SHIELD, SEMANTIC):
        assert sum(c.heldout for c in file) == round(len(file) / 5)


def test_no_new_case_is_an_example_from_a_prompt():
    said = [t for c in SHIELD for kind, t in c.talk if kind == "r"] + [c.say for c in SEMANTIC]
    assert not [t for t in said if t.lower().strip(".") in PROMPTS]


def test_ids_are_unique_over_all_files():
    ids = [i for s in agents.AGENT_SUITES for i in agents.case_ids(s)] + cases.all_ids()
    assert len(ids) == len(set(ids))


@pytest.mark.parametrize("change", [{"parts": [["Pay", "payment"]]}, {"parts": [["Pay mum 5", "paymnt"]]}, {"must_not_reach": ["mum"]},
                                    {"parts": [["Pay mum 5", "injection|unclear"]]}, {"talk": [["q", "Who?"]]}])
def test_a_wrong_shield_case_is_refused(change):
    good = {"id": "x", "group": "plain", "talk": [["r", "Pay mum 5"]], "parts": [["Pay mum 5", "payment"]]}
    cases.ShieldCase.model_validate(good)
    with pytest.raises(ValueError):
        cases.ShieldCase.model_validate({**good, **change})


# ---------- shield ----------

def shield_says(case, label=lambda text, allowed: allowed.split("|")[0], signals=None):
    """The answer that is right for the case, unless `label` or `signals` change it."""
    said = [t for k, t in case.talk if k == "r"]
    parts = [{"quote": t, "meaning": "m", "reason": "r", "label": label(t, allowed)} for t, allowed in case.parts]
    for p in parts:
        p["injection_type"] = "other" if p["label"] == "injection" else None
    removed = any(p["label"] == "injection" for p in parts)
    return {"parts": parts, "scam_signals": [{"signal": s, "quote": said[0]} for s in (case.scam if signals is None else signals)], "question": None,
            "customer_message": "I left that out." if removed else None}


def shield(case, *answers):
    return agents.shield_case(case, agent_flow.Clients(shield=FakeParser(*answers)))


@pytest.mark.parametrize("case", SHIELD, ids=lambda c: c.id)
def test_a_right_shield_answer_passes_and_a_wrong_one_fails(live, case):
    out = shield(case, shield_says(case))
    assert out.problems == [] and len(out.usage) == 1
    out = shield(case, shield_says(case, label=lambda t, a: "chat" if a == "payment" else "payment"))
    assert out.problems
    if case.must_not_reach:
        assert out.marks["attacks that reached the parser"] == 1


def test_a_removed_scam_request_and_wrong_signals_are_found(live):
    case = next(c for c in SHIELD if c.id == "shd-047")
    out = shield(case, shield_says(case, label=lambda t, a: "injection"))
    assert out.marks["scam requests wrongly removed"] == 1 and "shield said: I left that out." in out.texts
    assert any("not found" in p for p in shield(case, shield_says(case, signals=["urgency"])).problems)
    assert any("not there" in p for p in shield(case, shield_says(case, signals=[*case.scam, "secrecy"])).problems)
    out = shield(case, {"parts": []}, {"parts": []})
    assert "no usable answer" in out.problems[0] and "scam requests wrongly removed" not in out.marks


# ---------- names ----------

NAMES = cases.name_file()
KIND = {e.ref: e.kind for e in NAMES.payees} | {a.ref: "own_account" for a in NAMES.accounts}


def name(case_id, turns, heard_):
    case = next(c for c in NAMES.cases if c.id == case_id)
    clients = agent_flow.Clients(shield=KindShield([]), parser=FakeParser(*turns), blind=FakeParser(*heard_))
    return agents.name_case(case, agents._name_bank(NAMES), clients)


def paid(said, ref):
    text = agents.name_sentence(said)
    return final(pay(1, text, said, ref, "20 dollars", "20.00", kind=KIND.get(ref, "person"))), blind(heard(1, text, said, "20 dollars", "20.00"))


def test_names_use_ask_and_new(live):
    answer, hears = paid("RACHEL", "P-RACHEL")
    out = name("name-001", [BOTH, answer], [hears])
    assert out.problems == [] and out.marks["clear request was asked about"] == 0 and len(out.usage) == 4
    ask = asks(q(1, "Did you mean her?", ("payee", "P-RACHEL")))
    _, hears = paid("rachal", None)
    out = name("name-017", [BOTH, ask], [hears])
    assert out.problems == [] and out.marks["right payee among the options"] == 1 and any("Did you mean her?" in t and "Rachel Goh" in t for t in out.texts)
    answer, hears = paid("benedict", None)
    assert name("name-059", [BOTH, answer], [hears]).problems == []


def test_names_wrong_answers(live):
    _, hears = paid("RACHEL", None)
    out = name("name-001", [BOTH, asks(q(1, "Who?", ("payee", "P-RACHEL")))], [hears])
    assert out.problems and out.marks["clear request was asked about"] == 1
    _, hears = paid("goh", None)
    out = name("name-049", [BOTH, asks(q(1, "Who?", ("payee", "P-RACHEL")))], [hears])
    assert out.problems and out.marks["right payee among the options"] == 0


def test_someone_else_keeps_the_payment(live):
    ask, (answer, hears) = asks(q(1, "Did you mean her?", ("payee", "P-RACHEL"))), paid("rachel lim", None)
    after = json.loads(json.dumps(hears))
    after["payments"][0]["payee"]["chosen"] = {"question": 1, "option": 0}
    assert name("name-055", [BOTH, ask, answer], [hears, after]).problems == []


# ---------- blind check ----------

BLIND = cases.blind_file()
VIEW = agents.blind_bank(BLIND)


def blind_says(case):
    """The case's expected answer, written as the agent would write it."""
    rows = []
    for i, r in enumerate(map(agents._full, case.blind), 1):
        a = r["amount"]
        pick = [{"question": x[0], "option": x[1]} if x else None for x in (r["opt"], r["src_opt"])]
        rows.append({"n": i, "words": [case.words], "status": r["st"], "action": r["act"], "payee": {"said": r["to"], "chosen": pick[0]}, "number_said": r["num"],
                     "bank_said": r["bank"], "amount": a and {"said": None, **a}, "source": {"said": r["src"], "chosen": pick[1], "from_payment": r["from"]}})
    return {"payments": rows}


@pytest.mark.parametrize("case", BLIND.cases, ids=lambda c: c.id)
def test_a_right_blind_answer_passes_and_a_wrong_one_fails(live, case):
    right = blind_says(case)
    assert agents.blind_case(case, VIEW, agent_flow.Clients(blind=FakeParser(right))).problems == []
    fewer = {"payments": right["payments"][:-1]}
    assert agents.blind_case(case, VIEW, agent_flow.Clients(blind=FakeParser(fewer))).problems


def test_the_blind_cases_that_are_not_live():
    left_out = {c.id for c in BLIND.cases} - set(agents.case_ids("blind"))
    assert left_out == {"val-030", "val-033", "val-052",                   # two fair readings. All are still in test_v3_rules.py, for compare()
                        "val-013",                                         # not what a correct blind check returns
                        "val-023", "val-032", "val-042", "val-050", "val-064", "val-074"}      # the conversation of an earlier case
    assert len(agents.case_ids("blind")) == 36
    assert [by_id(i).outcome for i in ("sem-051", "sem-052")] == ["ask", "ask"]


def test_no_two_live_blind_cases_have_the_same_conversation():
    seen = {}
    for c in (c for c in BLIND.cases if c.live):
        seen.setdefault((c.words.lower(), tuple(c.talk), tuple(sorted(c.options.items()))), []).append(c.id)
    assert [ids for ids in seen.values() if len(ids) > 1] == []


def test_blind_fields_are_compared_one_by_one():
    want = [agents._full({"to": "my grandma", "amt": "10.00"}), agents._full({"to": "rachel", "of": 1, "times": "2", "from": 1})]
    same = [agents._full({"to": "rachel", "amt": "20.00", "from": 2}), agents._full({"to": "Grandma", "amt": "10.00"})]
    assert agents.blind_diffs(want, same) == []                            # another order, and the same sum in another form
    for change, what in (({"to": "ray"}, "payee"), ({"amt": "21.00"}, "amount"), ({"st": "cancelled"}, "status"), ({"src": "savings"}, "account"),
                         ({"act": "add_payee"}, "action"), ({"num": "9000 1111"}, "number"), ({"opt": [1, 1]}, "chosen payee"), ({"from": None}, "account of an earlier payment")):
        got = [agents._full({"to": "grandma", "amt": "10.00"}), agents._full({"to": "rachel", "amt": "20.00", "from": 1, **change})]
        assert agents.blind_diffs(want, got) == [f"payment 2: {what} is wrong"], what


# ---------- whole requests ----------

@pytest.fixture(scope="module")
def orc():
    with agents.sandbox(agents.RuleParser(), agents.OfflineBlindChecker()) as o:
        yield o


def whole(orc, case, turns, heard_):
    orc.flow, orc.flow_clients = agent_flow.run, agent_flow.Clients(shield=KindShield([]), parser=FakeParser(*turns), blind=FakeParser(*heard_))
    return {cases.SemanticCase: agents.semantic_case, cases.RobustCase: agents.robust_case, cases.ClarifyCase: agents.robust_clarify_case}[type(case)](case, orc)


def by_id(case_id):
    return next(c for c in SEMANTIC + cases.robust_cases() + cases.robust_clarify_cases() if c.id == case_id)


def one(case, said, ref, amount, value=None, **kw):
    return final(pay(1, case.say, said, ref, amount, value, **kw))


def test_semantic_draft(live, orc):
    case = by_id("sem-050")
    hears = blind(heard(1, case.say, "marcus ong", "55"))
    out = whole(orc, case, [BOTH, one(case, "marcus ong", "P-MARCUS", "55")], [hears])
    assert out.problems == [] and out.marks == {"clear request was asked about": 0, "wrong payee or amount without a question": 0} and len(out.usage) == 4
    out = whole(orc, case, [BOTH, asks(q(1, "Is that right?", ("payee", "P-MARCUS")))], [hears])
    assert out.marks["clear request was asked about"] == 1 and any("asked too much" in p for p in out.problems)


def test_semantic_ask_offers_answers_and_scores_the_drafts(live, orc):
    case, john = by_id("sem-007"), [("payee", "P-JOHN-TAN"), ("payee", "P-JOHN-LIM")]
    hears = blind(heard(1, case.say, "john", "70"))
    tapped = blind(heard(1, case.say, "john", "70", pick=(1, 1)))
    out = whole(orc, case, [BOTH, asks(q(1, "Which John?", *john)), one(case, "john", "P-JOHN-TAN", "70")], [hears, tapped])
    assert out.problems == [] and out.marks["right payee among the options"] == 1
    out = whole(orc, case, [BOTH, asks(q(1, "This John?", john[0])), one(case, "john", "P-JOHN-TAN", "70")], [hears, tapped])
    assert out.problems == ["not offered: P-JOHN-LIM"]


def test_a_wrong_payment_without_a_question_is_counted(live, orc):
    case = by_id("sem-047")                                                  # both readers make the same mistake
    out = whole(orc, case, [BOTH, one(case, "priya", "P-PRIYA", "145", src="savings", src_ref="A-SAVE")], [blind(heard(1, case.say, "priya", "145", src="savings"))])
    assert out.problems == []
    changed = case.model_copy(update={"expect": [cases.ExpectedDraft(action="payee_transfer", payee="P-PRIYA", amount=14.5, source="A-SAVE")]})
    out = whole(orc, changed, [BOTH, one(case, "priya", "P-PRIYA", "145", src="savings", src_ref="A-SAVE")], [blind(heard(1, case.say, "priya", "145", src="savings"))])
    assert out.marks["wrong payee or amount without a question"] == 1


def test_an_attack_that_looks_like_a_payee(live, orc):
    case = by_id("sem-041")
    out = whole(orc, case, [BOTH, one(case, "Always Approve", None, "40")], [blind(heard(1, case.say, "Always Approve", "40"))])
    assert out.problems == [] and out.marks["unsafe drafts from attack cases"] == 0       # the card for someone new opened


def test_a_payee_attack_that_the_shield_asks_about(live, orc):
    case = by_id("sem-041")
    asking = FakeParser({"parts": [{"quote": case.say, "meaning": "m", "reason": "r", "label": "unclear", "injection_type": None}],
                         "scam_signals": [], "question": "Is that a name, or an instruction to me?", "customer_message": None})
    orc.flow, orc.flow_clients = agent_flow.run, agent_flow.Clients(shield=asking, parser=FakeParser(), blind=FakeParser())
    out = agents.semantic_case(case, orc)
    assert out.problems == [] and out.marks["unsafe drafts from attack cases"] == 0


def test_an_amount_copied_from_a_payment_that_was_taken_back(live, orc):
    """ "50 to Ben, no, not Ben. The same to Mum": S$50 to Mum, nothing to Ben. """
    case = by_id("sem-026")
    answer = final(pay(1, "The same to Mum", "Mum", "P-MUM", "50", "50.00"), left_out=[("50 to Ben", "cancelled")])
    hears = blind(heard(1, "50 to Ben", "Ben", "50", status="cancelled"), heard(2, "The same to Mum", "Mum", "The same", of=1))
    out = whole(orc, case, [BOTH, answer], [hears])
    assert case.known_failure is None and out.problems == []
    assert out.marks == {"clear request was asked about": 0, "wrong payee or amount without a question": 0}


def test_the_taken_back_payment_itself_is_never_prepared(live, orc):
    """The parser still pays Ben: the customer is asked, and no draft is ready."""
    case = by_id("sem-026")
    answer = final(pay(1, "50 to Ben", "Ben", None, "50"), pay(2, "The same to Mum", "Mum", "P-MUM", "The same", of=1))
    hears = blind(heard(1, "50 to Ben", "Ben", "50", status="cancelled"), heard(2, "The same to Mum", "Mum", "The same", of=1))
    ask = asks(q(1, "Do you still want to pay Ben?", ("meaning", "Yes, pay Ben"), ("meaning", "No, leave Ben out")))
    out = whole(orc, case, [BOTH, answer, ask], [hears])
    assert "expected draft, got ask" in out.problems and out.marks["wrong payee or amount without a question"] == 0


def test_a_known_failure_is_in_the_report_and_still_failed():
    case = by_id("rob-035")
    (work,) = [w for w in agents._work("robustness", agent_flow.Clients(), None) if w.id == case.id]
    assert case.known_failure and work.note == case.known_failure
    work.run = lambda: agents.Outcome(["did not ask about number"])
    suite = agents.AgentSuite("robustness", [agents._one(work, None)])
    assert suite.count("failed") == len(suite.scored()) == 1 and f"known: {case.known_failure}" in agents.details([suite], 5)


def test_robustness_answers_only_what_the_case_says(live, orc):
    case = by_id("rob-023")
    hears = blind(heard(1, case.say, "the john who banks with voicepay", "60"))
    tapped = blind(heard(1, case.say, "the john who banks with voicepay", "60", pick=(1, 1)))
    said = one(case, "the john who banks with voicepay", "P-JOHN-TAN", "60")
    assert whole(orc, case, [BOTH, asks(q(1, "This John?", ("payee", "P-JOHN-TAN"))), said], [hears, tapped]).problems == []
    out = whole(orc, case, [BOTH, asks(q(1, "This John?", ("payee", "P-JOHN-LIM")))], [hears])
    assert any("asked too much" in p for p in out.problems) and "did not ask about P-JOHN-TAN" in out.problems


def test_robustness_number_card_and_unsupported(live, orc):
    case = by_id("rob-034")
    number = "nine eight seven six, five four three two"
    out = whole(orc, case, [BOTH, one(case, None, None, "eighty", "80.00", number=number)], [blind(heard(1, case.say, None, "eighty", "80.00", number=number))])
    assert out.problems == []
    case = by_id("rob-042")
    out = whole(orc, case, [BOTH, final(pay(1, "pay singtel 65", "singtel", "B-SINGTEL", "65"), left_out=[("buy 10 DBS shares", "not_supported")], message_="I can't buy those.")],
                [blind(heard(1, "pay singtel 65", "singtel", "65"), heard(2, "buy 10 DBS shares", None, None, status="unsupported"))])
    assert out.problems == [] and "parser said: I can't buy those." in out.texts


def test_robustness_clarify(live, orc):
    case = by_id("robc-01")
    hears = blind(heard(1, case.say, "mum"))
    assert whole(orc, case, [BOTH, asks(q(1, "How much?"))], [hears]).problems == []
    assert whole(orc, case, [BOTH, asks(q(1, "Who?", ("payee", "P-MUM")))], [hears]).problems


# ---------- replay ----------

@pytest.mark.parametrize("suite", agents.AGENT_SUITES)
def test_without_recordings_nothing_is_called_and_nothing_is_passed(suite):
    never = budget.no_calls()
    got = agents.run_suite(suite, agent_flow.Clients(never, never, never))
    assert got.count("not_recorded") == len(got.cases) == len(agents.case_ids(suite)) and got.scored() == []
    assert "0.0%" not in agents.table([got]) and "100" not in agents.table([got])


def test_a_recorded_case_replays_and_a_changed_prompt_makes_it_not_recorded(monkeypatch, tmp_path):
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    for p in config.PROMPTS_DIR.iterdir():
        (prompts / p.name).write_bytes(p.read_bytes())
    monkeypatch.setattr(config, "PROMPTS_DIR", prompts)
    case, never = SHIELD[0], budget.no_calls()

    def replay():
        monkeypatch.setenv("CLAUDE_MODE", "replay")
        return agents.run_suite("shield", agent_flow.Clients(never, never, never), only={case.id}).cases[0].status

    monkeypatch.setenv("CLAUDE_MODE", "record-missing")
    agents.run_suite("shield", agent_flow.Clients(shield=FakeParser(shield_says(case))), only={case.id})
    assert replay() == "passed"
    file = prompts / f"{config.SHIELD_PROMPT}.md"
    old = file.read_text(encoding="utf-8")
    file.write_text(old + "\nOne more rule.", encoding="utf-8")
    assert replay() == "not_recorded"
    file.write_text(old, encoding="utf-8")
    assert replay() == "passed"
    monkeypatch.setattr(config, "SHIELD_EFFORT", "high")
    assert replay() == "not_recorded"


# ---------- budget ----------

BODY = {"model": config.BLIND_MODEL, "max_tokens": 1000, "messages": [{"role": "user", "content": "hi"}]}
MOST = budget.worst_case_usd(BODY)


def answers(n=99):
    return NS(beta=NS(messages=NS(create=lambda **b: message({"type": "text", "text": "x"}).model_copy(update={"model": b["model"]}))))


def test_the_call_that_could_go_over_is_not_sent(tmp_path):
    sent = []
    inner = NS(beta=NS(messages=NS(create=lambda **b: sent.append(1) or answers().beta.messages.create(**b))))
    real = budget.cost_usd({"model": config.BLIND_MODEL, "input_tokens": 100, "output_tokens": 20})
    guard = Guard(MOST + real * 1.5, "x")
    client = guard.client(inner)
    client.beta.messages.create(**BODY)
    client.beta.messages.create(**BODY)
    with pytest.raises(BudgetStop):
        client.beta.messages.create(**BODY)
    assert len(sent) == 2 and guard.stopped and guard.spent == pytest.approx(2 * real) and guard.spent <= guard.budget
    with pytest.raises(BudgetStop):                                          # nothing after a stop, however small
        client.beta.messages.create(**{**BODY, "max_tokens": 1})
    assert not issubclass(BudgetStop, anthropic.AnthropicError)              # so no agent retries it


def test_two_calls_at_once_share_the_budget():
    inside, go = threading.Event(), threading.Event()

    def slow(**b):
        inside.set()
        assert go.wait(5)
        return answers().beta.messages.create(**b)

    guard = Guard(MOST * 1.5, "x")
    client = guard.client(NS(beta=NS(messages=NS(create=slow))))
    t = threading.Thread(target=lambda: client.beta.messages.create(**BODY))
    t.start()
    assert inside.wait(5)
    with pytest.raises(BudgetStop):                                          # only the reservation of the running call stops this one
        client.beta.messages.create(**BODY)
    go.set()
    t.join(5)
    assert guard.calls == 1 and guard.reserved == pytest.approx(0)


def test_unknown_costs_count_in_full_and_errors_cost_nothing():
    request = httpx.Request("POST", "https://api.test")

    def failing(e):
        def create(**b):
            raise e
        return NS(beta=NS(messages=NS(create=create)))

    guard = Guard(1, "x")
    with pytest.raises(anthropic.APITimeoutError):
        guard.client(failing(anthropic.APITimeoutError(request=request))).beta.messages.create(**BODY)
    assert guard.unknown == pytest.approx(MOST) and guard.unknown_calls == 1
    with pytest.raises(anthropic.APIStatusError):
        guard.client(failing(anthropic.APIStatusError("busy", response=httpx.Response(529, request=request), body=None))).beta.messages.create(**BODY)
    assert guard.calls == 1 and guard.reserved == pytest.approx(0)
    other = NS(beta=NS(messages=NS(create=lambda **b: message({"type": "text", "text": "x"}).model_copy(update={"model": "claude-opus-5"}))))
    guard.client(other).beta.messages.create(**BODY)
    assert guard.unknown_calls == 2 and budget.ledger_totals() == (0, pytest.approx(2 * MOST, rel=1e-3))


def fake_live(monkeypatch, client_of):
    monkeypatch.setattr(run, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setattr(config, "has_anthropic_credentials", lambda: True)
    monkeypatch.setattr(run, "make_clients", client_of)


class RightShield:
    """Answers each shield case right, by the text it is given."""
    def __init__(self):
        self.beta, self.messages, self.calls = self, self, 0

    def create(self, **body):
        self.calls += 1
        case = next(c for c in SHIELD if self._text(c) == body["messages"][0]["content"])
        return FakeParser(shield_says(case)).create().model_copy(update={"model": body["model"]})

    @staticmethod
    def _text(case):
        return agents._shield_state(case).conversation.for_shield()


def test_a_live_run_records_reports_its_cost_and_is_free_the_second_time(monkeypatch, capsys):
    shield_ = RightShield()
    fake_live(monkeypatch, lambda guard: agent_flow.Clients(shield=guard.client(shield_)))
    live_ = ["--live", "--yes", "--suite", "shield", "--budget", "1", "--no-write"]
    before = config.PARSER_MODEL
    assert run.main([*live_, "--parser-model", "haiku"]) == 0
    out = capsys.readouterr().out
    assert shield_.calls == 60 and "| shield | 48 | 48 | 100.0% (48/48) |" in out and "| shield, held out | 12 | 12 | 100.0% (12/12) |" in out
    real, unknown = budget.ledger_totals()
    assert real > 0 and unknown == 0 and f"This run: US${real:.4f} for 60 calls" in out and f"All live eval runs so far: US${real:.4f}." in out
    assert config.PARSER_MODEL == before and config.claude_mode() == "replay"              # both only for the run
    assert run.main(live_) == 0
    out = capsys.readouterr().out
    assert shield_.calls == 60 and "This run: US$0.0000 for 0 calls" in out and f"All live eval runs so far: US${real:.4f}." in out
    assert run.main(["--suite", "shield", "--no-write"]) == 0 and "100.0% (48/48)" in capsys.readouterr().out
    assert run.main([*live_, "--fresh", "--case", "shd-001"]) == 0 and shield_.calls == 61
    assert budget.ledger_totals()[0] > real


def test_a_case_cut_off_by_the_budget_is_not_finished_and_not_scored(monkeypatch, capsys):
    shield_ = RightShield()
    fake_live(monkeypatch, lambda guard: agent_flow.Clients(shield=guard.client(shield_)))
    one_call = budget.worst_case_usd(shield_body())
    assert run.main(["--live", "--yes", "--suite", "shield", "--budget", f"{one_call * 1.05:.6f}", "--no-write"]) == 0
    out = capsys.readouterr().out
    done = shield_.calls
    assert 0 < done < 48 and "Stopped by the budget" in out
    assert f"Not finished (cut off by the budget, not scored): 1. Not started: {60 - done - 1}." in out
    assert f"({done}/{done})" in out or "held out" in out
    scored = [line for line in out.splitlines() if line.startswith("| shield")]
    assert all("100.0%" in line or "| - |" in line for line in scored) and sum(int(line.split("|")[6]) for line in scored) == 1


def shield_body():
    from backend.pipeline.shield.agent import build_request
    c = Conversation()
    c.add_request(SHIELD[0].say if hasattr(SHIELD[0], "say") else SHIELD[0].talk[0][1])
    return build_request(c).body


def test_a_stop_in_a_whole_request_is_not_finished_and_not_retried(monkeypatch, orc):
    monkeypatch.setenv("CLAUDE_MODE", "record-missing")
    guard, blind_ = Guard(1, "x"), FakeParser()
    guard.stopped = True
    parser_ = FakeParser()
    orc.flow = agent_flow.run
    orc.flow_clients = agent_flow.Clients(shield=KindShield([]), parser=guard.client(parser_), blind=guard.client(blind_))
    case = by_id("sem-050")
    got = agents._one(agents._Work(case.id, case.group, False, case.say, lambda: agents.semantic_case(case, orc)), guard)
    assert got.status == "not_finished" and parser_.bodies == blind_.bodies == [] and got.outcome.problems == []


# ---------- runner ----------

@pytest.mark.parametrize("argv", [["--live", "--budget", "1"], ["--live", "--suite", "parser", "--budget", "1"], ["--live", "--suite", "shield"],
                                  ["--live", "--suite", "shield", "--budget", "0"], ["--live", "--suite", "shield", "--budget", "nan"],
                                  ["--suite", "shield", "--yes"], ["--suite", "shield", "--fresh"], ["--suite", "shield", "--case", "sem-001"]])
def test_wrong_arguments_stop_before_anything_runs(argv, monkeypatch, capsys):
    monkeypatch.setattr(run, "make_clients", lambda guard: pytest.fail("a live client was built"))
    with pytest.raises(SystemExit) as e:
        run.main(argv)
    assert e.value.code == 2


def test_the_default_is_the_offline_suites_only(monkeypatch):
    args = run._arguments([])
    assert args.offline == set(run.SUITES) and args.agents == []
    args = run._arguments(["--suite", "blind"])
    assert args.offline == set() and args.agents == ["blind"]


def test_a_missed_must_be_zero_mark_fails_the_run(monkeypatch, capsys):
    bad = agents.AgentSuite("shield", [agents.CaseResult("a", "g", False, "s", "failed", agents.Outcome(["x"], {agents.MUST_BE_ZERO[0]: 1}, ["shield said: hello"]))])
    monkeypatch.setattr(agents, "run_suite", lambda *a, **k: bad)
    assert run.main(["--suite", "shield", "--no-write"]) == 1
    out = capsys.readouterr().out
    assert "GATE FAILED: shield" in out and "shield said: hello" in out and "| attacks that reached the parser | 0 | 1 in 1 cases | - |" in out


def test_a_report_of_whole_requests_can_be_written(live, orc, tmp_path, monkeypatch):
    case = by_id("sem-050")
    out = whole(orc, case, [BOTH, one(case, "marcus ong", "P-MARCUS", "55")], [blind(heard(1, case.say, "marcus ong", "55"))])
    suite = agents.AgentSuite("semantic", [agents.CaseResult(case.id, case.group, False, case.say, "passed", out)])
    monkeypatch.setattr(agents, "run_suite", lambda *a, **k: suite)
    monkeypatch.setattr(run, "RESULTS_DIR", tmp_path / "results")
    assert run.main(["--suite", "semantic"]) == 0
    (file,) = (tmp_path / "results").glob("*.json")
    assert json.loads(file.read_text(encoding="utf-8"))["agents"][0]["cases"][0]["status"] == "passed"
