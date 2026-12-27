"""The documents stay true: links work, named files exist, lists match the code, and no private label comes back."""
import re
import subprocess
from pathlib import Path
from typing import get_args

import pytest

from backend.pipeline.agent_models import StopReason
from backend.shared import config
from backend.shared.db import ALL_TABLES
from backend.shared.models import SessionState
from evals.agents import AGENT_SUITES
from evals.run import SUITES

ROOT = Path(__file__).resolve().parents[2]
LOCAL_ONLY = ("data/dcta.db", "data/audio", "data/id_key", "evals/results")      # made on your own computer, not in Git

if not (ROOT / ".git").exists():
    pytest.skip("needs a Git copy, to know which files belong to the project", allow_module_level=True)


def tracked(*patterns: str) -> list[Path]:
    out = subprocess.run(["git", "ls-files", "-z", "--", *patterns], cwd=ROOT, capture_output=True, check=True).stdout.decode("utf-8")
    return [ROOT / f for f in out.split("\0") if f and (ROOT / f).is_file()]


def read(path: Path | str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


DOCS = [p for p in tracked("*.md") if "prompts" not in p.parts]
name = lambda p: p.relative_to(ROOT).as_posix()  # noqa: E731


def anchors(path: Path) -> set[str]:
    """The ids GitHub gives to headings."""
    heads = re.findall(r"^#{1,6} +(.+?) *$", re.sub(r"```.*?```", "", path.read_text(encoding="utf-8"), flags=re.S), re.M)
    return {re.sub(r"[^\w\- ]", "", h.replace("`", "").lower()).replace(" ", "-") for h in heads}


@pytest.mark.parametrize("doc", DOCS, ids=name)
def test_links_lead_somewhere(doc):
    text = re.sub(r"```.*?```", "", doc.read_text(encoding="utf-8"), flags=re.S)
    links = re.findall(r"\]\(([^)\s]+)\)", text) + re.findall(r'(?:src|href)="([^"]+)"', text)
    for link in links:
        if re.match(r"https?:|mailto:", link):
            continue
        target, _, anchor = link.partition("#")
        file = (doc.parent / target).resolve() if target else doc
        assert file.exists(), f"{name(doc)}: {link} does not exist"
        assert not anchor or anchor in anchors(file), f"{name(doc)}: {link} has no such heading"


@pytest.mark.parametrize("doc", DOCS, ids=name)
def test_named_files_exist(doc):
    for path in re.findall(r"`((?:backend|frontend|data|docs|evals|tests|\.claude|\.github)/[\w./\-]*)(?:\*[\w./*]*)?`", doc.read_text(encoding="utf-8")):
        assert path.startswith(LOCAL_ONLY) or (ROOT / path).exists(), f"{name(doc)} names {path}, which does not exist"


def test_every_document_is_in_the_index():
    index = read("docs/README.md")
    assert [p.name for p in (ROOT / "docs").glob("*.md") if p.name != "README.md" and f"({p.name})" not in index] == []


# ---------- lists and numbers in the documents, against the code ----------

def test_routes():
    ours = set(re.findall(r'^@app\.(?:get|post|websocket)\("([^"]+)"', read("backend/main.py"), re.M))      # importing the app would make data/dcta.db
    assert ours
    said = {re.sub(r"\{\w+\}", "{sid}", p.split("?")[0]) for p in re.findall(r"`(?:GET|POST|WS) (/[^`]*)`", read("docs/api-and-data.md"))}
    assert said == {re.sub(r"\{\w+\}", "{sid}", p) for p in ours}


def test_tables_states_and_stop_reasons():
    assert {t for t in ALL_TABLES if f"`{t}`" not in read("docs/api-and-data.md")} == set()
    used = {s.value for s in SessionState} - {"rejected"}            # never set: a refused payload can be sent again
    assert {s for s in used if f"| `{s}` |" not in read("docs/architecture.md")} == set()
    assert {r for r in get_args(StopReason) if f"`{r}`" not in read("docs/pipeline.md")} == set()


def test_gateway_codes():
    codes = set(re.findall(r'GatewayRejected\("([A-Z_]+)"', read("backend/bank/gateway.py")))
    table = read("docs/security.md").split("## Gateway checks")[1].split("Checks 1 and 2")[0]
    assert codes and codes == set(re.findall(r"`([A-Z_]{5,})`", table))


def test_eval_suites():
    text = read("docs/evaluation.md")
    assert [s for s in SUITES + AGENT_SUITES if f"| `{s}` |" not in text] == []


def test_limits_and_settings():
    security, pipeline, readme = read("docs/security.md"), read("docs/pipeline.md"), read("README.md")
    money = {k: f"S${v // 100:,}" for k, v in config.LIMITS_CENTS.items()}
    for text in (f"One payment above {money['step_up_single']} ", f"total above {money['step_up_daily']} ", f"First payment above {money['new_payee_amount']} ",
                 f"More than {money['new_payee_cap']} within {config.NEW_PAYEE_HOURS} hours", f"More than {config.MAX_PAYMENTS_PER_10_MIN} payments in 10 minutes",
                 f"expires after {config.PAYLOAD_TTL_S} seconds", f"At most {config.MAX_EDITS_PER_SESSION} edits"):
        assert text in security, text
    for text in (f"{config.SHIELD_PROMPT}.md", f"{config.AGENT_PARSER_PROMPT}.md", f"{config.AGENT_BLIND_PROMPT}.md",
                 f"| Question rounds | {config.AGENT_PARSER_MAX_ASK_ROUNDS}, plus {config.VALIDATION_ASK_ROUNDS} ",
                 f"| Model calls per request | {config.AGENT_PARSER_MAX_CALLS} |", f"| {config.AGENT_PARSER_DEADLINE_S} seconds, not counting",
                 f"at most {config.SHIELD_MAX_QUESTIONS} times", f"{config.MAX_CARD_ROUNDS} steps on cards", f"After {config.IDLE_TIMEOUT_S // 60} minutes without",
                 f"tries of {config.BLIND_TIMEOUT_S} seconds"):
        assert text in pipeline, text
    models = {"claude-opus-5-5": "Claude Opus 5.5", "claude-haiku-5-5": "Claude Haiku 5.5"}
    for model in (config.PARSER_MODEL, config.BLIND_MODEL, config.SHIELD_MODEL):
        assert models[model] in readme and models[model] in pipeline and model in read("CLAUDE.md")
    assert f"at most {config.MAX_PAYMENTS_PER_10_MIN} payments in 10 minutes" in readme


# ---------- names a first-time reader can't know ----------

PRIVATE = re.compile(r"\bM\d{1,2}[a-c]?\b(?![ .,\d-]*[a-zA-Z]?\d)|\bUI P\d\b|\b[Pp]ipeline v\d\b|\bv3\b|\bPhase [A-Z0-9]\b|\b[Mm]ilestones?\b|owner to review|\bGUESS\b|docs/\d\d\b")
ALLOWED = {"CLAUDE.md"}                       # the rule against these labels has to name them


@pytest.mark.parametrize("text", ["(M3) done", "UI P2: overview", "Phase V tests", "pipeline v3", "see docs/10", "GUESS: 20x"])
def test_private_labels_are_recognised(text):
    assert PRIVATE.search(text)


def test_no_private_labels():
    found = []
    for path in tracked("*.py", "*.md", "*.html", "*.css", "*.js", "*.yaml", "*.yml", "*.txt", ".env.example"):
        if name(path) in ALLOWED or "prompts" in path.parts or path == Path(__file__).resolve():
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "<path" not in line and PRIVATE.search(line):
                found.append(f"{name(path)}:{n}: {line.strip()[:120]}")
    assert found == []
