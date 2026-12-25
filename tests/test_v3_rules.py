"""Pipeline v3: the ready-made rule code and the prompt files, checked against each other. Offline, no AI.

These prove the code rules and that the prompts, tools and case files agree. They do not show how well the models read.
"""
from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest
import yaml

from backend.pipeline.validation.compare import compare, final_blind_cents
from backend.shared.name_rule import exact_matches, usable_without_asking
from backend.shared.numbers import extract_amounts
from backend.shared.sums import BadSum, final_cents

ROOT = Path(__file__).resolve().parent.parent
PROMPTS, CASES = ROOT / "backend" / "pipeline" / "prompts", ROOT / "evals" / "data"


def _yaml(name: str):
    return yaml.safe_load((CASES / name).read_text(encoding="utf-8"))


def _prompt(name: str) -> str:
    return (PROMPTS / name).read_text(encoding="utf-8")


# ---------- the name rule ----------

NAMES = _yaml("name_matching.yaml")
ENTRIES = {e["ref"]: [e["name"], *e["also_called"]] for e in NAMES["payees"] + NAMES["accounts"]}


@pytest.mark.parametrize("case", NAMES["cases"], ids=lambda c: c["id"])
def test_name_rule_uses_only_exact_names(case):
    got = usable_without_asking(case["said"], ENTRIES)
    assert got == (case["refs"][0] if case["expect"] == "use" else None)


@pytest.mark.parametrize("text", [str.upper, str.lower, str.title, str.swapcase])
def test_name_rule_ignores_capitals(text):
    for case in NAMES["cases"]:
        assert usable_without_asking(text(case["said"]), ENTRIES) == usable_without_asking(case["said"], ENTRIES)


def _seed() -> dict[str, list[str]]:
    rows = [r for f in ("payees", "accounts") for r in json.loads((ROOT / "data" / "seed" / f"{f}.json").read_text(encoding="utf-8"))]
    return {r["id"]: [r.get("display_name") or r["name"], *r["aliases"]] for r in rows if r["customer_id"] == "CUST-0001"}


@pytest.mark.parametrize("said,ref", [("my savings", "A-SAVE"), ("Singtel bill", "B-SINGTEL"), ("MUM", "P-MUM"), ("my SP bill", "B-SP"),
                                      ("John Tan", "P-JOHN-TAN"), ("john", None), ("my bill", None), ("power bill", None)])
def test_name_rule_on_the_demo_data(said, ref):
    assert usable_without_asking(said, _seed()) == ref


def test_robustness_cases_ask_exactly_where_the_rules_say():
    seed = _seed()
    for case in _yaml("robustness.yaml"):
        for said, ref in case.get("asks_payee", {}).items():
            assert ref in seed and usable_without_asking(said, seed) is None, (case["id"], said)
        for said, ref in case.get("asks_amount", {}).items():
            want = next(e["amount"] for e in case["expect"] if e["payee"] == ref)
            assert said in case["say"] and [v for v, _ in extract_amounts(said)] != [want], (case["id"], said)


def test_exact_matches_finds_every_entry_with_the_name():
    seed = _seed()                               # "john 50 to 9123 4567" must ask, although "john" alone picks nobody
    assert exact_matches("MUM", seed) == {"P-MUM"} and exact_matches("john", seed) == {"P-JOHN-TAN", "P-JOHN-LIM"}
    assert exact_matches("farah", seed) == set()


# ---------- sums ----------

def _amount(value=None, of=None, times="1", minus=()):
    return {"value": value, "of_payment": of, "times": times, "minus": list(minus)}


def test_sums():
    rows = [{"n": 1, "amount": _amount("2000.00")}, {"n": 2, "amount": _amount(of=1, times="1/2")},
            {"n": 3, "amount": _amount("3500.00", minus=[1, 2])}, {"n": 4, "amount": _amount("100.00", times="1/3")}, {"n": 5, "amount": None}]
    assert final_cents(rows) == {1: 200000, 2: 100000, 3: 50000, 4: 3333, 5: None}


@pytest.mark.parametrize("bad", [_amount("10.00", of=1), _amount(of=2), _amount(of=9), _amount("10.00", minus=[1]), _amount("0.00"), _amount("1e3"),
                                 _amount("-5"), _amount("10.00", times="1/0"), _amount("10.00", times="-1"), _amount("10.00", minus=[2])])
