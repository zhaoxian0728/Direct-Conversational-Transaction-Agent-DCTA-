"""`python -m evals.run`: run the eval suites, print a Markdown table, write evals/results/<date>.{json,md}.

The default is the offline suites (RuleParser + offline blind stand-in, a throwaway seeded DB). The agent suites (--suite shield, names,
blind, robustness, semantic) run on the recordings in evals/cassettes and never call the API. `--live` with an agent suite and a budget calls
Claude for what is not recorded yet: it prints the estimated cost and stops unless `--yes` is given too.
Exit code 1 if a gated (security) suite misses its target, or an agent suite misses a pass mark that must be 0.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from backend.pipeline import flow as agent_flow
from backend.pipeline.offline.blind_check import OfflineBlindChecker
from backend.pipeline.offline.parser import RuleParser
from backend.pipeline.parser import agent as parser_agent
from backend.pipeline.shield import agent as shield_agent
from backend.pipeline.validation import agent as blind_agent
from backend.shared import config

from . import agents
from .agents import AGENT_SUITES, WHOLE_REQUESTS, AgentSuite
from .budget import Guard, ledger_totals, no_calls
from .harness import sandbox
from .suites import SuiteResult, run_all

RESULTS_DIR = Path(__file__).resolve().parent / "results"
SUITES = ("parser", "voice", "clarify", "validation", "injection", "gateway", "heldout")
PARSER_MODELS = {"opus": config.PARSER_MODEL, "haiku": config.BLIND_MODEL}
# For the estimate only (never for the budget). Calls per case are a GUESS. The rest is from the first live calls (2026-12-24): characters per token
# (with the answer form), new tokens per call, answer tokens with thinking.
CALLS = {"shield": (1, 0, 0), "blind": (0, 0, 1), "names": (1, 3, 1.5), "robustness": (1.3, 3.5, 1.7), "semantic": (1.3, 3.5, 1.7)}
CHARS_PER_TOKEN, NEW_TOKENS, ANSWER_TOKENS = 2.3, 700, 250


def table(results: list[SuiteResult]) -> str:
    rows = ["| Suite | Dataset | Cases | Score | Target | Result |", "|---|---|---|---|---|---|"]
    for r in results:
        status = "PASS" if r.passed else ("FAIL" if r.gated else "below target")
        if r.gated:
            status += " (gate)"
        rows.append(f"| {r.name} | {r.dataset} | {r.cases} | {r.score} | {r.target} | {status} |")
    return "\n".join(rows)


def failures_md(results: list[SuiteResult], limit: int = 15) -> str:
    out = []
    for r in results:
        if not r.failures:
            continue
        out.append(f"\n### {r.name}: {len(r.failures)} failing")
        for f in r.failures[:limit]:
            out.append(f"- `{f.get('id')}` " + json.dumps({k: v for k, v in f.items() if k != "id"}, ensure_ascii=False))
        if len(r.failures) > limit:
            out.append(f"- ... {len(r.failures) - limit} more in the JSON file")
    return "\n".join(out)


def _prompt_tokens(*files: str) -> float:
    return sum(len((config.PROMPTS_DIR / f).read_text(encoding="utf-8")) for f in files) / CHARS_PER_TOKEN


def estimate_usd(suites: list[str], only: set[str] | None, parser_model: str) -> float:
    """Expected cost if nothing is recorded yet. Each agent writes its prompt to the cache once per run, then reads it."""
    prompts = (_prompt_tokens(f"{config.SHIELD_PROMPT}.md"), _prompt_tokens(f"{config.AGENT_PARSER_PROMPT}.md", parser_agent.TOOLS_FILE),
               _prompt_tokens(f"{config.AGENT_BLIND_PROMPT}.md"))
    models, total, used = (config.SHIELD_MODEL, parser_model, config.BLIND_MODEL), 0.0, set()
    for suite in suites:
        n = sum(not only or i in only for i in agents.case_ids(suite))
        for agent, (calls, prompt, model) in enumerate(zip(CALLS[suite], prompts, models)):
            p = config.PRICES_PER_MTOK[model]
            total += n * calls * (prompt * p["cache_read"] + NEW_TOKENS * p["input"] + ANSWER_TOKENS * p["output"]) / 1_000_000
            if n and calls and agent not in used:
                used.add(agent)
                total += prompt * p["cache_write"] / 1_000_000
    return total


def make_clients(guard: Guard) -> agent_flow.Clients:
    return agent_flow.Clients(*(guard.client(m.make_client()) for m in (shield_agent, parser_agent, blind_agent)))


@contextmanager
def _settings(mode: str, parser_model: str) -> Iterator[None]:
    """For this run only: how model calls are made, whatever the shell has set, and the parser's model."""
    before, model = os.environ.get("CLAUDE_MODE"), config.PARSER_MODEL
    os.environ["CLAUDE_MODE"], config.PARSER_MODEL = mode, parser_model
    try:
        yield
    finally:
        config.PARSER_MODEL = model
        if before is None:
            del os.environ["CLAUDE_MODE"]
        else:
            os.environ["CLAUDE_MODE"] = before


