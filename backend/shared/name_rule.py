"""Used by the parser check and compare: when may a payee or account be used WITHOUT asking the customer?

Only when the words are the saved name (or a saved other name) and no other entry could be meant.
Everything else needs the customer's choice. There is no list of typos, nicknames or sound-alikes here:
the LLM suggests entries by meaning, this rule only decides whether a question can be skipped.
"""
import re
import unicodedata


def _words(text: str) -> list[str]:
    """Lower case, accents removed, punctuation treated as a space. "MARY-ANN" -> ["mary", "ann"]."""
    text = unicodedata.normalize("NFKD", text or "").casefold()
    text = "".join(c for c in text if not unicodedata.combining(c)).replace("'", "").replace("\u2019", "")
    return re.sub(r"[\W_]+", " ", text).split()


def _forms(text: str) -> set[str]:
    """The letters and digits in order, with and without a leading "my" or "the" ("my mum", but also "My Linh")."""
    w = _words(text)
    forms = {"".join(w)}
    if len(w) > 1 and w[0] in ("my", "the"):
        forms.add("".join(w[1:]))
    return forms - {""}


def exact_matches(said: str, entries: dict[str, list[str]]) -> set[str]:
    """Every ref whose name, or other name, is exactly these words. Two saved Johns both match "john"."""
    forms = _forms(said)
    return {ref for ref, names in entries.items() if any(forms & _forms(n) for n in names)}


def usable_without_asking(said: str, entries: dict[str, list[str]]) -> str | None:
    """`entries`: ref -> [name, other names...]. The one ref the words name exactly, else None (ask the customer)."""
    exact = exact_matches(said, entries)
    if len(exact) != 1:
        return None
    ref = exact.pop()
    # Another entry whose name contains all these words ("Kelvin Lau" and "Kelvin Lau Jun Jie") could also be meant.
    phrases = [w for w in (_words(said), _words(re.sub(r"^\s*(my|the)\s+", "", said, flags=re.I))) if w]
    for other, names in entries.items():
        if other != ref:
            for name in names:
                w = _words(name)
                if any(w[i:i + len(p)] == p for p in phrases for i in range(len(w))):
                    return None
    return ref
