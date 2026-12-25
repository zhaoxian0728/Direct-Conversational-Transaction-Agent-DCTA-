"""New-payee formats (bank, account number, name) and near-miss name matching. Pure functions.

Shared by the rule parser, the resolver, the Validation Agent, the offline blind check and the gateway, so they
all agree on what a well-formed new payee is. The gateway re-checks everything here before it inserts a row.
"""
from __future__ import annotations

import hashlib
import hmac
import re

from backend.shared import config
from backend.shared.name_rule import _words
from backend.shared.numbers import blank_proxies, extract_proxies, normalise_proxy
from backend.shared.paynow import classify, display_proxy, format_problem, luhn_ok

# Demo banks only (neutral names, docs/01). Bank name -> words a customer may use for it.
BANKS: dict[str, list[str]] = {
    "VoicePay": ["voicepay", "voice pay"],
    "Harbour Bank": ["harbour bank", "harbor bank", "harbour"],
    "Lion City Bank": ["lion city bank", "lion city"],
}
PAYNOW_BANK = "PayNow"            # a new payee saved by PayNow proxy

# 8 to 14 digits, dashes or spaces between groups ("123-456-7890", "1234 5678 90"). A number that starts with + is a phone number.
ACCOUNT_RE = re.compile(r"(?<![\w.@+-])\d(?:[ -]?\d){7,13}(?![\w@]|-\d)")
_NAME_OK = re.compile(r"[A-Za-z][A-Za-z .'-]{0,38}[A-Za-z.]|[A-Za-z]")
NAME_MAX_WORDS = 4

NAME_PROBLEM = "What name should I save the new payee under? Letters only, up to 4 words."
ACCOUNT_PROBLEM = "That account number doesn't look right (it should have 8 to 14 digits). Please say it again."
MOBILE_AS_ACCOUNT = "That's a mobile number. Choose Mobile to pay by PayNow."
# The one text for a well-formed PayNow number that is not in the directory (owner's wording, docs/10, 2026-12-24).
NOT_ON_PAYNOW = "We couldn't find this number on PayNow. Check it, or pay by bank account instead."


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
    """A mobile number is never a bank account number (docs/10, 2026-12-24)."""
    d = account_digits(account)
    if classify(normalise_proxy(account or "")) == "mobile":
        return MOBILE_AS_ACCOUNT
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


METHODS = ("paynow", "bank", "card", "bill")
# F4: the keys a new payee may carry, by method. Anything else is rejected (fail closed); the form drops hidden fields first.
METHOD_KEYS = {"paynow": {"name", "method", "bank", "proxy"}, "bank": {"name", "method", "bank", "account"},
               "card": {"name", "method", "bank", "card_number"}, "bill": {"name", "method", "biller_id", "ref"}}
CAP_LINE = "S$500 limit for 24 hours for payees added through the assistant."
NAME_EMPTY = "Add a name so you can pay them by voice later."
MOBILE_PROBLEM = "Singapore mobile numbers have 8 digits and start with 8 or 9."
CARD_PROBLEM = "That card number doesn't look right. Check every digit."
BILL_REF_PROBLEM = "That reference doesn't match this biller's format."
Billers = dict[str, dict]       # biller id -> {"name", "ref_format", "ref_hint", "example", ...}


def method_of(np: dict) -> str | None:
    """`method` as signed; a dict from before F4 (no `method`) is PayNow when bank is PayNow, else a bank account."""
    m = np.get("method")
    if m is not None:
        return m if m in METHODS else None
    return "paynow" if np.get("bank") == PAYNOW_BANK else "bank"


def card_digits(number: str | None) -> str:
    return re.sub(r"\D", "", number or "")


def card_problem(number: str | None) -> str | None:
    raw = number or ""
    d = card_digits(raw)
    if re.search(r"[^\d\s-]", raw) or not 13 <= len(d) <= 19 or not luhn_ok(d):
        return CARD_PROBLEM
    return None


def bill_problem(biller_id: str | None, ref: str | None, billers: Billers | None) -> str | None:
    """Reference format per biller (its `ref_format`), 6 to 20 characters of digits, letters and dashes."""
    if billers is None:
        return "biller directory unavailable"
    b = billers.get(biller_id or "")
    if b is None:
        return "unknown biller"
    r = (ref or "").strip()
    if not 6 <= len(r) <= 20 or not re.fullmatch(r"[A-Za-z0-9-]+", r) or not re.fullmatch(b["ref_format"], r):
        return f"{BILL_REF_PROBLEM} {b.get('ref_hint', '')}".strip()
    return None


def masked_card(issuer: str, number: str) -> str:
    return f"{issuer} card ****{card_digits(number)[-4:]}"


