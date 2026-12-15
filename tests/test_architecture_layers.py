"""Standalone architecture checks for src/penna."""

from __future__ import annotations

import io
import re
import tokenize
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "src" / "penna"

DOMAIN_SUBPKGS = ("runtime", "model", "context", "permission", "task", "tools", "cli")


def test_all_seven_concept_subpackages_exist():
    for sp in DOMAIN_SUBPKGS:
        assert (PKG / sp / "__init__.py").is_file(), f"Missing subpackage {sp}"
    root_py = {p.name for p in PKG.glob("*.py")}
    assert root_py == {"__init__.py", "__main__.py"}, f"Unexpected root .py files: {root_py}"


def test_no_disallowed_lint_or_type_suppressions_in_runtime_code():
    """Forbid E731, F401, and type: ignore suppressions in runtime code; fix types or code instead."""
    forbidden = ("noqa: e731", "noqa: f401", "type: ignore")
    offenders: list[str] = []
    for py in sorted(PKG.rglob("*.py")):
        src = py.read_text(encoding="utf-8")
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                low = tok.string.lower()
                if any(pat in low for pat in forbidden):
                    offenders.append(f"{py.relative_to(PKG)}:{tok.start[0]} {tok.string}")
    assert not offenders, "Disallowed suppressions found:\n" + "\n".join(offenders)


def test_no_raw_control_characters_in_python_sources():
    """Control characters must be escaped so edits do not corrupt source strings."""
    bad = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
    offenders = [f"{py.relative_to(PKG)}:{n}" for py in sorted(PKG.rglob("*.py"))
                 for n, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1) if bad.search(line)]
    assert offenders == []


def test_e2e_suite_forbids_mocks_and_fake_models():
    """ADR 0016: tests/e2e/test_*.py must exercise real processes/servers/tools with zero mocks."""
    e2e_dir = Path(__file__).resolve().parent / "e2e"
    forbidden = re.compile(r"\b(FakeModel|SimpleNamespace|MagicMock|AsyncMock|unittest\.mock|monkeypatch)\b")
    offenders: list[str] = []
    for py in sorted(e2e_dir.glob("test_*.py")):
        for n, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
            m = forbidden.search(line)
            if m:
                offenders.append(f"{py.name}:{n} forbidden token {m.group(0)!r}")
    assert not offenders, "ADR 0016 violation — mocks forbidden in tests/e2e/:\n" + "\n".join(offenders)
