"""Zero-pollution ephemeral dependency manager for Penna benchmarks.

Keeps Penna's core virtual environment clean by running optional scientific
graders, Inspect/AgentDojo suites, Harbor CLI, and local peer harnesses via
ephemeral `uv run --no-project --with ...` or `uvx` invocations and disposable
`benchmarks/.tools/` directories.
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

__all__ = [
    "DEPENDENCY_CATALOG",
    "CleanupReport",
    "DependencyTierSpec",
    "build_ephemeral_python_cmd",
    "build_uvx_cmd",
    "clean_ephemeral_tools",
    "format_dependency_catalog",
    "uv_executable",
]


@dataclass(frozen=True)
class DependencyTierSpec:
    """Declarative specification for one benchmark dependency tier."""

    id: str
    label: str
    tier: Literal["zero_dep", "ephemeral_uv", "harbor_docker"]
    packages: tuple[str, ...]
    benchmarks: tuple[str, ...]
    install_strategy: str
    cleanup_hint: str


@dataclass(frozen=True)
class CleanupReport:
    """Summary of disposable benchmark artifacts removed from disk."""

    removed_paths: tuple[str, ...]
    freed_bytes: int


DEPENDENCY_CATALOG: tuple[DependencyTierSpec, ...] = (
    DependencyTierSpec(
        id="zero-dep",
        label="Zero-Dependency Local Benchmarks",
        tier="zero_dep",
        packages=(),
        benchmarks=(
            "AIME25",
            "IFBench",
            "LiveCodeBench",
            "Aider Polyglot Python",
            "RepoQA",
            "BFCL v3/v4",
            "LoCoMo",
            "CanItEdit",
            "RefactorBench",
            "LongMemEval",
            "Compaction Probes",
            "Edit Protocol Micro-bench",
            "Mock 100-MCP Tool Scaling",
            "Offline AgentDojo Canary",
        ),
        install_strategy="Pure Python stdlib + benchmarks/.cache/ datasets (zero installs)",
        cleanup_hint="Optional cache removal via clean_ephemeral_tools(bench_root, include_cache=True)",
    ),
    DependencyTierSpec(
        id="grading-sci",
        label="Scientific & Numerical Grading Stack",
        tier="ephemeral_uv",
        packages=("numpy", "scipy", "h5py", "pandas", "sympy", "syllapy"),
        benchmarks=(
            "SciCode",
            "Data Analysis (Scientific)",
            "IFBench Syllable Grading",
        ),
        install_strategy="uv run --no-project --with-requirements benchmarks/requirements.txt python ...",
        cleanup_hint="Ephemeral uv cache only; Penna venv remains untouched",
    ),
    DependencyTierSpec(
        id="inspect-agentdojo",
        label="Inspect AI & Full AgentDojo Security Suite",
        tier="ephemeral_uv",
        packages=("inspect-ai", "inspect-evals", "agentdojo"),
        benchmarks=(
            "AgentDojo (Full Suite)",
            "Inspect AI Security Evals",
        ),
        install_strategy="uv run --no-project --with inspect-ai --with inspect-evals --with agentdojo python ...",
        cleanup_hint="Ephemeral uv cache only; Penna venv remains untouched",
    ),
    DependencyTierSpec(
        id="harbor-cli",
        label="Harbor Benchmark Orchestrator CLI",
        tier="ephemeral_uv",
        packages=("harbor",),
        benchmarks=(
            "Harbor Orchestrator",
            "Terminal-Bench",
            "SWE-bench",
        ),
        install_strategy="uvx --from harbor harbor ...",
        cleanup_hint="uvx cache; remove job outputs via clean_ephemeral_tools(bench_root, include_jobs=True)",
    ),
    DependencyTierSpec(
        id="local-peers",
        label="Local Peer Harness CLIs",
        tier="ephemeral_uv",
        packages=("mini-swe-agent", "aider-chat"),
        benchmarks=("Peer Harness Comparison (Local CLI)",),
        install_strategy="uvx mini-swe-agent ... / uvx aider-chat ... (Node shims in benchmarks/.tools/)",
        cleanup_hint="Delete disposable tools via clean_ephemeral_tools(bench_root)",
    ),
    DependencyTierSpec(
        id="harbor-docker",
        label="Containerized Harbor Suites & Peer Harnesses",
        tier="harbor_docker",
        packages=("docker", "harbor"),
        benchmarks=(
            "Terminal-Bench 4.1",
            "Terminal-Bench-Science 0.1",
            "SWE-bench Pro V2",
            "SWE-bench-Live",
            "Aider Polyglot 6-lang",
            "tau2-bench",
            "RedCode-Exec",
            "Containerized Peer Harnesses",
        ),
        install_strategy="Docker containers launched via Harbor with MeteringProxy localhost bridge",
        cleanup_hint="clean_ephemeral_tools(bench_root, include_jobs=True) + docker system prune",
    ),
)


def uv_executable() -> str | None:
    """Locate the `uv` executable on PATH, or return None if unavailable."""
    return shutil.which("uv")


def build_ephemeral_python_cmd(
    packages: Sequence[str],
    python_args: Sequence[str],
    *,
    requirements_file: Path | None = None,
) -> list[str]:
    """Build a `uv run --no-project` Python command that never mutates Penna's venv."""
    cmd: list[str] = ["uv", "run", "--no-project"]
    if requirements_file is not None:
        cmd.extend(["--with-requirements", str(requirements_file)])
    for pkg in packages:
        cleaned = pkg.strip()
        if cleaned:
            cmd.extend(["--with", cleaned])
    cmd.append("python")
    cmd.extend(str(arg) for arg in python_args)
    return cmd


