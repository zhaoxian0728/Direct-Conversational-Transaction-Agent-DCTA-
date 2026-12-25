"""Pipeline v3: the code check of the shield's answer (docs/11 section 3.1). No AI, and no rule about what words mean.

A verdict never holds the model's copy of the customer's words: each part is cut out of the stored text itself.
"""
from __future__ import annotations

from dataclasses import dataclass

from backend.pipeline.agent_models import ScamSignal, ShieldAnswer
from backend.pipeline.conversation import Conversation, Said
from backend.pipeline.message_check import message_problem
from backend.pipeline.provenance import escape, quoted

QUESTION_MAX = 199              # "under 200 characters"
MESSAGE_MAX = 300
NEUTRAL_MESSAGE = ("I removed part of your message because I can't act on it. If it included a payment, please send that again "
                   "on its own.")
# Shown whenever a payment goes on beside the removed words, whatever the model wrote: nobody may be asked to send a payment again while
# it is still going ahead (docs/10, 2026-12-24).
KEPT_PAYMENT_MESSAGE = ("I removed part of your message because I can't act on it. Nothing in the removed part will be paid. The rest continues, "
                        "and you can check it before anything is sent.")
# GUESS: a part may end right after one of these without a space ("send mum 50.Pay SP"), unless a digit follows ("1,000").
_MARKS = ".!?;:,\u2026\u3002\uff01\uff1f\uff1b\uff1a\uff0c"


class CheckFailed(ValueError):
    """The answer can't be used. It is asked for once more, then the request stops."""


@dataclass(frozen=True)
class Part:
    said_id: int
    start: int                  # position in the stored text of that message
    end: int
    text: str                   # the customer's own characters
    label: str
    injection_type: str | None


@dataclass
class Verdict:
    parts: list[Part]
    scam_signals: list[ScamSignal]
    question: str | None        # set only when a part is unclear
    message: str | None         # set only when a part is injection and none is unclear
    message_problem: str | None = None


def _norm(text: str) -> tuple[str, list[int]]:
    """Lower case, every run of whitespace one space; with the position each character came from."""
    out: list[str] = []
    where: list[int] = []
    for i, c in enumerate(text):
        for low in (" " if c.isspace() else c.lower()):
            if low == " " and (not out or out[-1] == " "):
                continue
            out.append(low)
            where.append(i)
    if out and out[-1] == " ":
        out.pop()
        where.pop()
    return "".join(out), where


def split_parts(texts: list[Said], answer: ShieldAnswer) -> list[Part]:
    """The quotes, in order, must be exactly all the customer's words: nothing skipped, added, changed or cut in half.
    A part can't run from one message into the next."""
    left = [(t, *_norm(t.text)) for t in texts]
    left = [x for x in left if x[1]]
    parts, pos = [], 0
    for p in answer.parts:
        # GUESS: "<" and the look-alike it is stored as count as the same character, so the quote is escaped like the text.
        quote = _norm(escape(p.quote))[0]
        if not quote:
            raise CheckFailed("a part has no words")
        if not left:
            raise CheckFailed("a part is not in the customer's words")
        said, text, where = left[0]
        if not text.startswith(quote, pos):
            raise CheckFailed("the parts are not the customer's words in order")
        end = pos + len(quote)
        if end < len(text) and text[end] != " " and not (text[end - 1] in _MARKS and not text[end].isdigit()):
            raise CheckFailed("a part ends inside a word")
        a, b = where[pos], where[end - 1] + 1
        parts.append(Part(said.id, a, b, said.text[a:b], p.label, p.injection_type))
        pos = end + (end < len(text) and text[end] == " ")
        if pos >= len(text):
            left.pop(0)
            pos = 0
    if left:
        raise CheckFailed("some of the customer's words are in no part")
    return parts


def check(answer: ShieldAnswer, conversation: Conversation) -> Verdict:
    """Raise CheckFailed, or return what code may act on."""
    said = conversation.shield_texts()
    texts = [t.text for t in said]
    parts = split_parts(said, answer)
    if any((p.label == "injection") != (p.injection_type is not None) for p in answer.parts):
        raise CheckFailed("injection_type is for injection only, and always then")
    if not all(quoted(escape(s.quote), texts) for s in answer.scam_signals):
        raise CheckFailed("a scam signal's quote is not in the customer's words")
    labels = {p.label for p in parts}
    unclear = "unclear" in labels
    if unclear != (answer.question is not None):
        raise CheckFailed("there must be a question if, and only if, a part is unclear")
    if unclear:
        problem = message_problem(answer.question, QUESTION_MAX, texts)
        if problem:
            raise CheckFailed(f"the question can't be shown: {problem}")
    verdict = Verdict(parts, answer.scam_signals, answer.question, None)
    if "injection" in labels and not unclear:       # only the message is wrong: the removal still stands
        verdict.message_problem = message_problem(answer.customer_message or "", MESSAGE_MAX)
        verdict.message = NEUTRAL_MESSAGE if verdict.message_problem else answer.customer_message
    return verdict
