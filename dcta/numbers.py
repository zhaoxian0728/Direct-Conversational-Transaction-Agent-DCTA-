"""Deterministic amount extraction, shared by the rule parser and the Validation Agent."""
from __future__ import annotations

import re

UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "a": 1,
}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
SCALES = {"hundred": 100, "thousand": 1_000, "k": 1_000, "grand": 1_000, "million": 1_000_000, "mil": 1_000_000, "m": 1_000_000}
NUMBER_WORDS = set(UNITS) | set(TENS) | set(SCALES) | {"and"}

_DIGIT_RE = re.compile(r"(?:s\$|\$|sgd\s*)?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{1,2}))?\s*(k|m|grand|thousand|million|mil)?\b", re.I)


def _words_to_number(tokens: list[str]) -> float | None:
    total, current, seen = 0, 0, False
    for t in tokens:
        if t in UNITS:
            current += UNITS[t]; seen = True
        elif t in TENS:
            current += TENS[t]; seen = True
        elif t == "hundred":
            current = (current or 1) * 100; seen = True
        elif t in SCALES:
            total += (current or 1) * SCALES[t]; current = 0; seen = True
        elif t == "and":
            continue
    return float(total + current) if seen else None


def extract_amounts(text: str) -> list[tuple[float, str]]:
    """Return every amount mentioned in `text` as (value, original_text)."""
    found: list[tuple[float, str]] = []
    lowered = strip_proxies(text).lower()  # phone numbers / NRIC / UEN are not amounts
    # digits, optional cents, optional scale suffix ("5k", "1.2 million")
    for m in _DIGIT_RE.finditer(lowered):
        value = float(m.group(1).replace(",", ""))
        if m.group(2):
            value += float("0." + m.group(2))
        if m.group(3):
            value *= SCALES[m.group(3).lower()]
        found.append((value, m.group(0).strip()))
    # spelled-out numbers ("fifty", "two thousand five hundred")
    tokens = re.findall(r"[a-z]+", lowered.replace("-", " "))
    run: list[str] = []
    for tok in tokens + ["<end>"]:
        if tok in NUMBER_WORDS and not (not run and tok in ("and", "k", "m")):
            run.append(tok)
            continue
        # trim leading/trailing filler and lone "a"
        while run and run[-1] in ("and", "a"):
            run.pop()
        while run and run[0] == "and":
            run.pop(0)
        if run and run != ["a"]:
            value = _words_to_number(run)
            if value is not None and value > 0:
                found.append((value, " ".join(run)))
        run = []
    return found


def amount_in_text(amount: float, text: str) -> bool:
    return any(abs(v - amount) < 0.005 for v, _ in extract_amounts(text))


def is_bare_small_word_amount(amount_text: str) -> bool:
    """True for amounts spoken as a bare word with no scale ("fifty"), which ASR and people often get wrong."""
    toks = re.findall(r"[a-z]+", amount_text.lower())
    return bool(toks) and all(t in UNITS or t in TENS or t in ("and", "hundred") for t in toks)


# ---------- PayNow proxies (mobile, NRIC/FIN, UEN) ----------

_PROXY_RE = re.compile(
    r"(?:\+?65[\s-]?)?\b[89]\d{3}[\s-]?\d{4}\b"   # SG mobile, optional +65, optional space
    r"|\b[STFGM]\d{7}[A-Z]\b"                      # NRIC / FIN
    r"|\b(?:\d{8,9}|[TSR]\d{2}[A-Z]{2}\d{4})[A-Z]\b",  # UEN
    re.I,
)


def normalise_proxy(p: str) -> str:
    p = re.sub(r"[\s-]", "", p).upper()
    return p[3:] if p.startswith("+65") else (p[2:] if len(p) == 10 and p.startswith("65") and p[2] in "89" else p)


def extract_proxies(text: str) -> list[str]:
    return [normalise_proxy(m.group(0)) for m in _PROXY_RE.finditer(text)]


def strip_proxies(text: str) -> str:
    return _PROXY_RE.sub(" ", text)


def amount_words(amount: float, currency: str = "SGD") -> str:
    """50.5 -> 'Fifty dollars and fifty cents' (shown on the confirmation screen)."""
    ones = ["", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
            "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
    tens = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]

    def below_1000(n: int) -> str:
        parts = []
        if n >= 100:
            parts.append(ones[n // 100] + " hundred"); n %= 100
        if n >= 20:
            parts.append(tens[n // 10] + ("-" + ones[n % 10] if n % 10 else "")); n = 0
        if n:
            parts.append(ones[n])
        return " ".join(parts)

    dollars, cents = int(amount), round((amount - int(amount)) * 100)
    words, n = [], dollars
    for scale, name in ((1_000_000, "million"), (1_000, "thousand"), (1, "")):
        if n >= scale:
            words.append((below_1000(n // scale) + " " + name).strip()); n %= scale
    text = " ".join(words) or "zero"
    unit = "dollars" if currency in ("SGD", "USD") else currency
    text = f"{text} {unit}" + (f" and {below_1000(cents)} cents" if cents else "")
    return text[0].upper() + text[1:]
