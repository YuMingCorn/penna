"""Regression test verifying CLI mypy --strict error counts stay within baseline on both Linux and Windows."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = REPO_ROOT / "scripts" / "arch_baseline.json"
MYPY_ERROR_RE = re.compile(r"^([^:]+):(\d+):\s+error:")


def _measure_cli_mypy_errors(platform: str, cache_dir: Path) -> tuple[dict[str, int], dict[str, list[str]]]:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--strict",
            "--platform",
            platform,
            "--cache-dir",
            str(cache_dir),
            "--no-error-summary",
            "src/penna/cli",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode not in (0, 1):
        raise RuntimeError(
            f"mypy --platform {platform} crashed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    counts: dict[str, int] = defaultdict(int)
    details: dict[str, list[str]] = defaultdict(list)
    for line in proc.stdout.splitlines():
        match = MYPY_ERROR_RE.match(line)
        if match:
            rel = match.group(1).replace("\\", "/")
            if rel.startswith("src/penna/"):
                rel = rel[len("src/penna/") :]
            counts[rel] += 1
            details[rel].append(line)
    return dict(sorted(counts.items())), dict(details)


@pytest.mark.parametrize("platform", ("linux", "win32"))
def test_cli_mypy_errors_within_baseline_on_platform(platform: str, tmp_path: Path) -> None:
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    ceilings: dict[str, int] = baseline["mypy_cli_errors"]
    actual, details = _measure_cli_mypy_errors(platform, tmp_path / f"mypy-cache-{platform}")

    exceeded: list[str] = []
    for rel in sorted(set(actual) | set(ceilings)):
        count = actual.get(rel, 0)
        limit = ceilings.get(rel, 0)
        if count > limit:
            sample = "\n    ".join(details.get(rel, []))
            exceeded.append(f"  {rel}: {count} > {limit} (--platform {platform})\n    {sample}")

    assert not exceeded, (
        f"CLI mypy --strict errors exceeded scripts/arch_baseline.json on --platform {platform}:\n"
        + "\n".join(exceeded)
    )


@pytest.mark.parametrize("platform", ("linux", "darwin"))
def test_core_mypy_strict_clean_on_platform(platform: str, tmp_path: Path) -> None:
    cache_dir = tmp_path / f"mypy-core-cache-{platform}"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "mypy",
            "--platform",
            platform,
            "--cache-dir",
            str(cache_dir),
            "--no-error-summary",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    assert proc.returncode == 0, (
        f"Core mypy --strict failed on --platform {platform} (rc={proc.returncode}):\n"
        f"{proc.stdout}{proc.stderr}"
    )
