"""AST architectural layer boundary lint for the 7 concept-aligned subpackages."""

from __future__ import annotations

import ast
import re
from pathlib import Path

PKG = Path(__file__).resolve().parents[1]

DOMAIN_SUBPKGS = ("runtime", "model", "context", "permission", "task", "tools", "cli")

# Subpackages that must never import the presentation layer (cli)
NO_UI_SUBPKGS = ("runtime", "model", "context", "permission", "task", "tools")

# Lower-level subpackages that must never import task orchestration or cli
LOWER_SUBPKGS = ("model", "context", "permission")


def _imported_subpackages(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"))
    hits: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level == 2 and mod:
                hits.add(mod.split(".")[0])
            elif node.level == 0 and mod.startswith("agent_harness."):
                parts = mod.split(".")
                if len(parts) >= 2:
                    hits.add(parts[1])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("agent_harness."):
                    parts = alias.name.split(".")
                    if len(parts) >= 2:
                        hits.add(parts[1])
    return hits


def test_all_seven_concept_subpackages_exist():
    for sp in DOMAIN_SUBPKGS:
        assert (PKG / sp / "__init__.py").is_file(), f"Missing subpackage {sp}"
    # No stray legacy flat domain modules left at package root
    root_py = {p.name for p in PKG.glob("*.py")}
    assert root_py == {"__init__.py", "__main__.py"}, f"Unexpected root .py files: {root_py}"


def test_domain_layers_never_import_cli():
    violations: list[str] = []
    for sp in NO_UI_SUBPKGS:
        for f in sorted((PKG / sp).rglob("*.py")):
            bad = _imported_subpackages(f) & {"cli"}
            if bad:
                violations.append(f"{sp}/{f.relative_to(PKG / sp)} imports {sorted(bad)}")
    assert not violations, "Layer violations:\n" + "\n".join(violations)


def test_lower_layers_never_import_task_or_ui():
    violations: list[str] = []
    for sp in LOWER_SUBPKGS:
        for f in sorted((PKG / sp).rglob("*.py")):
            bad = _imported_subpackages(f) & {"task", "cli"}
            if bad:
                violations.append(f"{sp}/{f.relative_to(PKG / sp)} imports {sorted(bad)}")
    assert not violations, "Layer violations:\n" + "\n".join(violations)


def test_no_disallowed_lint_or_type_suppressions_in_runtime_code():
    """Forbid E731, F401, and type: ignore suppressions in runtime code; fix types or code instead."""
    import io
    import tokenize

    forbidden = ("noqa: e731", "noqa: f401", "type: ignore")
    offenders: list[str] = []
    for py in sorted(PKG.rglob("*.py")):
        if "tests" in py.relative_to(PKG).parts:
            continue
        src = py.read_text(encoding="utf-8")
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                low = tok.string.lower()
                if any(pat in low for pat in forbidden):
                    offenders.append(f"{py.relative_to(PKG)}:{tok.start[0]} {tok.string}")
    assert not offenders, "Disallowed suppressions found:\n" + "\n".join(offenders)


def test_no_raw_control_characters_in_python_sources():
    """寫成跳脫序列（例如 "\x01"）才看得見；原始控制字元會在編輯時悄悄壞掉或變成別的字。"""
    bad = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
    offenders = [f"{py.relative_to(PKG)}:{n}" for py in sorted(PKG.rglob("*.py"))
                 for n, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1) if bad.search(line)]
    assert offenders == []
