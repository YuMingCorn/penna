"""Deterministic harness audit encoding recurring CI, WAL, trace, TUI, and test-hygiene failure modes.

Checks H1-H7 turn concrete regressions caught during PR #18 and PR #20 into fast, rerunnable probes:
  H1  wal-first-write        Fresh Session.append() creates .jsonl synchronously inside an event loop.
  H2  trace-seq-reconcile    Trace batched writes stay monotonic and gap-free across external appends.
  H3  tui-redraw-quiescence  FullScreen emits 0 redraws on non-live modal panels and F2 select mode.
  H4  render-cache-decouple  ActivityPanel 500KB detail render reuses cached Fragments without O(N) churn.
  H5  ci-budget-sharding     CI job count <= 20, E2E shards balanced, benchmark pytest disables heavy plugins.
  H6  test-determinism       Tests avoid unguarded <50ms CI timers and scalar-mtime tie-break sorts.
  H7  cross-os-ci-hygiene    Workflow YAML valid, Windows pytest avoids Git Bash, TUI restores CTRL_C_EVENT, install.ps1 avoids Get-FileHash.

Usage:
    uv run python scripts/harness_audit.py [--fast] [--json] [--root PATH]
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

MAX_CI_CONCURRENT_JOBS = 20
MAX_E2E_SHARD_IMBALANCE = 1.35
TIGHT_WALL_CLOCK_MS = 100.0
TIGHT_TIMING_VARS: tuple[str, ...] = (
    "elapsed_ms",
    "duration_ms",
    "latency_ms",
    "cpu_ms",
    "ttfp_ms",
)


@dataclass(frozen=True)
class AuditFinding:
    check_id: str
    severity: Literal["error", "warn"]
    location: str
    message: str


@dataclass(frozen=True)
class CheckResult:
    check_id: str
    title: str
    ok: bool
    elapsed_s: float
    detail: str
    findings: tuple[AuditFinding, ...] = ()


def check_h1_wal_first_write() -> CheckResult:
    """H1: Fresh Session.append() inside a running loop must materialize .jsonl before returning."""
    from penna.context.session import Session, sessions_dir

    t0 = time.perf_counter()
    findings: list[AuditFinding] = []

    async def _probe() -> None:
        with tempfile.TemporaryDirectory(prefix="penna-audit-h1-") as td:
            root = Path(td)
            s = Session(sessions_dir(root) / "h1-durability.jsonl")
            try:
                s.append({"role": "user", "content": "first-turn"})
                if not s.path.is_file():
                    findings.append(
                        AuditFinding(
                            "H1",
                            "error",
                            "src/penna/context/session.py",
                            "First Session.append() inside running loop returned before creating .jsonl file on disk.",
                        )
                    )
                    return
                lines = [ln for ln in s.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if not lines:
                    findings.append(
                        AuditFinding(
                            "H1",
                            "error",
                            "src/penna/context/session.py",
                            "First Session.append() created an empty .jsonl file instead of committing record 1.",
                        )
                    )
                s.append({"role": "assistant", "content": "second-turn"})
            finally:
                s.close()

    asyncio.run(_probe())
    dt = time.perf_counter() - t0
    ok = not findings
    return CheckResult(
        "H1",
        "wal-first-write",
        ok,
        dt,
        "OK (first append created .jsonl synchronously inside event loop)" if ok else findings[0].message,
        tuple(findings),
    )


def check_h2_trace_seq_reconciliation() -> CheckResult:
    """H2: Trace batched writes stay monotonic and gap-free across external appends and concurrent enqueues."""
    from penna.trace.recorder import Trace, _RecordJob

    t0 = time.perf_counter()
    findings: list[AuditFinding] = []
    with tempfile.TemporaryDirectory(prefix="penna-audit-h2-") as td:
        root = Path(td)
        events_path = root / "events.jsonl"
        events_path.write_text(
            json.dumps({"seq": 10, "ts": 1.0, "type": "obs", "agent": "ext"}) + "\n",
            encoding="utf-8",
        )
        tr = Trace(root)
        try:
            tr._drain_batch([_RecordJob(1, "obs", "outputs/{seq:06d}.txt", {"agent": "lead", "idx": 0}, 1.1)])
            tr._seq = 13
            tr._drain_batch(
                [
                    _RecordJob(2, "obs", "outputs/{seq:06d}.txt", {"agent": "lead", "idx": 1}, 1.2),
                    _RecordJob(12, "obs", "outputs/{seq:06d}.txt", {"agent": "lead", "idx": 2}, 1.3),
                    _RecordJob(13, "obs", "outputs/{seq:06d}.txt", {"agent": "lead", "idx": 3}, 1.4),
                ]
            )
        finally:
            tr.close(timeout=5.0)
        rows = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        seqs = [int(r["seq"]) for r in rows]
        expected_seqs = [10, 11, 12, 13, 14]
        expected_files = [f"outputs/{n:06d}.txt" for n in (11, 12, 13, 14)]
        actual_files = [r.get("file") for r in rows[1:]]
        if seqs != expected_seqs:
            findings.append(
                AuditFinding(
                    "H2",
                    "error",
                    "src/penna/trace/recorder.py",
                    f"Trace seq reconciliation drifted: got {seqs}, expected {expected_seqs}.",
                )
            )
        if actual_files != expected_files:
            findings.append(
                AuditFinding(
                    "H2",
                    "error",
                    "src/penna/trace/recorder.py",
                    f"Trace file_template drifted: got {actual_files}, expected {expected_files}.",
                )
            )

    dt = time.perf_counter() - t0
    ok = not findings
    return CheckResult(
        "H2",
        "trace-seq-reconcile",
        ok,
        dt,
        "OK (seqs=[10..14], file templates aligned)" if ok else findings[0].message,
        tuple(findings),
    )


def check_h3_tui_redraw_quiescence(*, fast: bool = False) -> CheckResult:
    """H3: FullScreen must not spin-redraw when a non-live panel is open or F2 select mode is active."""
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output import DummyOutput
    from rich.text import Text

    from penna.cli.screen.fullscreen import FullScreen

    class _SizedOutput(DummyOutput):
        def get_size(self) -> Size:
            return Size(rows=28, columns=100)

        def encoding(self) -> str:
            return "utf-8"

    class _StaticPanel:
        live = False
        editing = False
        field = Buffer()
        redraw: Callable[[], None] = staticmethod(lambda: None)

        def render(self, width: int, height: int) -> list[tuple[str, str]]:
            return []

    t0 = time.perf_counter()
    findings: list[AuditFinding] = []

    async def _probe() -> None:
        screen = FullScreen(output=_SizedOutput(), mouse=False, guard_s=0.0)
        screen.status_fn = lambda: Text("busy")
        screen.is_idle = lambda: False
        screen._status_drawn = [("", "idle")]

        frames = 0

        def _count_frame() -> None:
            nonlocal frames
            frames += 1

        setattr(screen, "_request_frame", _count_frame)

        # 1. Hidden status bar behind a non-live modal panel must never trigger a redraw.
        screen.panel = _StaticPanel()
        screen._refresh_status(force=True)
        if frames != 0:
            findings.append(
                AuditFinding(
                    "H3",
                    "error",
                    "src/penna/cli/screen/fullscreen.py",
                    f"_refresh_status triggered {frames} redraw(s) while non-live panel hid the status bar.",
                )
            )

        # 2. Live _tick() loop with a non-live panel open must stay completely quiescent.
        if not fast:
            frames = 0
            tick_task = asyncio.create_task(screen._tick())
            try:
                await asyncio.sleep(0.75)
            finally:
                tick_task.cancel()
                try:
                    await tick_task
                except asyncio.CancelledError:
                    pass
            if frames != 0:
                findings.append(
                    AuditFinding(
                        "H3",
                        "error",
                        "src/penna/cli/screen/fullscreen.py",
                        f"_tick() emitted {frames} background redraw(s) in 0.75s with non-live panel open.",
                    )
                )

        # 3. F2 select mode (non-empty status prefix) with unchanged status must emit 0 redraws.
        screen.panel = None
        screen._mouse_enabled = False
        screen._status_fragments()
        frames = 0
        screen._refresh_status(force=True)
        if frames != 0:
            findings.append(
                AuditFinding(
                    "H3",
                    "error",
                    "src/penna/cli/screen/fullscreen.py",
                    f"F2 select-mode status prefix triggered {frames} spurious redraw(s) on unchanged status.",
                )
            )

    asyncio.run(_probe())
    dt = time.perf_counter() - t0
    ok = not findings
    mode_note = "refresh+select-mode" if fast else "refresh+live-tick+select-mode"
    return CheckResult(
        "H3",
        "tui-redraw-quiescence",
        ok,
        dt,
        f"OK (0 spurious redraws across {mode_note})" if ok else findings[0].message,
        tuple(findings),
    )


def check_h4_render_cache_decoupling() -> CheckResult:
    """H4: ActivityPanel 500KB detail render must cache rendered Fragments and reuse them across frames."""
    from penna.cli.panels.activity import ActivityItem, ActivityPanel
    from penna.runtime.subagent.registry import RUNNING

    t0 = time.perf_counter()
    findings: list[AuditFinding] = []
    payload = "\n".join(f"log-line-{i:05d}: {'x' * 36}" for i in range(10_500))
    item = ActivityItem(
        id="bg_audit",
        kind="shell",
        title="bg_audit",
        description="audit",
        status=RUNNING,
        activity="running",
        elapsed_s=1.0,
        stoppable=True,
    )
    panel = ActivityPanel(
        fetch_items=lambda: [item],
        fetch_log=lambda _iid: [payload],
        refresh_interval_s=0.5,
        initial_id="bg_audit",
        initial_subview="detail",
    )
    panel.render(100, 24)
    cache_obj = panel._detail_wrap_cache
    if cache_obj is None:
        findings.append(
            AuditFinding(
                "H4",
                "error",
                "src/penna/cli/panels/activity.py",
                "ActivityPanel._detail_wrap_cache was not populated after initial 500KB render.",
            )
        )
    else:
        cached_payload = cache_obj[4]
        if not cached_payload or not isinstance(cached_payload[0], list):
            findings.append(
                AuditFinding(
                    "H4",
                    "error",
                    "src/penna/cli/panels/activity.py",
                    "ActivityPanel._detail_wrap_cache must store pre-built Fragments (list[Fragments]) to avoid O(N) per-frame rebuilds.",
                )
            )
        t_cached = time.perf_counter()
        for _ in range(9):
            panel.render(100, 24)
        cached_ms = (time.perf_counter() - t_cached) * 1000.0
        if panel._detail_wrap_cache is not cache_obj:
            findings.append(
                AuditFinding(
                    "H4",
                    "error",
                    "src/penna/cli/panels/activity.py",
                    "ActivityPanel._detail_wrap_cache invalidated unexpectedly across unchanged frames.",
                )
            )
        cached_ceiling_ms = 250.0 if os.environ.get("CI") else 100.0
        if cached_ms > cached_ceiling_ms:
            findings.append(
                AuditFinding(
                    "H4",
                    "error",
                    "src/penna/cli/panels/activity.py",
                    f"9 cached ActivityPanel renders took {cached_ms:.1f}ms (> {cached_ceiling_ms:.0f}ms ceiling).",
                )
            )
    dt = time.perf_counter() - t0
    ok = not findings
    return CheckResult(
        "H4",
        "render-cache-decouple",
        ok,
        dt,
        f"OK (500KB cache reused across 10 frames in {dt * 1000:.1f}ms)" if ok else findings[0].message,
        tuple(findings),
    )


def _count_ci_jobs(ci_text: str) -> tuple[int, int]:
    """Parse .github/workflows/ci.yml with stdlib only; return (total_jobs, e2e_shards)."""
    lines = ci_text.splitlines()
    in_jobs = False
    current_job: str | None = None
    in_matrix = False
    matrix_indent = -1
    job_matrices: dict[str, dict[str, int]] = {}
    e2e_shards = 1

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_jobs = stripped == "jobs:"
            current_job = None
            in_matrix = False
            continue
        if not in_jobs:
            continue
        if indent == 2 and stripped.endswith(":"):
            current_job = stripped[:-1]
            job_matrices[current_job] = {}
            in_matrix = False
            continue
        if current_job is None:
            continue
        if stripped == "matrix:":
            in_matrix = True
            matrix_indent = indent
            continue
        if in_matrix:
            if indent <= matrix_indent:
                in_matrix = False
                continue
            m = re.match(r"^([A-Za-z0-9_-]+):\s*\[([^\]]*)\]", stripped)
            if m:
                key = m.group(1)
                items = [x.strip() for x in m.group(2).split(",") if x.strip()]
                job_matrices[current_job][key] = max(1, len(items))
                if current_job == "e2e" and key == "shard":
                    e2e_shards = max(1, len(items))

    total = 0
    for dims in job_matrices.values():
        prod = 1
        for n in dims.values():
            prod *= n
        total += prod
    return total, e2e_shards


def _check_benchmark_pytest_plugins(root: Path) -> list[AuditFinding]:
    """Flag subprocess pytest calls under benchmarks/ that omit -p no:cov or -p no:xdist."""
    findings: list[AuditFinding] = []
    bench_dir = root / "benchmarks"
    if not bench_dir.is_dir():
        return findings
    for path in sorted(bench_dir.rglob("*.py")):
        src = path.read_text(encoding="utf-8", errors="replace")
        if "pytest" not in src or "subprocess" not in src:
            continue
        try:
            tree = ast.parse(src, filename=str(path))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_subproc = (
                isinstance(func, ast.Attribute)
                and func.attr == "run"
                and isinstance(func.value, ast.Name)
                and func.value.id == "subprocess"
            )
            if not is_subproc or not node.args:
                continue
            cmd_node = node.args[0]
            str_lits = [
                elt.value
                for elt in ast.walk(cmd_node)
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
            # Handle command built in a preceding local list variable (e.g., cmd = [...]; subprocess.run(cmd, ...))
            if not str_lits and isinstance(cmd_node, ast.Name):
                str_lits = _collect_local_list_strings(tree, cmd_node.id, node.lineno)
            if "pytest" not in str_lits:
                continue
            missing = [flag for flag in ("no:cov", "no:xdist") if flag not in str_lits]
            if missing:
                rel = path.relative_to(root).as_posix()
                findings.append(
                    AuditFinding(
                        "H5",
                        "error",
                        f"{rel}:{node.lineno}",
                        f"subprocess.run pytest call omits plugin disables {missing} (adds ~10x overhead per task).",
                    )
                )
    return findings


def _collect_local_list_strings(tree: ast.AST, var_name: str, before_line: int) -> list[str]:
    best_line = -1
    best_lits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and node.lineno < before_line:
            if any(isinstance(t, ast.Name) and t.id == var_name for t in node.targets):
                if node.lineno > best_line:
                    best_line = node.lineno
                    best_lits = [
                        elt.value
                        for elt in ast.walk(node.value)
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                    ]
    return best_lits


def check_h5_ci_budget_and_sharding(root: Path) -> CheckResult:
    """H5: Enforce CI concurrency cap (<=20), E2E shard balance, and lean benchmark subprocess pytest."""
    t0 = time.perf_counter()
    findings: list[AuditFinding] = []
    ci_file = root / ".github" / "workflows" / "ci.yml"
    total_jobs = 0
    shard_ratio = 1.0
    e2e_shards = 1

    if ci_file.is_file():
        total_jobs, e2e_shards = _count_ci_jobs(ci_file.read_text(encoding="utf-8"))
        if total_jobs > MAX_CI_CONCURRENT_JOBS:
            findings.append(
                AuditFinding(
                    "H5",
                    "error",
                    ".github/workflows/ci.yml",
                    f"CI defines {total_jobs} concurrent jobs (> {MAX_CI_CONCURRENT_JOBS} GitHub public-repo cap causes queueing).",
                )
            )
    else:
        findings.append(AuditFinding("H5", "warn", ".github/workflows/ci.yml", "Workflow file not found."))

    e2e_dir = root / "tests" / "e2e"
    if e2e_dir.is_dir() and e2e_shards > 1:
        files = sorted(
            e2e_dir.rglob("test_*.py"),
            key=lambda p: (-p.stat().st_size, p.as_posix()),
        )
        bins: list[int] = [0] * e2e_shards
        for p in files:
            idx = min(range(e2e_shards), key=lambda i: bins[i])
            bins[idx] += p.stat().st_size
        min_b = max(1, min(bins))
        shard_ratio = max(bins) / min_b
        if shard_ratio > MAX_E2E_SHARD_IMBALANCE:
            findings.append(
                AuditFinding(
                    "H5",
                    "error",
                    "tests/e2e/",
                    f"E2E {e2e_shards}-shard byte imbalance {shard_ratio:.2f}x exceeds {MAX_E2E_SHARD_IMBALANCE:.2f}x (bins={bins}).",
                )
            )

    findings.extend(_check_benchmark_pytest_plugins(root))
    dt = time.perf_counter() - t0
    ok = not any(f.severity == "error" for f in findings)
    detail = (
        f"OK ({total_jobs}/{MAX_CI_CONCURRENT_JOBS} CI jobs, {e2e_shards} E2E shards ratio={shard_ratio:.2f}x, bench pytest lean)"
        if ok
        else findings[0].message
    )
    return CheckResult("H5", "ci-budget-sharding", ok, dt, detail, tuple(findings))


def _func_uses_ci_env(func: ast.AST) -> bool:
    for node in ast.walk(func):
        if isinstance(node, ast.Constant) and node.value == "CI":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "process_time":
            return True
    return False


def check_h6_test_determinism(root: Path) -> CheckResult:
    """H6: Detect tight unguarded wall-clock budgets and scalar-mtime sorts in tests/."""
    t0 = time.perf_counter()
    findings: list[AuditFinding] = []
    tests_dir = root / "tests"
    files_scanned = 0
    if tests_dir.is_dir():
        for path in sorted(tests_dir.rglob("test_*.py")):
            files_scanned += 1
            src = path.read_text(encoding="utf-8", errors="replace")
            if not any(tok in src for tok in (*TIGHT_TIMING_VARS, "mtime")):
                continue
            try:
                tree = ast.parse(src, filename=str(path))
            except SyntaxError:
                continue
            rel = path.relative_to(root).as_posix()
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if not node.name.startswith("test_"):
                    continue
                has_ci_headroom = _func_uses_ci_env(node)
                for sub in ast.walk(node):
                    # 1. Bare tight timing assert (`<= 100ms`) without CI headroom
                    if isinstance(sub, ast.Assert) and isinstance(sub.test, ast.Compare):
                        left = sub.test.left
                        if (
                            isinstance(left, ast.Name)
                            and left.id in TIGHT_TIMING_VARS
                            and len(sub.test.ops) == 1
                            and isinstance(sub.test.ops[0], (ast.Lt, ast.LtE))
                            and len(sub.test.comparators) == 1
                            and isinstance(sub.test.comparators[0], ast.Constant)
                            and isinstance(sub.test.comparators[0].value, (int, float))
                            and float(sub.test.comparators[0].value) <= TIGHT_WALL_CLOCK_MS
                            and not has_ci_headroom
                        ):
                            findings.append(
                                AuditFinding(
                                    "H6",
                                    "error",
                                    f"{rel}:{sub.lineno}",
                                    f"Bare timing assertion `{left.id} < {sub.test.comparators[0].value}` lacks CI xdist headroom.",
                                )
                            )
                    # 2. `sorted(..., key=lambda x: x.mtime)` returning scalar mtime (OS coarse-mtime tie flake)
                    if (
                        isinstance(sub, ast.Call)
                        and isinstance(sub.func, ast.Name)
                        and sub.func.id == "sorted"
                    ):
                        for kw in sub.keywords:
                            if kw.arg == "key" and isinstance(kw.value, ast.Lambda):
                                body = kw.value.body
                                if isinstance(body, ast.Attribute) and body.attr in ("mtime", "st_mtime"):
                                    findings.append(
                                        AuditFinding(
                                            "H6",
                                            "error",
                                            f"{rel}:{sub.lineno}",
                                            "sorted(..., key=lambda x: x.mtime) without secondary tie-breaker flakes on coarse FS mtimes.",
                                        )
                                    )

    dt = time.perf_counter() - t0
    ok = not any(f.severity == "error" for f in findings)
    return CheckResult(
        "H6",
        "test-determinism",
        ok,
        dt,
        f"OK ({files_scanned} test files clean)" if ok else findings[0].message,
        tuple(findings),
    )


def _check_workflow_yaml_hygiene(root: Path) -> tuple[list[AuditFinding], int]:
    """Validate .github/workflows/*.yml syntax traps (leading '!' YAML tags, tabs, unbalanced expressions, PyYAML)."""
    findings: list[AuditFinding] = []
    wf_dir = root / ".github" / "workflows"
    scanned = 0
    if not wf_dir.is_dir():
        return findings, scanned

    yaml_mod: object | None = None
    try:
        import importlib

        yaml_mod = importlib.import_module("yaml")
    except ImportError:
        yaml_mod = None

    for wf in sorted(list(wf_dir.glob("*.yml")) + list(wf_dir.glob("*.yaml"))):
        scanned += 1
        rel = wf.relative_to(root).as_posix()
        text = wf.read_text(encoding="utf-8", errors="replace")
        for lineno, raw in enumerate(text.splitlines(), start=1):
            leading = raw[: len(raw) - len(raw.lstrip(" \t"))]
            if "\t" in leading:
                findings.append(
                    AuditFinding(
                        "H7",
                        "error",
                        f"{rel}:{lineno}",
                        "YAML indentation contains a tab character (GitHub Actions rejects tabs).",
                    )
                )
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                continue
            m_if = re.match(r"^if:\s*(.+)$", stripped)
            if m_if:
                expr = m_if.group(1).strip()
                if expr.startswith("!"):
                    findings.append(
                        AuditFinding(
                            "H7",
                            "error",
                            f"{rel}:{lineno}",
                            "Unquoted 'if:' expression starting with '!' is parsed as a YAML tag; use '!=' / '||' or wrap in quotes/${{ ... }}.",
                        )
                    )
            if "${{" in stripped or "}}" in stripped:
                if stripped.count("${{") != stripped.count("}}"):
                    findings.append(
                        AuditFinding(
                            "H7",
                            "error",
                            f"{rel}:{lineno}",
                            "Unbalanced '${{' / '}}' GitHub Actions expression delimiters on line.",
                        )
                    )
        if yaml_mod is not None:
            safe_load = getattr(yaml_mod, "safe_load", None)
            if callable(safe_load):
                try:
                    safe_load(text)
                except Exception as exc:
                    findings.append(
                        AuditFinding(
                            "H7",
                            "error",
                            rel,
                            f"YAML parse error: {exc}",
                        )
                    )
    return findings, scanned


def _check_ci_windows_pytest_shell(root: Path) -> list[AuditFinding]:
    """Flag shell: bash on Windows-matrix steps that run 'pytest tests' (Git Bash drops CTRL_C_EVENT)."""
    findings: list[AuditFinding] = []
    ci_file = root / ".github" / "workflows" / "ci.yml"
    if not ci_file.is_file():
        return findings
    lines = ci_file.read_text(encoding="utf-8", errors="replace").splitlines()
    in_jobs = False
    current_job: str | None = None
    job_has_windows = False
    step_shell_bash = False
    step_shell_line = 0
    in_step_run = False
    step_run_indent = -1

    for lineno, raw in enumerate(lines, start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_jobs = stripped == "jobs:"
            current_job = None
            job_has_windows = False
            step_shell_bash = False
            in_step_run = False
            continue
        if not in_jobs:
            continue
        if indent == 2 and stripped.endswith(":"):
            current_job = stripped[:-1]
            job_has_windows = False
            step_shell_bash = False
            in_step_run = False
            continue
        if current_job is None:
            continue
        if "windows-latest" in stripped or "windows-20" in stripped:
            job_has_windows = True
        if stripped.startswith("- "):
            step_shell_bash = False
            step_shell_line = 0
            in_step_run = False
        if re.match(r"^(?:-\s+)?shell:\s*bash\b", stripped):
            step_shell_bash = True
            step_shell_line = lineno
        if re.match(r"^(?:-\s+)?run:\s*", stripped):
            in_step_run = True
            step_run_indent = indent
            if job_has_windows and step_shell_bash and re.search(r"\bpytest\s+tests\b", stripped):
                findings.append(
                    AuditFinding(
                        "H7",
                        "error",
                        f".github/workflows/ci.yml:{step_shell_line or lineno}",
                        "Windows-matrix 'pytest tests' step must not use 'shell: bash' (Git Bash inherits SetConsoleCtrlHandler(NULL, TRUE) and drops ConPTY Ctrl+C).",
                    )
                )
            continue
        if in_step_run:
            if indent <= step_run_indent:
                in_step_run = False
            elif job_has_windows and step_shell_bash and re.search(r"\bpytest\s+tests\b", stripped):
                findings.append(
                    AuditFinding(
                        "H7",
                        "error",
                        f".github/workflows/ci.yml:{step_shell_line or lineno}",
                        "Windows-matrix 'pytest tests' step must not use 'shell: bash' (Git Bash inherits SetConsoleCtrlHandler(NULL, TRUE) and drops ConPTY Ctrl+C).",
                    )
                )
    return findings


def _check_windows_console_ctrl_c_restore(root: Path) -> list[AuditFinding]:
    """Ensure setup_windows_console() re-enables CTRL_C_EVENT via SetConsoleCtrlHandler(None, False)."""
    term_file = root / "src" / "penna" / "cli" / "term.py"
    if not term_file.is_file():
        return []
    src = term_file.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(src, filename=str(term_file))
    except SyntaxError:
        return []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "setup_windows_console":
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "SetConsoleCtrlHandler"
                    and len(sub.args) == 2
                    and isinstance(sub.args[0], ast.Constant)
                    and sub.args[0].value is None
                    and isinstance(sub.args[1], ast.Constant)
                    and sub.args[1].value is False
                ):
                    return []
            return [
                AuditFinding(
                    "H7",
                    "error",
                    f"src/penna/cli/term.py:{node.lineno}",
                    "setup_windows_console() must call SetConsoleCtrlHandler(None, False) so TUI startup Ctrl+C works when launched from Git Bash/MSYS2.",
                )
            ]
    return []


def _check_install_ps1_module_free_hash(root: Path) -> list[AuditFinding]:
    """Forbid Get-FileHash in install.ps1 (breaks under pwsh -> powershell.exe PSModulePath inheritance)."""
    ps1 = root / "install.ps1"
    if not ps1.is_file():
        return []
    findings: list[AuditFinding] = []
    for lineno, raw in enumerate(ps1.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        code = raw.split("#", 1)[0]
        if re.search(r"\bGet-FileHash\b", code, re.IGNORECASE):
            findings.append(
                AuditFinding(
                    "H7",
                    "error",
                    f"install.ps1:{lineno}",
                    "Avoid Get-FileHash in install.ps1 (breaks when Windows PowerShell 5.1 inherits pwsh PSModulePath); use [System.Security.Cryptography.SHA256]::Create().",
                )
            )
    return findings


def check_h7_cross_os_ci_hygiene(root: Path) -> CheckResult:
    """H7: Guard workflow YAML syntax, Windows ConPTY shell/SIGINT hygiene, and PSModulePath-free install.ps1."""
    t0 = time.perf_counter()
    wf_findings, wf_scanned = _check_workflow_yaml_hygiene(root)
    findings: list[AuditFinding] = [
        *wf_findings,
        *_check_ci_windows_pytest_shell(root),
        *_check_windows_console_ctrl_c_restore(root),
        *_check_install_ps1_module_free_hash(root),
    ]
    dt = time.perf_counter() - t0
    ok = not any(f.severity == "error" for f in findings)
    return CheckResult(
        "H7",
        "cross-os-ci-hygiene",
        ok,
        dt,
        f"OK ({wf_scanned} workflow(s), Windows shell/CTRL_C_EVENT, and install.ps1 clean)" if ok else findings[0].message,
        tuple(findings),
    )


def run_audit(root: Path, *, fast: bool = False) -> list[CheckResult]:
    """Run all H1-H7 harness audit checks against `root`."""
    return [
        check_h1_wal_first_write(),
        check_h2_trace_seq_reconciliation(),
        check_h3_tui_redraw_quiescence(fast=fast),
        check_h4_render_cache_decoupling(),
        check_h5_ci_budget_and_sharding(root),
        check_h6_test_determinism(root),
        check_h7_cross_os_ci_hygiene(root),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Penna harness audit checks (H1-H7).")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root path")
    parser.add_argument("--fast", action="store_true", help="Skip 0.75s live _tick() sleep (for precommit)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")
    args = parser.parse_args(argv)
    root = args.root.resolve()

    t0 = time.perf_counter()
    results = run_audit(root, fast=args.fast)
    total_s = time.perf_counter() - t0
    failed = [r for r in results if not r.ok]

    if args.as_json:
        payload = {
            "ok": not failed,
            "elapsed_s": round(total_s, 3),
            "checks": [asdict(r) for r in results],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        mode = "fast" if args.fast else "full"
        print(f"=== penna harness-audit ({mode}, {total_s:.2f}s) ===")
        for r in results:
            status = "PASS" if r.ok else "FAIL"
            print(f"  [{status}] {r.check_id} {r.title:22s} ({r.elapsed_s * 1000:5.1f}ms)  {r.detail}")
            for f in r.findings:
                print(f"         [{f.severity}] {f.location}: {f.message}")

    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
