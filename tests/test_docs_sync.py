"""Tests preventing documentation, governance, and installer drift."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import penna

REPO_ROOT = Path(__file__).resolve().parent.parent
COMMANDS_DIR = REPO_ROOT / "src" / "penna" / "cli" / "commands"
ARGS_PY = REPO_ROOT / "src" / "penna" / "cli" / "args.py"
COMMANDS_GUIDE = REPO_ROOT / "docs" / "guides" / "commands-and-tools.md"
README_EN = REPO_ROOT / "README.md"
README_ZH = REPO_ROOT / "README.zh-TW.md"

BENCH_README_EN = REPO_ROOT / "benchmarks" / "README.md"
BENCH_README_ZH = REPO_ROOT / "benchmarks" / "README.zh-TW.md"
HARBOR_README = REPO_ROOT / "benchmarks" / "harbor" / "README.md"
RUN_HARBOR_PY = REPO_ROOT / "benchmarks" / "harbor" / "run_harbor.py"

_INTERNAL_FLAGS: frozenset[str] = frozenset()
_HARBOR_INTERNAL_FLAGS: frozenset[str] = frozenset()
_MD_LINK_RX = re.compile(r"\[[^\]]*\]\(([^)#]+)(?:#[^)]*)?\)|href=\"([^\"#]+)(?:#[^\"]*)?\"")


def _registered_commands() -> list[str]:
    names: list[str] = []
    for path in sorted(COMMANDS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Name)
                    and dec.func.id == "command"
                    and dec.args
                    and isinstance(dec.args[0], ast.Constant)
                    and isinstance(dec.args[0].value, str)
                ):
                    names.append(dec.args[0].value)
    return sorted(set(names))


def _top_level_long_flags() -> list[str]:
    text = ARGS_PY.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=str(ARGS_PY))
    flags: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument"
        ):
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("--"):
                    flags.add(arg.value)
    return sorted(flags - _INTERNAL_FLAGS)


def _local_links(md_path: Path) -> list[str]:
    text = md_path.read_text(encoding="utf-8")
    links: list[str] = []
    for match in _MD_LINK_RX.finditer(text):
        target = (match.group(1) or match.group(2) or "").strip()
        if not target or target.startswith(("http://", "https://", "mailto:")):
            continue
        links.append(target)
    return links


def test_all_registered_commands_documented() -> None:
    guide_text = COMMANDS_GUIDE.read_text(encoding="utf-8")
    commands = _registered_commands()
    assert commands, "Expected registered @command decorators"
    missing = [cmd for cmd in commands if f"`{cmd}`" not in guide_text]
    assert not missing, f"Commands missing from {COMMANDS_GUIDE.name}: {missing}"


def test_all_top_level_flags_documented_in_readme() -> None:
    readme_text = README_EN.read_text(encoding="utf-8")
    flags = _top_level_long_flags()
    assert flags, "Expected top-level CLI flags in args.py"
    missing = [flag for flag in flags if f"`{flag}" not in readme_text]
    assert not missing, f"CLI flags missing from README.md: {missing}"


def test_readme_local_links_exist() -> None:
    broken: list[str] = []
    for readme in (README_EN, README_ZH):
        for target in _local_links(readme):
            resolved = (readme.parent / target).resolve()
            if not resolved.exists():
                broken.append(f"{readme.name}: {target}")
    assert not broken, f"Broken local links: {broken}"


def test_governance_files_and_changelog_version() -> None:
    license_path = REPO_ROOT / "LICENSE"
    changelog_path = REPO_ROOT / "CHANGELOG.md"
    assert license_path.is_file(), "LICENSE must exist in repo root"
    assert changelog_path.is_file(), "CHANGELOG.md must exist in repo root"
    changelog_text = changelog_path.read_text(encoding="utf-8")
    pattern = re.compile(rf"^#+\s+.*{re.escape(penna.__version__)}.*$", re.MULTILINE)
    assert pattern.search(changelog_text), (
        f"CHANGELOG.md must contain a heading matching version {penna.__version__}"
    )


def test_installer_scripts_reference_sha256sums() -> None:
    for script_name in ("install.sh", "install.ps1"):
        script_path = REPO_ROOT / script_name
        assert script_path.is_file(), f"{script_name} must exist in repo root"
        content = script_path.read_text(encoding="utf-8")
        assert "SHA256SUMS.txt" in content, f"{script_name} must reference SHA256SUMS.txt"


def test_benchmark_harbor_flags_documented() -> None:
    tree = ast.parse(RUN_HARBOR_PY.read_text(encoding="utf-8"), filename=str(RUN_HARBOR_PY))
    flags = sorted(
        {
            arg.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument"
            for arg in node.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("--")
        }
        - _HARBOR_INTERNAL_FLAGS
    )
    assert flags, "Expected CLI flags in benchmarks/harbor/run_harbor.py"
    readme_text = HARBOR_README.read_text(encoding="utf-8")
    missing = [flag for flag in flags if f"`{flag}" not in readme_text]
    assert not missing, f"Harbor CLI flags missing from {HARBOR_README.name}: {missing}"


def test_benchmark_peer_harnesses_documented() -> None:
    from benchmarks.adapters.peer_cli import LOCAL_PEER_HARNESSES

    assert LOCAL_PEER_HARNESSES
    for doc in (BENCH_README_EN, BENCH_README_ZH):
        text = doc.read_text(encoding="utf-8")
        missing = [peer for peer in LOCAL_PEER_HARNESSES if f"`{peer}`" not in text]
        assert not missing, f"Local peer harnesses missing from {doc.relative_to(REPO_ROOT)}: {missing}"


def test_benchmark_readme_local_links_exist() -> None:
    broken: list[str] = []
    for doc in (BENCH_README_EN, BENCH_README_ZH, HARBOR_README):
        for target in _local_links(doc):
            resolved = (doc.parent / target).resolve()
            if not resolved.exists():
                broken.append(f"{doc.relative_to(REPO_ROOT)}: {target}")
    assert not broken, f"Broken benchmark doc local links: {broken}"
