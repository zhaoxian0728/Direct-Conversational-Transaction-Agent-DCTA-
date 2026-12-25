"""Pipeline v3: the live-mode flow (docs/11 section 1). Plain functions over one state object. No database access.

    shield -> parser, with the blind check beside it -> compare -> agreed, or one question to the customer

The orchestrator calls run(), saves the returned state and writes the audit event. The cards, the validator and risk come after it.
"""
from __future__ import annotations

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeout
from dataclasses import dataclass
from typing import Any

from backend.bank.queries import BankView
from backend.pipeline.agent_models import BlindAnswer, FlowResult, FlowState, Unclear
from backend.pipeline.conversation import Conversation, Said, Unanswered
from backend.pipeline.parser import agent as parser_agent
from backend.pipeline.parser.check import to_intents
from backend.pipeline.provenance import _flat
from backend.pipeline.shield import agent as shield_agent
from backend.pipeline.shield.check import KEPT_PAYMENT_MESSAGE, NEUTRAL_MESSAGE, Part, Verdict
from backend.pipeline.validation import agent as blind_agent
from backend.pipeline.validation import differences
from backend.shared import config

_BLIND_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="blind-check")


class FlowFailed(RuntimeError):
    """Something unexpected went wrong. It carries the state, so that the calls already made and their log are not lost."""

    def __init__(self, state: FlowState):
        super().__init__("the flow failed")
        self.state = state


@dataclass
class Clients:
    """One Anthropic client per agent; tests pass fakes."""
    shield: Any = None
    parser: Any = None
    blind: Any = None


# A step works on the state it is given. It returns a FlowResult to end the run, or None to go on.
Step = Callable[[FlowState, BankView, Clients], FlowResult | None]

# Progress for the page: (step, "running" | "done" | "waiting" | "failed", detail). It only tells; nothing here reads it back.
Report = Callable[[str, str, str | None], None]


def _tell(report: Report | None, step: str, status: str, detail: str | None = None) -> None:
    """A progress report that goes wrong must never change what happens to a payment."""
    if report is not None:
        try:
            report(step, status, detail)
        except Exception:  # noqa: BLE001 - see above
            pass


def _ended(result: FlowResult | None) -> str:
    """How a step ended. "waiting": it asked the customer something, so it is neither finished nor failed."""
    return {None: "done", "ask": "waiting", "stop": "failed", "frozen": "failed"}.get(result and result.kind, "done")


def _watched(report: Report | None, step: str, work: Callable[[], FlowResult | None], detail: Callable[[], str | None] = lambda: None) -> FlowResult | None:
    _tell(report, step, "running")
    try:
        result = work()
    except Exception:
        _tell(report, step, "failed")
        raise
    _tell(report, step, _ended(result), detail())
    return result


def shield(state: FlowState, bank: BankView, clients: Clients) -> FlowResult | None:
    """Every new customer text is read here before any other agent sees it. The model only labels; this code decides."""
    conversation = state.conversation
    state.removed_message = None
    new = [e for e in conversation.said if e.kept is None]
    if not new:                                             # only taps in this turn
        return None
    if any(e.text for e in conversation.said):
        clients.shield = clients.shield or shield_agent.make_client()
        verdict = shield_agent.read(conversation, clients.shield, state.calls, state.log)
        if verdict is None:
            return FlowResult(kind="stop", state=state, stop_reason="shield_failed")
    else:
        verdict = Verdict([], [], None, None)               # nothing readable was sent
    _add_signals(state, verdict)
    if verdict.question is not None:                        # the texts stay unscreened, so no other agent can read them
        if state.shield_questions >= config.SHIELD_MAX_QUESTIONS:
            return FlowResult(kind="stop", state=state, stop_reason="shield_gave_up")
        state.shield_questions += 1
        conversation.ask("shield", verdict.question)
        return FlowResult(kind="ask", state=state)
    _remove(state, verdict)
    if not _something_left(conversation):
        return FlowResult(kind="nothing_to_do", state=state, message=state.removed_message)
    return _removed_replies(state, new)


def _add_signals(state: FlowState, verdict: Verdict) -> None:
    known = {(s.signal, _flat(s.quote)) for s in state.scam_signals}
    for s in verdict.scam_signals:
        if (s.signal, _flat(s.quote)) not in known:
            known.add((s.signal, _flat(s.quote)))
            state.scam_signals.append(s)


