"""Unified tiered verification runner for penna (Tier 0 fast, Tier 1 precommit, Tier 2 full).

Usage:
    uv run python scripts/verify.py --tier fast [--testmon]
    uv run python scripts/verify.py --tier precommit
    uv run python scripts/verify.py --tier full [--skip-pytest]
    uv run python scripts/verify.py --tighten
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import codemap
import guard
import harness_audit
import startup_probe

GUARD_SCRIPTS: tuple[str, ...] = (
    "scripts/guard.py",
    "scripts/codemap.py",
    "scripts/harness_audit.py",
    "scripts/startup_probe.py",
    "scripts/verify.py",
)


@dataclass(frozen=True)
class StepResult:
    name: str
    ok: bool
    elapsed_s: float
    detail: str


def _resolve_ruff_cmd() -> list[str]:
    ruff_bin = shutil.which("ruff")
    if ruff_bin:
        return [ruff_bin]
    uvx_bin = shutil.which("uvx")
    if uvx_bin:
        return [uvx_bin, "ruff"]
    raise RuntimeError("Neither 'ruff' nor 'uvx' was found on PATH; cannot run static lint.")


def _run_step(
    name: str,
    cmd: list[str],
    *,
    cwd: Path = REPO_ROOT,
    extra_env: dict[str, str] | None = None,
) -> StepResult:
    t0 = time.perf_counter()
    env = dict(os.environ)
    env.setdefault("PYTHONUTF8", "1")
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, env=env, check=False)
    elapsed = time.perf_counter() - t0
    ok = proc.returncode == 0
    output = (proc.stdout + "\n" + proc.stderr).strip()
    if ok:
        last_line = output.splitlines()[-1] if output else "ok"
        return StepResult(name=name, ok=True, elapsed_s=elapsed, detail=last_line)
    return StepResult(name=name, ok=False, elapsed_s=elapsed, detail=output or f"exit {proc.returncode}")


def _run_ast_and_codemap_step(root: Path, *, with_mypy_cli: bool) -> list[StepResult]:
    results: list[StepResult] = []
    t0 = time.perf_counter()
    modules, metrics = guard.scan_repo(root)
    baseline = guard.load_baseline(root / "scripts" / "arch_baseline.json")
    report = guard.evaluate_guard(
        root,
        baseline,
        with_mypy_cli=with_mypy_cli,
        preparsed=(modules, metrics),
    )
    dt_guard = time.perf_counter() - t0
    results.append(
        StepResult(
            name="ast-guard" + ("+mypy-cli" if with_mypy_cli else ""),
            ok=report.ok,
            elapsed_s=dt_guard,
            detail=guard._format_report(report)
            if not report.ok
            else f"OK ({report.files_scanned} files, 0 violations, {len(report.stale_ceilings)} tightenable)",
        )
    )

    t1 = time.perf_counter()
    result = codemap.build_codemap(root, preparsed=modules, preparsed_metrics=metrics)
    issues = [f"SPEC {p}" for p in result.problems] + codemap.stale_outputs(root, result)
    ok_map = not issues
    detail_map = (
        f"OK ({len(result.files)} codemap files match AST)"
        if ok_map
        else "\n".join([*issues, "Fix specs in scripts/codemap.py, then run: uv run python scripts/codemap.py"])
    )
    results.append(
        StepResult(
            name="codemap-freshness",
            ok=ok_map,
            elapsed_s=time.perf_counter() - t1,
            detail=detail_map,
        )
    )
    return results


def _run_harness_audit_step(root: Path, *, fast: bool) -> StepResult:
    t0 = time.perf_counter()
    checks = harness_audit.run_audit(root, fast=fast)
    elapsed = time.perf_counter() - t0
    failed = [c for c in checks if not c.ok]
    if not failed:
        summary = ", ".join(f"{c.check_id}" for c in checks)
        return StepResult(
            name="harness-audit",
            ok=True,
            elapsed_s=elapsed,
            detail=f"OK ({len(checks)} checks: {summary})",
        )
    lines = [f"FAILED ({len(failed)}/{len(checks)} checks)"]
    for c in failed:
        lines.append(f"  [{c.check_id}] {c.title}: {c.detail}")
        for f in c.findings:
            lines.append(f"    {f.location}: {f.message}")
    return StepResult(
        name="harness-audit",
        ok=False,
        elapsed_s=elapsed,
        detail="\n".join(lines),
    )


def _run_startup_step(root: Path, *, mode: str, runs: int) -> StepResult:
    t0 = time.perf_counter()
    baseline = guard.load_baseline(root / "scripts" / "arch_baseline.json")
    budgets = startup_probe.parse_budgets(baseline.startup_budgets)
    if not budgets:
        return StepResult(
            name=f"startup-{mode}",
            ok=False,
            elapsed_s=time.perf_counter() - t0,
            detail="startup_budgets missing from scripts/arch_baseline.json",
        )
    dets, timings, failures = startup_probe.run_startup_checks(
        root, budgets, mode=mode, runs=runs
    )
    elapsed = time.perf_counter() - t0
    if not failures:
        summary = ", ".join(
            f"{d.probe_id}={len(d.penna_modules)}p/{d.total_modules}m"
            + (f"/{timings[d.probe_id].median_ms:.0f}ms" if d.probe_id in timings else "")
            for d in dets
        )
        return StepResult(
            name=f"startup-{mode}",
            ok=True,
            elapsed_s=elapsed,
            detail=f"OK ({len(dets)} probes: {summary})",
        )
    lines: list[str] = [f"FAILED ({len(failures)} probe(s))"]
    for fail in failures:
        lines.append(f"  [{fail.probe_id}] {fail.label}")
        for r in fail.reasons:
            lines.append(f"    breach: {r}")
        if fail.new_penna_modules:
            lines.append(f"    new penna modules: {', '.join(fail.new_penna_modules[:10])}")
        for c in fail.culprit_chains:
            lines.append(f"    chain: {c}")
        for h in fail.top_hotspots[:3]:
            lines.append(f"    hotspot: {h}")
    return StepResult(
        name=f"startup-{mode}",
        ok=False,
        elapsed_s=elapsed,
        detail="\n".join(lines),
    )


def run_tier(
    root: Path,
    tier: str,
    *,
    with_testmon: bool = False,
    skip_pytest: bool = False,
    timing_runs: int = 5,
) -> list[StepResult]:
    results: list[StepResult] = []
    ruff_cmd = _resolve_ruff_cmd()

    # 1. Ruff static lint (single source of truth from pyproject.toml)
    results.append(
        _run_step(
            "ruff",
            [*ruff_cmd, "check", "--output-format", "concise", "src/penna", "benchmarks", *GUARD_SCRIPTS],
            cwd=root,
        )
    )

    # 2. Single-pass AST guard + CODEBASE_MAP freshness (+ CLI mypy ratchet in precommit/full)
    results.extend(_run_ast_and_codemap_step(root, with_mypy_cli=(tier in ("precommit", "full"))))

    # 3. Strict mypy on all 10 clean subpackages + package root (from pyproject.toml)
    results.append(_run_step("mypy-core", [sys.executable, "-m", "mypy"], cwd=root))
    mypy_path = str(root / "src")
    if existing_mypy_path := os.environ.get("MYPYPATH"):
        mypy_path = f"{mypy_path}{os.pathsep}{existing_mypy_path}"
    results.append(
        _run_step(
            "mypy-guard-scripts",
            [
                sys.executable,
                "-m",
                "mypy",
                "--strict",
                "--no-warn-unused-configs",
                "--follow-imports=silent",
                *GUARD_SCRIPTS,
            ],
            cwd=root,
            extra_env={"MYPYPATH": mypy_path},
        )
    )

    # 4. Startup & eager-loading checks (Tier 1 deterministic, Tier 2 timing) + harness audit (H1-H7)
    if tier == "precommit":
        results.append(_run_startup_step(root, mode="deterministic", runs=timing_runs))
        results.append(_run_harness_audit_step(root, fast=True))
    elif tier == "full":
        results.append(_run_startup_step(root, mode="timing", runs=timing_runs))
        results.append(_run_harness_audit_step(root, fast=False))

    # 5. Tests (optional testmon in Tier 0, full offline pytest in Tier 2)
    if with_testmon and tier in ("fast", "precommit"):
        results.append(
            _run_step(
                "pytest-testmon",
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "--testmon",
                    "-q",
                    "-m",
                    "not e2e and not terminal and not live_llm",
                ],
                cwd=root,
            )
        )
    elif tier == "full" and not skip_pytest:
        results.append(
            _run_step(
                "pytest-full",
                [sys.executable, "-m", "pytest", "tests", "-n", "auto", "-m", "not live_llm", "-q"],
                cwd=root,
            )
        )

    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tiered AI-Native verification runner for penna.")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root path")
    parser.add_argument(
        "--tier",
        choices=("fast", "precommit", "full"),
        default="fast",
        help="Verification tier: fast (Tier 0), precommit (Tier 1), full (Tier 2)",
    )
    parser.add_argument("--testmon", action="store_true", help="Run pytest --testmon in fast/precommit tiers")
    parser.add_argument("--skip-pytest", action="store_true", help="Skip full pytest in Tier 2")
    parser.add_argument("--runs", type=int, default=5, help="Interleaved runs for Tier 2 startup timing")
    parser.add_argument(
        "--tighten",
        action="store_true",
        help="Regenerate CODEBASE_MAP.md and monotonically tighten arch_baseline.json downward",
    )
    args = parser.parse_args(argv)
    root: Path = args.root.resolve()

    if args.tighten:
        rc1 = codemap.main(["--root", str(root)])
        rc2 = guard.main(
            ["--root", str(root), "--baseline", str(root / "scripts" / "arch_baseline.json"), "--tighten", "--with-mypy-cli"]
        )
        rc3 = startup_probe.main(
            ["--root", str(root), "--baseline", str(root / "scripts" / "arch_baseline.json"), "--tighten", "--runs", str(args.runs)]
        )
        return 0 if (rc1 == 0 and rc2 == 0 and rc3 == 0) else 1

    t_start = time.perf_counter()
    results = run_tier(
        root,
        args.tier,
        with_testmon=args.testmon,
        skip_pytest=args.skip_pytest,
        timing_runs=args.runs,
    )
    total_s = time.perf_counter() - t_start

    failed = [r for r in results if not r.ok]
    print(f"=== penna verify --tier {args.tier} ({total_s:.2f}s) ===")
    for r in results:
        status = "PASS" if r.ok else "FAIL"
        first_line = r.detail.splitlines()[0] if r.detail else ""
        print(f"  [{status}] {r.name:20s} ({r.elapsed_s:5.2f}s)  {first_line}")
        if not r.ok and len(r.detail.splitlines()) > 1:
            for extra in r.detail.splitlines()[1:]:
                print(f"         {extra}")

    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
