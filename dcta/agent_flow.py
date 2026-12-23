"""Pipeline v3: the live-mode flow (docs/11 section 1). Plain functions over one state object. No database access.

The orchestrator calls run(), saves the returned state and writes the audit event. The blind check and compare are still missing, so
`CONNECTED` stays False until Phase V and live mode refuses every request with rebuilding(). Only tests call run() until then.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import config, parser_agent, shield_agent
from .agent_models import FlowResult, FlowState
from .bank import BankView
from .conversation import Conversation, Said, Unanswered
from .provenance import _flat
from .shield_check import NEUTRAL_MESSAGE, Part, Verdict

CONNECTED = False            # Phase V turns this on: no payment may go through without the blind check
REBUILDING = "Live mode is being rebuilt. Nothing was sent."


@dataclass
class Clients:
    """One Anthropic client per agent; tests pass fakes."""
    shield: Any = None
    parser: Any = None
    blind: Any = None


# A step works on the state it is given. It returns a FlowResult to end the run, or None to go on.
Step = Callable[[FlowState, BankView, Clients], FlowResult | None]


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
    before = len(conversation.removed)
    for said in conversation.said:
        parts, gone, kept_before = [p for p in verdict.parts if p.said_id == said.id], _gone_before(conversation, said), said.kept
        removed = {p for p in parts if _newly_removed(p, gone)}
        conversation.screen(said.id, [p.text for p in parts if p not in removed], [p.text for p in parts if p in removed])
        if kept_before is not None and "".join(kept_before.split()) != "".join(said.kept.split()):
            state.restart_parser = True                     # the parser has already read words that are gone now
    state.extra_confirm = state.extra_confirm or bool(conversation.removed)
    if len(conversation.removed) > before:
        state.removed_message = verdict.message or NEUTRAL_MESSAGE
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


def blind(state: FlowState, bank: BankView, clients: Clients) -> FlowResult | None:
    raise NotImplementedError("Phase V")


def compare(state: FlowState, bank: BankView, clients: Clients) -> FlowResult | None:
    raise NotImplementedError("Phase V")


def rebuilding(state: FlowState, bank: BankView, clients: Clients) -> FlowResult:
    """Live mode until Phase V: no agent is called and every request ends here."""
    return FlowResult(kind="nothing_to_do", state=state, message=REBUILDING, detail={"cause": "live_mode_not_connected"})


def run(state: FlowState, bank: BankView, clients: Clients) -> FlowResult:
    """The caller's state is not changed: a run that raises leaves the session as it was."""
    state = state.model_copy(deep=True)
    for step in (shield, parser, blind, compare):
        result = step(state, bank, clients)
        if result is not None:
            return result
    raise RuntimeError("the flow ended without a result")      # never passes by default
