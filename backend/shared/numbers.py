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
_DOLLARS, _CENTS = ("dollar", "dollars"), ("cent", "cents")
NUMBER_WORDS = set(UNITS) | set(TENS) | set(SCALES) | {"and"}
DIGIT_WORDS = {w: v for w, v in UNITS.items() if w != "a" and v < 10}   # after "point": "one point two k"

# ASR hears "grand" as "grant" ("move a grant to my savings"). Read it as "grand" only in an amount slot:
# after a digit or a number word ("two grant", "5 grant"), or after "a" when a destination or the end follows
# ("a grant to ..."). "a grant application", "the grant", "grant me 50" are left alone.
_GRANT = re.compile(r"\bgrant\b")
_NUMBER_BEFORE = re.compile(r"(?:\d|\b(?:" + "|".join(sorted((set(UNITS) - {"a"}) | set(TENS) | {"hundred"}, key=len, reverse=True)) + r"))\s*$")
_A_BEFORE = re.compile(r"\ba\s+$")
_SLOT_AFTER = re.compile(r"\s*(?:$|[.,;:!?$]|(?:to|into|over|across|from|for)\b)")

# digits, then cents either as ".40" or spoken ("182 dollars 40", "5 dollars and 5 cents"), or only cents ("30 cents"), then an
# optional scale. A unit may be joined on ("5.30dollars"). Never part of a number: "5.305", "5,30" and "5 hundred" do not match.
_DIGIT_RE = re.compile(
    r"(?:s\$|\$|sgd\s*)?(?<!\d)(?<!\d[.,])(\d{1,3}(?:,\d{3})+|\d+)"
    r"(?:\.(\d{1,2})"
    r"|\s*dollars?\s+(?:and\s+)?(\d{1,2})(?:\s*cents?)?(?!\d|[.,]\d|\s*(?:dollars?|bucks|k|grand|thousand|million|mil)\b)"
    r"|(\s*cents?\b))?"
    r"\s*(k|m|grand|thousand|million|mil)?(?:\b|(?=(?:dollars?|bucks?|sgd)\b))(?![.,]?\d)(?!\s*(?:cents?|hundred|k|m|grand|thousand|million|mil)\b)", re.I)


def _grant_as_grand(lowered: str) -> str:
    """Same-length rewrite ("grant" and "grand" are both 5 letters), so spans still index the original text."""
    def fix(m: re.Match) -> str:
        before, after = lowered[:m.start()], lowered[m.end():]
        in_slot = _NUMBER_BEFORE.search(before) or (_A_BEFORE.search(before) and _SLOT_AFTER.match(after))
        return "grand" if in_slot else m.group(0)
    return _GRANT.sub(fix, lowered)


def _words_to_number(tokens: list[str]) -> float | None:
    if "point" in tokens:
        return _decimal_words(tokens)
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


def _decimal_words(tokens: list[str]) -> float | None:
    """'one point two k' = 1200, 'twelve point five' = 12.5: one or two digit words, then at most one scale.
    Any other shape is not read as an amount (the customer is asked instead)."""
    at = tokens.index("point")
    whole, rest = _words_to_number(tokens[:at]), tokens[at + 1:]
    digits = []
    while rest and rest[0] in DIGIT_WORDS and len(digits) < 2:
        digits.append(str(DIGIT_WORDS[rest.pop(0)]))
    if whole is None or not digits or len(rest) > 1 or (rest and rest[0] not in SCALES):
        return None
    value = whole + float("0." + "".join(digits))
    return value * (SCALES[rest[0]] if rest else 1)


def _cents(words: list[str]) -> float | None:
    """'thirty' (cents) = 0.30. None for "five thirty cents" or "one point five cents": those have no single reading."""
    joined_up = any(a in UNITS and (b in UNITS or b in TENS) for a, b in zip(words, words[1:]))
    value = None if joined_up or "point" in words else _words_to_number(words)
    return None if value is None else value / 100


def _cents_after(lowered: str, tokens: list[tuple[str, int, int]], at: int) -> tuple[float, int] | None:
    """The cents after the "dollars" at `at`: "five dollars [and] thirty cents" -> (0.30, index of "cents")."""
    end = at + 1
    while tokens[end][0] in UNITS or tokens[end][0] in TENS or tokens[end][0] == "and":       # the "<end>" token stops it
        end += 1
    words = [t[0] for t in tokens[at + 1:end]]
    if words[:1] == ["and"]:
        words = words[1:]
    if not words or "and" in words or tokens[end][0] not in _CENTS:
        return None
    if re.search(r"[^a-z\s-]", lowered[tokens[at][1]:tokens[end][2]]):          # a comma or digits in between: not one amount
        return None
    cents = _cents(words)
    return (cents, end) if cents is not None and 0 < cents < 1 else None


def extract_amounts(text: str) -> list[tuple[float, str]]:
    """Return every amount mentioned in `text` as (value, original_text)."""
    return [(value, words) for value, words, _, _ in extract_amount_spans(text)]


