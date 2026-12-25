"""Pipeline v3: the parser agent (docs/11 section 3.2). A tool loop on Opus 5.5 that can pause for the customer.

The model only names things and asks. Code runs the two list tools, checks each question (parser_questions) and the answer
(parser_check). The message list is only ever appended to: with preserved thinking, a changed earlier message can be refused by the
API. It lives in memory on the state and is never saved.

step() returns None when a checked answer is on the state (parser_check.to_intents hands it to resolve()), else how the run ends.
"""
from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from functools import lru_cache
from typing import Any

import anthropic
from pydantic import ValidationError

from backend.bank.queries import BankView
from backend.pipeline.agent_models import AskCustomer, FlowResult, FlowState, ParserAnswer, PendingAsk, Unclear
from backend.pipeline.conversation import NONE_DRAWN
from backend.pipeline.llm_client import LlmRequest, call
from backend.pipeline.offline.parser import echo_content, tool_calls
from backend.pipeline.parser.check import ACCOUNT_STOP, KIND_OF_PAYEE, Checked, check, may_ask_account, rounds_left
from backend.pipeline.parser.questions import QuestionRefused, show
from backend.pipeline.provenance import escape
from backend.pipeline.validation.differences import not_asked
from backend.shared import config
from backend.shared.models import Account, Payee
from backend.shared.paynow import mask_long_numbers

TRIES = 2                                # per model call: one retry, ours, so the SDK's own are off
MAX_FAILED_CHECKS = 2                    # the second in a row stops the request
TOOLS_FILE = "parser_tools_v4.json"
NONE_TAPPED = NONE_DRAWN.replace(" ", "_")          # "none_of_these"
LIST_AGAIN = "You have already called this tool in this request. Use the list you have."
LOOK_FIRST = "Not shown to the customer. Look things up first, then ask everything in one ask_customer call."
ONE_ASK = "Not shown to the customer. Put every question in one ask_customer call."


class _Stop(Exception):
    """Ends the request with nothing drafted. `cause` picks the customer's message in the orchestrator."""

    def __init__(self, reason: str, cause: str | None = None):
        super().__init__(reason)
        self.reason, self.detail = reason, {"cause": cause} if cause else {}


class _BadOutput(ValueError):
    """The response can't be used: cut off, no tool call where one was promised, or JSON that does not fit the form."""


def _clock() -> float:
    return time.monotonic()


def make_client() -> anthropic.Anthropic:
    return anthropic.Anthropic(max_retries=0, timeout=config.PARSER_TIMEOUT_S)


# ---------- the request ----------

@lru_cache(maxsize=4)
def _fixed(version: str) -> tuple[str, str]:
    """The prompt and the tools: the same bytes for every call of a request."""
    return tuple((config.PROMPTS_DIR / name).read_text(encoding="utf-8") for name in (f"{version}.md", TOOLS_FILE))