def build_uvx_cmd(
    package: str,
    tool_args: Sequence[str],
    *,
    from_spec: str | None = None,
) -> list[str]:
    """Build an ephemeral `uvx` command for running a standalone Python CLI tool."""
    cleaned_pkg = package.strip()
    if not cleaned_pkg:
        raise ValueError("package must not be empty")
    cmd: list[str] = ["uvx"]
    if from_spec is not None and from_spec.strip():
        cmd.extend(["--from", from_spec.strip()])
    cmd.append(cleaned_pkg)
    cmd.extend(str(arg) for arg in tool_args)
    return cmd


def _dir_size_bytes(path: Path) -> int:
    total = 0
    if path.is_file() or path.is_symlink():
        try:
            return path.lstat().st_size
        except OSError:
            return 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for fname in files:
            fpath = Path(root) / fname
            try:
                total += fpath.lstat().st_size
            except OSError:
                continue
    return total


def _remove_readonly(func: object, path: str, _exc: object) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        return
    if callable(func):
        func(path)


def _rmtree_safe(target: Path) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_remove_readonly)
    else:
        shutil.rmtree(target, onerror=_remove_readonly)


def _is_within_root(root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def clean_ephemeral_tools(
    bench_root: Path,
    *,
    include_cache: bool = False,
    include_jobs: bool = False,
) -> CleanupReport:
    """Safely remove disposable benchmark tool directories without touching tracked files."""
    root = Path(bench_root).resolve()
    targets: list[Path] = [root / ".tools"]
    if include_cache:
        targets.append(root / ".cache")
    if include_jobs:
        targets.append(root / "harbor" / "jobs")

    removed: list[str] = []
    freed_bytes = 0

    for target in targets:
        if not target.exists() and not target.is_symlink():
            continue
        if target.is_symlink() or not _is_within_root(root, target):
            continue
        freed_bytes += _dir_size_bytes(target)
        if target.is_dir():
            _rmtree_safe(target)
        else:
            target.unlink()
        removed.append(str(target))

    return CleanupReport(removed_paths=tuple(removed), freed_bytes=freed_bytes)


def format_dependency_catalog() -> str:
    """Render DEPENDENCY_CATALOG as a concise Markdown table."""
    lines = [
        "| ID | Tier | Label | Packages | Ephemeral Strategy |",
        "| --- | --- | --- | --- | --- |",
    ]
    for spec in DEPENDENCY_CATALOG:
        pkgs = ", ".join(spec.packages) if spec.packages else "(stdlib only)"
        lines.append(
            f"| `{spec.id}` | `{spec.tier}` | {spec.label} | {pkgs} | `{spec.install_strategy}` |"
        )
    return "\n".join(lines)
