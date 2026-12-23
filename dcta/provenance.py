"""Pipeline v3: who wrote a piece of text. Set by code only, never by a model (docs/11 section 2).

customer  = the customer's own words, typed or spoken, and the options they tapped
untrusted = text from the bank or another person: PayNow names, tool results
system    = text the app shows, such as a question
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel

Provenance = Literal["customer", "untrusted", "system"]


class Span(BaseModel):
    text: str
    provenance: Provenance
    source: str          # where it came from, e.g. "transcript", "reply:2", "tap:1", "card"


_TAG_CHARS = str.maketrans({"<": "\u2039", ">": "\u203a"})     # look-alikes that can't open or close a tag


def escape(text: str) -> str:
    """Make text safe to put inside our tags: tag characters become look-alikes; control characters (except new line and
    tab) and invisible format characters (zero-width, text direction) are removed."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf"))
    return text.translate(_TAG_CHARS)


def wrap_customer(text: str) -> str:
    return f"<customer_words>{escape(text)}</customer_words>"


def wrap_untrusted(text: str, source: str) -> str:
    source = escape(source).replace('"', "'").replace("\n", " ")
    return f'<untrusted_data source="{source}">{escape(text)}</untrusted_data>'


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def quoted(phrase: str, texts: Iterable[str]) -> bool:
    """The phrase is inside ONE of the customer's texts, after lower-casing and collapsing whitespace only."""
    p = _flat(phrase)
    return bool(p) and any(p in _flat(t) for t in texts)