def _gone_before(conversation: Conversation, said: Said) -> list[tuple[int, int]]:
    """Where the words removed from this text by earlier runs are."""
    out = []
    for text in {r.text for r in conversation.removed if r.said_id == said.id}:
        at = said.text.find(text)
        while at >= 0:
            out.append((at, at + len(text)))
            at = said.text.find(text, at + 1)
    return out


def _newly_removed(part: Part, gone: list[tuple[int, int]]) -> bool:
    """An injection, or a part that holds removed words because this run split the text in other places. A part that lies
    inside removed words is not new: Conversation.screen() keeps it out."""
    if any(a <= part.start and part.end <= b for a, b in gone):
        return False
    return part.label == "injection" or any(a < part.end and part.start < b for a, b in gone)


def _remove(state: FlowState, verdict: Verdict) -> None:
    conversation = state.conversation
    before, kept_payment = len(conversation.removed), False
    for said in conversation.said:
        parts, gone, kept_before = [p for p in verdict.parts if p.said_id == said.id], _gone_before(conversation, said), said.kept
        removed = {p for p in parts if _newly_removed(p, gone)}
        kept_payment |= any(p.label == "payment" and p not in removed and not any(a <= p.start and p.end <= b for a, b in gone) for p in parts)
        conversation.screen(said.id, [p.text for p in parts if p not in removed], [p.text for p in parts if p in removed])
        if kept_before is not None and "".join(kept_before.split()) != "".join(said.kept.split()):
            state.restart_parser = True                     # the parser has already read words that are gone now
    state.extra_confirm = state.extra_confirm or bool(conversation.removed)
    if len(conversation.removed) > before:
        goes_on = kept_payment and _something_left(conversation)
        state.removed_message = KEPT_PAYMENT_MESSAGE if goes_on else verdict.message or NEUTRAL_MESSAGE
        state.log.append({"event": "shield_removed", "data": {"removed": [r.text for r in conversation.removed[before:]],
                                                              "message": state.removed_message}})


def _something_left(conversation: Conversation) -> bool:
    """GUESS: a reply to the parser's question ("the second one") means nothing once the request itself is gone."""
    asked_by_shield = {q.id for q in conversation.questions if q.asked_by == "shield"}
    return any(e.kept and (not e.question_ids or asked_by_shield & set(e.question_ids)) for e in conversation.said)


def _removed_replies(state: FlowState, new: list[Said]) -> FlowResult | None:
    """A reply of this turn that was removed whole: the parser's question stays open and no round is counted; the shield's own
    question is settled by its verdict (docs/10, 2026-12-24). GUESS: a question from an earlier turn is closed as well, because
    the parser starts again."""
    whole = [e for e in new if e.question_ids and e.text and not e.kept]
    answered_now = {q for e in whole for q in e.question_ids}
    reopened = state.conversation.open_questions()
    again = [q for q in reopened if q.asked_by == "parser" and q.id in answered_now]
    state.conversation.entries += [Unanswered(question_id=q.id) for q in reopened if q not in again]
    if whole:
        state.removed_replies += 1
        if state.removed_replies >= config.SHIELD_MAX_REMOVED_REPLIES:
            return FlowResult(kind="stop", state=state, stop_reason="shield_gave_up")
    return FlowResult(kind="ask", state=state) if again else None


def parser(state: FlowState, bank: BankView, clients: Clients) -> FlowResult | None:
    clients.parser = clients.parser or parser_agent.make_client()
    return parser_agent.step(state, bank, clients.parser)


class BlindRun:
    """The blind check, running beside the parser on the conversation as it is now. Its calls count even when it is dropped."""

    def __init__(self, state: FlowState, clients: Clients):
        clients.blind = clients.blind or blind_agent.make_client()
        self._calls: list[dict] = []
        self._log: list[dict] = []
        self._dropped = threading.Event()
        conversation = state.conversation.model_copy(deep=True)          # the parser may add a question meanwhile
        self._future = _BLIND_POOL.submit(blind_agent.read, conversation, clients.blind, self._calls, self._log, self._dropped)

    def collect(self, state: FlowState) -> BlindAnswer | None:
        """None = failed or too late. Never a pass."""
        try:
            return self._future.result(timeout=config.BLIND_TRIES * config.BLIND_TIMEOUT_S + 2)
        except FuturesTimeout:
            self._log.append({"event": "blind_try_failed", "data": {"problem": "no answer in time"}})
            return None
        finally:
            state.calls += list(self._calls)
            state.log += list(self._log)

    def drop(self, state: FlowState) -> None:
        """The parser asked or stopped, so this reading is out of date. GUESS: wait for the try that is running (at most one 8 s
        try) so that it is counted."""
        self._dropped.set()
        self.collect(state)