# A phone or account number said one digit at a time ("nine one two three, four five six seven"): never an amount.
_SAID_DIGIT = r"(?:zero|oh|o|one|two|three|four|five|six|seven|eight|nine|double|triple)"
_SAID_NUMBER = re.compile(rf"\b(?:plus[\s,-]+)?{_SAID_DIGIT}(?:[\s,-]+{_SAID_DIGIT})+\b", re.I)
SAID_NUMBER_MIN = 7                      # digits; fewer may be an amount


def said_numbers(text: str) -> list[tuple[str, int, int]]:
    """(digits, start, end) of every number of 7 digits or more that is said one digit at a time."""
    found = [(words_to_digits(m.group(0)), m.start(), m.end()) for m in _SAID_NUMBER.finditer(text)]
    return [f for f in found if len(f[0].lstrip("+")) >= SAID_NUMBER_MIN]


def write_said_numbers(text: str) -> tuple[str, list[str]]:
    """The text with those numbers in digits, and the numbers."""
    found = said_numbers(text)
    for digits, a, b in reversed(found):
        text = text[:a] + digits + text[b:]
    return text, [d for d, _, _ in found]


def blank_said_numbers(text: str) -> str:
    """Those numbers become spaces, so positions stay put."""
    for _, a, b in said_numbers(text):
        text = text[:a] + " " * (b - a) + text[b:]
    return text


def extract_amount_spans(text: str) -> list[tuple[float, str, int, int]]:
    """Every amount in `text` as (value, original_text, start, end); positions index into `text`.

    Digit amounts come first, then spelled-out ones (the order `extract_amounts` has always used).
    """
    found: list[tuple[float, str, int, int]] = []
    lowered = _grant_as_grand(blank_said_numbers(blank_proxies(text)).lower())  # numbers to pay are not amounts; same length as text
    # digits, optional cents, optional scale suffix ("5k", "1.2 million")
    for m in _DIGIT_RE.finditer(lowered):
        value = float(m.group(1).replace(",", ""))
        if m.group(2):
            value += float("0." + m.group(2))
        if m.group(3):                      # spoken cents: "dollars 40" is 0.40, "dollars 5" is 0.05
            value += int(m.group(3)) / 100
        if m.group(4):
            value /= 100
        if m.group(5):
            value *= SCALES[m.group(5).lower()]
        words = m.group(0).strip()
        start = m.start() + (len(m.group(0)) - len(m.group(0).lstrip()))
        found.append((value, words, start, start + len(words)))
    # spelled-out numbers ("fifty", "two thousand five hundred")
    tokens = [(m.group(0), m.start(), m.end()) for m in re.finditer(r"[a-z]+", lowered.replace("-", " "))]
    run: list[tuple[str, int, int]] = []
    tokens.append(("<end>", len(lowered), len(lowered)))
    skip_to = 0
    for i, tok in enumerate(tokens):
        word = tok[0]
        if i < skip_to:                     # already read as the cents of "five dollars thirty cents"
            continue
        decimal_point = word == "point" and run and tokens[i + 1][0] in DIGIT_WORDS and "point" not in [t[0] for t in run]
        if decimal_point or (word in NUMBER_WORDS and not (not run and word in ("and", "k", "m"))):
            run.append(tok)
            continue
        # trim leading/trailing filler and lone "a"
        while run and run[-1][0] in ("and", "a"):
            run.pop()
        while run and run[0][0] == "and":
            run.pop(0)
        words = [t[0] for t in run]
        # a scale word after digits ("5 grand", "5.305 thousand") is not an amount of its own
        after_digits = run and run[0][0] in SCALES and re.search(r"\d\s*$", lowered[:run[0][1]])
        if run and words != ["a"] and not after_digits:
            value, end = _words_to_number(words), run[-1][2]
            if word in _CENTS and not lowered[end:tok[1]].strip(" -"):
                value, end = _cents(words), tok[2]
                words.append(word)
            elif word in _DOLLARS and (cents := _cents_after(lowered, tokens, i)):
                skip_to = cents[1] + 1
                words += [t[0] for t in tokens[i:skip_to]]
                value, end = None if value is None else round(value + cents[0], 2), tokens[cents[1]][2]
            if value is not None and value > 0:
                found.append((value, " ".join(words), run[0][1], end))
        run = []
    return found


def show_amount(amount: float) -> str:
    """500 -> '500', 182.4 -> '182.40', 50000 -> '50,000' (for messages that name the field)."""
    return f"{amount:,.0f}" if round(amount, 2) == int(amount) else f"{amount:,.2f}"


def amount_in_text(amount: float, text: str) -> bool:
    return any(abs(v - amount) < 0.005 for v, _ in extract_amounts(text))


def is_bare_small_word_amount(amount_text: str) -> bool:
    """True for amounts spoken as a bare word with no scale ("fifty"), which ASR and people often get wrong."""
    toks = re.findall(r"[a-z]+", amount_text.lower())
    return bool(toks) and all(t in UNITS or t in TENS or t in ("and", "hundred") for t in toks)