def masked_destination(np: dict[str, str]) -> str:
    """What the UI shows for a new payee's account: masked number, masked card, PayNow proxy or bill reference."""
    m = method_of(np)
    if m == "paynow":
        return display_proxy(np.get("proxy", ""))
    if m == "card":
        return masked_card(np.get("bank", ""), np.get("card_number", ""))
    if m == "bill":
        return f"Acct {np.get('ref', '')}"
    return masked_account(np.get("bank", ""), np.get("account", ""))


def payee_fields(np: dict[str, str], billers: Billers | None = None) -> dict:
    """The `payees` columns a new payee becomes (gateway insert). A card number is never stored: last 4 only."""
    m = method_of(np)
    if m == "paynow":
        return {"kind": "person", "bank": PAYNOW_BANK, "account_masked": display_proxy(np["proxy"]), "paynow_proxy": np["proxy"]}
    if m == "card":
        return {"kind": "card", "bank": np["bank"], "account_masked": f"Card ****{card_digits(np['card_number'])[-4:]}"}
    if m == "bill":
        return {"kind": "biller", "bank": "Biller", "account_masked": f"Acct {np['ref']}", "bill_ref": np["ref"],
                "bill_ref_format": (billers or {})[np["biller_id"]]["ref_format"]}
    return {"kind": "person", "bank": np["bank"], "account_masked": f"****{account_digits(np['account'])[-4:]}"}


def paynow_proxy_problem(proxy: str | None) -> str | None:
    p = proxy or ""
    if not p:
        return "missing PayNow proxy"
    if classify(p) is None and re.fullmatch(r"\d{1,12}", p):
        return MOBILE_PROBLEM
    return format_problem(p)


def details_problem(np: dict[str, str], billers: Billers | None = None) -> str | None:
    """Re-check of a new payee as signed in the payload (gateway): name, the method, only that method's fields."""
    if name_problem(np.get("name", "")):
        return NAME_PROBLEM
    m = method_of(np)
    if m is None:
        return f"unknown method {np.get('method')!r}"
    extra = set(np) - METHOD_KEYS[m]
    if extra:
        return f"fields that don't belong to {m}: {sorted(extra)}"
    if m == "paynow":
        if np.get("bank") not in (None, PAYNOW_BANK):
            return "PayNow payee must not name a bank"
        return paynow_proxy_problem(np.get("proxy"))
    if m == "bill":
        return bill_problem(np.get("biller_id"), np.get("ref"), billers)
    if np.get("bank") not in BANKS:
        return f"unknown bank {np.get('bank')!r}"
    return card_problem(np.get("card_number")) if m == "card" else account_problem(np.get("account"))


def _typed_number(raw: str) -> str:
    return account_digits(raw) if not re.search(r"[^\d\s-]", raw) else raw


def normalise_card_values(values: dict) -> dict[str, str]:
    """Save payee card values -> a `new_payee` dict. Keeps the chosen method's fields only (typed values of hidden
    methods are ignored), trims, cleans the name and stores typed numbers as digits. Does not validate."""
    m = values.get("method")
    out: dict[str, str] = {"name": clean_name(str(values.get("name") or "")), "method": m if m in METHODS else ""}
    s = lambda k: str(values.get(k) or "").strip()      # noqa: E731
    if m == "paynow":
        out.update(bank=PAYNOW_BANK, proxy=normalise_proxy(s("proxy")))
    elif m == "bank":
        out.update(bank=s("bank"), account=_typed_number(s("account")))
    elif m == "card":
        out.update(bank=s("bank"), card_number=_typed_number(s("card_number")))
    elif m == "bill":
        out.update(biller_id=s("biller_id"), ref=s("ref").upper())
    return out


CARD_WORDS_PREFIX = "Payee details - "


def card_words(np: dict[str, str], billers: Billers | None = None) -> str:
    """The Save payee card as words, appended to what the customer said so the Validation Agent and the blind check see
    it (the same way F3 adds the typed number). Holds the full number: masked wherever the page, audit or DB sees it."""
    m = method_of(np)
    if m == "paynow":
        what = f"PayNow {np.get('proxy', '')}"
    elif m == "card":
        what = f"{np.get('bank', '')} card {np.get('card_number', '')}"
    elif m == "bill":
        what = f"{(billers or {}).get(np.get('biller_id', ''), {}).get('name', '')} bill reference {np.get('ref', '')}"
    else:
        what = f"{np.get('bank', '')} account {np.get('account', '')}"
    return f"{CARD_WORDS_PREFIX}{np.get('name', '')}: {what}"