def build_request(messages: list[dict], timeout: float) -> LlmRequest:
    prompt, tools_text = _fixed(config.AGENT_PARSER_PROMPT)
    tools = json.loads(tools_text)
    tools[-1]["cache_control"] = {"type": "ephemeral"}
    return LlmRequest(config.AGENT_PARSER_PROMPT, {
        "model": config.PARSER_MODEL,
        "max_tokens": config.PARSER_MAX_TOKENS,
        "system": [{"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}}],
        "tools": tools,
        "messages": list(messages),
        "output_config": {"effort": config.PARSER_EFFORT,
                          "format": {"type": "json_schema", "schema": anthropic.transform_schema(ParserAnswer)}},
        "betas": [config.FALLBACK_BETA],
        "fallbacks": "default",
        "timeout": timeout,
    })


def _read(response: Any) -> tuple[list[Any], ParserAnswer | None]:
    """The tool calls to run, or the final answer."""
    if response.stop_reason == "tool_use":
        calls = tool_calls(response.content)
        if not calls:
            raise _BadOutput("stop_reason was tool_use but no tool call came back")
        return calls, None
    if response.stop_reason != "end_turn":
        raise _BadOutput(f"stop_reason {response.stop_reason}")
    texts = [b.text for b in response.content if b.type == "text"]          # after a fallback, the last text is the answer
    try:
        return [], ParserAnswer.model_validate_json(texts[-1] if texts else "")
    except ValidationError as e:
        raise _BadOutput(f"the answer does not fit the form ({e.error_count()} problems)") from e


def _ask_model(state: FlowState, client: Any) -> tuple[Any, list[Any], ParserAnswer | None]:
    """One turn of the model, with one retry. Every try counts as a call and uses model time."""
    cause = "unavailable"
    for n in range(1, TRIES + 1):
        left = config.AGENT_PARSER_DEADLINE_S - state.parser_seconds
        if state.parser_calls >= config.AGENT_PARSER_MAX_CALLS:
            raise _Stop("parser_failed", "no_output")
        if left <= 0:
            raise _Stop("parser_failed", "unavailable")
        state.parser_calls += 1
        started = _clock()
        try:
            reply = call("parser", build_request(state.parser_messages, min(config.PARSER_TIMEOUT_S, left)),
                         lambda body: client.beta.messages.create(**body), retry=n > 1)
            state.calls.append(reply.usage)
            if reply.response.stop_reason == "refusal":                     # the server-side fallback has already been tried
                _log(state, "parser_refused", {"calls": state.parser_calls})
                raise _Stop("parser_failed", "refused")
            return (reply.response, *_read(reply.response))
        except (anthropic.AnthropicError, _BadOutput) as e:
            cause = "no_output" if isinstance(e, _BadOutput) else "unavailable"
            _log(state, "parser_try_failed", {"try": n, "problem": f"{type(e).__name__}: {e}"})
        finally:
            state.parser_seconds += _clock() - started
    raise _Stop("parser_failed", cause)


# ---------- the message list ----------

def _user(state: FlowState, content: str | list[dict]) -> None:
    state.parser_messages.append({"role": "user", "content": content})


def _start(state: FlowState) -> None:
    """A new message list from what is left of the conversation. The limits go on counting."""
    state.restart_parser = False
    state.parser_messages, state.listed, state.pending_ask, state.told = [], [], None, []
    state.parser_from = len(state.conversation.questions)
    state.failed_checks, state.message_told = 0, False
    state.shield_drawn = _last_shield_question(state)
    _forget_answer(state)
    _user(state, state.conversation.for_parser())


def _forget_answer(state: FlowState) -> None:
    state.parser_answer = state.parser_message = None
    state.settled, state.dropped, state.proofs = [], [], {}


def _last_shield_question(state: FlowState) -> int:
    return max((q.id for q in state.conversation.questions if q.asked_by == "shield"), default=0)


def _resume(state: FlowState) -> None:
    """The customer has answered: one tool_result. A question the shield asked in between, and its reply, follow it in the same
    message, in the form the prompt describes."""
    conversation, ask = state.conversation, state.pending_ask
    replies = []
    for n, question_id in enumerate(ask.question_ids, 1):
        q, tap = conversation.question(question_id), conversation.tapped(question_id)
        value = None if tap is None else q.options[tap - 1].value if tap else NONE_TAPPED
        typed = " ".join(e.kept for e in conversation.said if question_id in e.question_ids and conversation._kept(e))
        replies.append({"question": n, "tapped": value, "typed": typed or None})
    content = [{"type": "tool_result", "tool_use_id": ask.tool_use_id, "content": _json({"replies": replies})}]
    lines = []
    for q in conversation.questions:
        if q.asked_by == "shield" and q.id > state.shield_drawn:
            lines.append(f"<question>{q.text}</question>")
            lines += [f"<reply>{e.kept}</reply>" for e in conversation.said if q.id in e.question_ids and conversation._kept(e)]
    if lines:
        content.append({"type": "text", "text": "\n".join(lines)})
    state.pending_ask, state.shield_drawn = None, _last_shield_question(state)
    _forget_answer(state)
    _user(state, content)


# ---------- the tools ----------

def _json(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False)


def _last4(number: str) -> str:
    return "****" + re.sub(r"[^A-Za-z0-9]", "", number)[-4:]


def _payee_row(p: Payee) -> dict:
    """No nickname (untrusted free text), no usual amount, no full number."""
    return {"ref": p.payee_id, "name": escape(p.display_name), "kind": KIND_OF_PAYEE[p.kind],
            "also_called": [escape(a) for a in p.aliases], "bank": p.bank, "account": _last4(p.account_masked)}


def _account_row(a: Account, bank: BankView) -> dict:
    return {"ref": a.account_id, "name": escape(a.name), "also_called": [escape(x) for x in a.aliases], "account": _last4(a.masked),
            "default": a.account_id == bank.default_source}


def _result(block: Any, content: str, error: bool = False) -> dict:
    out = {"type": "tool_result", "tool_use_id": block.id, "content": content}
    return {**out, "is_error": True} if error else out


def _list_tool(state: FlowState, block: Any, bank: BankView) -> dict:
    if block.name in state.listed:
        return _result(block, LIST_AGAIN, True)
    if block.name == "list_saved_payees":
        rows = {"payees": [_payee_row(p) for p in bank.payees]}
    elif block.name == "list_my_accounts":
        rows = {"accounts": [_account_row(a, bank) for a in bank.accounts]}
    else:
        return _result(block, "There is no such tool.", True)
    state.listed.append(block.name)
    _log(state, "parser_tool", {"tool": block.name, "rows": len(next(iter(rows.values())))})
    return _result(block, _json(rows))


def _run_tools(state: FlowState, calls: list[Any], bank: BankView) -> FlowResult | None:
    asks = [b for b in calls if b.name == "ask_customer"]
    if len(calls) == 1 and asks:
        return _ask(state, asks[0], bank)
    why = LOOK_FIRST if len(asks) < len(calls) else ONE_ASK
    _user(state, [_result(b, why, True) if b in asks else _list_tool(state, b, bank) for b in calls])
    return None


def _ask(state: FlowState, block: Any, bank: BankView) -> FlowResult | None:
    """Show the questions and pause, or give the parser the reason they can't be shown."""
    try:
        try:
            ask = AskCustomer.model_validate(block.input)
        except ValidationError as e:
            raise QuestionRefused(f"The input does not fit the tool ({e.error_count()} problems).") from e
        about_accounts = [q for q in ask.questions if any(o.kind == "account" for o in q.options)]
        if state.must_ask:                                  # the reserved round: the parser's own 3 do not count here
            if missed := not_asked(ask, state.unclear):
                raise QuestionRefused(f"Ask about every point, offering all it names. Still to do: {missed}")
        elif about_accounts and not may_ask_account(state) and (rounds_left(state) or len(about_accounts) == len(ask.questions)):
            raise QuestionRefused(ACCOUNT_STOP.format(n=about_accounts[0].payment))
        elif not rounds_left(state):
            raise _Stop("clarification_limit")
        ids = show(ask, state, bank)
    except QuestionRefused as e:
        _failed(state, [str(e)])
        _user(state, [_result(block, escape(str(e)), True)])
        return None
    if state.must_ask:
        state.must_ask, state.validation_questions = False, state.validation_questions + ids
        state.validation_rounds += 1
    else:
        state.ask_rounds += 1
        state.account_tries += bool(about_accounts)
    state.failed_checks, state.told = 0, []
    state.pending_ask = PendingAsk(tool_use_id=block.id, question_ids=ids)
    _log(state, "parser_asked", {"round": state.ask_rounds + state.validation_rounds, "questions": [q.question for q in ask.questions]})
    return FlowResult(kind="ask", state=state)


# ---------- the answer ----------

def _failed(state: FlowState, reasons: list[str]) -> None:
    state.failed_checks += 1
    _log(state, "parser_check_failed", {"in_a_row": state.failed_checks, "reasons": reasons})
    if state.failed_checks >= MAX_FAILED_CHECKS:
        raise _Stop("parser_failed", "no_output")


def _send_back(state: FlowState, texts: list[str]) -> None:
    _user(state, f"<check_result>{escape(chr(10).join(texts))}</check_result>")


def _finish(state: FlowState, answer: ParserAnswer, checked: Checked) -> None:
    """The check passed. The payments without an account stay in the answer: compare needs them, and takes them out."""
    state.parser_answer, state.parser_message = answer, checked.message
    state.settled, state.dropped, state.proofs = checked.settled, checked.dropped, checked.proofs
    state.failed_checks = 0
    _log(state, "parser_answer", {"answer": answer.model_dump(), "dropped": checked.dropped, "message": checked.message})


def _check(state: FlowState, answer: ParserAnswer, bank: BankView) -> Checked | None:
    """The check's result if the answer can be used. None: the parser has been told why not, or what to ask."""
    checked = check(answer, state, bank)
    asks = [t.text for t in checked.ask]
    if checked.failures:
        _failed(state, checked.failures)
        _send_back(state, checked.failures)
    elif asks:                                              # not a failure, unless it was told and did not ask
        if not rounds_left(state):
            raise _Stop("clarification_limit")
        if set(asks) & set(state.told):
            _failed(state, asks)
        state.told += asks
        _log(state, "parser_told_to_ask", {"texts": asks})
        _send_back(state, asks)
    elif checked.write_message:
        state.message_told = True
        _send_back(state, checked.write_message)
    else:
        return checked
    return None


def _log(state: FlowState, event: str, data: dict) -> None:
    state.log.append({"event": event, "data": mask_long_numbers(data)})


# ---------- the step ----------

def step(state: FlowState, bank: BankView, client: Any) -> FlowResult | None:
    return _until_stopped(state, lambda: _loop(state, bank, client))


def ask_about(state: FlowState, points: list[Unclear], bank: BankView, client: Any) -> FlowResult:
    """The one reserved round (docs/11 section 3.4): the parser must ask the customer about these points. Until its question is
    shown no answer is taken, so it can't switch silently. GUESS: refusing to ask twice stops with parser_failed."""
    state.unclear, state.must_ask = points, True
    _forget_answer(state)
    _send_back(state, [p.text for p in points])
    return _until_stopped(state, lambda: _turns(state, bank, client))


def _until_stopped(state: FlowState, work: Callable[[], FlowResult | None]) -> FlowResult | None:
    try:
        return work()
    except _Stop as e:
        _forget_answer(state)
        return FlowResult(kind="stop", state=state, stop_reason=e.reason, detail=e.detail)


def _loop(state: FlowState, bank: BankView, client: Any) -> FlowResult | None:
    if state.restart_parser or not state.parser_messages:
        _start(state)
    elif state.pending_ask is not None:
        _resume(state)
    elif state.parser_answer is not None:                   # nothing new for the parser in this run
        return None
    return _turns(state, bank, client)


def _turns(state: FlowState, bank: BankView, client: Any) -> FlowResult | None:
    while True:
        response, calls, answer = _ask_model(state, client)
        state.parser_messages.append({"role": "assistant", "content": echo_content(response.content)})
        if answer is None:
            result = _run_tools(state, calls, bank)
            if result is not None:
                return result
            continue
        if state.must_ask:
            texts = [p.text for p in state.unclear]
            _failed(state, texts)
            _send_back(state, texts)
            continue
        checked = _check(state, answer, bank)
        if checked is not None:
            _finish(state, answer, checked)
            return None