# ---------- PayNow proxies (mobile, NRIC/FIN, UEN, VPA) ----------
# Shape only: backend.shared.paynow checks NRIC/FIN check letters, UEN years and VPA bank codes. A malformed proxy is
# still extracted so the resolver can ask for it again.

# A mobile number has 8 digits and starts with 8 or 9, with or without +65 (docs/10, 2026-12-24). It is never part of a longer number that
# is joined with dashes ("123-81234-000"). Written the normal way (81234000, 8123 4000, 8123-4000), a separate number may stand beside it:
# "8123 4000 50" is a mobile and an amount. Any other grouping ("81 23 40 00") counts only when no other digits stand beside it.
_DASHES = "\u2010-\u2015\u2212-"                      # the hyphen last: this goes inside [...]
_GAP = rf"[ \u00a0\u202f{_DASHES}]?"                 # within one number: no line break
_COUNTRY = rf"(?:(?:\(\+65\)|\+?65)[\s{_DASHES}]?)?"
_MOBILE_NORMAL = rf"(?<!\w)(?<!\d[{_DASHES}]){_COUNTRY}[89]\d{{3}}[\s{_DASHES}]?\d{{4}}(?!\w)(?![{_DASHES}]\d)"
_MOBILE_OTHER = rf"(?<![\w.,$+{_DASHES}])(?<!\d\s){_COUNTRY}[89](?:{_GAP}\d){{7}}(?!\w)(?![\s{_DASHES}]*\d)(?!\.\d)"

_PROXY_RE = re.compile(
    r"\b[a-z0-9][a-z0-9._-]{2,29}@[a-z]+\b"         # VPA (synthetic demo format, see backend.shared.paynow)
    rf"|{_MOBILE_NORMAL}|{_MOBILE_OTHER}"
    r"|\b[STFGM]\d{7}[A-Z]\b"                      # NRIC / FIN
    r"|\b(?:\d{8,9}|[TSR]\d{2}[A-Z]{2}\d{4})[A-Z]\b",  # UEN
    re.I,
)
_COUNTRY_CODE = re.compile(r"^(?:\+65)*(?:\+?65(?=[89]\d{7}$)|(?<=\+65))")


def normalise_proxy(p: str) -> str:
    """No spaces, dashes or +65. A +65 that is there twice ("+65 +65 8123 4000", pasted into a box that shows it) goes too."""
    if "@" in p:                                   # VPA: lower case, no spaces (dashes are allowed in a handle)
        return re.sub(r"\s", "", p).lower()
    return _COUNTRY_CODE.sub("", re.sub(rf"[\s(){_DASHES}]", "", p).upper())


def extract_proxies(text: str) -> list[str]:
    return [normalise_proxy(m.group(0)) for m in _PROXY_RE.finditer(text)]


def strip_proxies(text: str) -> str:
    return _PROXY_RE.sub(" ", text)


def blank_proxies(text: str) -> str:
    """Like strip_proxies, but each proxy becomes spaces of the same length, so positions stay put."""
    return _PROXY_RE.sub(lambda m: " " * len(m.group(0)), text)


def proxy_spans(text: str) -> list[tuple[str, int, int]]:
    """(normalised proxy, start, end) for every PayNow proxy in `text`."""
    return [(normalise_proxy(m.group(0)), m.start(), m.end()) for m in _PROXY_RE.finditer(text)]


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


# ---------- spoken digits (field dictation, F3) ----------

_DIGIT_WORD = {"zero": "0", "oh": "0", "o": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
               "six": "6", "seven": "7", "eight": "8", "nine": "9"}
_REPEAT = {"double": 2, "triple": 3}
_SPOKEN_LETTER = re.compile(r"^[a-z]$")


def words_to_digits(text: str) -> str:
    """'nine one two three, four five six seven' -> '91234567'. For the number field's heard value.

    Digit words (zero/oh/o = 0), "double"/"triple" before a digit word, "plus" -> "+", numerals pass through, and
    single spoken letters stay as capitals (an NRIC/FIN or UEN: "S one two ... D"). Anything else is dropped, so
    the field only ever holds characters a number can have. The customer still checks every digit (the page shows
    the words that were heard next to the result). Never used to decide a payment on its own.
    """
    out: list[str] = []
    repeat = 1
    for tok in re.findall(r"[a-z]+|\d+|@|\+", (text or "").lower()):
        if tok in _REPEAT:
            repeat = _REPEAT[tok]
        elif tok in _DIGIT_WORD and not (tok == "o" and out and out[-1].isalpha()):
            out.append(_DIGIT_WORD[tok] * repeat); repeat = 1
        elif tok.isdigit():
            out.append(tok * repeat); repeat = 1
        elif tok == "plus" or tok == "+":
            out.append("+")
        elif tok == "at" or tok == "@":
            out.append("@")
        elif _SPOKEN_LETTER.match(tok):
            out.append(tok.upper()); repeat = 1
        else:
            repeat = 1
    return "".join(out)