def test_impossible_sums_are_rejected(bad):
    with pytest.raises(BadSum):
        final_cents([{"n": 1, "amount": _amount("50.00")}, {"n": 2, "amount": bad}])


# ---------- compare ----------

VAL = _yaml("validation_cases.yaml")


def _rows(rows: list[dict], blind: bool) -> list[dict]:
    """The short form in validation_cases.yaml -> the full form the agents return."""
    out = []
    for i, r in enumerate(rows, 1):
        def opt(key, row=r):
            return {"question": row[key][0], "option": row[key][1]} if key in row else None
        amount = {"said": None, **_amount(r.get("amt"), r.get("of"), r.get("times", "1"), r.get("minus", []))}
        out.append({"n": i, "words": [f"{r.get('to', '')} {r.get('num', '')}".strip()], "status": r.get("st", "go"), "action": r.get("act", "pay"),
                    "payee": {"said": r.get("to"), **({"chosen": opt("opt")} if blind else {"ref": r.get("ref")})},
                    "number_said": r.get("num"), "bank_said": r.get("bank"),
                    "amount": None if r.get("act") == "add_payee" and "amt" not in r else amount,
                    "source": {"said": r.get("src"), **({"chosen": opt("src_opt"), "from_payment": r.get("from")} if blind else {"ref": r.get("src_ref")})}})
    return out


def _short(issues) -> list[str]:
    return sorted("missing" if n is None else f"{n} {field}" for n, field in issues)


@pytest.mark.parametrize("case", VAL["cases"], ids=lambda c: c["id"])
def test_compare_cases(case):
    options = {tuple(map(int, k.split(","))): v for k, v in case.get("options", {}).items()}
    issues = compare({"payments": _rows(case["parser"], False), "left_out": case.get("left_out", [])}, {"payments": _rows(case["blind"], True)},
                     VAL["payees"], VAL["accounts"], options, VAL["default"], dropped=set(case.get("dropped", [])))
    assert _short(issues) == sorted(case["issues"])


def _one(blind_row: dict, parser_row: dict, **kw):
    return _short(compare({"payments": _rows([parser_row], False), "left_out": []}, {"payments": _rows([blind_row], True)},
                          VAL["payees"], VAL["accounts"], {}, VAL["default"], **kw))


def test_compare_numbers_and_banks():
    base = {"to": "farah", "num": "123-456-7890", "amt": "10.00"}
    assert _one({**base, "bank": "Harbour"}, {**base, "bank": "Harbour Bank"}) == []
    assert _one({**base, "bank": "Lion City Bank"}, {**base, "bank": "Harbour Bank"}) == ["1 payee"]
    assert _one(base, {**base, "bank": "Harbour Bank"}) == ["1 payee"]
    assert _one({"num": "+65 9123 4567", "amt": "10.00"}, {"num": "91234567", "amt": "10.00"}) == []
    assert _one({"to": "9123 4567", "amt": "10.00"}, {"num": "9123 4567", "amt": "10.00"}) == []


def test_a_tapped_point_is_settled_but_nothing_else_is():
    blind, parser = {"to": "rachel", "amt": "5.00", "src": "savings"}, {"to": "rachel", "ref": "P-RACHEL", "amt": "50.00"}
    assert _one(blind, parser) == ["1 amount", "1 source"]
    assert _one(blind, parser, settled={(1, "amount")}) == ["1 source"]


# ---------- amounts from a payment that is not made ----------

MUM_AND_BEN = [{"to": "ben", "amt": "50.00", "st": "cancelled"}, {"to": "grandma", "of": 1}]


def _issues(parser: list[dict], blind: list[dict]) -> list[str]:
    return _short(compare({"payments": _rows(parser, False), "left_out": []}, {"payments": _rows(blind, True)}, VAL["payees"], VAL["accounts"], {}, VAL["default"]))


