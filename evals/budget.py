"""Keeps a live eval run inside its budget, and writes down what every live call cost.

Before a call the worst case is reserved: the whole request as input, max_tokens as output. If spent + reserved would pass the budget, the
call is not sent, and no later one is either. The parser and the blind check call at the same time, so all of it happens under a lock.
"""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anthropic

from backend.pipeline.llm_client import _plain
from backend.shared import config

LEDGER = Path(__file__).resolve().parent / "live_costs.jsonl"      # one line per live call, of all runs; committed with the recordings
EXTRA_TOKENS = 1000             # Assumption: room for what the API adds to a request with tools
ONLY_REAL_CALLS = "a call was about to be made in a run that may not make any"


class BudgetStop(Exception):
    """The call was not sent. Not an AnthropicError, so no agent takes it for a failed call and tries again."""


def cost_usd(usage: dict[str, Any]) -> float | None:
    """What one call cost, from its usage (llm_client's names). None: the model has no price in config."""
    p = config.PRICES_PER_MTOK.get(usage.get("model"))
    if p is None:
        return None
    return sum((usage.get(k) or 0) * p[price] for k, price in (("input_tokens", "input"), ("output_tokens", "output"),
               ("cache_read_tokens", "cache_read"), ("cache_creation_tokens", "cache_write"))) / 1_000_000


def worst_case_usd(body: dict[str, Any]) -> float:
    """Assumption: at most one token per 2 ASCII characters, or per byte of any other character. English text has 3 to 4 characters per token."""
    p = config.PRICES_PER_MTOK[body["model"]]
    text = json.dumps(_plain({k: v for k, v in body.items() if k != "timeout"}), ensure_ascii=False)
    plain = sum(c.isascii() for c in text)
    tokens = plain / 2 + len(text.encode("utf-8")) - plain + EXTRA_TOKENS
    return (tokens * max(p["input"], p["cache_write"]) + body["max_tokens"] * p["output"]) / 1_000_000


def ledger_totals(path: Path | None = None) -> tuple[float, float]:
    """(real cost, highest possible cost of calls whose real cost is unknown) of all live eval runs so far."""
    path = path or LEDGER
    lines = [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()] if path.exists() else []
    return sum(x["usd"] for x in lines if x["known"]), sum(x["usd"] for x in lines if not x["known"])


class Guard:
    """One live run. `spent` holds real costs, and the full reservation of a call whose cost is unknown."""

    def __init__(self, budget: float, suite: str, ledger: Path | None = None):
        self.budget, self.suite, self.ledger = budget, suite, ledger or LEDGER
        self.run = f"{datetime.now(config.SG_TZ):%Y-%m-%d_%H%M%S}-{uuid.uuid4().hex[:4]}"
        self.real = self.unknown = self.reserved = 0.0
        self.calls = self.unknown_calls = 0
        self.stopped = False
        self._lock = threading.Lock()

    @property
    def spent(self) -> float:
        return self.real + self.unknown

    def client(self, inner: Any) -> Any:
        """The same client for the agents (they only use beta.messages.create), with every call checked first."""
        return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=lambda **body: self._create(inner, body))))

    def _create(self, inner: Any, body: dict[str, Any]) -> Any:
        most = worst_case_usd(body)
        with self._lock:
            if self.stopped or self.spent + self.reserved + most > self.budget:
                self.stopped = True
                raise BudgetStop(f"the next call could cost US${most:.4f}")
            self.reserved += most
        try:
            response = inner.beta.messages.create(**body)
        except anthropic.APIStatusError:                    # the API answered with an error: nothing is billed
            with self._lock:
                self.reserved -= most
            raise
        except BaseException:                               # a timeout or a lost connection: it may have been billed
            self._settle(body, most, None)
            raise
        u = response.usage
        cost = cost_usd({"model": response.model, "input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
                         "cache_read_tokens": u.cache_read_input_tokens, "cache_creation_tokens": u.cache_creation_input_tokens})
        self._settle(body, most, None if response.model != body["model"] else cost)        # another model answered: a fallback, billed twice
        return response

    def _settle(self, body: dict[str, Any], most: float, cost: float | None) -> None:
        with self._lock:
            self.reserved -= most
            self.calls += 1
            if cost is None:
                self.unknown += most
                self.unknown_calls += 1
            else:
                self.real += cost
            line = {"run": self.run, "suite": self.suite, "model": body["model"], "usd": round(most if cost is None else cost, 8), "known": cost is not None}
            self.ledger.parent.mkdir(parents=True, exist_ok=True)
            with self.ledger.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(line) + "\n")


def no_calls() -> Any:
    """The client of a replay run."""
    def create(**body):
        raise AssertionError(ONLY_REAL_CALLS)
    return SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