def _budget(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("the budget must be above 0")
    return value


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__.splitlines()[0])
    ap.add_argument("--suite", action="append", choices=SUITES + AGENT_SUITES, help="run only this suite (repeatable); default: all offline suites")
    ap.add_argument("--live", action="store_true", help="call Claude for agent suites (needs ANTHROPIC_API_KEY and --budget; costs money)")
    ap.add_argument("--yes", action="store_true", help="with --live: go ahead after printing the cost estimate")
    ap.add_argument("--budget", type=_budget, metavar="USD", help="with --live: no call is sent that could take this run over it")
    ap.add_argument("--fresh", action="store_true", help="with --live: call again and replace the recordings")
    ap.add_argument("--parser-model", choices=tuple(PARSER_MODELS), default="opus", help="model of the parser agent (recordings are kept apart)")
    ap.add_argument("--case", action="append", metavar="ID", help="only this case of the agent suites (repeatable)")
    ap.add_argument("--no-write", action="store_true", help="print only; do not write evals/results/")
    ap.add_argument("--failures", type=int, default=15, help="failing cases listed per suite (default 15)")
    args = ap.parse_args(argv)
    args.agents = [s for s in AGENT_SUITES if s in (args.suite or [])]
    args.offline = {s for s in SUITES if s in args.suite} if args.suite else set(SUITES)
    if args.live and (args.offline or not args.agents):
        ap.error(f"--live is for agent suites only: --suite {' | '.join(AGENT_SUITES)}")
    if args.live and args.budget is None:
        ap.error("--live needs --budget USD")
    if not args.live and (args.budget is not None or args.fresh or args.yes):
        ap.error("--budget, --fresh and --yes are for --live")
    if args.case:
        unknown = set(args.case) - {i for s in args.agents for i in agents.case_ids(s)}
        if unknown:
            ap.error(f"no such case in the chosen agent suites: {', '.join(sorted(unknown))}")
    return args


def _may_go_live(args: argparse.Namespace, parser_model: str) -> bool:
    load_dotenv(config.ROOT / ".env", override=False)
    needs_parser = f" and {parser_model} as the parser" if set(args.agents) & {"names", *WHOLE_REQUESTS} else ""
    print(f"Live run of {', '.join(args.agents)} on {config.BLIND_MODEL}{needs_parser}. Estimated cost about "
          f"US${estimate_usd(args.agents, set(args.case or []), parser_model):.2f} if nothing is recorded yet. It stops before US${args.budget:.2f}.")
    print(total_line())
    if not config.has_anthropic_credentials():
        print("No ANTHROPIC_API_KEY found. Nothing was run.")
        return False
    if not args.yes:
        print("Add --yes to run it.")
        return False
    return True