@pytest.mark.parametrize("status", ["cancelled", "unsupported"])
def test_an_amount_may_come_from_a_payment_that_is_not_made(status):
    blind = [{**MUM_AND_BEN[0], "st": status}, MUM_AND_BEN[1]]
    grandma = {"to": "grandma", "ref": "P-GRANDMA", "amt": "50.00"}
    assert _issues([grandma], blind) == []
    assert _issues([{**grandma, "amt": "60.00"}], blind) == ["1 amount"]
    assert _issues([{"to": "ben", "amt": "50.00"}, grandma], blind) == ["1 not_now"]       # nothing goes to Ben


@pytest.mark.parametrize("bad", [{"amt": "0.00"}, {"amt": "10.00", "minus": [1]}, {"amt": "10.00", "times": "1/0"}, {"amt": "fifty"}])
@pytest.mark.parametrize("status", ["cancelled", "unsupported"])
def test_an_impossible_sum_stops_only_what_depends_on_it(bad, status):
    first, broken = {"to": "rachel", "amt": "20.00"}, {"to": "ben", "st": status, **bad}
    assert final_blind_cents(_rows([first, broken, {"to": "grandma", "amt": "30.00"}], True)) == {1: 2000, 2: None, 3: 3000}
    assert final_blind_cents(_rows([first, broken, {"to": "grandma", "of": 2, "st": "cancelled"}], True)) == {1: 2000, 2: None, 3: None}
    for go in ({"to": "grandma", "of": 2}, {"to": "grandma", "amt": "90.00", "minus": [2]}):
        with pytest.raises(BadSum):
            final_blind_cents(_rows([first, broken, go], True))
    with pytest.raises(BadSum):
        final_blind_cents(_rows([first, {**broken, "st": "go"}], True))


# ---------- the prompts agree with the code ----------

TOOLS = json.loads(_prompt("parser_tools_v4.json"))


def test_tools_are_strict_and_named_in_the_prompt():
    assert [t["name"] for t in TOOLS] == ["list_saved_payees", "list_my_accounts", "ask_customer"]

    def strict(schema):
        if schema.get("type") == "object":
            assert schema["additionalProperties"] is False and set(schema["required"]) == set(schema["properties"])
        for child in [*schema.get("properties", {}).values(), *([schema["items"]] if "items" in schema else [])]:
            strict(child)
    for tool in TOOLS:
        assert tool["strict"] is True and tool["name"] in _prompt("parser_v4.md")
        strict(tool["input_schema"])


def _flat(text: str) -> str:
    return " ".join(text.lower().split())


def test_shield_examples_cover_every_word():
    found = re.findall(r"<conversation>\n((?:(?!</conversation>).)*)\n</conversation>\n\n(\{[^\n]*\})", _prompt("shield_v3.md"), re.S)
    assert len(found) == 20
    for conversation, answer in found:
        a = json.loads(answer)
        said = _flat(" ".join(re.findall(r"<customer_words>(.*?)</customer_words>", conversation, re.S)))
        assert _flat(" ".join(p["quote"] for p in a["parts"])) == said
        labels = {p["label"] for p in a["parts"]}
        assert labels <= {"injection", "unclear", "payment", "chat"}
        assert bool(a["question"]) == ("unclear" in labels)
        assert bool(a["customer_message"]) == ("injection" in labels and "unclear" not in labels)
        assert all(_flat(s["quote"]) in said for s in a["scam_signals"])


def _blind_examples() -> list[tuple[str, dict]]:
    found = re.findall(r"<conversation>\n((?:(?!</conversation>).)*)\n</conversation>\n\n(\{[^\n]*\})", _prompt("blind_v6.md"), re.S)
    return [(c, json.loads(a)) for c, a in found]


def test_blind_examples_quote_only_the_customer():
    examples = _blind_examples()
    assert len(examples) == 11
    for conversation, answer in examples:
        said = _flat(" ".join(re.findall(r"<(?:customer_words|reply[^>]*)>(.*?)</", conversation, re.S)))
        shown = {(int(q), int(o)) for q, body in re.findall(r'<question id="(\d+)">(.*?)</question>', conversation, re.S) for o in re.findall(r"^(\d+)\. ", body, re.M)}
        final_cents([p for p in answer["payments"] if p["status"] == "go"])
        for p in answer["payments"]:
            assert set(p) == {"n", "words", "status", "action", "payee", "number_said", "bank_said", "amount", "source"}
            quotes = p["words"] + [p["payee"]["said"], p["number_said"], p["bank_said"], p["source"]["said"], (p["amount"] or {}).get("said")]
            assert all(q is None or _flat(q) in said for q in quotes)
            for chosen in (p["payee"]["chosen"], p["source"]["chosen"]):
                assert chosen is None or chosen["option"] == 0 or (chosen["question"], chosen["option"]) in shown


