"""Works out the amounts an agent described as sums. The LLM never does the maths; this function does.

Used by the parser check, the compare step and the validator, so all three always get the same number.
"""
from __future__ import annotations

import re
from fractions import Fraction
from math import floor

_VALUE = re.compile(r"\d{1,9}(?:\.\d{1,2})?")            # "250.00"
_TIMES = re.compile(r"\d{1,4}(?:\.\d{1,4})?|\d{1,4}/\d{1,4}")   # "1", "0.5", "1/2"


class BadSum(ValueError):
    """The sum can't be worked out: the answer that holds it is rejected."""


def final_cents(payments: list[dict]) -> dict[int, int | None]:
    """n -> cents. (value or amount of an earlier payment) x times - (earlier payments), rounded down to the cent."""
    out: dict[int, int | None] = {}
    for p in payments:
        a = p["amount"]
        if a is None or (a["value"] is None and a["of_payment"] is None):
            out[p["n"]] = None
            continue
        try:
            if (a["value"] is None) == (a["of_payment"] is None):
                raise BadSum("needs exactly one base")
            if a["value"] is not None and not _VALUE.fullmatch(a["value"]) or not _TIMES.fullmatch(a["times"]):
                raise BadSum("not a plain number")
            base = Fraction(a["value"]) * 100 if a["value"] is not None else Fraction(out[a["of_payment"]])
            cents = floor(base * Fraction(a["times"]) - sum(out[m] for m in a["minus"]))
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as e:      # a later, missing or empty payment
            raise BadSum(f"payment {p['n']}: {e}") from e
        if cents <= 0:
            raise BadSum(f"payment {p['n']}: not above zero")
        out[p["n"]] = cents
    return out
