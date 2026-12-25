"""`python -m evals.make_cases`: generate template parser cases (docs/07 B).

Phrase templates x payees x amount forms. The script picks the payee and the amount, so it also writes the
answer; no model is involved. Fixed seed: a rerun writes the same files.
Writes evals/data/parser_generated.yaml (80%) and the generated block of evals/data/heldout.yaml (every 5th case).
"""
from __future__ import annotations

import json
import random
from decimal import Decimal
from pathlib import Path

from backend.shared import config

from .cases import DATA_DIR

SEED = 20261217
CUSTOMER = "CUST-0001"
N_SINGLE, N_DOUBLE = 80, 20
GAP = 20     # docs/10: the resolver asks "50 or 50,000?" for a bare number word 20x below the usual amount

# (words said, value). Bare number words are skipped where the plausibility question would rightly fire.
AMOUNTS = [("fifty", "50.00"), ("50", "50.00"), ("$50.00", "50.00"), ("a grand", "1000.00"), ("5k", "5000.00"),
           ("182 dollars 40", "182.40"), ("$1,200", "1200.00"), ("two hundred", "200.00"), ("75 dollars", "75.00"),
           ("S$65.50", "65.50"), ("three thousand", "3000.00"), ("1.5k", "1500.00")]
BARE_WORDS = {"fifty", "two hundred"}

# payee id -> names a customer would say (unique among CUST-0001's payees; never a bare "john")
NAMES = {
    "P-JOHN-TAN": ["john tan"], "P-JOHN-LIM": ["john lim"], "P-MUM": ["mum", "my mum"],
    "P-LANDLORD": ["my landlord"], "P-PRIYA": ["priya", "priya nair"], "P-MARCUS": ["marcus", "marcus ong"],
    "P-SARAH": ["sarah", "sarah chua"], "P-KUMAR": ["kumar plumbing"],
    "B-SP": ["SP", "SP group"], "B-SINGTEL": ["singtel"], "B-TOWNCOUNCIL": ["town council"],
}
PAYNOW = [("9123 4567", "91234567"), ("98765432", "98765432"), ("8765 4321", "87654321")]

TEMPLATES = {
    "person": ["send {amount} to {name}", "pay {name} {amount}", "transfer {amount} to {name}",
               "can you send {name} {amount} please", "give {name} {amount}"],
    "biller": ["pay my {name} bill {amount}", "pay {name} {amount}", "pay the {name} bill, {amount}"],
    "card": ["pay {amount} to my credit card", "pay my visa {amount}", "pay off my credit card, {amount}"],
    "own_in": ["move {amount} to my savings", "transfer {amount} to my savings account"],
    "own_out": ["move {amount} from my savings to my current account"],
    "paynow": ["paynow {amount} to {name}", "send {amount} to {name} by PayNow"],
}
ACTION = {"person": "payee_transfer", "biller": "bill_payment", "card": "card_payment",
          "own_in": "own_transfer", "own_out": "own_transfer", "paynow": "paynow"}


def _usual() -> dict[str, Decimal]:
    rows = json.loads((config.SEED_DIR / "payees.json").read_text(encoding="utf-8"))
    return {r["id"]: Decimal(r["usual_amount"]) for r in rows if r["customer_id"] == CUSTOMER}


def _singles() -> list[dict]:
    usual = _usual()
    missing = set(NAMES) - set(usual)
    if missing:
        raise ValueError(f"seed has no {sorted(missing)} for {CUSTOMER}")
    out = []
    for kind, templates in TEMPLATES.items():
        if kind in ("person", "biller"):
            targets = [(n, pid) for pid, names in NAMES.items() if (pid[0] == "P") == (kind == "person") for n in names]
        elif kind == "card":
            targets = [("", "C-VP-VISA")]
        elif kind == "paynow":
            targets = PAYNOW
        else:
            targets = [("", "A-SAVE" if kind == "own_in" else "A-MULTI")]
        for t in templates:
            for name, payee in targets:
                for words, value in AMOUNTS:
                    if words in BARE_WORDS and usual.get(payee, Decimal(0)) >= Decimal(value) * GAP:
                        continue
                    exp = {"action": ACTION[kind], "payee": payee, "amount": value}
                    if kind == "own_out":
                        exp["source"] = "A-SAVE"
                    out.append({"say": t.format(amount=words, name=name), "expect": [exp]})
    return out


def generate() -> list[dict]:
    rng = random.Random(SEED)
    singles = _singles()
    picked = rng.sample(singles, N_SINGLE)
    pool = [s for s in singles if s["expect"][0]["action"] != "own_transfer"]
    doubles = []
    while len(doubles) < N_DOUBLE:
        a, b = rng.sample(pool, 2)
        if a["expect"][0]["payee"] == b["expect"][0]["payee"]:
            continue
        joiner = rng.choice([" and ", ", then ", " and then ", ". Also "])
        doubles.append({"say": a["say"] + joiner + b["say"], "expect": a["expect"] + b["expect"]})
    cases = picked + doubles
    for i, c in enumerate(cases, 1):
        c["id"] = f"gen-{i:03d}"
    return cases


def _yaml(c: dict, suite: str | None = None) -> str:
    lines = [f"- id: {c['id']}"]
    if suite:
        lines.append(f"  suite: {suite}")
    lines += [f"  say: {json.dumps(c['say'])}", "  expect:"]
    for e in c["expect"]:
        extra = f", source: {e['source']}" if "source" in e else ""
        lines.append(f"    - {{action: {e['action']}, payee: \"{e['payee']}\", amount: {e['amount']}{extra}}}")
    return "\n".join(lines)


GEN_HEADER = ("# GENERATED by `python -m evals.make_cases` (fixed seed). Do not edit: change the templates in\n"
              "# evals/make_cases.py and rerun. Every 5th generated case lives in heldout.yaml instead.\n\n")
BEGIN, END = "# BEGIN GENERATED (python -m evals.make_cases)", "# END GENERATED"


def write(data_dir: Path = DATA_DIR) -> tuple[int, int]:
    cases = generate()
    held = [c for i, c in enumerate(cases) if i % 5 == 4]
    train = [c for i, c in enumerate(cases) if i % 5 != 4]
    (data_dir / "parser_generated.yaml").write_text(GEN_HEADER + "\n\n".join(_yaml(c) for c in train) + "\n",
                                                    encoding="utf-8")
    heldout = data_dir / "heldout.yaml"
    text = heldout.read_text(encoding="utf-8") if heldout.exists() else f"{BEGIN}\n{END}\n"
    head, rest = text.split(BEGIN, 1)
    tail = rest.split(END, 1)[1]
    block = "\n\n".join(_yaml(c, "parser") for c in held)
    heldout.write_text(f"{head}{BEGIN}\n{block}\n{END}{tail}", encoding="utf-8")
    return len(train), len(held)


if __name__ == "__main__":
    n_train, n_held = write()
    print(f"Wrote {n_train} cases to parser_generated.yaml and {n_held} to heldout.yaml")
