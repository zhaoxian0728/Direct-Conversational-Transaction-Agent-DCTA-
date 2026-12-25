"""The compare step: do the parser's list and the blind check's list say the same thing?

Plain code, no AI, no list of phrases. It returns the differences; an empty list means the two readings agree.
It compares MEANING after code has worked it out (which entry a name points to, the final cents), not wording.

parser: {"payments": [...], "left_out": [...]}   as in parser_v4.md
blind:  {"payments": [...]}                      as in blind_v6.md
entries / accounts: ref -> [name, other names...];  options: (question, option) -> ref or text shown on the button.
         Option 0 means the customer said none of these.
settled: {(n, field)}: points the customer TAPPED in the confirm round; the caller has already checked that the
         draft holds exactly the tapped value.
dropped: payment numbers that code leaves out because the customer named an account they don't have. They still count
         in the sums and in the pairing, but nothing about them is a difference: they will not be paid.
pairs:   filled in for the caller: parser payment n -> the blind check's n it was compared with. It changes no result.
"""
from __future__ import annotations

import re
from itertools import permutations

from backend.shared.name_rule import _words, usable_without_asking
from backend.shared.sums import BadSum, final_cents

FIELDS = ("action", "payee", "amount", "source")


def _num(text: str | None) -> str:
    digits = re.sub(r"[^0-9a-z@.]", "", (text or "").lower())
    return digits[2:] if len(digits) == 10 and digits.startswith("65") else digits


def _blind_number(b: dict) -> str:
    """The number the blind check heard, also when it put it in `said` ("20 to 9123 4567")."""
    said = b["payee"]["said"] or ""
    return _num(b["number_said"]) or (_num(said) if len(re.sub(r"\D", "", said)) >= 7 else "")


def _same_bank(a: str | None, b: str | None) -> bool:
    """"Harbour" and "Harbour Bank" are the same; a bank only one reader heard is a difference."""
    return not (a or b) or _overlap(a, b)


def _overlap(a: str | None, b: str | None) -> bool:
    """One description holds all the words of the other ("farah" / "my friend farah")."""
    x, y = set(_words(a or "")), set(_words(b or ""))
    return bool(x and y) and (x <= y or y <= x)


def _pick(field: dict, entries: dict, options: dict) -> str | None:
    """The entry the blind check's words point to: the option the customer chose, else an exact saved name."""
    if field["chosen"]:
        ref = options.get((field["chosen"]["question"], field["chosen"]["option"]))
        return ref if ref in entries else None         # a typed number or "none of these" is not an entry
    return usable_without_asking(field["said"], entries) if field["said"] else None


def _default_source(dest: str | None, accounts: dict, default: str) -> str | None:
    """No account named: the default one, or the only other one when the money goes INTO the default account."""
    if dest != default:
        return default
    others = [a for a in accounts if a != default]
    return others[0] if len(others) == 1 else None


def _source(b: dict, by_n: dict, everyone: dict, accounts: dict, options: dict, default: str) -> str | None:
    s = b["source"]
    if s["said"] or s["chosen"]:
        return _pick(s, accounts, options)
    if s["from_payment"] is not None:
        first = by_n.get(s["from_payment"])
        ref = _pick(first["payee"], everyone, options) if first else None
        return ref if ref in accounts else None
    return _default_source(_pick(b["payee"], everyone, options), accounts, default)


def final_blind_cents(payments: list[dict]) -> dict[int, int | None]:
    """The blind check's payments: n -> cents. Sums run over all of them, because "the same to Mum" may copy the amount of a payment
    that was taken back or is unsupported. If the amount of a payment that is not "go" can't be worked out, it has none.
    Raises BadSum for a "go" payment, also when it depends on such an amount."""
    rows: list[dict] = []
    for p in payments:
        try:
            final_cents([*rows, p])
        except BadSum:
            if p["status"] == "go":
                raise
            p = {**p, "amount": None}
        rows.append(p)
    return final_cents(rows)


