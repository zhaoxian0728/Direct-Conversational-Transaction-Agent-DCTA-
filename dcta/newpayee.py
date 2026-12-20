"""New-payee formats (bank, account number, name) and near-miss name matching. Pure functions.

Shared by the rule parser, the resolver, the Validation Agent, the offline blind check and the gateway, so they
all agree on what a well-formed new payee is. The gateway re-checks everything here before it inserts a row.
"""
from __future__ import annotations

import re

from .numbers import normalise_proxy
from .paynow import classify, display_proxy, format_problem

# Demo banks only (neutral names, docs/01). Bank name -> words a customer may use for it.
BANKS: dict[str, list[str]] = {
    "VoicePay": ["voicepay", "voice pay"],
    "Harbour Bank": ["harbour bank", "harbor bank", "harbour"],
    "Lion City Bank": ["lion city bank", "lion city"],
}
PAYNOW_BANK = "PayNow"            # a new payee saved by PayNow proxy

# 8 to 14 digits, dashes or spaces between groups ("123-456-7890", "1234 5678 90")
ACCOUNT_RE = re.compile(r"(?<![\w.@-])\d(?:[ -]?\d){7,13}(?![\w@]|-\d)")
_NAME_OK = re.compile(r"[A-Za-z][A-Za-z .'-]{0,38}[A-Za-z.]|[A-Za-z]")
NAME_MAX_WORDS = 4

NAME_PROBLEM = "What name should I save the new payee under? Letters only, up to 4 words."
ACCOUNT_PROBLEM = "That account number doesn't look right (it should have 8 to 14 digits). Please say it again."


def _low(text: str) -> str:
    return " " + re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", (text or "").lower())).strip() + " "


def bank_in(text: str) -> str | None:
    """The demo bank named in `text` (longest alias wins), else None."""
    low, best = _low(text), None
    for name, words in BANKS.items():
        for w in words:
            if f" {w} " in low and (best is None or len(w) > len(best[1])):
                best = (name, w)
    return best[0] if best else None


def find_accounts(text: str) -> list[str]:
    """Account numbers in `text`, digits only, in order."""
    return [re.sub(r"\D", "", m.group(0)) for m in ACCOUNT_RE.finditer(text or "")]


def account_digits(account: str | None) -> str:
    return re.sub(r"\D", "", account or "")


def account_problem(account: str | None) -> str | None:
    d = account_digits(account)
    return None if 8 <= len(d) <= 14 and not re.search(r"[^\d\s-]", account or "") else ACCOUNT_PROBLEM


def clean_name(name: str | None) -> str:
    """'alice wong' -> 'Alice Wong'; strips a leading my/the and surrounding punctuation."""
    n = re.sub(r"\s+", " ", (name or "").strip(" .,;:'\"")).strip()
    n = re.sub(r"^(?:my|the)\s+", "", n, flags=re.I)
    return " ".join(w[:1].upper() + w[1:] for w in n.split(" ")) if n else ""


def name_problem(name: str) -> str | None:
    ok = bool(name) and _NAME_OK.fullmatch(name) and len(name.split()) <= NAME_MAX_WORDS
    return None if ok else NAME_PROBLEM


def masked_account(bank: str, account: str) -> str:
    return f"{bank} ****{account_digits(account)[-4:]}"


def masked_destination(np: dict[str, str]) -> str:
    """What the UI shows for a new payee's account: masked number, or the masked PayNow proxy."""
    if np.get("bank") == PAYNOW_BANK:
        return display_proxy(np.get("proxy", ""))
    return masked_account(np.get("bank", ""), np.get("account", ""))


def details_problem(np: dict[str, str]) -> str | None:
    """Re-check of a new payee as signed in the payload (gateway): name, then bank + account or proxy."""
    if name_problem(np.get("name", "")):
        return NAME_PROBLEM
    if np.get("bank") == PAYNOW_BANK:
        return format_problem(np.get("proxy", "")) if np.get("proxy") else "missing PayNow proxy"
    if np.get("bank") not in BANKS:
        return f"unknown bank {np.get('bank')!r}"
    return account_problem(np.get("account"))