def card_values_from_words(words: str) -> tuple[str, str] | None:
    """(name, rest) from `card_words` text, else None."""
    if not words.startswith(CARD_WORDS_PREFIX) or ":" not in words:
        return None
    name, rest = words[len(CARD_WORDS_PREFIX):].split(":", 1)
    return name.strip(), rest.strip()


def card_field_problems(values: dict, billers: Billers | None = None) -> dict[str, str]:
    """Per-field messages for the Save payee card (field -> text); {} means it can continue. Same rules as the gateway."""
    np = normalise_card_values(values)
    out: dict[str, str] = {}
    if not np["name"]:
        out["name"] = NAME_EMPTY
    elif name_problem(np["name"]):
        out["name"] = NAME_PROBLEM
    m = np["method"]
    if not m:
        out["method"] = "Choose how you pay them."
    elif m == "paynow":
        want = values.get("proxy_kind")                # the second segmented control: mobile | nric | uen
        if not np["proxy"]:
            out["proxy"] = "Enter their PayNow number."
        elif (p := paynow_proxy_problem(np["proxy"])):
            out["proxy"] = p
        elif want in ("mobile", "nric", "uen") and classify(np["proxy"]) != want:
            out["proxy"] = MOBILE_PROBLEM if want == "mobile" else f"That isn't a {'NRIC/FIN' if want == 'nric' else 'UEN'}."
    elif m == "bank":
        if np["bank"] not in BANKS:
            out["bank"] = "Choose a bank."
        if (p := account_problem(np["account"])):
            out["account"] = p
    elif m == "card":
        if np["bank"] not in BANKS:
            out["bank"] = "Choose the card issuer."
        if card_problem(np["card_number"]):
            out["card_number"] = CARD_PROBLEM
    elif m == "bill":
        if np["biller_id"] not in (billers or {}):
            out["biller_id"] = "Choose a biller."
        elif (p := bill_problem(np["biller_id"], np["ref"], billers)):
            out["ref"] = p
    return out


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
NUMBER_PROBLEM = "I can't use that number. Choose the type, then check every digit."
CHECK_NUMBER = "Check this number. A Singapore mobile number has 8 digits and starts with 8 or 9."
KINDS = ("mobile", "account", "nric", "uen")          # what the cards offer; a VPA only when the customer gave one
KIND_PROBLEM = {"mobile": MOBILE_PROBLEM, "nric": "That isn't an NRIC/FIN.", "uen": "That isn't a UEN.",
                "vpa": "That VPA doesn't look right. It should look like name@vpay."}


def classify_number(text: str | None, want: str | None = None) -> dict:
    """What a typed, pasted or heard number is: {"type", "value", "problem"}.

    type: mobile | nric | uen | vpa (PayNow proxies), account (bank account), or None when it is neither.
    `value` is the normalised proxy or the account digits. `problem` is None when the shape and checks pass
    (NRIC check letter, UEN shape, VPA bank code, 8 to 14 account digits). Shape only: whether a proxy is
    registered is the PayNow directory's job. An 8-digit number starting 8 or 9 is always a mobile; any other
    8 to 14 digits are a bank account, but 9 digits starting 8 or 9 without dashes
    may be a mobile with a digit too many, so the customer is asked.
    `want`: the type the customer picked on a card. The number must be that type, and the problem is about that type.
    """
    raw = (text or "").strip()
    if want in (*KINDS, "vpa"):
        return _as_kind(raw, want)
    if not raw:
        return {"type": None, "value": "", "problem": NUMBER_PROBLEM}
    proxy = normalise_proxy(raw)
    if classify(proxy) == "mobile":
        return {"type": "mobile", "value": proxy, "problem": None}
    if re.search(r"[A-Za-z@]", raw):
        kind = classify(proxy)
        if kind is not None:
            return {"type": kind, "value": proxy, "problem": format_problem(proxy)}
    digits = re.sub(r"\D", "", raw)
    if re.search(r"[^\d\s+-]", raw):                                 # "number 8123 4000.": one number and other characters
        found = extract_proxies(raw)
        if len(found) == 1 and not re.search(r"\d", blank_proxies(raw)) and not format_problem(found[0]):
            return {"type": classify(found[0]), "value": found[0], "problem": None}
        return {"type": None, "value": proxy if re.search(r"[A-Za-z@]", raw) else "", "problem": NUMBER_PROBLEM}
    if "+" in raw or re.fullmatch(r"[89]\d{6}", digits) or re.fullmatch(r"[89]\d{8}", digits) and "-" not in raw:
        return {"type": None, "value": digits, "problem": CHECK_NUMBER}
    problem = account_problem(digits)
    return {"type": "account" if not problem else None, "value": digits, "problem": problem}


