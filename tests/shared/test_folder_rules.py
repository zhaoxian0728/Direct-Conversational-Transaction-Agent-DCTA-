"""The folders keep the two sides apart: the bank never depends on the AI side, and shared code depends on neither."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2] / "backend"


def _imports(path: Path) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {a.name for a in node.names}
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path}: write the full name, so that this test can read it"
            found |= {f"{node.module}.{a.name}" for a in node.names}
    return found


@pytest.mark.parametrize("folder,not_allowed", [("bank", ("pipeline", "speech", "main")), ("shared", ("pipeline", "bank", "speech", "main", "seed"))])
def test_a_folder_does_not_import_the_other_side(folder, not_allowed):
    files = list((BACKEND / folder).rglob("*.py"))
    assert len(files) > 3
    bad = {(f.name, name) for f in files for name in _imports(f)
           if any(name == f"backend.{x}" or name.startswith(f"backend.{x}.") for x in not_allowed)}
    assert not bad
