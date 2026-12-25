"""Pipeline v3: the one conversation of a request, and how each agent sees it (docs/11 sections 2 to 4).

Entries are only appended. Text is escaped and card numbers are masked when it is stored, so every agent, and the quote
check, works on exactly the same characters, and no card number leaves the backend (docs/10, 2026-12-24).

A customer text starts as "not screened" (`kept is None`). Drawing it for the parser or the blind check then raises: nothing
reaches them before the shield. Removed text is stored apart in `removed` and is never drawn for them.
"""
from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, Field

from backend.pipeline.provenance import _flat, escape, quoted, wrap_customer
from backend.shared import config
from backend.shared.paynow import mask_card

AskedBy = Literal["shield", "parser"]
NONE = "none"                       # the page's option for "No, someone else", "Neither" and "None of these"
NONE_DRAWN = "none of these"        # how every one of them is drawn for the agents


class NotScreened(RuntimeError):
    """Customer text would reach the parser or the blind check before the shield has read it."""


class CardOpen(ValueError):
    """The customer typed or spoke while a card is open (HTTP 409). Nothing was changed: the page keeps their words in the box."""

    def __init__(self):
        super().__init__("Please finish or cancel this card first.")


class ReplyRejected(ValueError):
    """The reply does not fit the open questions (HTTP 422). Nothing was changed."""


def _clean(text: str) -> str:
    return mask_card(escape(text)).strip()


class Option(BaseModel):
    """One answer to tap. `value` (a ref, amount, meaning or number) never goes to the page. `agent_text` differs from
    `page_text` only for a number: it leaves out the PayNow name and whether the number is registered."""
    kind: Literal["payee", "account", "amount", "meaning", "number"]
    value: str
    page_text: str
    agent_text: str
    disabled_reason: str | None = None       # shown greyed out with this reason; can't be tapped


class Question(BaseModel):
    type: Literal["question"] = "question"
    id: int                                  # unique in the session
    asked_by: AskedBy
    text: str
    payment: int | None = None               # the parser's payment number this is about
    options: list[Option] = Field(default_factory=list)
    none_text: str | None = None             # button text of the extra "none" option, if the question has one


class Said(BaseModel):
    """The customer's words: a request, or a typed or spoken reply. One reply may answer several questions."""
    type: Literal["said"] = "said"
    id: int
    text: str
    question_ids: list[int] = Field(default_factory=list)      # empty = a request, not a reply
    kept: str | None = None                                    # what the shield left; None = not screened yet


class Tap(BaseModel):
    type: Literal["tap"] = "tap"
    question_id: int
    option: int                              # 1, 2, ...; 0 = none of these


class Unanswered(BaseModel):
    type: Literal["unanswered"] = "unanswered"
    question_id: int


class Removed(BaseModel):
    said_id: int
    text: str


class ReplyItem(BaseModel):
    """The answer to one question, as the page sends it."""
    question_id: int
    option: int | Literal["none"] | None = None
    text: str | None = None


Entry = Annotated[Union[Question, Said, Tap, Unanswered], Field(discriminator="type")]