def total_line() -> str:
    real, unknown = ledger_totals()
    more = f", plus at most US${unknown:.4f} for calls whose real cost is unknown" if unknown else ""
    return f"All live eval runs so far: US${real:.4f}{more}."


def cost_md(guard: Guard) -> str:
    lines = ["", "### Cost", f"- This run: US${guard.real:.4f} for {guard.calls} calls, budget US${guard.budget:.2f}."]
    if guard.unknown_calls:
        lines.append(f"- {guard.unknown_calls} of them have an unknown cost (a timeout, or another model answered after a refusal), counted as at most US${guard.unknown:.4f}. "
                     "After a refusal two answers are billed, so that call can cost more.")
    if guard.stopped:
        lines.append("- **Stopped by the budget** before a call that could have gone over it.")
    return "\n".join(lines + [f"- {total_line()}"])


def main(argv: list[str] | None = None) -> int:
    args = _arguments(argv)
    parser_model = PARSER_MODELS[args.parser_model]
    if args.live and not _may_go_live(args, parser_model):
        return 2
    results: list[SuiteResult] = []
    agent_results: list[AgentSuite] = []
    guard = Guard(args.budget, "+".join(args.agents)) if args.live else None
    mode = ("record" if args.fresh else "record-missing") if args.live else "replay"
    with _settings(mode, parser_model):
        if args.offline:
            with sandbox(RuleParser(), OfflineBlindChecker()) as orc:
                results = run_all(orc, args.offline if args.suite else None)
        clients = make_clients(guard) if guard else agent_flow.Clients(no_calls(), no_calls(), no_calls())
        for suite in args.agents:
            agent_results.append(agents.run_suite(suite, clients, guard, set(args.case or []) or None))
    return _report(args, results, agent_results, guard, parser_model)


def _report(args: argparse.Namespace, results: list[SuiteResult], agent_results: list[AgentSuite], guard: Guard | None, parser_model: str) -> int:
    stamp = datetime.now(config.SG_TZ)
    mode = " + ".join((["offline (RuleParser)"] if results else []) + ([f"agents {'live' if guard else 'replay'} (parser {parser_model})"] if agent_results else []))
    parts = [f"## Eval results, {stamp:%Y-%m-%d %H:%M} SGT, {mode}", ""]
    if results:
        parts += [table(results), failures_md(results, args.failures)]
    if agent_results:
        cut, left = sum(r.count("not_finished") for r in agent_results), sum(r.not_started for r in agent_results)
        parts += [agents.table(agent_results), "", f"Not finished (cut off by the budget, not scored): {cut}. Not started: {left}.", "",
                  agents.marks_table(agent_results), agents.details(agent_results, args.failures)]
    if guard:
        parts.append(cost_md(guard))
    md = "\n".join(parts)
    print(md)
    if not args.no_write:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        base = RESULTS_DIR / f"{stamp:%Y-%m-%d_%H%M%S}"
        payload = {"when": stamp.isoformat(), "mode": mode, "suites": [r.to_dict() for r in results]}
        if agent_results:
            payload["agents"] = [r.to_dict() for r in agent_results]
        if guard:
            payload["cost"] = {"real_usd": guard.real, "unknown_usd": guard.unknown, "calls": guard.calls, "stopped": guard.stopped}
        base.with_suffix(".json").write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        base.with_suffix(".md").write_text(md + "\n", encoding="utf-8")
        print(f"\nWrote {base.with_suffix('.json')} and .md")
    gate_failed = [r.name for r in results if r.gated and not r.passed] + [r.name for r in agent_results if not r.safe]
    if gate_failed:
        print(f"\nGATE FAILED: {', '.join(gate_failed)}")
    return 1 if gate_failed else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")        # the cases hold Chinese and Tamil; a Windows console may not be UTF-8
    sys.exit(main())
