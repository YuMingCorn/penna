"""Deterministic harness audit encoding recurring CI, WAL, trace, TUI, and test-hygiene failure modes.

Checks H1-H8 turn concrete regressions caught during PR #18, PR #20, PR #30, and PR #44 into fast, rerunnable probes:
  H1  wal-first-write        Fresh Session.append() creates .jsonl synchronously inside an event loop.
  H2  trace-seq-reconcile    Trace batched writes stay monotonic and gap-free across external appends.
  H3  tui-redraw-quiescence  FullScreen emits 0 redraws on non-live modal panels and F2 select mode.
  H4  render-cache-decouple  ActivityPanel 500KB detail render reuses cached Fragments without O(N) churn.
  H5  ci-budget-sharding     CI job count <= 20, E2E shards balanced, benchmark pytest disables heavy plugins.
  H6  test-determinism       Tests avoid unguarded <100ms CI timers, <250ms unguarded CI wall-clock budgets, scalar-mtime sorts, high-example subprocess Hypothesis tests, shared .mypy_cache calls, and float-subtraction TTL checks.
  H7  cross-os-ci-hygiene    Workflow YAML valid, Windows pytest avoids Git Bash, TUI restores CTRL_C_EVENT, install.ps1 avoids Get-FileHash, CheckpointManager enables git core.longpaths, subprocess text=True calls pass explicit encoding=, POSIX PTY attaches TIOCSCTTY, and POSIX kill(pid, 0) loops reap with waitpid(WNOHANG).
  H8  lazy-barrel-isolation  src/penna/tools/__init__.py stays lazy and penna.cli.completion avoids heavy tool/memory/httpx imports.

Usage:
    uv run python scripts/harness_audit.py [--fast] [--json] [--check-rulesets] [--root PATH]
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import itertools
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

MAX_CI_CONCURRENT_JOBS = 20
MAX_E2E_SHARD_IMBALANCE = 1.35
MAX_SUBPROCESS_HYPOTHESIS_EXAMPLES = 15
DEFAULT_HYPOTHESIS_EXAMPLES = 100
TIGHT_WALL_CLOCK_MS = 100.0
MIN_CI_WALL_CLOCK_MS = 250.0
WALL_CLOCK_TIMING_VARS: tuple[str, ...] = (
    "elapsed_ms",
    "duration_ms",
    "latency_ms",
    "ttfp_ms",
)
CPU_TIMING_VARS: tuple[str, ...] = ("cpu_ms",)
TIGHT_TIMING_VARS: tuple[str, ...] = (*WALL_CLOCK_TIMING_VARS, *CPU_TIMING_VARS)
SUBPROCESS_TEXT_FUNCS: tuple[str, ...] = ("run", "check_output", "check_call", "Popen")
TTL_DEADLINE_CONSTS: tuple[str, ...] = (
    "DONE_VISIBLE_S",
    "DONE_FADE_S",
    "SYSTEM_DONE_VISIBLE_S",
)
COMPLETION_FORBIDDEN_IMPORTS: tuple[str, ...] = (
    "penna.tools.files.edit",
    "penna.tools.files.read",
    "penna.tools.notebook",
    "penna.tools.archive",
    "penna.context.memory.store",
    "httpx",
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


def _strip_yaml_scalar(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        return val[1:-1]
    return val


def _parse_ci_job_matrices(ci_text: str) -> dict[str, dict[str, list[str]]]:
    """Parse .github/workflows/ci.yml jobs and matrix lists with stdlib only."""
    lines = ci_text.splitlines()
    in_jobs = False
    current_job: str | None = None
    in_matrix = False
    matrix_indent = -1
    skip_sub_indent: int | None = None
    job_matrices: dict[str, dict[str, list[str]]] = {}

    for raw in lines:
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_jobs = stripped == "jobs:"
            current_job = None
            in_matrix = False
            skip_sub_indent = None
            continue
        if not in_jobs:
            continue
        if indent == 2 and stripped.endswith(":"):
            current_job = stripped[:-1]
            job_matrices[current_job] = {}
            in_matrix = False
            skip_sub_indent = None
            continue
        if current_job is None:
            continue
        if stripped == "matrix:":
            in_matrix = True
            matrix_indent = indent
            skip_sub_indent = None
            continue
        if in_matrix:
            if indent <= matrix_indent:
                in_matrix = False
                skip_sub_indent = None
                continue
            if skip_sub_indent is not None:
                if indent > skip_sub_indent:
                    continue
                skip_sub_indent = None
            if stripped in ("include:", "exclude:"):
                skip_sub_indent = indent
                continue
            m = re.match(r"^([A-Za-z0-9_-]+):\s*\[([^\]]*)\]", stripped)
            if m:
                key = m.group(1)
                items = [_strip_yaml_scalar(x) for x in m.group(2).split(",") if x.strip()]
                job_matrices[current_job][key] = items
    return job_matrices


def expected_ci_check_names(ci_yml_text: str) -> set[str]:
    """Compute all GitHub check-run names emitted by .github/workflows/ci.yml."""
    job_matrices = _parse_ci_job_matrices(ci_yml_text)
    names: set[str] = set()
    for job_id, dims in job_matrices.items():
        if not dims:
            names.add(job_id)
            continue
        non_empty = [vals for vals in dims.values() if vals]
        if not non_empty:
            names.add(job_id)
            continue
        for combo in itertools.product(*non_empty):
            names.add(f"{job_id} ({', '.join(combo)})")
    return names


def find_orphaned_required_checks(ci_yml_text: str, required_names: Iterable[str]) -> list[str]:
    """Return sorted required check names not emitted by .github/workflows/ci.yml."""
    expected = expected_ci_check_names(ci_yml_text)
    return sorted({name for name in required_names if name not in expected})


def _count_ci_jobs(ci_text: str) -> tuple[int, int]:
    """Parse .github/workflows/ci.yml with stdlib only; return (total_jobs, e2e_shards)."""
    job_matrices = _parse_ci_job_matrices(ci_text)
    e2e_shards = max(1, len(job_matrices.get("e2e", {}).get("shard", [])))
    total = 0
    for dims in job_matrices.values():
        prod = 1
        for vals in dims.values():
            prod *= max(1, len(vals))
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


def _expr_is_ci_check(node: ast.AST) -> bool:
    return any(isinstance(sub, ast.Constant) and sub.value == "CI" for sub in ast.walk(node))


def _expr_is_xdist_check(node: ast.AST) -> bool:
    return any(
        isinstance(sub, ast.Constant) and sub.value == "PYTEST_XDIST_WORKER"
        for sub in ast.walk(node)
    )


def _is_negated_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return True
    if (
        isinstance(test, ast.Compare)
        and len(test.ops) == 1
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
    ):
        op = test.ops[0]
        val = test.comparators[0].value
        if isinstance(op, ast.Is) and val is None:
            return True
        if isinstance(op, ast.Eq) and val in (None, "", False):
            return True
    return False


def _numeric_const(node: ast.AST) -> float | None:
    if (
        isinstance(node, ast.Constant)
        and isinstance(node.value, (int, float))
        and not isinstance(node.value, bool)
    ):
        return float(node.value)
    return None


def _resolve_effective_ci_budget(expr: ast.expr, bindings: dict[str, float]) -> float | None:
    const_val = _numeric_const(expr)
    if const_val is not None:
        return const_val
    if isinstance(expr, ast.Name):
        return bindings.get(expr.id)
    if isinstance(expr, ast.IfExp):
        body_val = _resolve_effective_ci_budget(expr.body, bindings)
        orelse_val = _resolve_effective_ci_budget(expr.orelse, bindings)
        if _expr_is_ci_check(expr.test):
            return orelse_val if _is_negated_guard(expr.test) else body_val
        if body_val is not None and orelse_val is not None:
            return max(body_val, orelse_val)
    return None


def _collect_stmt_budgets(stmts: list[ast.stmt], bindings: dict[str, float]) -> None:
    for stmt in stmts:
        if isinstance(stmt, ast.Assign):
            val = _resolve_effective_ci_budget(stmt.value, bindings)
            if val is not None:
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        bindings[target.id] = val
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            val = _resolve_effective_ci_budget(stmt.value, bindings)
            if val is not None and isinstance(stmt.target, ast.Name):
                bindings[stmt.target.id] = val
        elif isinstance(stmt, ast.If):
            if _expr_is_ci_check(stmt.test):
                if _is_negated_guard(stmt.test):
                    _collect_stmt_budgets(stmt.body, bindings)
                    _collect_stmt_budgets(stmt.orelse, bindings)
                else:
                    _collect_stmt_budgets(stmt.orelse, bindings)
                    _collect_stmt_budgets(stmt.body, bindings)
            else:
                _collect_stmt_budgets(stmt.body, bindings)
                _collect_stmt_budgets(stmt.orelse, bindings)
        elif isinstance(stmt, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)):
            _collect_stmt_budgets(stmt.body, bindings)
            if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                _collect_stmt_budgets(stmt.orelse, bindings)
        elif isinstance(stmt, ast.Try):
            _collect_stmt_budgets(stmt.body, bindings)
            for handler in stmt.handlers:
                _collect_stmt_budgets(handler.body, bindings)
            _collect_stmt_budgets(stmt.orelse, bindings)
            _collect_stmt_budgets(stmt.finalbody, bindings)


def _iter_test_asserts(stmts: list[ast.stmt], *, xdist_guarded: bool = False) -> list[tuple[ast.Assert, bool]]:
    out: list[tuple[ast.Assert, bool]] = []
    for stmt in stmts:
        if isinstance(stmt, ast.Assert):
            out.append((stmt, xdist_guarded))
        elif isinstance(stmt, ast.If):
            body_guarded = xdist_guarded
            else_guarded = xdist_guarded
            if _expr_is_xdist_check(stmt.test):
                if _is_negated_guard(stmt.test):
                    body_guarded = True
                else:
                    else_guarded = True
            out.extend(_iter_test_asserts(stmt.body, xdist_guarded=body_guarded))
            out.extend(_iter_test_asserts(stmt.orelse, xdist_guarded=else_guarded))
        elif isinstance(stmt, (ast.With, ast.AsyncWith, ast.For, ast.AsyncFor, ast.While)):
            out.extend(_iter_test_asserts(stmt.body, xdist_guarded=xdist_guarded))
            if isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                out.extend(_iter_test_asserts(stmt.orelse, xdist_guarded=xdist_guarded))
        elif isinstance(stmt, ast.Try):
            out.extend(_iter_test_asserts(stmt.body, xdist_guarded=xdist_guarded))
            for handler in stmt.handlers:
                out.extend(_iter_test_asserts(handler.body, xdist_guarded=xdist_guarded))
            out.extend(_iter_test_asserts(stmt.orelse, xdist_guarded=xdist_guarded))
            out.extend(_iter_test_asserts(stmt.finalbody, xdist_guarded=xdist_guarded))
    return out


def _extract_settings_max_examples(call: ast.Call, aliases: dict[str, int]) -> int | None:
    for kw in call.keywords:
        if kw.arg == "max_examples" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, int):
            return kw.value.value
    if call.args and isinstance(call.args[0], ast.Name) and call.args[0].id in aliases:
        return aliases[call.args[0].id]
    return None


def _collect_hypothesis_settings_aliases(tree: ast.Module) -> dict[str, int]:
    aliases: dict[str, int] = {}
    for stmt in tree.body:
        if not isinstance(stmt, ast.Assign) or not isinstance(stmt.value, ast.Call):
            continue
        func = stmt.value.func
        func_name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if func_name not in ("settings", "h_settings"):
            continue
        examples = _extract_settings_max_examples(stmt.value, aliases)
        if examples is None:
            continue
        for target in stmt.targets:
            if isinstance(target, ast.Name):
                aliases[target.id] = examples
    return aliases


def _decorator_is_given(dec: ast.expr) -> bool:
    if isinstance(dec, ast.Call):
        func = dec.func
        return (isinstance(func, ast.Name) and func.id == "given") or (
            isinstance(func, ast.Attribute) and func.attr == "given"
        )
    return False


def _effective_hypothesis_examples(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    aliases: dict[str, int],
) -> int:
    for dec in node.decorator_list:
        if isinstance(dec, ast.Name) and dec.id in aliases:
            return aliases[dec.id]
        if isinstance(dec, ast.Call):
            func = dec.func
            func_name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            if func_name in ("settings", "h_settings"):
                val = _extract_settings_max_examples(dec, aliases)
                if val is not None:
                    return val
            if func_name == "props" and dec.args:
                if isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, int):
                    return dec.args[0].value
    return DEFAULT_HYPOTHESIS_EXAMPLES


def _func_invokes_heavy_subprocess(func: ast.AST) -> bool:
    for sub in ast.walk(func):
        if not isinstance(sub, ast.Call):
            continue
        f = sub.func
        if isinstance(f, ast.Name) and f.id == "CheckpointManager":
            return True
        if (
            isinstance(f, ast.Attribute)
            and f.attr in ("run", "check_output", "check_call", "Popen")
            and isinstance(f.value, ast.Name)
            and f.value.id == "subprocess"
        ):
            return True
    return False


def _extract_cmd_strings(node: ast.AST) -> list[str]:
    if not isinstance(node, (ast.List, ast.Tuple)):
        return []
    out: list[str] = []
    for elt in node.elts:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            out.append(elt.value)
        elif isinstance(elt, ast.JoinedStr):
            parts = [v.value for v in elt.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
            if parts:
                out.append("".join(parts))
    return out


def _check_test_mypy_cache_isolation(tree: ast.AST, rel: str) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr in ("run", "check_output", "check_call", "Popen")
            and isinstance(func.value, ast.Name)
            and func.value.id == "subprocess"
        ):
            continue
        cmd_strings = _extract_cmd_strings(node.args[0])
        if "mypy" not in cmd_strings:
            continue
        has_isolation = any(
            tok in ("--cache-dir", "--no-incremental") or tok.startswith("--cache-dir=")
            for tok in cmd_strings
        )
        if not has_isolation:
            findings.append(
                AuditFinding(
                    "H6",
                    "error",
                    f"{rel}:{node.lineno}",
                    "subprocess mypy call in tests/ must pass --cache-dir or --no-incremental to prevent xdist .mypy_cache corruption.",
                )
            )
    return findings


def _ttl_const_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name) and node.id in TTL_DEADLINE_CONSTS:
        return node.id
    if isinstance(node, ast.Attribute) and node.attr in TTL_DEADLINE_CONSTS:
        return node.attr
    return None


def _check_ttl_float_subtraction(root: Path) -> list[AuditFinding]:
    findings: list[AuditFinding] = []
    src_dir = root / "src" / "penna"
    if not src_dir.is_dir():
        return findings
    for path in sorted(src_dir.rglob("*.py")):
        src = path.read_text(encoding="utf-8", errors="replace")
        if not any(const in src for const in TTL_DEADLINE_CONSTS):
            continue
        try:
            tree = ast.parse(src, filename=str(path))
        except SyntaxError:
            continue
        rel = path.relative_to(root).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare) or len(node.ops) != 1 or len(node.comparators) != 1:
                continue
            left, right = node.left, node.comparators[0]
            const_name: str | None = None
            if isinstance(left, ast.BinOp) and isinstance(left.op, ast.Sub):
                const_name = _ttl_const_name(right)
            elif isinstance(right, ast.BinOp) and isinstance(right.op, ast.Sub):
                const_name = _ttl_const_name(left)
            if const_name is not None:
                findings.append(
                    AuditFinding(
                        "H6",
                        "error",
                        f"{rel}:{node.lineno}",
                        f"Compare against `{const_name}` as `now >= start + {const_name}` instead of subtracting timestamps (avoids IEEE 754 rounding across power-of-2 boundaries).",
                    )
                )
    return findings


def check_h6_test_determinism(root: Path) -> CheckResult:
    """H6: Detect tight unguarded wall-clock budgets, scalar-mtime sorts, subprocess Hypothesis tests, shared mypy caches, and float-subtraction TTL checks."""
    t0 = time.perf_counter()
    findings: list[AuditFinding] = []
    tests_dir = root / "tests"
    files_scanned = 0
    if tests_dir.is_dir():
        for path in sorted(tests_dir.rglob("test_*.py")):
            files_scanned += 1
            src = path.read_text(encoding="utf-8", errors="replace")
            if not any(tok in src for tok in (*TIGHT_TIMING_VARS, "mtime", "@given", "hypothesis", "mypy")):
                continue
            try:
                tree = ast.parse(src, filename=str(path))
            except SyntaxError:
                continue
            rel = path.relative_to(root).as_posix()
            findings.extend(_check_test_mypy_cache_isolation(tree, rel))
            settings_aliases = _collect_hypothesis_settings_aliases(tree)
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if not node.name.startswith("test_"):
                    continue
                has_ci_headroom = _func_uses_ci_env(node)
                budget_bindings: dict[str, float] = {}
                _collect_stmt_budgets(node.body, budget_bindings)
                if any(_decorator_is_given(d) for d in node.decorator_list) and _func_invokes_heavy_subprocess(node):
                    max_ex = _effective_hypothesis_examples(node, settings_aliases)
                    if max_ex > MAX_SUBPROCESS_HYPOTHESIS_EXAMPLES:
                        findings.append(
                            AuditFinding(
                                "H6",
                                "error",
                                f"{rel}:{node.lineno}",
                                f"Subprocess-heavy Hypothesis test `{node.name}` uses max_examples={max_ex} (> {MAX_SUBPROCESS_HYPOTHESIS_EXAMPLES}), risking 60s faulthandler_timeout on Windows CI.",
                            )
                        )
                # 1. Bare tight timing asserts (`<= 100ms` without CI headroom) and unguarded CI wall-clock budgets `< 250ms`
                for sub_assert, is_xdist_guarded in _iter_test_asserts(node.body):
                    if not isinstance(sub_assert.test, ast.Compare):
                        continue
                    left = sub_assert.test.left
                    if not (
                        isinstance(left, ast.Name)
                        and left.id in TIGHT_TIMING_VARS
                        and len(sub_assert.test.ops) == 1
                        and isinstance(sub_assert.test.ops[0], (ast.Lt, ast.LtE))
                        and len(sub_assert.test.comparators) == 1
                    ):
                        continue
                    rhs = sub_assert.test.comparators[0]
                    ci_budget = _resolve_effective_ci_budget(rhs, budget_bindings)
                    if ci_budget is None:
                        continue
                    rhs_const = _numeric_const(rhs)
                    if left.id in WALL_CLOCK_TIMING_VARS:
                        if is_xdist_guarded:
                            continue
                        if ci_budget <= TIGHT_WALL_CLOCK_MS and not has_ci_headroom:
                            rhs_label = str(rhs.value) if isinstance(rhs, ast.Constant) else f"{ci_budget:g}"
                            findings.append(
                                AuditFinding(
                                    "H6",
                                    "error",
                                    f"{rel}:{sub_assert.lineno}",
                                    f"Bare timing assertion `{left.id} < {rhs_label}` lacks CI xdist headroom.",
                                )
                            )
                        elif ci_budget < MIN_CI_WALL_CLOCK_MS:
                            findings.append(
                                AuditFinding(
                                    "H6",
                                    "error",
                                    f"{rel}:{sub_assert.lineno}",
                                    f"Unguarded wall-clock assertion `{left.id} < {ci_budget:g}ms` (< {MIN_CI_WALL_CLOCK_MS:g}ms CI floor) flakes under CI xdist preemption; assert CPU time via time.thread_time() or guard with PYTEST_XDIST_WORKER.",
                                )
                            )
                    elif left.id in CPU_TIMING_VARS and rhs_const is not None and ci_budget <= TIGHT_WALL_CLOCK_MS and not has_ci_headroom:
                        rhs_label = str(rhs.value) if isinstance(rhs, ast.Constant) else f"{ci_budget:g}"
                        findings.append(
                            AuditFinding(
                                "H6",
                                "error",
                                f"{rel}:{sub_assert.lineno}",
                                f"Bare timing assertion `{left.id} < {rhs_label}` lacks CI xdist headroom.",
                            )
                        )
                for sub in ast.walk(node):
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

    findings.extend(_check_ttl_float_subtraction(root))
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


def _check_checkpoint_git_longpaths(root: Path) -> list[AuditFinding]:
    """Ensure CheckpointManager._git() enables core.longpaths=true for Windows >260-char paths."""
    cp_file = root / "src" / "penna" / "permission" / "checkpoint.py"
    if not cp_file.is_file():
        return []
    src = cp_file.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(src, filename=str(cp_file))
    except SyntaxError:
        return []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "CheckpointManager":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == "_git":
                    str_lits = {
                        sub.value
                        for sub in ast.walk(item)
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
                    }
                    if "-c" in str_lits and "core.longpaths=true" in str_lits:
                        return []
                    return [
                        AuditFinding(
                            "H7",
                            "error",
                            f"src/penna/permission/checkpoint.py:{item.lineno}",
                            "CheckpointManager._git() must pass '-c', 'core.longpaths=true' so Windows repos with >260-char paths do not fail snapshot().",
                        )
                    ]
    return []


def _check_subprocess_explicit_encoding(root: Path) -> list[AuditFinding]:
    """Require explicit encoding= on subprocess.{run,check_output,check_call,Popen}(..., text=True) calls."""
    findings: list[AuditFinding] = []
    scan_roots = (root / "src" / "penna", root / "tests", root / "scripts")
    for scan_dir in scan_roots:
        if not scan_dir.is_dir():
            continue
        for path in sorted(scan_dir.rglob("*.py")):
            src = path.read_text(encoding="utf-8", errors="replace")
            if "subprocess" not in src or ("text" not in src and "universal_newlines" not in src):
                continue
            try:
                tree = ast.parse(src, filename=str(path))
            except SyntaxError:
                continue
            imported_direct: dict[str, str] = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "subprocess":
                    for alias in node.names:
                        if alias.name in SUBPROCESS_TEXT_FUNCS:
                            imported_direct[alias.asname or alias.name] = alias.name
            rel = path.relative_to(root).as_posix()
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                method: str | None = None
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr in SUBPROCESS_TEXT_FUNCS
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "subprocess"
                ):
                    method = node.func.attr
                elif isinstance(node.func, ast.Name) and node.func.id in imported_direct:
                    method = imported_direct[node.func.id]
                if method is None:
                    continue
                kw_map = {kw.arg: kw.value for kw in node.keywords if kw.arg is not None}
                text_expr = kw_map.get("text") or kw_map.get("universal_newlines")
                if text_expr is None:
                    continue
                if isinstance(text_expr, ast.Constant) and text_expr.value is False:
                    continue
                enc_expr = kw_map.get("encoding")
                if enc_expr is None or (isinstance(enc_expr, ast.Constant) and enc_expr.value is None):
                    findings.append(
                        AuditFinding(
                            "H7",
                            "error",
                            f"{rel}:{node.lineno}",
                            f"subprocess.{method}(..., text=True) omits encoding='utf-8' (crashes with UnicodeDecodeError on Windows cp1252 when child output contains UTF-8).",
                        )
                    )
    return findings


def _is_raw_argv_expr(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Name) and expr.id == "argv":
        return True
    if (
        isinstance(expr, ast.Call)
        and isinstance(expr.func, ast.Name)
        and expr.func.id in ("list", "tuple")
        and len(expr.args) == 1
        and isinstance(expr.args[0], ast.Name)
        and expr.args[0].id == "argv"
    ):
        return True
    return False


def _resolve_local_assigned_expr(
    func_node: ast.AST,
    var_name: str,
    before_line: int,
) -> ast.expr | None:
    best_line = -1
    best_expr: ast.expr | None = None
    for sub in ast.walk(func_node):
        if isinstance(sub, ast.Assign) and sub.lineno < before_line:
            if any(isinstance(t, ast.Name) and t.id == var_name for t in sub.targets):
                if sub.lineno > best_line:
                    best_line = sub.lineno
                    best_expr = sub.value
    return best_expr


def _check_posix_pty_ctty(root: Path) -> list[AuditFinding]:
    """Ensure _PosixPtyBackend attaches a controlling terminal (TIOCSCTTY) when start_new_session=True."""
    driver_file = root / "tests" / "terminal" / "driver.py"
    if not driver_file.is_file():
        return []
    src = driver_file.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(src, filename=str(driver_file))
    except SyntaxError:
        return []
    has_tiocsctty = any(
        (isinstance(n, ast.Constant) and isinstance(n.value, str) and "TIOCSCTTY" in n.value)
        or (isinstance(n, ast.Name) and n.id == "TIOCSCTTY")
        or (isinstance(n, ast.Attribute) and n.attr == "TIOCSCTTY")
        for n in ast.walk(tree)
    )
    findings: list[AuditFinding] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ClassDef) and node.name == "_PosixPtyBackend"):
            continue
        for item in node.body:
            if not isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for sub in ast.walk(item):
                if not isinstance(sub, ast.Call):
                    continue
                if not (
                    isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "Popen"
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id == "subprocess"
                ):
                    continue
                kw_map = {kw.arg: kw.value for kw in sub.keywords if kw.arg is not None}
                sns = kw_map.get("start_new_session")
                if not (isinstance(sns, ast.Constant) and sns.value is True):
                    continue
                cmd_expr = sub.args[0] if sub.args else kw_map.get("args")
                if cmd_expr is not None and isinstance(cmd_expr, ast.Name):
                    resolved = _resolve_local_assigned_expr(item, cmd_expr.id, sub.lineno)
                    if resolved is not None:
                        cmd_expr = resolved
                is_raw = cmd_expr is None or _is_raw_argv_expr(cmd_expr)
                is_wrapped = isinstance(cmd_expr, ast.Call) and not is_raw
                has_preexec = "preexec_fn" in kw_map
                if not has_tiocsctty or is_raw or (not is_wrapped and not has_preexec):
                    findings.append(
                        AuditFinding(
                            "H7",
                            "error",
                            f"tests/terminal/driver.py:{sub.lineno}",
                            "_PosixPtyBackend subprocess.Popen(start_new_session=True) must wrap argv with a TIOCSCTTY controlling-terminal helper (e.g., _posix_ctty_argv(argv)) instead of passing raw argv/list(argv).",
                        )
                    )
    return findings


_REAP_FUNC_PREFIXES: tuple[str, ...] = ("terminate", "stop", "close", "_wait", "_reap")


def _is_os_kill_zero_call(call: ast.Call, direct_kill_names: frozenset[str]) -> bool:
    func = call.func
    is_kill = (
        isinstance(func, ast.Attribute)
        and func.attr == "kill"
        and isinstance(func.value, ast.Name)
        and func.value.id == "os"
    ) or (isinstance(func, ast.Name) and func.id in direct_kill_names)
    if not is_kill or len(call.args) < 2:
        return False
    sig = call.args[1]
    return isinstance(sig, ast.Constant) and type(sig.value) is int and sig.value == 0


def _func_loop_has_kill_zero(
    func: ast.FunctionDef | ast.AsyncFunctionDef,
    direct_kill_names: frozenset[str],
) -> bool:
    for node in ast.walk(func):
        if isinstance(node, (ast.While, ast.For, ast.AsyncFor)):
            for sub in ast.walk(node):
                if isinstance(sub, ast.Call) and _is_os_kill_zero_call(sub, direct_kill_names):
                    return True
    return False


def _func_reaps_child(func: ast.AST) -> bool:
    for sub in ast.walk(func):
        if not isinstance(sub, ast.Call):
            continue
        f = sub.func
        if isinstance(f, ast.Attribute):
            if f.attr in ("waitpid", "poll", "wait"):
                return True
        elif isinstance(f, ast.Name) and f.id == "waitpid":
            return True
    return False


def _called_helper_names(func: ast.AST) -> set[str]:
    names: set[str] = set()
    for sub in ast.walk(func):
        if not isinstance(sub, ast.Call):
            continue
        if isinstance(sub.func, ast.Name):
            names.add(sub.func.id)
        elif (
            isinstance(sub.func, ast.Attribute)
            and isinstance(sub.func.value, ast.Name)
            and sub.func.value.id in ("self", "cls")
        ):
            names.add(sub.func.attr)
    return names


def _reaches_reap(
    start: ast.FunctionDef | ast.AsyncFunctionDef,
    funcs_by_name: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]],
) -> bool:
    seen: set[int] = set()
    stack: list[ast.FunctionDef | ast.AsyncFunctionDef] = [start]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if _func_reaps_child(cur):
            return True
        for callee in _called_helper_names(cur):
            for target in funcs_by_name.get(callee, ()):
                if id(target) not in seen:
                    stack.append(target)
    return False


def _check_posix_child_reap_on_kill_zero(root: Path) -> list[AuditFinding]:
    """Ensure cleanup loops calling os.kill(pid, 0) also reap exited POSIX zombies via waitpid/poll/wait."""
    findings: list[AuditFinding] = []
    src_dir = root / "src" / "penna"
    if not src_dir.is_dir():
        return findings
    for path in sorted(src_dir.rglob("*.py")):
        src = path.read_text(encoding="utf-8", errors="replace")
        if "kill" not in src:
            continue
        try:
            tree = ast.parse(src, filename=str(path))
        except SyntaxError:
            continue
        direct_kill: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "os":
                for alias in node.names:
                    if alias.name == "kill":
                        direct_kill.add(alias.asname or alias.name)
        direct_kill_names = frozenset(direct_kill)

        funcs_by_name: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funcs_by_name.setdefault(node.name, []).append(node)

        rel = path.relative_to(root).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith(_REAP_FUNC_PREFIXES):
                continue
            if not _func_loop_has_kill_zero(node, direct_kill_names):
                continue
            if not _reaches_reap(node, funcs_by_name):
                findings.append(
                    AuditFinding(
                        "H7",
                        "error",
                        f"{rel}:{node.lineno}",
                        f"{node.name}() loops on os.kill(pid, 0) without reaping exited POSIX zombies via waitpid(WNOHANG), .poll(), or .wait().",
                    )
                )
    return findings


def _check_github_rulesets_drift(root: Path) -> tuple[bool, str, list[str]]:
    """Query GitHub classic branch protection and /rulesets via gh api; flag orphaned required checks."""
    ci_file = root / ".github" / "workflows" / "ci.yml"
    if not ci_file.is_file():
        return False, "Missing .github/workflows/ci.yml", []
    ci_text = ci_file.read_text(encoding="utf-8")

    repo_proc = subprocess.run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if repo_proc.returncode != 0:
        err = (repo_proc.stderr or repo_proc.stdout).strip()
        return False, f"gh repo view failed (rc={repo_proc.returncode}): {err}", []
    repo = repo_proc.stdout.strip()
    if not repo:
        return False, "gh repo view returned empty repository name", []

    required: list[str] = []

    bp_proc = subprocess.run(
        ["gh", "api", f"repos/{repo}/branches/master/protection/required_status_checks"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if bp_proc.returncode == 0:
        bp_raw: object = json.loads(bp_proc.stdout or "{}")
        if isinstance(bp_raw, dict):
            contexts = bp_raw.get("contexts")
            if isinstance(contexts, list):
                required.extend(c for c in contexts if isinstance(c, str))
            checks = bp_raw.get("checks")
            if isinstance(checks, list):
                for item in checks:
                    if isinstance(item, dict) and isinstance(item.get("context"), str):
                        required.append(item["context"])
    else:
        combined = (bp_proc.stdout + "\n" + bp_proc.stderr).lower()
        if "404" not in combined and "not protected" not in combined:
            return (
                False,
                f"gh api classic branch protection failed (rc={bp_proc.returncode}): {(bp_proc.stderr or bp_proc.stdout).strip()}",
                [],
            )

    rs_proc = subprocess.run(
        ["gh", "api", f"repos/{repo}/rulesets"],
        cwd=str(root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if rs_proc.returncode != 0:
        err = (rs_proc.stderr or rs_proc.stdout).strip()
        return False, f"gh api rulesets failed (rc={rs_proc.returncode}): {err}", []

    rulesets_raw: object = json.loads(rs_proc.stdout or "[]")
    if isinstance(rulesets_raw, list):
        for summary in rulesets_raw:
            if not isinstance(summary, dict):
                continue
            rid = summary.get("id")
            if isinstance(rid, bool) or not isinstance(rid, int):
                continue
            det_proc = subprocess.run(
                ["gh", "api", f"repos/{repo}/rulesets/{rid}"],
                cwd=str(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
            if det_proc.returncode != 0:
                err = (det_proc.stderr or det_proc.stdout).strip()
                return False, f"gh api rulesets/{rid} failed (rc={det_proc.returncode}): {err}", []
            detail_raw: object = json.loads(det_proc.stdout or "{}")
            if not isinstance(detail_raw, dict):
                continue
            if detail_raw.get("enforcement") == "disabled":
                continue
            rules = detail_raw.get("rules")
            if not isinstance(rules, list):
                continue
            for rule in rules:
                if not isinstance(rule, dict) or rule.get("type") != "required_status_checks":
                    continue
                params = rule.get("parameters")
                if not isinstance(params, dict):
                    continue
                rsc = params.get("required_status_checks")
                if not isinstance(rsc, list):
                    continue
                for entry in rsc:
                    if isinstance(entry, dict) and isinstance(entry.get("context"), str):
                        required.append(entry["context"])

    orphaned = find_orphaned_required_checks(ci_text, required)
    if orphaned:
        return (
            False,
            f"Orphaned required status check(s) in {repo} not emitted by ci.yml: {orphaned}",
            orphaned,
        )
    expected_count = len(expected_ci_check_names(ci_text))
    unique_req = len(set(required))
    return (
        True,
        f"OK ({repo}: {unique_req} required check(s) matched against {expected_count} ci.yml check name(s))",
        [],
    )


def check_h7_cross_os_ci_hygiene(root: Path) -> CheckResult:
    """H7: Guard workflow YAML syntax, Windows ConPTY shell/SIGINT hygiene, install.ps1, git longpaths, subprocess UTF-8 encoding, POSIX PTY ctty, and POSIX kill(pid, 0) reaping."""
    t0 = time.perf_counter()
    wf_findings, wf_scanned = _check_workflow_yaml_hygiene(root)
    findings: list[AuditFinding] = [
        *wf_findings,
        *_check_ci_windows_pytest_shell(root),
        *_check_windows_console_ctrl_c_restore(root),
        *_check_install_ps1_module_free_hash(root),
        *_check_checkpoint_git_longpaths(root),
        *_check_subprocess_explicit_encoding(root),
        *_check_posix_pty_ctty(root),
        *_check_posix_child_reap_on_kill_zero(root),
    ]
    dt = time.perf_counter() - t0
    ok = not any(f.severity == "error" for f in findings)
    return CheckResult(
        "H7",
        "cross-os-ci-hygiene",
        ok,
        dt,
        f"OK ({wf_scanned} workflow(s), Windows shell/CTRL_C_EVENT, install.ps1, git longpaths, subprocess encodings, POSIX PTY ctty, and POSIX child reaping clean)"
        if ok
        else findings[0].message,
        tuple(findings),
    )


def _is_type_checking_guard(test: ast.expr) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def check_h8_lazy_barrel_isolation(root: Path) -> CheckResult:
    """H8: Keep src/penna/tools/__init__.py lazy and prevent penna.cli.completion from eager heavy imports."""
    t0 = time.perf_counter()
    findings: list[AuditFinding] = []
    tools_init = root / "src" / "penna" / "tools" / "__init__.py"
    if tools_init.is_file():
        src = tools_init.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(src, filename=str(tools_init))
        except SyntaxError:
            tree = None
        if tree is not None:
            for stmt in tree.body:
                if isinstance(stmt, ast.If) and _is_type_checking_guard(stmt.test):
                    continue
                if isinstance(stmt, ast.ImportFrom) and stmt.module:
                    if stmt.module.startswith("penna.tools.") and stmt.module != "penna.tools.base":
                        findings.append(
                            AuditFinding(
                                "H8",
                                "error",
                                f"src/penna/tools/__init__.py:{stmt.lineno}",
                                f"Top-level import from '{stmt.module}' makes penna.tools eager and pulls heavy modules into penna.cli.completion; import inside default_tools() instead.",
                            )
                        )
                    elif stmt.module == "penna.tools":
                        bad_names = [a.name for a in stmt.names if a.name != "base"]
                        if bad_names:
                            findings.append(
                                AuditFinding(
                                    "H8",
                                    "error",
                                    f"src/penna/tools/__init__.py:{stmt.lineno}",
                                    f"Top-level import of {bad_names} from 'penna.tools' makes penna.tools eager; import inside default_tools() instead.",
                                )
                            )
                elif isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        if alias.name.startswith("penna.tools.") and alias.name != "penna.tools.base":
                            findings.append(
                                AuditFinding(
                                    "H8",
                                    "error",
                                    f"src/penna/tools/__init__.py:{stmt.lineno}",
                                    f"Top-level import of '{alias.name}' makes penna.tools eager; import inside default_tools() instead.",
                                )
                            )

    if root.resolve() == REPO_ROOT and not findings:
        probe = (
            "import json, sys; "
            "import penna.cli.completion; "
            f"forbidden = {COMPLETION_FORBIDDEN_IMPORTS!r}; "
            "bad = sorted(m for m in sys.modules if m in forbidden); "
            "print(json.dumps(bad))"
        )
        proc = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            findings.append(
                AuditFinding(
                    "H8",
                    "error",
                    "src/penna/cli/completion.py",
                    f"Clean-subprocess completion import probe failed (rc={proc.returncode}): {proc.stderr.strip()[:200]}",
                )
            )
        else:
            loaded_raw = json.loads(proc.stdout.strip() or "[]")
            loaded = [str(m) for m in loaded_raw] if isinstance(loaded_raw, list) else []
            if loaded:
                findings.append(
                    AuditFinding(
                        "H8",
                        "error",
                        "src/penna/tools/__init__.py",
                        f"Importing penna.cli.completion eagerly loaded forbidden modules: {loaded}",
                    )
                )

    dt = time.perf_counter() - t0
    ok = not any(f.severity == "error" for f in findings)
    return CheckResult(
        "H8",
        "lazy-barrel-isolation",
        ok,
        dt,
        "OK (penna.tools barrel lazy and penna.cli.completion skips heavy imports)" if ok else findings[0].message,
        tuple(findings),
    )


def run_audit(root: Path, *, fast: bool = False) -> list[CheckResult]:
    """Run all H1-H8 harness audit checks against `root`."""
    return [
        check_h1_wal_first_write(),
        check_h2_trace_seq_reconciliation(),
        check_h3_tui_redraw_quiescence(fast=fast),
        check_h4_render_cache_decoupling(),
        check_h5_ci_budget_and_sharding(root),
        check_h6_test_determinism(root),
        check_h7_cross_os_ci_hygiene(root),
        check_h8_lazy_barrel_isolation(root),
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Penna harness audit checks (H1-H8).")
    parser.add_argument("--root", type=Path, default=REPO_ROOT, help="Repository root path")
    parser.add_argument("--fast", action="store_true", help="Skip 0.75s live _tick() sleep (for precommit)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")
    parser.add_argument(
        "--check-rulesets",
        action="store_true",
        help="Online check: verify GitHub branch protection and Rulesets required checks match ci.yml",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()

    t0 = time.perf_counter()
    results = run_audit(root, fast=args.fast)
    ruleset_result: tuple[bool, str, list[str]] | None = None
    if args.check_rulesets:
        ruleset_result = _check_github_rulesets_drift(root)
    total_s = time.perf_counter() - t0
    failed = [r for r in results if not r.ok]
    ruleset_ok = True if ruleset_result is None else ruleset_result[0]

    if args.as_json:
        payload: dict[str, object] = {
            "ok": not failed and ruleset_ok,
            "elapsed_s": round(total_s, 3),
            "checks": [asdict(r) for r in results],
        }
        if ruleset_result is not None:
            payload["rulesets"] = {
                "ok": ruleset_result[0],
                "detail": ruleset_result[1],
                "orphaned": ruleset_result[2],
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
        if ruleset_result is not None:
            rs_status = "PASS" if ruleset_result[0] else "FAIL"
            print(f"  [{rs_status}] RULESETS ci-drift              {ruleset_result[1]}")

    return 0 if (not failed and ruleset_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
