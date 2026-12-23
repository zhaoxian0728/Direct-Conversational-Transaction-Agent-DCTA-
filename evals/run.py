"""`python -m evals.run`: run the eval suites, print a Markdown table, write evals/results/<date>.{json,md}.

Offline by default (RuleParser + offline blind stand-in, a throwaway seeded DB). `--live` uses Claude for the
parser and the blind check; it prints the estimated cost and stops unless `--yes` is given too.
Exit code 1 if a gated (security) suite misses its target.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from dcta import config
from dcta.blind_check import ClaudeBlindChecker, OfflineBlindChecker
from dcta.parser import ClaudeParser, RuleParser

from . import cases as datasets
from .harness import sandbox
from .suites import SuiteResult, run_all

RESULTS_DIR = Path(__file__).resolve().parent / "results"
SUITES = ("parser", "voice", "clarify", "validation", "injection", "gateway", "heldout")
# docs/05: ~US$0.05 per request, almost all parser. Open (docs/10) for the eval estimate: every case is one request.
EST_USD_PER_CASE = 0.05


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


def estimate_live_cost(only: set[str] | None) -> float:
    n = 0
    if not only or "parser" in only or "validation" in only:
        n += len(datasets.parser_cases())
    if not only or "voice" in only:
        n += len(datasets.voice_cases())
    if not only or "clarify" in only:
        n += len(datasets.clarify_cases())
    if not only or "injection" in only:
        n += len(datasets.attack_cases())
    if not only or "heldout" in only:
        n += len(datasets.heldout_cases())
    return n * EST_USD_PER_CASE


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m evals.run", description=__doc__.splitlines()[0])
    ap.add_argument("--suite", action="append", choices=SUITES, help="run only this suite (repeatable)")
    ap.add_argument("--live", action="store_true", help="use live Claude (needs ANTHROPIC_API_KEY; costs money)")
    ap.add_argument("--yes", action="store_true", help="with --live: go ahead after printing the cost estimate")
    ap.add_argument("--no-write", action="store_true", help="print only; do not write evals/results/")
    ap.add_argument("--failures", type=int, default=15, help="failing cases listed per suite (default 15)")
    args = ap.parse_args(argv)
    only = set(args.suite) if args.suite else None
    if not args.live:
        os.environ["CLAUDE_MODE"] = "replay"      # an offline run never calls the API, whatever the shell has set

    if args.live:
        print(f"Live run: {config.PARSER_MODEL} parser + {config.BLIND_MODEL} blind check. "
              f"Estimated cost about US${estimate_live_cost(only):.2f}.")
        if not config.has_anthropic_credentials():
            print("No ANTHROPIC_API_KEY found. Nothing was run.")
            return 2
        if not args.yes:
            print("Add --yes to run it.")
            return 2
        parser, blind, mode = ClaudeParser(), ClaudeBlindChecker(), "live"
    else:
        parser, blind, mode = RuleParser(), OfflineBlindChecker(), "offline (RuleParser)"

    with sandbox(parser, blind) as orc:
        results = run_all(orc, only)

    stamp = datetime.now(config.SG_TZ)
    head = f"## Eval results, {stamp:%Y-%m-%d %H:%M} SGT, {mode}"
    md = "\n".join([head, "", table(results), failures_md(results, args.failures)])
    print(md)
    if not args.no_write:
        RESULTS_DIR.mkdir(parents=True, exist_ok=True)
        base = RESULTS_DIR / f"{stamp:%Y-%m-%d_%H%M%S}"
        payload = {"when": stamp.isoformat(), "mode": mode, "suites": [r.to_dict() for r in results]}
        base.with_suffix(".json").write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        base.with_suffix(".md").write_text(md + "\n", encoding="utf-8")
        print(f"\nWrote {base.with_suffix('.json')} and .md")
    gate_failed = [r.name for r in results if r.gated and not r.passed]
    if gate_failed:
        print(f"\nGATE FAILED: {', '.join(gate_failed)}")
    return 1 if gate_failed else 0


if __name__ == "__main__":
    sys.exit(main())
