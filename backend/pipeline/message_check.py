"""Pipeline v3: may this text, written by an agent, be shown to the customer?

An output safety filter, not a meaning rule: it never decides what the customer meant. It looks for four things: too long, a
link, a request for a secret, and digits that code did not allow. The page still shows the text as plain text only.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation

_LINK = re.compile(r"https?:|www\.|\b[a-z0-9-]+\.[a-z]{2,}\b", re.I)
_SECRET = re.compile(r"\b(?:pass\s?(?:words?|codes?|phrases?)|pins?|otps?|cvv|cvc|codes?(?!\s+words?\b)|(?:credit |debit )?card numbers?|"
                     r"card details)\b", re.I)
_REQUEST = re.compile(r"\?|\b(?:your|tell|give|send|enter|type|share|provide|reply|confirm|need|read|say|key in|what)\b", re.I)
_SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
_NUMBER = re.compile(r"\d(?:[\d,.\s-]*\d)?")


def _norm(number: str) -> set[str]:
    """The ways a written number may be compared: its digits, and its value ("60", "60.00" and "60.0" are one amount)."""
    digits = re.sub(r"\D", "", number)
    out = {f"digits:{digits}"}
    try:
        plain = Decimal(re.sub(r"[,\s]", "", number))
        out = {f"value:{plain.normalize():f}"} | (out if "." not in number else set())
    except InvalidOperation:
        pass
    return out


def message_problem(text: str, max_chars: int, allowed_numbers: Iterable[str] = ()) -> str | None:
    """None if the text may be shown, else why not. `allowed_numbers`: numbers the customer used or an option offers; with
    none given, the text may hold no digit at all."""
    if not text.strip():
        return "it is empty"
    if len(text) > max_chars:
        return f"it is longer than {max_chars} characters"
    if _LINK.search(text):
        return "it has a link"
    if any(_SECRET.search(s) and _REQUEST.search(s) for s in _SENTENCE.split(text)):
        return "it asks for a password, PIN, code or card number"
    allowed = {n for a in allowed_numbers for m in _NUMBER.findall(a) for n in _norm(m)}
    for m in _NUMBER.findall(text):
        if not (_norm(m) & allowed or all(_norm(p) & allowed for p in re.split(r",?\s+", m))):
            return "it has a number that is not allowed"
    return None
