"""Unified tiered verification runner for penna (Tier 0 fast, Tier 1 precommit, Tier 2 full).

Usage:
    uv run python scripts/verify.py --tier fast [--testmon]
    uv run python scripts/verify.py --tier precommit
    uv run python scripts/verify.py --tier full [--skip-pytest]
    uv run python scripts/verify.py --tighten
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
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
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
    )
    elapsed = time.perf_counter() - t0
    ok = proc.returncode == 0
    output = (proc.stdout + "\n" + proc.stderr).strip()
    if ok:
        last_line = output.splitlines()[-1] if output else "ok"
        return StepResult(name=name, ok=True, elapsed_s=elapsed, detail=last_line)
    return StepResult(name=name, ok=False, elapsed_s=elapsed, detail=output or f"exit {proc.returncode}")


def _run_ast_and_codemap_step(
    root: Path,
    *,
    with_mypy_cli: bool,
    git_base_ref: str = guard.DEFAULT_GIT_BASE_REF,
) -> list[StepResult]:
    results: list[StepResult] = []
    t0 = time.perf_counter()
    modules, metrics = guard.scan_repo(root)
    baseline = guard.load_baseline(root / "scripts" / "arch_baseline.json")
    report = guard.evaluate_guard(
        root,
        baseline,
        with_mypy_cli=with_mypy_cli,
        strict_stale=True,
        git_base_ref=git_base_ref,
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


_ASSET_REF_RE = re.compile(r"""(?:src|href)=["'](/assets/[^"']+)["']""")


def _resolve_npm_cmd() -> list[str] | None:
    npm_bin = shutil.which("npm.cmd") or shutil.which("npm")
    return [npm_bin] if npm_bin else None


def compute_web_source_hash(root: Path) -> str:
    """Compute a deterministic LF-normalized SHA-256 over web frontend build inputs."""
    web_root = root / "web"
    rel_files: list[str] = []
    for name in ("index.html", "package.json", "vite.config.ts"):
        if (web_root / name).is_file():
            rel_files.append(name)
    web_src = web_root / "src"
    if web_src.is_dir():
        for path in web_src.rglob("*"):
            if not path.is_file() or path.suffix not in (".ts", ".tsx", ".css"):
                continue
            rel = path.relative_to(web_root).as_posix()
            if "__tests__" in Path(rel).parts or rel.endswith((".test.ts", ".test.tsx")):
                continue
            rel_files.append(rel)
    rel_files.sort()
    hasher = hashlib.sha256()
    for rel in rel_files:
        raw_text = (web_root / rel).read_text(encoding="utf-8").replace("\r\n", "\n")
        hasher.update(rel.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(raw_text.encode("utf-8"))
        hasher.update(b"\x00")
    return hasher.hexdigest()


def check_web_static_freshness(root: Path) -> tuple[bool, str]:
    """Verify src/penna/web/static/ assets exist and match the current web/ source hash."""
    web_src = root / "web" / "src"
    if not web_src.is_dir():
        return True, "OK (no web/src directory)"
    static_dir = root / "src" / "penna" / "web" / "static"
    index_html = static_dir / "index.html"
    if not index_html.is_file():
        return False, "MISSING src/penna/web/static/index.html (run 'npm --prefix web run build')"
    html_text = index_html.read_text(encoding="utf-8")
    refs = _ASSET_REF_RE.findall(html_text)
    if not refs:
        return False, "INVALID src/penna/web/static/index.html (no /assets/ references found)"
    for ref in refs:
        asset_path = static_dir / ref.lstrip("/")
        if not asset_path.is_file() or asset_path.stat().st_size == 0:
            return False, f"MISSING asset src/penna/web/static{ref} (run 'npm --prefix web run build')"
    stamp_path = static_dir / "build-hash.txt"
    expected = compute_web_source_hash(root)
    if not stamp_path.is_file():
        return False, "MISSING src/penna/web/static/build-hash.txt (run 'npm --prefix web run build')"
    actual = stamp_path.read_text(encoding="utf-8").strip()
    if actual != expected:
        return (
            False,
            f"STALE src/penna/web/static/ (stamp {actual[:12]} != source {expected[:12]}; "
            "run 'npm --prefix web run build')",
        )
    return True, f"OK ({len(refs)} assets, hash={expected[:12]})"


def _web_src_dirty(root: Path) -> bool:
    if not (root / ".git").exists():
        return False
    git_bin = shutil.which("git")
    if not git_bin:
        return False
    proc = subprocess.run(
        [git_bin, "status", "--porcelain", "--", "web/src"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _run_web_steps(root: Path, *, tier: str) -> list[StepResult]:
    web_dir = root / "web"
    if not (web_dir / "package.json").is_file():
        return []
    results: list[StepResult] = []
    node_modules_ok = (web_dir / "node_modules").is_dir()
    npm_cmd = _resolve_npm_cmd()

    if node_modules_ok and npm_cmd is not None:
        results.append(
            _run_step("web-typecheck", [*npm_cmd, "--prefix", "web", "run", "typecheck"], cwd=root)
        )
        if tier in ("precommit", "full"):
            results.append(_run_step("web-test", [*npm_cmd, "--prefix", "web", "test"], cwd=root))
    else:
        reason = "web/node_modules missing" if not node_modules_ok else "npm not found on PATH"
        if _web_src_dirty(root):
            results.append(
                StepResult(
                    name="web-typecheck",
                    ok=False,
                    elapsed_s=0.0,
                    detail=f"FAILED ({reason} while web/src/ has uncommitted edits; run 'npm --prefix web ci' or pass --skip-web)",
                )
            )
        else:
            results.append(
                StepResult(
                    name="web-typecheck",
                    ok=True,
                    elapsed_s=0.0,
                    detail=f"OK (skipped: {reason}; web/src clean)",
                )
            )

    if tier in ("precommit", "full"):
        t0 = time.perf_counter()
        ok_static, detail_static = check_web_static_freshness(root)
        results.append(
            StepResult(
                name="web-static-freshness",
                ok=ok_static,
                elapsed_s=time.perf_counter() - t0,
                detail=detail_static,
            )
        )
    return results


def run_tier(
    root: Path,
    tier: str,
    *,
    with_testmon: bool = False,
    skip_pytest: bool = False,
    skip_web: bool = False,
    timing_runs: int = 5,
    git_base_ref: str = guard.DEFAULT_GIT_BASE_REF,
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

    # 2. Single-pass AST guard + CODEMAP freshness (+ CLI mypy ratchet in precommit/full)
    results.extend(
        _run_ast_and_codemap_step(
            root,
            with_mypy_cli=(tier in ("precommit", "full")),
            git_base_ref=git_base_ref,
        )
    )

    # 3. Strict mypy on all 11 clean subpackages + package root (from pyproject.toml)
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

    # 4. Startup & eager-loading checks (Tier 1 deterministic, Tier 2 timing) + harness audit (H1-H11)
    if tier == "precommit":
        results.append(_run_startup_step(root, mode="deterministic", runs=timing_runs))
        results.append(_run_harness_audit_step(root, fast=True))
    elif tier == "full":
        results.append(_run_startup_step(root, mode="timing", runs=timing_runs))
        results.append(_run_harness_audit_step(root, fast=False))

    # 4.5. Web Studio frontend checks (typecheck, vitest, static bundle freshness)
    if not skip_web:
        results.extend(_run_web_steps(root, tier=tier))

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
    parser.add_argument("--skip-web", action="store_true", help="Skip web/ frontend typecheck, tests, and static freshness checks")
    parser.add_argument("--runs", type=int, default=5, help="Interleaved runs for Tier 2 startup timing")
    parser.add_argument(
        "--git-base-ref",
        default=guard.DEFAULT_GIT_BASE_REF,
        help="Git base ref for per-file line ceilings (empty string disables git mode)",
    )
    parser.add_argument(
        "--tighten",
        action="store_true",
        help="Regenerate CODEMAP.md and monotonically tighten arch_baseline.json downward",
    )
    args = parser.parse_args(argv)
    root: Path = args.root.resolve()

    if args.tighten:
        rc1 = codemap.main(["--root", str(root)])
        rc2 = guard.main(
            [
                "--root",
                str(root),
                "--baseline",
                str(root / "scripts" / "arch_baseline.json"),
                "--tighten",
                "--with-mypy-cli",
                "--git-base-ref",
                args.git_base_ref,
            ]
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
        skip_web=args.skip_web,
        timing_runs=args.runs,
        git_base_ref=args.git_base_ref,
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