def compare(parser: dict, blind: dict, entries: dict, accounts: dict, options: dict, default: str,
            settled: set[tuple[int, str]] = frozenset(), dropped: set[int] = frozenset(),
            pairs: dict[int, int] | None = None) -> list[tuple[int | None, str]]:
    """[(parser payment n, field or 'not_now' or 'extra'), (None, 'missing: words')]"""
    everyone = {**entries, **accounts}
    ps, bs = parser["payments"], blind["payments"]
    pc = final_cents(ps)
    bc = final_blind_cents(bs)
    by_n = {b["n"]: b for b in bs}

    def agree(p: dict, b: dict) -> dict[str, bool]:
        ref, theirs = p["payee"]["ref"], _pick(b["payee"], everyone, options)
        same_number = _num(p["number_said"]) == _blind_number(b) and _same_bank(p["bank_said"], b["bank_said"])
        if ref:                                     # the parser check has asked if a number did not fit the entry
            payee = theirs == ref and same_number
        else:                                       # someone new
            names = (_overlap(p["payee"]["said"], b["payee"]["said"])
                     or (bool(p["number_said"]) and not (p["payee"]["said"] and b["payee"]["said"])))
            # Neither reading may point to a saved entry, unless both heard the same number (that is where the money goes;
            # the parser check has asked about it) or both heard "save this payee" (the card checks if the name is taken).
            by_name = not b["payee"]["chosen"] and (bool(p["number_said"]) or p["action"] == b["action"] == "add_payee")
            payee = (theirs is None or by_name) and same_number and names
        src = p["source"]["ref"] or _default_source(ref, accounts, default)
        return {"action": p["action"] == b["action"], "payee": payee,
                "amount": b["status"] != "go" or pc[p["n"]] == bc.get(b["n"]),
                "source": src is not None and src == _source(b, by_n, everyone, accounts, options, default)}

    grid = {(p["n"], b["n"]): agree(p, b) for p in ps for b in bs}

    def score(p: dict, b: dict) -> tuple:
        g = grid[(p["n"], b["n"])]
        return (3 * g["payee"] + 2 * g["amount"] + g["source"] + g["action"] + (b["status"] == "go"),)

    # Pair the lists so that they agree as much as possible. Requests are small; long ones are paired greedily.
    slots = bs + [None] * len(ps)
    best = max(permutations(range(len(slots)), len(ps)) if len(slots) <= 8 else [_greedy(ps, bs, score)],
               key=lambda pick: sum(score(p, slots[i])[0] if slots[i] and (grid[(p["n"], slots[i]["n"])]["payee"]
                                    or grid[(p["n"], slots[i]["n"])]["amount"]) else 0 for p, i in zip(ps, pick)),
               default=())
    out: list[tuple[int | None, str]] = []
    used = set()
    for p, i in zip(ps, best):
        b = slots[i]
        if b is None or not (grid[(p["n"], b["n"])]["payee"] or grid[(p["n"], b["n"])]["amount"]):
            if p["n"] not in dropped:
                out.append((p["n"], "extra"))
            continue
        used.add(b["n"])
        if pairs is not None:
            pairs[p["n"]] = b["n"]
        if p["n"] in dropped:
            continue
        if b["status"] != "go":
            out.append((p["n"], "not_now"))
            continue
        out += [(p["n"], f) for f in FIELDS if not grid[(p["n"], b["n"])][f] and (p["n"], f) not in settled]
    told = [set(_words(x["said"])) for x in parser["left_out"] if x["reason"] != "cancelled"]
    for b in bs:
        if b["status"] == "go" and b["n"] not in used:
            words = set(_words(" ".join(b["words"])))
            if not any(words <= t or t <= words for t in told):       # left out AND the customer was told: fine
                out.append((None, "missing: " + " / ".join(b["words"])))
    return [x for x in out if (x[0], x[1]) not in settled]


def _greedy(ps: list, bs: list, score) -> tuple:
    free, pick = list(range(len(bs) + len(ps))), []
    for p in ps:
        i = max(free, key=lambda k: score(p, bs[k])[0] if k < len(bs) else 0)
        free.remove(i)
        pick.append(i)
    return tuple(pick)
