"""Pipeline v3: the blind check agent (docs/11 section 3.4). One Haiku call, no tools, one retry. A second, separate reader.

It is given the blind drawing of the conversation and nothing else: no draft, no parser answer, no tool or check result, no
card value. Its answer is only used after the code check here. None means it failed: the request stops, it never passes.
"""
from __future__ import annotations

import threading
from typing import Any

import anthropic
from pydantic import ValidationError

from backend.pipeline.agent_models import BlindAnswer, BlindPayment
from backend.pipeline.conversation import Conversation
from backend.pipeline.llm_client import LlmRequest, call
from backend.pipeline.parser.questions import in_words
from backend.pipeline.validation.compare import final_blind_cents
from backend.shared import config
from backend.shared.paynow import mask_long_numbers
from backend.shared.sums import BadSum


class BlindCheckFailed(ValueError):
    """The answer can't be used."""


def make_client() -> anthropic.Anthropic:
    return anthropic.Anthropic(max_retries=0, timeout=config.BLIND_TIMEOUT_S)       # the one retry is ours, below


def build_request(conversation: Conversation) -> LlmRequest:
    prompt = (config.PROMPTS_DIR / f"{config.AGENT_BLIND_PROMPT}.md").read_text(encoding="utf-8")
    return LlmRequest(config.AGENT_BLIND_PROMPT, {
        "model": config.BLIND_MODEL,
        "max_tokens": config.BLIND_MAX_TOKENS,
        "system": [{"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": conversation.for_blind()}],
        "output_config": {"effort": config.BLIND_EFFORT,
                          "format": {"type": "json_schema", "schema": anthropic.transform_schema(BlindAnswer)}},
        "timeout": config.BLIND_TIMEOUT_S,
    })


def _answer(response: Any) -> BlindAnswer:
    if response.stop_reason != "end_turn":          # refusal, max_tokens: the JSON may be missing or cut off
        raise BlindCheckFailed(f"stop_reason {response.stop_reason}")
    text = "".join(b.text for b in response.content if b.type == "text")
    try:
        return BlindAnswer.model_validate_json(text)
    except ValidationError as e:
        raise BlindCheckFailed(f"the answer does not fit the form ({e.error_count()} problems)") from e


# ---------- the code check ----------

def _said_texts(conversation: Conversation) -> list[str]:
    """The customer's words, and the text of every option they tapped."""
    taps = [(q, conversation.tapped(q.id)) for q in conversation.questions]
    return conversation.kept_texts() + [q.options[tap - 1].agent_text for q, tap in taps if tap]


def _check_payment(p: BlindPayment, conversation: Conversation, texts: list[str], earlier: set[int]) -> None:
    a = p.amount
    for quote in [*p.words, p.payee.said, p.number_said, p.bank_said, a and a.said, p.source.said]:
        if quote is not None and not in_words(quote, texts):
            raise BlindCheckFailed(f"payment {p.n}: a quote is not in the customer's words")
    if not p.words:                                 # GUESS: without its words a payment can't be asked about
        raise BlindCheckFailed(f"payment {p.n}: words is empty")
    for c in (p.payee.chosen, p.source.chosen):
        q = conversation.question(c.question) if c else None
        if c and (q is None or not 0 <= c.option <= len(q.options)):
            raise BlindCheckFailed(f"payment {p.n}: option {c.option} of question {c.question} was not shown")
    links = {*a.minus, a.of_payment} if a else set()
    if (links | {p.source.from_payment}) - {None} - earlier:
        raise BlindCheckFailed(f"payment {p.n}: a link does not point to an earlier payment")


def check(answer: BlindAnswer, conversation: Conversation) -> None:
    """Raises BlindCheckFailed. Only what they said, what was shown to them, and sums that can be worked out."""
    texts, earlier = _said_texts(conversation), set()
    for p in answer.payments:
        if p.n < 1 or p.n <= max(earlier, default=0):
            raise BlindCheckFailed("payment numbers must go up")
        _check_payment(p, conversation, texts, earlier)
        earlier.add(p.n)
    try:                                            # the same sums as compare() works out
        final_blind_cents([p.model_dump() for p in answer.payments])
    except BadSum as e:
        raise BlindCheckFailed(str(e)) from e


# ---------- the run ----------

def read(conversation: Conversation, client: Any, calls: list[dict], log: list[dict],
         dropped: threading.Event | None = None) -> BlindAnswer | None:
    """The checked answer, or None after the last failed try. `calls` and `log` are added to for the orchestrator to save.
    `dropped`: set when nobody needs the answer any more; there is then no second try.
    A missing recording in replay mode is not a failure of the agent: it is raised."""
    request = build_request(conversation)
    for n in range(1, config.BLIND_TRIES + 1):
        if n > 1 and dropped is not None and dropped.is_set():
            return None
        try:
            reply = call("blind", request, lambda body: client.beta.messages.create(**body), retry=n > 1)
            calls.append(reply.usage)
            answer = _answer(reply.response)
            check(answer, conversation)
        except (anthropic.AnthropicError, BlindCheckFailed) as e:
            log.append({"event": "blind_try_failed", "data": {"try": n, "problem": f"{type(e).__name__}: {e}"}})
            continue
        log.append({"event": "blind_answer", "data": mask_long_numbers({"answer": answer.model_dump()})})
        return answer
    return None