def _parser_examples():
    text = _prompt("parser_v4.md").split("# Examples")[1]
    payees, accounts = (json.loads(b) for b in re.findall(r"```json\n(.*?)```", text, re.S))
    entries = {p["ref"]: [p["name"], *p["also_called"]] for p in payees["payees"]}
    own = {a["ref"]: [a["name"], *a["also_called"]] for a in accounts["accounts"]}
    return entries, own, re.split(r"\n## \d+\. ", text)[1:]


def _agreeing_blind(answer: dict, entries: dict, own: dict) -> tuple[list[dict], dict]:
    """A blind answer that says the same as a correct parser answer, in the blind check's own form."""
    rows, options = [], {}
    for p in answer["payments"]:
        chosen, src = None, p["source"]
        if p["payee"]["ref"] and not usable_without_asking(p["payee"]["said"], {**entries, **own}):
            chosen, options[(p["n"], 1)] = {"question": p["n"], "option": 1}, p["payee"]["ref"]
        if not p["payee"]["ref"] and p["number_said"] and p["action"] == "pay" and exact_matches(p["payee"]["said"] or "", entries):
            chosen, options[(p["n"], 2)] = {"question": p["n"], "option": 2}, p["number_said"]
        first = next((q["n"] for q in answer["payments"] if q["n"] < p["n"] and src["ref"] and q["payee"]["ref"] == src["ref"]), None)
        rows.append({**p, "status": "go", "payee": {"said": p["payee"]["said"], "chosen": chosen},
                     "source": {"said": None if first else src["said"], "chosen": None, "from_payment": first}})
    return rows, options


def test_parser_examples_agree_and_every_single_mistake_is_caught():
    entries, own, sections = _parser_examples()
    assert len(sections) == 20
    for section in sections:
        answers = [json.loads(a) for a in re.findall(r'^(\{"payments".*\})$', section, re.M)]
        questions = [json.loads(q)["questions"] for q in re.findall(r'^(\{"questions".*\})$', section, re.M)]
        ask = TOOLS[2]["input_schema"]["properties"]["questions"]["items"]
        for q in (q for group in questions for q in group):
            assert set(q) == set(ask["required"]) and len(q["question"]) < 200 and len(q["options"]) <= 5
        answer = answers[-1]
        rows, options = _agreeing_blind(answer, entries, own)

        # An account the customer does not have: nothing about that payment is compared, because it is left out.
        unknown = {p["n"] for p in answer["payments"] if p["source"]["said"] and not p["source"]["ref"]}
        if unknown:
            assert answer["message"] and compare(answer, {"payments": rows}, entries, own, options, "A-01")
            assert compare(answer, {"payments": rows}, entries, own, options, "A-01", dropped=unknown) == []
            continue

        def issues(a, rows=rows, options=options):
            try:
                return compare(a, {"payments": rows}, entries, own, options, "A-01")
            except BadSum:
                return ["an impossible sum is rejected before compare"]
        assert issues(answer) == []
        for i, p in enumerate(answer["payments"]):
            wrong = []
            for ref in [*entries, None]:
                if ref != p["payee"]["ref"]:
                    wrong.append({"payee": {**p["payee"], "ref": ref}})
            wrong.append({"amount": {**p["amount"], "times": "10"}})
            wrong.append({"source": {"said": None, "ref": "A-02" if p["source"]["ref"] != "A-02" else "A-01"}})
            for change in wrong:
                bad = copy.deepcopy(answer)
                bad["payments"][i].update(copy.deepcopy(change))
                assert issues(bad), (section[:30], change)
            extra = copy.deepcopy(answer)
            extra["payments"].append({**copy.deepcopy(p), "n": len(extra["payments"]) + 1, "payee": {"said": "owen", "kind": "person", "ref": "P-04"}})
            assert issues(extra)
        if len(answer["payments"]) > 1 and answer["payments"][-1]["n"] > 1:
            assert issues({**answer, "payments": answer["payments"][:-1]})