def blind(state: FlowState, running: BlindRun) -> FlowResult | None:
    state.blind_answer = running.collect(state)
    if state.blind_answer is None:
        return FlowResult(kind="stop", state=state, stop_reason="blind_failed")
    return None


def compare(state: FlowState, bank: BankView, clients: Clients) -> FlowResult:
    """Always runs, also when an agent found no payment. The only way to "drafts_ready"."""
    points = differences.find(state, bank)
    if points:
        return _ask_once(state, points, bank, clients)
    intents = to_intents(state, bank)                       # without the dropped payments, which kept their place in the sums
    if not intents:
        return FlowResult(kind="nothing_to_do", state=state, message=state.parser_message)
    return FlowResult(kind="drafts_ready", state=state, drafts=intents)


def _ask_once(state: FlowState, points: list[Unclear], bank: BankView, clients: Clients) -> FlowResult:
    """The reserved round. Used up, or too much for one question: stop and name the point."""
    if state.validation_rounds >= config.VALIDATION_ASK_ROUNDS or len(points) > differences.MAX_POINTS:
        return FlowResult(kind="stop", state=state, stop_reason="still_unclear", detail={"unclear": differences.in_plain_words(points)})
    state.log.append({"event": "points_to_confirm", "data": {"points": [{"payment": p.n, "about": p.field} for p in points]}})
    return parser_agent.ask_about(state, points, bank, clients.parser)


def not_enough(state: FlowState, n: int, detail: dict[str, str], bank: BankView, clients: Clients, report: Report | None = None) -> FlowResult:
    """The validator found too little money for payment `n`: the reserved round if it is unused, else stop. After a restart the
    parser's messages are gone, so it can only stop."""
    state = state.model_copy(deep=True)
    if state.validation_rounds >= config.VALIDATION_ASK_ROUNDS or not state.parser_messages:
        _tell(report, "checked", "failed")
        return FlowResult(kind="stop", state=state, stop_reason="not_enough_money", detail=detail)
    clients.parser = clients.parser or parser_agent.make_client()
    point = Unclear(n=n, field="funds", text=differences.FUNDS.format(n=n))
    return _keeping_the_log(state, lambda: _watched(report, "checked", lambda: parser_agent.ask_about(state, [point], bank, clients.parser)))


def _keeping_the_log(state: FlowState, work: Callable[[], FlowResult]) -> FlowResult:
    try:
        return work()
    except Exception as e:
        raise FlowFailed(state) from e


def _steps(state: FlowState, bank: BankView, clients: Clients, report: Report | None) -> FlowResult:
    before = len(state.conversation.removed)

    def ignored() -> str | None:
        n = len(state.conversation.removed) - before
        return f"{n} part(s) ignored" if n else None

    result = _watched(report, "screened", lambda: shield(state, bank, clients), ignored)
    if result is not None:
        return result
    running = BlindRun(state, clients)

    def draft() -> FlowResult | None:
        try:
            result = parser(state, bank, clients)
        except Exception:
            running.drop(state)
            raise
        if result is not None:
            running.drop(state)
        return result

    result = _watched(report, "drafted", draft)
    if result is not None:
        return result
    _tell(report, "checked", "running")                     # the blind check began earlier; this is when the customer waits for it
    try:
        result = blind(state, running) or compare(state, bank, clients)
    except Exception:
        _tell(report, "checked", "failed")
        raise
    if result.kind != "drafts_ready":                       # else the rules come next, and the orchestrator ends the step
        _tell(report, "checked", _ended(result))
    return result


def run(state: FlowState, bank: BankView, clients: Clients, report: Report | None = None) -> FlowResult:
    """The caller's state is not changed. FlowFailed: an unexpected error, for the caller to freeze on."""
    state = state.model_copy(deep=True)
    return _keeping_the_log(state, lambda: _steps(state, bank, clients, report))
