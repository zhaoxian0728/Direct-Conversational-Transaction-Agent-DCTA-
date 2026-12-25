"""Pipeline v3: the one wrapper around every new model call: record, replay, usage (docs/11 section 2, rules 9 and 10).

    reply = call("shield", LlmRequest("shield_v3", {...SDK arguments...}), lambda body: client.beta.messages.create(**body))

CLAUDE_MODE (config.claude_mode): live = call. record = call and save. record-missing = call only when nothing is saved.
replay = never call; a missing recording raises. pytest and evals use replay.

A recording is used only for exactly the same request: prompt text, model, every setting and the messages (request_key). An agent's
own retry (`retry=True`) is a new call in record-missing mode too, as in production, and its answer replaces the saved one.

A recording holds the response only: no request, no header, no key. It gives back a real SDK message, but without the SDK's
`parsed_output`: callers read the JSON text and validate it with their own form (backend/pipeline/agent_models.py).
Errors from `send` are passed on untouched and never recorded. This module writes no database table.
"""
from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple

from anthropic.types.beta import BetaMessage
from pydantic import BaseModel

from backend.pipeline.offline.parser import _fell_back
from backend.shared import config

Agent = Literal["shield", "parser", "blind"]


class RecordingMissing(RuntimeError):
    """Replay mode, and this exact request was never recorded."""


@dataclass(frozen=True)
class LlmRequest:
    prompt_version: str
    body: dict[str, Any]          # the arguments for the SDK call


class LlmReply(NamedTuple):
    response: Any
    usage: dict[str, Any]         # the shape Orchestrator._record_llm_calls() saves


def _plain(obj: Any) -> Any:
    """Plain JSON data. SDK blocks lose their empty fields, so an SDK update that adds one does not change the key."""
    if isinstance(obj, type) and issubclass(obj, BaseModel):
        return obj.model_json_schema()
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json", exclude_none=True)
    if isinstance(obj, dict):
        return {str(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    raise TypeError(f"can't make a recording key from {type(obj).__name__}")


# Not part of the key. The parser's timeout is the time it has left, which is never the same twice; the others are secrets.
_NOT_IN_KEY = {"timeout", "api_key", "extra_headers"}


def request_key(agent: str, request: LlmRequest) -> str:
    """SHA-256 of the whole request, so a changed prompt, model, setting or message is another recording."""
    parts = {"agent": agent, "prompt_version": request.prompt_version, "body": {k: v for k, v in request.body.items() if k not in _NOT_IN_KEY}}
    text = json.dumps(_plain(parts), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def call(agent: Agent, request: LlmRequest, send: Callable[[dict[str, Any]], Any], retry: bool = False) -> LlmReply:
    mode, key = config.claude_mode(), request_key(agent, request)
    path = config.CASSETTE_DIR / agent / f"{key}.json"
    if path.exists() and (mode == "replay" or mode == "record-missing" and not retry):
        saved = json.loads(path.read_text(encoding="utf-8"))
        response = BetaMessage.model_validate(saved["response"])
        return LlmReply(response, {**_usage(agent, request, response, saved["ms"], key), "replayed": True})
    if mode == "replay":
        raise RecordingMissing(f"no recording for {agent} {key[:12]}; make one with CLAUDE_MODE=record-missing")
    started = time.perf_counter()
    response = send(request.body)
    ms = round((time.perf_counter() - started) * 1000)
    if mode != "live":
        saved = {"agent": agent, "model": request.body.get("model"), "prompt_version": request.prompt_version, "ms": ms,
                 "response": response.model_dump(mode="json", exclude={"parsed_output"})}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(saved, indent=1, ensure_ascii=False), encoding="utf-8")
    return LlmReply(response, _usage(agent, request, response, ms, key))


def _usage(agent: str, request: LlmRequest, response: Any, ms: int, key: str) -> dict[str, Any]:
    u = getattr(response, "usage", None)
    return {"model": getattr(response, "model", request.body.get("model")), "purpose": agent,
            "prompt_version": request.prompt_version, "stop_reason": getattr(response, "stop_reason", None),
            "input_tokens": getattr(u, "input_tokens", None), "output_tokens": getattr(u, "output_tokens", None),
            "cache_read_tokens": getattr(u, "cache_read_input_tokens", None),
            "cache_creation_tokens": getattr(u, "cache_creation_input_tokens", None),
            "ms": ms, "fell_back": _fell_back(response),
            "cassette_key": key}          # GUESS: kept in the `llm_call` audit event; llm_calls has no such column
