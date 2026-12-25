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


# How a card number is written: digits per group, and the first digits and length of each network's cards. Needed only when other
# digits touch the number, because then the checksum alone would also hit account numbers, phone numbers and amounts.
_CARD_GROUPS = ((4, 4, 4, 4), (4, 6, 5), (4, 6, 4), (4, 4, 4, 4, 3))
_CARD_NETWORK = re.compile(
    r"4\d{15}(?:\d{3})?"                                                            # Visa
    r"|5[1-5]\d{14}|2(?:22[1-9]|2[3-9]\d|[3-6]\d\d|7[01]\d|720)\d{12}"             # Mastercard
    r"|3[47]\d{13}|3(?:0[0-5]|[689]\d)\d{11}"                                       # American Express, Diners
    r"|(?:6011|65\d\d|64[4-9]\d|35(?:2[89]|[3-8]\d)|62\d\d)\d{12}(?:\d{3})?")      # Discover, JCB, UnionPay
_BARE_CARD_MIN = 15                      # one unbroken group: bank accounts here have at most 14 digits
_DIGIT_RUN = re.compile(r"(?<![\w-])\d(?:[ -]?\d)*(?![\w-])")
_CENTS = re.compile(r"\.\d\d?(?!\d)")


def _mask_whole(text: str) -> str:
    """A run of 13 to 19 digits that passes the checksum as a whole."""
    def sub(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return f"****{digits[-4:]}" if luhn_ok(digits) else m.group(0)
    return _CARD_IN_TEXT.sub(sub, text)


def _cards_in_run(run: str, ends_in_cents: bool) -> list[tuple[int, int]]:
    """Where the card numbers are in a run of digit groups. A card has one kind of separator, and its last group is not the start of an
    amount such as 8185.54. Two readings that overlap ("4111 1111 1111 1111 110" is a card of 16 digits and an amount, or one of 19)
    can't be told apart: they become one place, so no digit of a card is left."""
    groups = list(re.finditer(r"\d+", run))
    out: list[tuple[int, int]] = []
    for i, g in enumerate(groups):
        ends = [g.end()] if _BARE_CARD_MIN <= len(g.group()) <= 19 and luhn_ok(g.group()) else []
        for shape in _CARD_GROUPS:
            part = groups[i:i + len(shape)]
            digits = "".join(x.group() for x in part)
            separators = {run[x.end()] for x in part[:-1]}
            if len(separators) > 1 or ends_in_cents and part[-1] is groups[-1]:
                continue
            if tuple(len(x.group()) for x in part) == shape and _CARD_NETWORK.fullmatch(digits) and luhn_ok(digits):
                ends.append(part[-1].end())
        if not ends:
            continue
        if out and g.start() < out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], *ends))
        else:
            out.append((g.start(), max(ends)))
    return out


def mask_card(text: str) -> str:
    """F4: a card number in free text becomes ****1111, also with an amount or other digits right beside it. Digits that belong to
    no card found by its shape are then checked as a whole (13 to 19 digits that pass the Luhn check)."""
    out, at = [], 0
    for m in _DIGIT_RUN.finditer(text):
        for start, end in _cards_in_run(m.group(), bool(_CENTS.match(text, m.end()))):
            last4 = re.sub(r"\D", "", m.group()[start:end])[-4:]
            out += [_mask_whole(text[at:m.start() + start]), f"****{last4}"]
            at = m.start() + end
    return "".join(out) + _mask_whole(text[at:])


_LONG_NUMBER = re.compile(r"(?<![\w.])\d(?:[ -]?\d){6,}(?!\w|\.\d)")


def mask_long_numbers(obj: Any) -> Any:
    """Every account and phone number (7 digits or more) in any string keeps its last 4 digits. For the v3 agents' audit entries
    (docs/10, 2026-12-24)."""
    if isinstance(obj, str):
        return _LONG_NUMBER.sub(lambda m: "****" + re.sub(r"\D", "", m.group(0))[-4:], obj)
    if isinstance(obj, dict):
        return {k: mask_long_numbers(v) for k, v in obj.items()}
    return [mask_long_numbers(v) for v in obj] if isinstance(obj, (list, tuple)) else obj


# Text our own code writes that holds long numbers which are no bank account: a biller reference ("Acct 604411872") and a date.
_NOT_AN_ACCOUNT = r"\bAcct [\w-]+|(?<![\w.-])(?:19|20)\d\d-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])(?= \d\d:|(?!\s?-?\d))"
_ACCOUNT_IN_TEXT = re.compile(_NOT_AN_ACCOUNT + r"|(?<![\w.-])(?P<number>\d(?:[\s-]{0,3}\d)*+)(?!\w|\.\d|-\w)")
_ACCOUNT_FIELD = re.compile(r'("account"\s*:\s*")([\d\s-]+)(?=")')      # a card's answer is JSON in one string
_ACCOUNT_KEYS = ("account", "new_payee_account", "account_number")
_ACCOUNT_MIN = 8


def _last4(text: str) -> str:
    return "****" + re.sub(r"\D", "", text)[-4:]


def mask_accounts(text: str, keep: frozenset[str] = frozenset()) -> str:
    """A bank account number (8 digits or more) in free text keeps its last 4 digits. A mobile number alone, an amount with cents, a
    date and an id stay. An amount or a mobile number right beside other digits can't be told apart, so all of it is masked. `keep`: numbers (digits only) that stay."""
    def sub(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m["number"] or "")
        return m.group(0) if len(digits) < _ACCOUNT_MIN or digits in keep or re.fullmatch(r"(?:65)?[89]\d{7}", digits) else _last4(digits)
    return _ACCOUNT_IN_TEXT.sub(sub, _ACCOUNT_FIELD.sub(lambda m: m[1] + _last4(m[2]), text))


def mask_accounts_deep(obj: Any, keep: frozenset[str] = frozenset()) -> Any:
    """Bank account numbers in any string, and whole account fields, for everything that is stored: audit events and saved sessions.
    The page and the signed payload keep them. `ref` is a biller's reference."""
    if isinstance(obj, str):
        return mask_accounts(obj, keep)
    if isinstance(obj, dict):
        return {k: v if k == "ref" else _last4(v) if k in _ACCOUNT_KEYS and isinstance(v, str) and v else mask_accounts_deep(v, keep)
                for k, v in obj.items()}
    return [mask_accounts_deep(v, keep) for v in obj] if isinstance(obj, (list, tuple)) else obj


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