def classify_said(text: str | None, account_meant: bool) -> dict:
    """classify_number for a number from the customer's words. `account_meant`: they also named a bank, or chose it as an account, so
    digits that are no PayNow number are an account number."""
    found = classify_number(text)
    as_account = classify_number(text, "account") if account_meant and found["type"] is None else found
    return found if as_account["problem"] else as_account


def _as_kind(raw: str, want: str) -> dict:
    if want == "account":
        problem = account_problem(raw)
        return {"type": None if problem else "account", "value": account_digits(raw), "problem": problem}
    proxy = normalise_proxy(raw)
    problem = format_problem(proxy) if classify(proxy) == want else KIND_PROBLEM[want]
    return {"type": None if problem else want, "value": proxy, "problem": problem}


def kind_for(text: str | None) -> str:
    """The type a card opens on for a number the customer already gave, also when it has a digit too few or too many."""
    raw = (text or "").strip()
    found, proxy = classify_number(raw), normalise_proxy(raw)
    if found["type"]:
        return found["type"]
    if "@" in raw:
        return "vpa"
    if re.fullmatch(r"[STFGM]\d+[A-Z]?", proxy):
        return "nric"
    if re.search(r"[A-Z]", proxy) and re.search(r"\d", proxy):
        return "uen"
    return "account" if "+" not in raw and not re.match(r"[89]", proxy) and len(proxy) >= 5 else "mobile"


_SPACED_ACCOUNT = re.compile(r"(?<![\w.@+-])\d(?:[ -]{0,3}\d){7,13}(?![\w@]|[ -]{0,3}\d)")


def plain_account(answer: str) -> str:
    """An answer to the number card with the dashes and spaces taken out of a bank account number: "123-456-7890" -> "1234567890".
    Anything else, also a PayNow number, stays as typed."""
    found = classify_number(answer)
    if found["type"] == "account":
        return found["value"]
    for m in reversed(list(_SPACED_ACCOUNT.finditer(blank_proxies(answer)))):
        answer = answer[:m.start()] + account_digits(m.group()) + answer[m.end():]
    return answer


def account_payee_id(bank: str, digits: str) -> str:
    """Id of a one-time bank-account recipient: AC-<bank code>-<keyed hash>-<last 4>. The same account always has the same id, because
    the cap counts payments per id, and the full number can't be read from it (config.id_key)."""
    number = account_digits(digits)
    code = BANK_CODES.get(bank, "XX")
    tag = hmac.new(config.id_key(), f"{code}|{number}".encode(), hashlib.sha256).hexdigest()[:16]
    return f"AC-{code}-{tag}-{number[-4:]}"


# Words for someone by what they are to the customer ("Mum", "my landlord"). A bank's register never has them, so a different
# registered name says nothing. Whole words only: "Sis", not "Sisi".
RELATIONSHIPS = frozenset("""
mum mummy mom mommy mama mother dad daddy papa father parents sis sister bro brother daughter wife husband hubby spouse partner
girlfriend boyfriend gf bf fiance fiancee gran grandma granny grandpa grandmother grandfather auntie aunty aunt uncle cousin nephew niece
boss manager colleague landlord landlady tenant neighbour neighbor roommate housemate flatmate friend buddy bestie babe baby
teacher tutor coach trainer nanny babysitter helper maid cleaner plumber electrician handyman driver doctor dentist hairdresser barber agent
""".split())
_ALSO_NAMES = frozenset(("ma", "pa", "son"))          # surnames too: a relationship only when it is the whole name
_TITLES = frozenset(("my", "the", "mr", "mrs", "ms", "miss", "mdm", "madam", "dr"))


def name_differs(name: str | None, masked_name: str | None) -> bool:
    """Is the PayNow registered name (masked, "AS****** TA*") clearly not the name the customer gave?

    Every word they gave must fit a registered word on the letters that show, in any order. No name, or a word for what the person is
    to them, is no mismatch. It can't tell "James" from "JA**** NG", so the registered name is always shown as well."""
    mine = [w for w in _words(re.sub(r"['\u2019]s\b", "", name or "")) if w not in _TITLES]
    if not mine or RELATIONSHIPS & set(mine) or len(mine) == 1 and mine[0] in _ALSO_NAMES:
        return False
    shown = [w for w in (re.match(r"[a-z0-9]*", t.lower()).group(0) for t in re.split(r"[^\w*]+", masked_name or "")) if w]
    return not all(any(w.startswith(s) or s.startswith(w) for s in shown) for w in mine)


def name_warning(name: str | None, masked_name: str) -> str | None:
    """The warning the customer must tick before going on, or None."""
    return f"This number is registered to {masked_name}, not {clean_name(name)}. Check with them before you pay." if name_differs(name, masked_name) else None


def registered_line(masked_name: str) -> str:
    return f"Registered to {masked_name}. Check this is the right person before you pay."