def aliases_for(name: str) -> list[str]:
    """Search words for a new payee: full name, plus first name when it is long enough to be useful."""
    low = name.lower()
    first = low.split()[0]
    return [low] + ([first] if first != low and len(first) >= 3 else [])


# ---------- near-miss names ("Jaden" for "Jayden") ----------

NEAR_MAX_DISTANCE = 2
NEAR_MIN_LENGTH = 4       # Open (docs/10): very short aliases ("sp", "mum") match too much at distance 2


def edit_distance(a: str, b: str) -> int:
    """Levenshtein distance (insert, delete, substitute; each costs 1)."""
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def near_distance(heard: str, names: list[str]) -> int | None:
    """Smallest distance from `heard` to any of `names` within NEAR_MAX_DISTANCE, else None. Exact matches are
    not near misses (the resolver has already handled those)."""
    h = _low(heard).strip()
    if len(h) < NEAR_MIN_LENGTH:
        return None
    best = None
    for n in names:
        n = _low(n).strip()
        if len(n) < NEAR_MIN_LENGTH or n == h:
            continue
        d = edit_distance(h, n)
        if d <= NEAR_MAX_DISTANCE and (best is None or d < best):
            best = d
    return best


# ---------- F3: what kind of number did the customer type? ----------

BANK_CODES = {"VoicePay": "VP", "Harbour Bank": "HB", "Lion City Bank": "LC"}
NUMBER_PROBLEM = "Enter a PayNow mobile number, NRIC/FIN or UEN, or a bank account number (8 to 14 digits)."


def classify_number(text: str | None) -> dict:
    """What a typed, pasted or heard number is: {"type", "value", "problem"}.

    type: mobile | nric | uen | vpa (PayNow proxies), account (bank account), or None when it is neither.
    `value` is the normalised proxy or the account digits. `problem` is None when the shape and checks pass
    (NRIC check letter, UEN shape, VPA bank code, 8 to 14 account digits). Shape only: whether a proxy is
    registered is the PayNow directory's job. An 8-digit number starting 8 or 9 is a mobile; any other
    8 to 14 digits are a bank account (Open, docs/10).
    """
    raw = (text or "").strip()
    if not raw:
        return {"type": None, "value": "", "problem": NUMBER_PROBLEM}
    if re.search(r"[A-Za-z@]", raw):
        proxy = normalise_proxy(raw)
        kind = classify(proxy)
        if kind is None:
            return {"type": None, "value": proxy, "problem": NUMBER_PROBLEM}
        return {"type": kind, "value": proxy, "problem": format_problem(proxy)}
    if re.search(r"[^\d\s+-]", raw):
        return {"type": None, "value": "", "problem": NUMBER_PROBLEM}
    digits = re.sub(r"\D", "", raw)
    proxy = normalise_proxy(raw)
    if classify(proxy) == "mobile":
        return {"type": "mobile", "value": proxy, "problem": None}
    if raw.lstrip().startswith("+"):
        return {"type": None, "value": digits, "problem": format_problem(proxy)}
    problem = account_problem(digits)
    return {"type": "account" if not problem else None, "value": digits, "problem": problem}


def account_payee_id(bank: str, digits: str) -> str:
    """Id of a one-time bank-account recipient: AC-<bank code>-<digits>. The cap counts payments per id."""
    return f"AC-{BANK_CODES.get(bank, 'XX')}-{account_digits(digits)}"


def looks_like(name: str, masked_name: str) -> bool:
    """Does a PayNow registered name (masked, "TAN J** H**") fit the name the customer used ("Jayden")?
    True when some word of the name starts with the same letter as some word of the masked name. A loose, advisory
    test: it only decides whether to show "This doesn't look like <Name>". Open (docs/10)."""
    mine = {w[0] for w in re.findall(r"[a-z]+", (name or "").lower())}
    theirs = {w[0] for w in re.findall(r"[a-z]+", (masked_name or "").lower())}
    return bool(mine & theirs)
