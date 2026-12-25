"""Pipeline v3: the shield agent (docs/11 section 3.1). One Haiku call, no tools, one retry. It only labels; code decides.

Uses `messages.create` with `output_config.format` (platform docs, "Using a raw JSON schema"), not `parse`: a badly formed answer then
still has its usage logged. Haiku 5.5 may answer an enum in other capitals; that fails the form and is retried.
"""
from __future__ import annotations

from typing import Any

import anthropic
from pydantic import ValidationError

from backend.pipeline.agent_models import ShieldAnswer
from backend.pipeline.conversation import Conversation
from backend.pipeline.llm_client import LlmRequest, call
from backend.pipeline.shield.check import CheckFailed, Verdict, check
from backend.shared import config

TRIES = 2


def make_client() -> anthropic.Anthropic:
    return anthropic.Anthropic(max_retries=0, timeout=config.SHIELD_TIMEOUT_S)      # the one retry is ours, below


def build_request(conversation: Conversation) -> LlmRequest:
    prompt = (config.PROMPTS_DIR / f"{config.SHIELD_PROMPT}.md").read_text(encoding="utf-8")
    return LlmRequest(config.SHIELD_PROMPT, {
        "model": config.SHIELD_MODEL,
        "max_tokens": config.SHIELD_MAX_TOKENS,
        "system": [{"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": conversation.for_shield()}],
        "output_config": {"effort": config.SHIELD_EFFORT,
                          "format": {"type": "json_schema", "schema": anthropic.transform_schema(ShieldAnswer)}},
        "timeout": config.SHIELD_TIMEOUT_S,
    })


def _answer(response: Any) -> ShieldAnswer:
    if response.stop_reason != "end_turn":          # refusal, max_tokens: the JSON may be missing or cut off
        raise CheckFailed(f"stop_reason {response.stop_reason}")
    text = "".join(b.text for b in response.content if b.type == "text")
    try:
        return ShieldAnswer.model_validate_json(text)
    except ValidationError as e:
        raise CheckFailed(f"the answer does not fit the form ({e.error_count()} problems)") from e


def read(conversation: Conversation, client: Any, calls: list[dict], log: list[dict]) -> Verdict | None:
    """The checked verdict, or None after two failures. `calls` and `log` are added to for the orchestrator to save.
    A missing recording in replay mode is not a failure of the shield: it is raised."""
    request = build_request(conversation)
    for n in range(1, TRIES + 1):
        try:
            reply = call("shield", request, lambda body: client.beta.messages.create(**body), retry=n > 1)
            calls.append(reply.usage)
            answer = _answer(reply.response)
            verdict = check(answer, conversation)
        except (anthropic.AnthropicError, CheckFailed) as e:
            log.append({"event": "shield_try_failed", "data": {"try": n, "problem": f"{type(e).__name__}: {e}"}})
            continue
        log.append({"event": "shield_verdict", "data": {**answer.model_dump(), "message_problem": verdict.message_problem}})
        return verdict
    return None
