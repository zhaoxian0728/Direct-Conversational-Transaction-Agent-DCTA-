"""PayNow proxy types, format checks and NRIC/FIN masking. Pure functions: no I/O, no database.

Proxy types (docs/03): Singapore mobile, NRIC/FIN, UEN, VPA. A proxy that fails its format check is never
resolved; the customer is asked to say it again (fail closed).
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any, Literal

ProxyType = Literal["mobile", "nric", "uen", "vpa"]

# Open (docs/10): synthetic VPA format `handle@bankcode`; the docs don't define one and the real scheme
# isn't needed for a play-money demo. Bank codes are the demo banks only.
VPA_BANKS = {"vpay": "VoicePay", "harbour": "Harbour Bank", "lioncity": "Lion City Bank"}

_MOBILE = re.compile(r"[89]\d{7}")
_NRIC = re.compile(r"[STFGM]\d{7}[A-Z]")
_UEN_BUSINESS = re.compile(r"\d{8}[A-Z]")
_UEN_LOCAL = re.compile(r"(\d{4})\d{5}[A-Z]")
_UEN_OTHER = re.compile(r"[TSR]\d{2}[A-Z]{2}\d{4}[A-Z]")
_VPA = re.compile(r"([a-z0-9][a-z0-9._-]{2,29})@([a-z]+)")

_WEIGHTS = (2, 7, 6, 5, 4, 3, 2)
_OFFSET = {"S": 0, "T": 4, "F": 0, "G": 4, "M": 3}
_LETTERS = {"S": "JZIHGFEDCBA", "T": "JZIHGFEDCBA", "F": "XWUTRQPNMLK", "G": "XWUTRQPNMLK", "M": "XWUTRQPNJLK"}

PROBLEM = {
    "nric": "That NRIC/FIN doesn't look right (the check letter doesn't match). Please say it again.",
    "uen": "That UEN doesn't look right. Please say it again.",
    "vpa": "That VPA doesn't look right. It should look like name@vpay. Please say it again.",
    None: "I didn't recognise that as a mobile number, NRIC/FIN, UEN or VPA. Please say it again.",
}


def nric_check_letter(body: str) -> str:
    """Check letter for prefix + 7 digits ("S1234567" -> "D")."""
    prefix, digits = body[0].upper(), body[1:8]
    total = sum(int(d) * w for d, w in zip(digits, _WEIGHTS)) + _OFFSET[prefix]
    return _LETTERS[prefix][total % 11]


def nric_valid(p: str) -> bool:
    p = p.upper()
    return bool(_NRIC.fullmatch(p)) and nric_check_letter(p[:8]) == p[8]


def _uen_valid(p: str) -> bool:
    if _UEN_BUSINESS.fullmatch(p) or _UEN_OTHER.fullmatch(p):
        return True
    m = _UEN_LOCAL.fullmatch(p)
    return bool(m) and 1900 <= int(m.group(1)) <= date.today().year


def classify(proxy: str) -> ProxyType | None:
    """The type a proxy *looks like* (shape only; `format_problem` also checks checksums and bank codes)."""
    p = proxy or ""
    if "@" in p:
        return "vpa"
    p = p.upper()
    if _MOBILE.fullmatch(p):
        return "mobile"
    if _NRIC.fullmatch(p):
        return "nric"
    if _UEN_BUSINESS.fullmatch(p) or _UEN_LOCAL.fullmatch(p) or _UEN_OTHER.fullmatch(p):
        return "uen"
    return None


def format_problem(proxy: str) -> str | None:
    """None if the (normalised) proxy is well formed, else the fixed message to show the customer."""
    kind = classify(proxy)
    if kind == "mobile":
        return None
    if kind == "nric":
        return None if nric_valid(proxy) else PROBLEM["nric"]
    if kind == "uen":
        return None if _uen_valid(proxy.upper()) else PROBLEM["uen"]
    if kind == "vpa":
        m = _VPA.fullmatch(proxy)
        return None if m and m.group(2) in VPA_BANKS else PROBLEM["vpa"]
    return PROBLEM[None]


def mask_nric_id(p: str) -> str:
    """S1234567D -> S****567D (first letter, last three digits and the check letter)."""
    return f"{p[0]}****{p[5:]}"


def display_proxy(proxy: str) -> str:
    """How a proxy is shown anywhere in the UI. NRIC/FIN is always masked."""
    kind = classify(proxy)
    if kind == "mobile":
        return f"+65 {proxy[:4]} {proxy[4:]}"
    if kind == "nric":
        return f"NRIC/FIN {mask_nric_id(proxy.upper())}"
    if kind == "uen":
        return f"UEN {proxy}"
    if kind == "vpa":
        return f"VPA {proxy}"
    return proxy


# ---------- masking for the UI and the audit log ----------

_NRIC_IN_TEXT = re.compile(r"(?<![A-Za-z0-9])([STFGMstfgm])\s?(\d{4})(\d{3})\s?([A-Za-z])(?![A-Za-z0-9])")


def mask_nric(text: str) -> str:
    """Mask every NRIC/FIN-shaped id in free text (valid checksum or not: a mistyped NRIC is still personal)."""
    return _NRIC_IN_TEXT.sub(lambda m: f"{m.group(1).upper()}****{m.group(3)}{m.group(4).upper()}", text)


_CARD_IN_TEXT = re.compile(r"(?<![\w-])\d(?:[ -]?\d){12,18}(?![\w-])")   # not inside a hash or id


def luhn_ok(number: str) -> bool:
    d = [int(c) for c in number][::-1]
    return (sum(d[0::2]) + sum(sum(divmod(x * 2, 10)) for x in d[1::2])) % 10 == 0


def mask_card(text: str) -> str:
    """F4: a card number in free text (13 to 19 digits that pass the Luhn check) becomes ****1111."""
    def sub(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return f"****{digits[-4:]}" if luhn_ok(digits) else m.group(0)
    return _CARD_IN_TEXT.sub(sub, text)


def mask_cards_deep(obj: Any) -> Any:
    """Card numbers only (a `card_number` value, or a Luhn-valid digit run in any string). Used before a session is persisted."""
    if isinstance(obj, str):
        return mask_card(obj)
    if isinstance(obj, dict):
        return {k: (f"****{re.sub(chr(92) + 'D', '', v)[-4:]}" if k == "card_number" and isinstance(v, str) else mask_cards_deep(v))
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [mask_cards_deep(v) for v in obj]
    return obj


def mask_deep(obj: Any) -> Any:
    """Same structure, every string masked: NRIC/FIN and card numbers. Dict keys are left alone (they are our own field names)."""
    if isinstance(obj, str):
        return mask_card(mask_nric(obj))
    if isinstance(obj, dict):
        return {k: (f"****{re.sub(chr(92) + 'D', '', v)[-4:]}" if k == "card_number" and isinstance(v, str) else mask_deep(v))
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [mask_deep(v) for v in obj]
    return obj
