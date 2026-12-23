"""Pipeline v3: the live-mode flow (docs/11 section 1). Plain functions over one state object. No database access.

The orchestrator calls run(), saves the returned state and writes the audit event. Phase 0 is the frame only: the steps are
filled in by phases S, P and V, and `CONNECTED` stays False until the Merge step, so live mode still uses the old classes.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .agent_models import FlowResult, FlowState
from .bank import BankView

CONNECTED = False            # the Merge step turns this on


@dataclass
class Clients:
    """One Anthropic client per agent; tests pass fakes."""
    shield: Any = None
    parser: Any = None
    blind: Any = None


# A step works on the state it is given. It returns a FlowResult to end the run, or None to go on.
Step = Callable[[FlowState, BankView, Clients], FlowResult | None]


def shield(state: FlowState, bank: BankView, clients: Clients) -> FlowResult | None:
    raise NotImplementedError("Phase S")


def parser(state: FlowState, bank: BankView, clients: Clients) -> FlowResult | None:
    raise NotImplementedError("Phase P")


def blind(state: FlowState, bank: BankView, clients: Clients) -> FlowResult | None:
    raise NotImplementedError("Phase V")


def compare(state: FlowState, bank: BankView, clients: Clients) -> FlowResult | None:
    raise NotImplementedError("Phase V")


def run(state: FlowState, bank: BankView, clients: Clients) -> FlowResult:
    """The caller's state is not changed: a run that raises leaves the session as it was."""
    state = state.model_copy(deep=True)
    for step in (shield, parser, blind, compare):
        result = step(state, bank, clients)
        if result is not None:
            return result
    raise RuntimeError("the flow ended without a result")      # never passes by default
