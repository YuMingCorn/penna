"""Checks that replace prose rules about the repository's own files.

Each test enforces a rule that used to live only in a README, skill or commit message.
"""

from __future__ import annotations

import ast
import re
import subprocess
import tomllib
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _tracked(suffix: str) -> list[Path]:
    try:
        r = subprocess.run(["git", "ls-files", "-z", f"*{suffix}"], cwd=ROOT, capture_output=True)
    except OSError:
        pytest.skip("git is not installed")
    if r.returncode != 0:
        pytest.skip("not a git checkout")
    return [ROOT / p for p in r.stdout.decode("utf-8").split("\0") if p and (ROOT / p).is_file()]


_FENCE = re.compile(r"^(```|~~~).*?^\1", re.M | re.S)
_INLINE_CODE = re.compile(r"`[^`\n]*`")
_LINK = re.compile(r"\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")


def test_relative_markdown_links_resolve():
    broken = []
    for md in _tracked(".md"):
        text = _INLINE_CODE.sub("", _FENCE.sub("", md.read_text(encoding="utf-8-sig")))
        for target in _LINK.findall(text):
            if "://" in target or target.startswith(("mailto:", "#")):
                continue
            path = unquote(target.split("#", 1)[0].split("?", 1)[0])
            if path and not (md.parent / path).exists():
                broken.append(f"{md.relative_to(ROOT).as_posix()}: {target}")
    assert not broken, "relative links to files that do not exist:\n" + "\n".join(broken)


def test_pytest_addopts_does_not_force_parallel_workers():
    """Starting 20 xdist workers costs about 9 s, which a one-test run should not pay; scripts/verify.py adds -n."""
    ini = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]
    addopts = ini.get("addopts", "")
    tokens = addopts.split() if isinstance(addopts, str) else list(addopts)
    assert not [t for t in tokens if t in ("-n", "--numprocesses") or t.startswith(("-n=", "--numprocesses="))]


def _text_io_without_encoding(tree: ast.AST) -> list[int]:
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or {k.arg for k in node.keywords} & {"encoding", None}:
            continue
        fn = node.func
        if isinstance(fn, ast.Attribute) and fn.attr in ("read_text", "write_text"):
            lines.append(node.lineno)
        elif isinstance(fn, ast.Name) and fn.id == "open":
            mode = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "mode"), None)
            if not (isinstance(mode, ast.Constant) and "b" in str(mode.value)):
                lines.append(node.lineno)
    return lines


def test_text_file_io_names_its_encoding():
    """Windows defaults to the locale code page (cp950 here), so text I/O without encoding= breaks on non-ASCII."""
    hits = []
    for py in _tracked(".py"):
        for line in _text_io_without_encoding(ast.parse(py.read_text(encoding="utf-8-sig"), str(py))):
            hits.append(f"{py.relative_to(ROOT).as_posix()}:{line}")
    assert not hits, 'add encoding="utf-8" to:\n' + "\n".join(hits)


# The project calls its agent roles Lead, Subagent and Teammate; these older names must not spread. The baseline
# is the count on 2026-12-05 (three "parent agent" in the subagent prompt, runtime/subagent.py); it may only go down.
_AVOIDED_ROLE_NAMES = re.compile(r"\b(main agent|parent agent|orchestrator|child agent|peer agent)\b", re.I)
_AVOIDED_BASELINE = 3


def test_no_new_avoided_role_names_in_source():
    hits = [f"{py.relative_to(ROOT).as_posix()}: {m[0]}"
            for py in _tracked(".py") if py.is_relative_to(ROOT / "src")
            for m in _AVOIDED_ROLE_NAMES.finditer(py.read_text(encoding="utf-8"))]
    assert len(hits) <= _AVOIDED_BASELINE, "use Lead, Subagent or Teammate:\n" + "\n".join(hits)