class Conversation(BaseModel):
    entries: list[Entry] = Field(default_factory=list)
    removed: list[Removed] = Field(default_factory=list)

    # ---------- reading ----------

    @property
    def questions(self) -> list[Question]:
        return [e for e in self.entries if isinstance(e, Question)]

    @property
    def said(self) -> list[Said]:
        return [e for e in self.entries if isinstance(e, Said)]

    def question(self, question_id: int) -> Question | None:
        return next((q for q in self.questions if q.id == question_id), None)

    def _replies(self, question_id: int) -> list[Said]:
        return [e for e in self.said if question_id in e.question_ids]

    def tapped(self, question_id: int) -> int | None:
        """The option number tapped, 0 for none of these, None if this question was not tapped."""
        return next((e.option for e in self.entries if isinstance(e, Tap) and e.question_id == question_id), None)

    def open_questions(self) -> list[Question]:
        """Questions still waiting. One whose reply the shield removed completely is open again."""
        closed = {e.question_id for e in self.entries if isinstance(e, (Tap, Unanswered))}
        closed |= {q for e in self.said if e.kept != "" for q in e.question_ids}
        return [q for q in self.questions if q.id not in closed]

    def kept_texts(self) -> list[str]:
        """Everything the customer said that the shield left: the texts for the quote check."""
        return [t for t in map(self._kept, self.said) if t]

    def request_text(self) -> str:
        """The customer's remaining request, without replies, for the input box after a stop.
        GUESS: if the shield never finished, this is what they typed (they see only their own words)."""
        return " ".join(t for t in (e.text if e.kept is None else e.kept for e in self.said if not e.question_ids) if t)

    @staticmethod
    def _kept(e: Said) -> str:
        if e.kept is None:
            raise NotScreened(f"text {e.id} has not been through the shield")
        return e.kept

    # ---------- adding ----------

    def add_request(self, text: str) -> Said:
        return self._add_said(text, [])

    def _add_said(self, text: str, question_ids: list[int]) -> Said:
        entry = Said(id=len(self.said) + 1, text=_clean(text), question_ids=question_ids)
        self.entries.append(entry)
        return entry

    def ask(self, asked_by: AskedBy, text: str, options: list[Option] | None = None, none_text: str | None = None,
            payment: int | None = None) -> Question:
        opts = [o.model_copy(update={"agent_text": _clean(o.agent_text)}) for o in options or []]
        q = Question(id=len(self.questions) + 1, asked_by=asked_by, text=_clean(text), options=opts, none_text=none_text,
                     payment=payment)
        self.entries.append(q)
        return q

    def check_round(self, replies: list[ReplyItem], text: str | None) -> None:
        """Raise ReplyRejected if these answers do not fit the open questions. Changes nothing."""
        open_ids = {q.id: q for q in self.open_questions()}
        ids = [r.question_id for r in replies]
        if len(set(ids)) != len(ids):
            raise ReplyRejected("a question is answered twice")
        answered = set()
        for r in replies:
            q = open_ids.get(r.question_id)
            if q is None:
                raise ReplyRejected(f"no open question {r.question_id}")
            self._check_text(r.text)
            if r.option is not None and _blank(r.text) is None:
                self._check_option(q, r.option)
            elif r.option is not None:             # GUESS: one answer per question, a tap or words
                raise ReplyRejected(f"question {q.id} has both an option and a text")
            if r.option is not None or _blank(r.text) is not None:
                answered.add(q.id)
        self._check_text(text)
        if _blank(text) is None and not answered:
            raise ReplyRejected("the reply is empty")
        if _blank(text) is not None and answered == set(open_ids):   # GUESS: never drop the customer's words silently
            raise ReplyRejected("every question already has an answer, so the text belongs to none of them")

    @staticmethod
    def _check_text(text: str | None) -> None:
        if text and len(text) > config.REPLY_MAX_CHARS:
            raise ReplyRejected(f"a reply can have at most {config.REPLY_MAX_CHARS} characters")

    @staticmethod
    def _check_option(q: Question, option: int | str) -> None:
        if option == NONE:
            if q.none_text is None:
                raise ReplyRejected(f"question {q.id} has no such option")
        elif not 1 <= option <= len(q.options):
            raise ReplyRejected(f"question {q.id} has no option {option}")
        elif q.options[option - 1].disabled_reason:
            raise ReplyRejected(f"option {option} of question {q.id} can't be chosen")

    def record_round(self, replies: list[ReplyItem], text: str | None) -> None:
        """Store all answers of a round. The outer `text` (main input box or mic) answers every open question that has
        neither a tap nor its own text; without it, those questions are recorded as unanswered."""
        self.check_round(replies, text)
        by_id = {r.question_id: r for r in replies}
        rest: list[int] = []
        for q in self.open_questions():
            r = by_id.get(q.id)
            if r and r.option is not None:
                self.entries.append(Tap(question_id=q.id, option=0 if r.option == NONE else r.option))
            elif r and _blank(r.text) is not None:
                self._add_said(r.text, [q.id])
            else:
                rest.append(q.id)
        if rest and _blank(text) is not None:
            self._add_said(text, rest)
        else:
            self.entries += [Unanswered(question_id=i) for i in rest]

    def screen(self, said_id: int, kept: list[str], removed: list[str]) -> None:
        """The shield's verdict on one text, as its parts in order. What was removed once stays removed, whatever a later
        run says, also when the later run splits the text in other places."""
        e = next((x for x in self.said if x.id == said_id), None)
        if e is None or not all(quoted(p, [e.text]) for p in kept + removed):
            raise ValueError("the parts are not from this text")
        before = {r.text for r in self.removed if r.said_id == said_id}
        self.removed += [Removed(said_id=said_id, text=t) for t in dict.fromkeys(removed) if t not in before]
        gone = [_flat(r.text) for r in self.removed if r.said_id == said_id]
        if not gone:
            e.kept = e.text
            return
        e.kept = " ".join(p for p in kept if not any(_flat(p) in g or g in _flat(p) for g in gone))

    # ---------- the three drawings ----------

    def shield_texts(self) -> list[Said]:
        """The customer's texts in the order the shield sees them (its parts must cover them in this order)."""
        out: list[Said] = []
        for e in self.entries:
            if isinstance(e, Said) and not e.question_ids:
                out.append(e)
            elif isinstance(e, Question):          # a reply comes right after the last question it answers
                out += [r for r in self._replies(e.id) if max(r.question_ids) == e.id]
        return out

    def for_shield(self) -> str:
        """Every customer text as it was said, once each, and every question's text. No options, no taps."""
        lines = []
        for e in self.entries:
            if isinstance(e, Said) and not e.question_ids:
                lines.append(wrap_customer(e.text))
            elif isinstance(e, Question):
                lines.append(f"<question>{e.text}</question>")
                lines += [wrap_customer(r.text) for r in self._replies(e.id) if max(r.question_ids) == e.id]
        return _conversation(lines)

    def for_parser(self) -> str:
        """The parser's first message: kept requests, and shield questions with their replies. Replies to the parser's own
        questions reach it as tool results instead."""
        lines = []
        for e in self.entries:
            if isinstance(e, Said) and not e.question_ids and self._kept(e):
                lines.append(wrap_customer(e.kept))
            elif isinstance(e, Question) and e.asked_by == "shield":
                lines.append(f"<question>{e.text}</question>")
                lines += [f"<reply>{r.kept}</reply>" for r in self._replies(e.id) if self._kept(r)]
        return "\n".join(lines)

    def for_blind(self) -> str:
        """Kept words, every question with its numbered options, and what the customer replied or tapped."""
        lines = []
        for e in self.entries:
            if isinstance(e, Said) and not e.question_ids and self._kept(e):
                lines.append(wrap_customer(e.kept))
            elif isinstance(e, Question):
                shown = [e.text] + [f"{i}. {o.agent_text}" for i, o in enumerate(e.options, 1)]
                lines.append(f'<question id="{e.id}">' + "\n".join(shown) + "</question>")
                lines += [f'<reply question="{e.id}">{r.kept}</reply>' for r in self._replies(e.id) if self._kept(r)]
                tap = self.tapped(e.id)
                if tap is not None:
                    lines.append(f'<tapped question="{e.id}">{tap or NONE_DRAWN}</tapped>')
        return _conversation(lines)

    # ---------- the page ----------

    def questions_view(self) -> list[dict]:
        """The open questions for the page. Option values stay in the backend. All text is plain text, never HTML."""
        out = []
        for q in self.open_questions():
            options = [{"option": i, "text": o.page_text, "disabled_reason": o.disabled_reason} for i, o in enumerate(q.options, 1)]
            if q.none_text:
                options.append({"option": NONE, "text": q.none_text, "disabled_reason": None})
            out.append({"question_id": q.id, "asked_by": q.asked_by, "text": q.text, "options": options})
        return out


def _blank(text: str | None) -> str | None:
    """None when nothing readable is left after cleaning (spaces, zero-width characters)."""
    return _clean(text or "") or None


def _conversation(lines: list[str]) -> str:
    return "\n".join(["<conversation>", *lines, "</conversation>"])
