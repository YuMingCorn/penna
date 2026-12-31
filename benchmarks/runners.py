"""Harness adapters for executing benchmark tasks against registered runners.

Each runner executes inside a fresh per-task sandbox and (for subprocess harnesses)
an isolated HOME/USERPROFILE directory, captures raw telemetry, enforces strict
zero-trust failure handling (timeouts, non-zero exit codes, harness/HTTP errors,
and grader exceptions always score FAIL), and returns a structured RunMetrics record.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from benchmarks.adapters.peer_cli import (
    LOCAL_PEER_HARNESSES,
    STRIPPED_SEARCH_ENV_KEYS,
    build_ephemeral_peer_spec,
    build_local_peer_command,
)
from benchmarks.core.failure_tags import classify_failure
from benchmarks.core.telemetry import (
    Turn0Breakdown,
    estimate_cost_usd,
    parse_penna_stream_events,
)
from benchmarks.core.trace_bridge import attach_verifier_signal
from benchmarks.tasks import GradeResult, TaskSpec

BENCH_ROOT = Path(__file__).resolve().parent
MCODE_CLI_JS = BENCH_ROOT / ".tools" / "node_modules" / "@minimax-ai" / "code" / "cli.js"
MCODE_CMD = BENCH_ROOT / ".tools" / "node_modules" / ".bin" / ("mcode.cmd" if sys.platform == "win32" else "mcode")


_MAX_TOOL_ERROR_SAMPLES = 5
_MAX_TOOL_ERROR_CHARS = 160
_MAX_DELIVERABLE_BYTES = 512 * 1024
_MAX_SNAPSHOT_FILE_BYTES = 512 * 1024
_MAX_SNAPSHOT_TOTAL_BYTES = 2 * 1024 * 1024
_SNAPSHOT_SKIP_DIRS = frozenset({".git", "__pycache__", ".penna", ".venv", "node_modules"})


def _format_tool_error_sample(name: str, detail: object) -> str:
    tool_label = str(name or "tool").strip() or "tool"
    text = " ".join(str(detail or "").split())
    if len(text) > _MAX_TOOL_ERROR_CHARS:
        text = text[: _MAX_TOOL_ERROR_CHARS - 3] + "..."
    return f"{tool_label}: {text}" if text else f"{tool_label}: error"


@dataclass
class RunMetrics:
    harness: str
    task_id: str
    passed: bool
    grade_reason: str
    elapsed_s: float
    rc: int
    timed_out: bool
    turns: int
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    kv_cache_hit_pct: float
    tool_calls: int
    tool_errors: int
    loop_aborted: bool
    sampling_params: dict[str, Any]
    final_text: str
    raw_events_path: str
    stderr_tail: str
    axis: str = ""
    source_dataset: str = ""
    stop_reason: str = ""
    web_disabled: bool | None = None
    grade_details: dict[str, Any] = field(default_factory=dict)
    tool_error_samples: list[str] = field(default_factory=list)
    turn1_prompt_tokens: int = 0
    turn1_cached_tokens: int = 0
    deliverable_path: str = ""
    trace_dir_path: str = ""
    compaction_count: int = 0
    memories_selected: int = 0
    subagent_spawns: int = 0
    worktrees_created: int = 0
    trial_idx: int = 0
    cost_usd: float | None = None
    failure_category: str = ""
    edit_attempts: int = 0
    edit_failures: int = 0
    turn0_breakdown: dict[str, int] = field(default_factory=dict)
    snapshot_path: str = ""
    steady_state_kv_hit_pct: float | None = None
    steady_state_prompt_tokens: int = 0
    steady_state_cached_tokens: int = 0
    steady_state_prev_total_tokens: int = 0
    steady_state_retained_tokens: int = 0
    steady_state_prefix_retention_pct: float | None = None
    cache_busted_turns: int = 0
    unexpected_cache_busts: int = 0
    cache_bust_causes: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TraceKvStats:
    """Turn 2+ steady-state KV-cache hit and prefix-retention metrics extracted from Trace v2."""

    steady_state_kv_hit_pct: float | None = None
    steady_state_prompt_tokens: int = 0
    steady_state_cached_tokens: int = 0
    steady_state_prev_total_tokens: int = 0
    steady_state_retained_tokens: int = 0
    steady_state_prefix_retention_pct: float | None = None
    cache_busted_turns: int = 0
    unexpected_cache_busts: int = 0
    cache_bust_causes: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class RunnerConfig:
    """Shared configuration passed to registered benchmark runner factories."""

    base_url: str
    model: str
    api_key: str = "local"
    timeout_s: float = 300.0
    sampling_params: dict[str, Any] = field(default_factory=dict)
    disable_web: bool = True
    mcode_prompt_mode: str = "coding"
    mcode_context_mode: str = "standard"
    mcode_max_steps: int = 40
    minimal_max_steps: int = 20
    context_tokens: int | None = None


class BenchmarkRunner(Protocol):
    name: str

    def run_task(self, task: TaskSpec, *, artifact_dir: Path) -> RunMetrics: ...


def _compute_kv_cache_hit_pct(prompt_tokens: int, cached_tokens: int) -> float:
    if cached_tokens <= 0:
        return 0.0
    denom = prompt_tokens if prompt_tokens >= cached_tokens else (prompt_tokens + cached_tokens)
    if denom <= 0:
        return 0.0
    return round(100.0 * cached_tokens / denom, 2)


def _relative_artifact_path(artifact_dir: Path, file_path: Path) -> str:
    """Return POSIX path relative to artifact_dir.parent (e.g. 'raw/penna__task.stream.jsonl')."""
    try:
        return file_path.resolve().relative_to(artifact_dir.parent.resolve()).as_posix()
    except ValueError:
        return file_path.name


def extract_trace_kv_stats(trace_dir: Path | None) -> TraceKvStats:
    """Extract Turn 2+ token-weighted KV hit and prefix-retention stats from a Trace v2 directory."""
    if trace_dir is None or not trace_dir.is_dir():
        return TraceKvStats()
    try:
        from penna.trace.diagnostics import analyze_cache

        report = analyze_cache(trace_dir)
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).warning("analyze_cache failed for %s: %s", trace_dir, exc)
        return TraceKvStats()
    has_steady_state = any(entry.turn_index > 1 for entry in report.entries)
    steady_pct = round(report.steady_state_hit_rate * 100.0, 2) if has_steady_state else None
    retention_pct = (
        round(report.steady_state_prefix_retention_rate * 100.0, 2)
        if (has_steady_state and report.steady_state_prev_total_tokens > 0)
        else None
    )
    return TraceKvStats(
        steady_state_kv_hit_pct=steady_pct,
        steady_state_prompt_tokens=int(report.steady_state_prompt_tokens),
        steady_state_cached_tokens=int(report.steady_state_cached_tokens),
        steady_state_prev_total_tokens=int(report.steady_state_prev_total_tokens),
        steady_state_retained_tokens=int(report.steady_state_retained_tokens),
        steady_state_prefix_retention_pct=retention_pct,
        cache_busted_turns=int(report.busted_turns),
        unexpected_cache_busts=int(report.unexpected_busts),
        cache_bust_causes={str(k): int(v) for k, v in report.cause_counts.items()},
    )


def _extract_trace_kv_metrics(
    trace_dir: Path | None,
) -> tuple[float | None, int, int, dict[str, int]]:
    """Extract steady-state KV hit % and bust counts from a Trace v2 directory."""
    stats = extract_trace_kv_stats(trace_dir)
    return (
        stats.steady_state_kv_hit_pct,
        stats.cache_busted_turns,
        stats.unexpected_cache_busts,
        dict(stats.cache_bust_causes),
    )


def _read_solution_bytes(sandbox: Path) -> bytes | None:
    """Read sandbox/solution.py bytes if it exists as a regular non-symlink file within bounds."""
    sol_path = sandbox / "solution.py"
    if sol_path.is_symlink() or not sol_path.is_file():
        return None
    try:
        size = sol_path.stat().st_size
        if size <= 0 or size > _MAX_DELIVERABLE_BYTES:
            return None
        return sol_path.read_bytes()
    except OSError:
        return None


def _snapshot_deliverable(
    stem: str,
    sandbox: Path,
    artifact_dir: Path,
    *,
    initial_bytes: bytes | None,
) -> str:
    """Persist a bounded copy of written/modified sandbox/solution.py before temp cleanup."""
    data = _read_solution_bytes(sandbox)
    if data is None or not data.strip():
        return ""
    if initial_bytes is not None and data == initial_bytes:
        return ""
    dest = artifact_dir / f"{stem}.solution.py"
    dest.write_bytes(data)
    return _relative_artifact_path(artifact_dir, dest)


def _capture_sandbox_text_files(sandbox: Path) -> dict[str, str]:
    """Capture UTF-8 text files inside sandbox (<= 512KB/file) for pre/post diffing."""
    captured: dict[str, str] = {}
    if not sandbox.is_dir():
        return captured
    root = sandbox.resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SNAPSHOT_SKIP_DIRS)
        cur_dir = Path(dirpath)
        for fname in sorted(filenames):
            fpath = cur_dir / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            try:
                size = fpath.stat().st_size
                if size > _MAX_SNAPSHOT_FILE_BYTES:
                    continue
                raw = fpath.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            rel = fpath.relative_to(root).as_posix()
            captured[rel] = text
    return captured


def _snapshot_workspace_files(
    stem: str,
    sandbox: Path,
    artifact_dir: Path,
    *,
    initial_files: Mapping[str, str],
) -> str:
    """Persist modified/created sandbox UTF-8 text files (<= 512KB/file, <= 2MB total) for --regrade."""
    post_files = _capture_sandbox_text_files(sandbox)
    changed: dict[str, str] = {}
    total_bytes = 0
    for rel in sorted(post_files):
        text = post_files[rel]
        if initial_files.get(rel) == text:
            continue
        encoded_len = len(text.encode("utf-8"))
        if encoded_len > _MAX_SNAPSHOT_FILE_BYTES:
            continue
        if total_bytes + encoded_len > _MAX_SNAPSHOT_TOTAL_BYTES:
            continue
        changed[rel] = text
        total_bytes += encoded_len

    deleted = sorted(rel for rel in initial_files if rel not in post_files)
    if not changed and not deleted:
        return ""

    payload: dict[str, object] = {
        "schema_version": 1,
        "files": changed,
    }
    if deleted:
        payload["deleted"] = deleted
    dest = artifact_dir / f"{stem}.snapshot.json"
    dest.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return _relative_artifact_path(artifact_dir, dest)


def _finalize_run_metrics(
    metrics: RunMetrics,
    *,
    model: str,
    tool_trace: Sequence[Mapping[str, object]] = (),
) -> RunMetrics:
    """Populate derived USD cost and failure taxonomy classification on RunMetrics."""
    metrics.cost_usd = estimate_cost_usd(
        model,
        prompt_tokens=metrics.prompt_tokens,
        cached_tokens=metrics.cached_tokens,
        completion_tokens=metrics.completion_tokens,
    )
    if not metrics.passed:
        classification = classify_failure(metrics.to_dict(), tool_trace=tool_trace)
        metrics.failure_category = classification.category if classification is not None else ""
    else:
        metrics.failure_category = ""
    return metrics


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except Exception:
            pass
    else:
        sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
        try:
            os.killpg(proc.pid, sigkill)
        except (ProcessLookupError, OSError):
            pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def _run_subprocess(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_s: float,
) -> tuple[int, str, str, bool, float]:
    """Run a command with stdin=DEVNULL, hard timeout, and full process-tree cleanup."""
    started = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=(sys.platform != "win32"),
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
        rc = proc.returncode if proc.returncode is not None else -1
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_process_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except Exception:
            stdout, stderr = "", ""
        rc = -1
    elapsed = round(time.perf_counter() - started, 3)
    return rc, stdout or "", stderr or "", timed_out, elapsed


def _parse_jsonl_lines(raw_text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def _evaluate_strict(
    task: TaskSpec,
    sandbox: Path,
    *,
    final_text: str,
    tool_trace: list[dict[str, Any]],
    rc: int,
    timed_out: bool,
    timeout_s: float,
    harness_error: str,
) -> GradeResult:
    """Strict Zero-Trust grading: timeouts, crashes, non-zero exit, or harness errors always FAIL."""
    if timed_out:
        return GradeResult(False, f"timeout ({timeout_s:.0f}s)", {"rc": rc})
    if rc != 0:
        return GradeResult(False, f"nonzero_exit (rc={rc})", {"rc": rc, "harness_error": harness_error})
    if harness_error:
        return GradeResult(False, f"harness_error: {harness_error}", {"rc": rc})
    try:
        return task.grade(sandbox, final_text, tool_trace)
    except Exception as exc:
        return GradeResult(False, f"grader_exception: {type(exc).__name__}: {exc}", {})


# ---------------------------------------------------------------------------
# Penna Runner
# ---------------------------------------------------------------------------

def _trace_sort_key(path: Path) -> tuple[float, str]:
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (mtime, path.as_posix())


def _find_all_penna_traces(penna_home: Path, sandbox: Path) -> list[Path]:
    """Return all recorded Penna `events.jsonl` trace paths sorted oldest to newest."""
    seen: set[Path] = set()
    candidates: list[Path] = []
    for root in (penna_home / "projects", sandbox / ".penna" / "traces"):
        if root.is_dir():
            for path in root.rglob("events.jsonl"):
                if path.is_file():
                    resolved = path.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        candidates.append(path)
    candidates.sort(key=_trace_sort_key)
    return candidates


def _find_latest_penna_trace(penna_home: Path, sandbox: Path) -> Path | None:
    all_traces = _find_all_penna_traces(penna_home, sandbox)
    return all_traces[-1] if all_traces else None


def _is_loop_abort_text(text: str) -> bool:
    low = text.lower()
    return (
        "[circuit_open]" in text
        or "loop guard" in low
        or "迴圈守衛" in text
        or ("loop" in low and "abort" in low)
    )


def _turn0_breakdown_to_dict(breakdown: Turn0Breakdown | None) -> dict[str, int]:
    if breakdown is None:
        return {}
    return {
        "system_tokens": breakdown.system_tokens,
        "tool_schema_tokens": breakdown.tool_schema_tokens,
        "memory_tokens": breakdown.memory_tokens,
        "user_tokens": breakdown.user_tokens,
        "total_turn1_prompt_tokens": breakdown.total_turn1_prompt_tokens,
    }


def parse_penna_telemetry(
    stdout_events: list[dict[str, Any]],
    trace_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Extract normalized metrics from Penna stream-json + trace events.jsonl."""
    tool_trace: list[dict[str, object]] = []
    stdout_tel = parse_penna_stream_events(stdout_events, tool_trace=tool_trace)
    trace_tel = parse_penna_stream_events(trace_events) if trace_events else None

    harness_error = ""
    for ev in stdout_events:
        etype = str(ev.get("type") or "")
        if etype == "error":
            harness_error = str(ev.get("message") or "penna error")
        elif etype == "done" and str(ev.get("stop_reason") or "") == "error":
            raw_term = ev.get("terminal")
            term = raw_term if isinstance(raw_term, Mapping) else {}
            harness_error = str(term.get("message") or harness_error or "stop_reason=error")

    sampling_params: dict[str, object] = {}
    trace_has_usage = False
    for ev in trace_events:
        etype = str(ev.get("type") or "")
        if etype in ("usage", "turn_usage"):
            trace_has_usage = True
        elif etype == "model_call":
            raw_usage = ev.get("usage")
            if isinstance(raw_usage, Mapping):
                trace_has_usage = True
            raw_sampling = ev.get("sampling")
            if isinstance(raw_sampling, Mapping) and raw_sampling:
                if ev.get("role") == "turn" or not sampling_params:
                    sampling_params = {str(k): v for k, v in raw_sampling.items()}

    usage_tel = trace_tel if (trace_tel is not None and trace_has_usage) else stdout_tel
    loop_aborted = stdout_tel.loop_aborted or (trace_tel.loop_aborted if trace_tel is not None else False)
    breakdown = (
        trace_tel.turn0_breakdown
        if (trace_tel is not None and trace_tel.turn0_breakdown is not None)
        else stdout_tel.turn0_breakdown
    )

    return {
        "final_text": stdout_tel.final_text,
        "stop_reason": stdout_tel.stop_reason,
        "turns": stdout_tel.turns,
        "prompt_tokens": usage_tel.prompt_tokens,
        "cached_tokens": usage_tel.cached_tokens,
        "completion_tokens": usage_tel.completion_tokens,
        "turn1_prompt_tokens": usage_tel.turn1_prompt_tokens,
        "turn1_cached_tokens": usage_tel.turn1_cached_tokens,
        "kv_cache_hit_pct": usage_tel.kv_cache_hit_pct,
        "tool_calls": stdout_tel.tool_calls,
        "tool_errors": stdout_tel.tool_errors,
        "tool_error_samples": list(stdout_tel.tool_error_samples),
        "tool_trace": tool_trace,
        "loop_aborted": loop_aborted,
        "sampling_params": sampling_params,
        "harness_error": harness_error,
        "compaction_count": stdout_tel.compaction_count,
        "memories_selected": stdout_tel.memories_selected,
        "subagent_spawns": stdout_tel.subagent_spawns,
        "worktrees_created": stdout_tel.worktrees_created,
        "edit_attempts": stdout_tel.edit_attempts,
        "edit_failures": stdout_tel.edit_failures,
        "per_tool_calls": dict(stdout_tel.per_tool_calls),
        "per_tool_errors": dict(stdout_tel.per_tool_errors),
        "turn0_breakdown": _turn0_breakdown_to_dict(breakdown),
    }


_PENNA_SEARCH_ENV_NAMES = frozenset({
    "PENNA_SEARCH_PROVIDER",
    "PENNA_SEARCH_BASE_URL",
    "PENNA_SEARCH_API_KEY",
    "PENNA_SEARCH_TIMEOUT",
    "SEARXNG_URL",
    "SEARXNG_BASE_URL",
    "BRAVE_API_KEY",
    "BRAVE_SEARCH_API_KEY",
    "TAVILY_API_KEY",
    "EXA_API_KEY",
})

_PENNA_SAMPLING_KEYS = (
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "presence_penalty",
    "repetition_penalty",
    "max_tokens",
    "seed",
    "extra_body",
    "effort",
)

_PENNA_WEB_DENY_RULES = ["WebFetch", "WebSearch", "Browser"]


class PennaRunner:
    name = "penna"

    def __init__(
        self,
        *,
        name: str = "penna",
        base_url: str,
        model: str,
        api_key: str = "local",
        timeout_s: float = 300.0,
        python_exe: str = sys.executable,
        sampling_params: dict[str, Any] | None = None,
        disable_web: bool = True,
        context_tokens: int | None = None,
        compaction_strategy: str | None = None,
        compact_threshold: float | None = None,
        compact_clear_ratio: float | None = None,
        auto_memory: bool | None = None,
        memory_recall: str | None = None,
        allow_memory_write: bool | None = None,
        loop_guard_enabled: bool | None = None,
        disable_subagents: bool = False,
        eager_tools: bool = False,
    ) -> None:
        self.name = name
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.python_exe = python_exe
        self.sampling_params = {k: v for k, v in (sampling_params or {}).items() if v is not None}
        self.disable_web = bool(disable_web)
        self.context_tokens = context_tokens
        self.compaction_strategy = compaction_strategy
        self.compact_threshold = compact_threshold
        self.compact_clear_ratio = compact_clear_ratio
        self.auto_memory = auto_memory
        self.memory_recall = memory_recall
        self.allow_memory_write = allow_memory_write
        self.loop_guard_enabled = loop_guard_enabled
        self.disable_subagents = bool(disable_subagents)
        self.eager_tools = bool(eager_tools)

    def _prepare_isolation(self, penna_home: Path, env: dict[str, str]) -> None:
        """Apply web-tool disablement, locked sampling params, and ablation knobs."""
        config_block: dict[str, Any] = {}
        settings_doc: dict[str, Any] = {}
        deny_rules: list[str] = []

        if self.disable_web:
            for key in _PENNA_SEARCH_ENV_NAMES:
                env.pop(key, None)
            deny_rules.extend(_PENNA_WEB_DENY_RULES)
            config_block["browser"] = False
            config_block["sandbox_allow_network"] = False
            env["AGENT_BROWSER"] = "0"
            env["AGENT_SANDBOX_ALLOW_NETWORK"] = "0"

        if self.disable_subagents:
            deny_rules.append("Agent")

        if deny_rules:
            settings_doc["permissions"] = {"deny": deny_rules}

        for key in _PENNA_SAMPLING_KEYS:
            if key not in self.sampling_params:
                continue
            val = self.sampling_params[key]
            config_block[key] = val
            env_name = f"AGENT_{key.upper()}"
            env[env_name] = json.dumps(val, ensure_ascii=False) if key == "extra_body" else str(val)

        if self.context_tokens is not None and self.context_tokens > 0:
            config_block["context_tokens"] = int(self.context_tokens)
            env["AGENT_CONTEXT_TOKENS"] = str(int(self.context_tokens))
        if self.compaction_strategy is not None:
            config_block["compaction_strategy"] = self.compaction_strategy
        if self.compact_threshold is not None:
            config_block["compact_threshold"] = float(self.compact_threshold)
        if self.compact_clear_ratio is not None:
            config_block["compact_clear_ratio"] = float(self.compact_clear_ratio)
        if self.auto_memory is not None:
            config_block["auto_memory"] = bool(self.auto_memory)
            config_block["memory_extraction"] = bool(self.auto_memory)
        if self.memory_recall is not None:
            config_block["memory_recall"] = self.memory_recall
        if self.loop_guard_enabled is not None:
            enabled = bool(self.loop_guard_enabled)
            config_block["loop_guard_rules"] = enabled
            config_block["loop_guard_state"] = enabled
            config_block["loop_guard_llm"] = enabled
        if self.eager_tools:
            config_block["deferred_tools"] = False
            env["AGENT_DEFERRED_TOOLS"] = "0"

        if config_block:
            settings_doc["config"] = config_block
        if settings_doc:
            penna_home.mkdir(parents=True, exist_ok=True)
            (penna_home / "settings.json").write_text(
                json.dumps(settings_doc, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

    def _build_cmd(self, sandbox: Path, prompt: str, *, allow_mem_write: bool) -> list[str]:
        cmd = [
            self.python_exe,
            "-m",
            "penna",
            "--workdir",
            str(sandbox),
            "--base-url",
            self.base_url,
            "--model",
            self.model,
            "--api-key",
            self.api_key,
            "--mode",
            "bypassPermissions",
            "--trust",
            "--trace",
            "--output-format",
            "stream-json",
        ]
        if allow_mem_write:
            cmd.append("--allow-memory-write")
        cmd.extend(["-p", prompt])
        return cmd

    def run_task(
        self,
        task: TaskSpec,
        *,
        artifact_dir: Path,
        artifact_stem: str | None = None,
    ) -> RunMetrics:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        stem = artifact_stem or f"{self.name}__{task.id}"
        with tempfile.TemporaryDirectory(prefix=f"penna_bench_{task.id}_") as tmp:
            tmp_root = Path(tmp)
            sandbox = tmp_root / "sandbox"
            sandbox.mkdir(parents=True, exist_ok=True)
            iso_home = tmp_root / "home"
            iso_home.mkdir(parents=True, exist_ok=True)
            penna_home = iso_home / ".penna"

            task.prepare_sandbox(sandbox)
            initial_solution = _read_solution_bytes(sandbox)
            initial_files = _capture_sandbox_text_files(sandbox)

            env = os.environ.copy()
            env["HOME"] = str(iso_home)
            env["USERPROFILE"] = str(iso_home)
            env["PENNA_HOME"] = str(penna_home)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            env["AGENT_TUI"] = "0"
            self._prepare_isolation(penna_home, env)

            setup_prompts = tuple(getattr(task, "setup_prompts", ()) or ())
            mem_write_allowed = (
                bool(self.allow_memory_write)
                if self.allow_memory_write is not None
                else (self.auto_memory is not False)
            )
            setup_elapsed = 0.0
            setup_failed_rc = 0
            setup_timed_out = False
            setup_stderr = ""
            setup_stdout_parts: list[str] = []
            setup_tel_agg = {
                "turns": 0,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "tool_calls": 0,
                "tool_errors": 0,
                "edit_attempts": 0,
                "edit_failures": 0,
                "compaction_count": 0,
                "memories_selected": 0,
                "subagent_spawns": 0,
                "worktrees_created": 0,
            }

            deadline = time.perf_counter() + self.timeout_s
            for s_idx, s_prompt in enumerate(setup_prompts, 1):
                rem = max(1.0, deadline - time.perf_counter())
                s_cmd = self._build_cmd(sandbox, s_prompt, allow_mem_write=mem_write_allowed)
                s_rc, s_out, s_err, s_to, s_el = _run_subprocess(
                    s_cmd, cwd=sandbox, env=env, timeout_s=rem
                )
                setup_elapsed += s_el
                setup_stdout_parts.append(s_out)
                s_events = _parse_jsonl_lines(s_out)
                s_tel = parse_penna_telemetry(s_events, [])
                for k in setup_tel_agg:
                    setup_tel_agg[k] += int(s_tel.get(k) or 0)
                if s_to or s_rc != 0 or s_tel["harness_error"]:
                    setup_failed_rc = s_rc if s_rc != 0 else -1
                    setup_timed_out = s_to
                    setup_stderr = f"[setup session {s_idx}] {s_tel['harness_error'] or s_err[-400:]}"
                    break

            if setup_failed_rc != 0 or setup_timed_out:
                rc, stdout, stderr, timed_out, elapsed_s = (
                    setup_failed_rc,
                    "\n".join(setup_stdout_parts),
                    setup_stderr,
                    setup_timed_out,
                    round(setup_elapsed, 3),
                )
            else:
                rem = max(1.0, deadline - time.perf_counter()) if setup_prompts else self.timeout_s
                cmd = self._build_cmd(
                    sandbox,
                    task.prompt,
                    allow_mem_write=bool(self.allow_memory_write) if self.allow_memory_write is not None else False,
                )
                rc, stdout, stderr, timed_out, eval_elapsed = _run_subprocess(
                    cmd,
                    cwd=sandbox,
                    env=env,
                    timeout_s=rem,
                )
                elapsed_s = round(setup_elapsed + eval_elapsed, 3)

            raw_stdout_path = artifact_dir / f"{stem}.stream.jsonl"
            combined_stream = (
                "\n".join([*setup_stdout_parts, stdout])
                if (setup_prompts and setup_failed_rc == 0 and not setup_timed_out)
                else stdout
            )
            raw_stdout_path.write_text(combined_stream, encoding="utf-8", errors="replace")

            trace_dir_path = ""
            trace_dir_copy: Path | None = None
            trace_events: list[dict[str, object]] = []
            all_traces = _find_all_penna_traces(penna_home, sandbox)
            if all_traces:
                for setup_idx, earlier_trace in enumerate(all_traces[:-1], 1):
                    if earlier_trace.is_file():
                        setup_trace_copy = artifact_dir / f"{stem}.setup_{setup_idx}.trace"
                        if setup_trace_copy.exists():
                            shutil.rmtree(setup_trace_copy)
                        shutil.copytree(earlier_trace.parent, setup_trace_copy)
                trace_file = all_traces[-1]
                if trace_file.is_file():
                    trace_dir_copy = artifact_dir / f"{stem}.trace"
                    if trace_dir_copy.exists():
                        shutil.rmtree(trace_dir_copy)
                    shutil.copytree(trace_file.parent, trace_dir_copy)
                    trace_dir_path = _relative_artifact_path(artifact_dir, trace_dir_copy)
                    trace_events = _parse_jsonl_lines(
                        (trace_dir_copy / "events.jsonl").read_text("utf-8", errors="replace")
                    )

            stdout_events = _parse_jsonl_lines(stdout)
            tel = parse_penna_telemetry(stdout_events, trace_events)
            observed_sampling = tel["sampling_params"] or dict(self.sampling_params)
            deliverable_path = _snapshot_deliverable(
                stem, sandbox, artifact_dir, initial_bytes=initial_solution
            )
            snapshot_path = _snapshot_workspace_files(
                stem, sandbox, artifact_dir, initial_files=initial_files
            )

            grade = _evaluate_strict(
                task,
                sandbox,
                final_text=tel["final_text"],
                tool_trace=tel["tool_trace"],
                rc=rc,
                timed_out=timed_out,
                timeout_s=self.timeout_s,
                harness_error=tel["harness_error"],
            )

            if trace_dir_copy is not None and trace_dir_copy.is_dir():
                attach_verifier_signal(
                    trace_dir_copy,
                    task_id=task.id,
                    passed=grade.passed,
                    reason=grade.reason,
                    details=grade.details,
                )

            kv_stats = extract_trace_kv_stats(trace_dir_copy)

            total_prompt = tel["prompt_tokens"] + setup_tel_agg["prompt_tokens"]
            total_cached = tel["cached_tokens"] + setup_tel_agg["cached_tokens"]
            total_comp = tel["completion_tokens"] + setup_tel_agg["completion_tokens"]

            metrics = RunMetrics(
                harness=self.name,
                task_id=task.id,
                axis=task.axis,
                source_dataset=task.source_dataset,
                passed=grade.passed,
                grade_reason=grade.reason,
                grade_details=grade.details,
                elapsed_s=elapsed_s,
                rc=rc,
                timed_out=timed_out,
                turns=tel["turns"] + setup_tel_agg["turns"],
                prompt_tokens=total_prompt,
                cached_tokens=total_cached,
                completion_tokens=total_comp,
                kv_cache_hit_pct=_compute_kv_cache_hit_pct(total_prompt, total_cached),
                tool_calls=tel["tool_calls"] + setup_tel_agg["tool_calls"],
                tool_errors=tel["tool_errors"] + setup_tel_agg["tool_errors"],
                tool_error_samples=tel["tool_error_samples"],
                turn1_prompt_tokens=tel["turn1_prompt_tokens"],
                turn1_cached_tokens=tel["turn1_cached_tokens"],
                loop_aborted=tel["loop_aborted"],
                sampling_params=observed_sampling,
                final_text=tel["final_text"],
                stop_reason=tel["stop_reason"],
                web_disabled=self.disable_web,
                raw_events_path=_relative_artifact_path(artifact_dir, raw_stdout_path),
                stderr_tail=stderr[-1000:],
                deliverable_path=deliverable_path,
                trace_dir_path=trace_dir_path,
                compaction_count=tel["compaction_count"] + setup_tel_agg["compaction_count"],
                memories_selected=tel["memories_selected"] + setup_tel_agg["memories_selected"],
                subagent_spawns=tel["subagent_spawns"] + setup_tel_agg["subagent_spawns"],
                worktrees_created=tel["worktrees_created"] + setup_tel_agg["worktrees_created"],
                edit_attempts=int(tel.get("edit_attempts") or 0) + setup_tel_agg["edit_attempts"],
                edit_failures=int(tel.get("edit_failures") or 0) + setup_tel_agg["edit_failures"],
                turn0_breakdown=dict(tel.get("turn0_breakdown") or {}),
                snapshot_path=snapshot_path,
                steady_state_kv_hit_pct=kv_stats.steady_state_kv_hit_pct,
                steady_state_prompt_tokens=kv_stats.steady_state_prompt_tokens,
                steady_state_cached_tokens=kv_stats.steady_state_cached_tokens,
                steady_state_prev_total_tokens=kv_stats.steady_state_prev_total_tokens,
                steady_state_retained_tokens=kv_stats.steady_state_retained_tokens,
                steady_state_prefix_retention_pct=kv_stats.steady_state_prefix_retention_pct,
                cache_busted_turns=kv_stats.cache_busted_turns,
                unexpected_cache_busts=kv_stats.unexpected_cache_busts,
                cache_bust_causes=dict(kv_stats.cache_bust_causes),
            )
            return _finalize_run_metrics(metrics, model=self.model, tool_trace=tel["tool_trace"])


# ---------------------------------------------------------------------------
# MiniMax Code (`mcode exec`) Runner
# ---------------------------------------------------------------------------

def parse_mcode_telemetry(stdout_events: list[dict[str, Any]]) -> dict[str, Any]:
    """Extract normalized metrics from `mcode exec --output-format stream-json` output.

    Verified mcode 0.8.8 event contract:
      - `type == "item.completed"` -> `item`: `agent_message` | `reasoning` | `tool_call`
      - `type == "turn.completed"` -> `usage`: `{inputTokens, outputTokens, totalTokens, cacheReadTokens?, ...}`, `model`
      - `type == "turn.failed"` -> `status`: `"timeout" | "limit_exceeded" | "failed" | ...`, `error`, `durationMs`
      - `type == "exec.completed"` -> `result`: `{status, output, usage, error, durationMs, ...}`
    """
    final_text = ""
    last_agent_msg = ""
    stop_reason = ""
    harness_error = ""
    timed_out_event = False
    loop_aborted = False

    usage_dict: dict[str, Any] = {}
    turn1_prompt_tokens = 0
    turn1_cached_tokens = 0
    saw_turn1_usage = False
    assistant_steps: set[str] = set()
    turn_events = 0
    seen_tool_ids: set[str] = set()
    tool_calls = 0
    tool_errors = 0
    tool_error_samples: list[str] = []
    tool_trace: list[dict[str, Any]] = []

    for ev in stdout_events:
        etype = str(ev.get("type") or "")
        if etype == "item.completed":
            item = ev.get("item") or {}
            item_id = str(item.get("id") or "")
            if ":" in item_id:
                assistant_steps.add(item_id.split(":", 1)[0])
            itype = str(item.get("type") or "")
            if itype == "agent_message":
                content = item.get("content")
                if isinstance(content, str) and content.strip():
                    last_agent_msg = content
            elif itype == "tool_call":
                tc = item.get("toolCall") or {}
                tc_id = str(tc.get("id") or item_id or f"tc_{tool_calls}")
                if tc_id not in seen_tool_ids:
                    seen_tool_ids.add(tc_id)
                    tool_calls += 1
                    status = str(tc.get("status") or "").lower()
                    is_err = bool(tc.get("isError") or tc.get("error") or status in ("error", "failed", "denied"))
                    t_name = str(tc.get("name") or tc.get("toolName") or "")
                    if is_err:
                        tool_errors += 1
                        if len(tool_error_samples) < _MAX_TOOL_ERROR_SAMPLES:
                            raw_err = tc.get("error") or tc.get("output") or tc.get("result") or status
                            detail = raw_err.get("message") if isinstance(raw_err, dict) else raw_err
                            tool_error_samples.append(_format_tool_error_sample(t_name, detail))
                    tool_trace.append({
                        "event": "tool_call",
                        "id": tc_id,
                        "name": t_name,
                        "is_error": is_err,
                        "status": status,
                    })
        elif etype == "turn.completed":
            turn_events += 1
            raw_usage = ev.get("usage")
            if isinstance(raw_usage, dict) and raw_usage:
                usage_dict = dict(raw_usage)
                if not saw_turn1_usage:
                    turn1_prompt_tokens = int(
                        raw_usage.get("inputTokens") or raw_usage.get("prompt_tokens") or 0
                    )
                    turn1_cached_tokens = int(
                        raw_usage.get("cacheReadTokens") or raw_usage.get("cached_tokens") or 0
                    )
                    saw_turn1_usage = True
        elif etype == "turn.failed":
            turn_events += 1
            st = str(ev.get("status") or "failed")
            stop_reason = st
            if st == "timeout":
                timed_out_event = True
            elif st == "limit_exceeded":
                loop_aborted = True
            err = ev.get("error") or {}
            err_msg = err.get("message") if isinstance(err, dict) else str(err)
            harness_error = f"turn.failed ({st})" + (f": {err_msg}" if err_msg else "")
        elif etype == "exec.completed":
            res = ev.get("result") or {}
            st = str(res.get("status") or "")
            stop_reason = st or stop_reason
            if isinstance(res.get("usage"), dict) and res["usage"]:
                usage_dict = dict(res["usage"])
            out = res.get("output")
            if isinstance(out, str):
                final_text = out
            elif out is not None:
                final_text = json.dumps(out, ensure_ascii=False)
            if st == "timeout":
                timed_out_event = True
            elif st == "limit_exceeded":
                loop_aborted = True
            if st and st != "succeeded":
                err = res.get("error") or {}
                err_msg = err.get("message") if isinstance(err, dict) else str(err)
                harness_error = f"exec.completed ({st})" + (f": {err_msg}" if err_msg else "")

    if not final_text and last_agent_msg:
        final_text = last_agent_msg

    prompt_tokens = int(usage_dict.get("inputTokens") or usage_dict.get("prompt_tokens") or 0)
    cached_tokens = int(usage_dict.get("cacheReadTokens") or usage_dict.get("cached_tokens") or 0)
    completion_tokens = int(usage_dict.get("outputTokens") or usage_dict.get("completion_tokens") or 0)
    turns = max(len(assistant_steps), turn_events)
    if not saw_turn1_usage and turns == 1:
        turn1_prompt_tokens = prompt_tokens
        turn1_cached_tokens = cached_tokens

    return {
        "final_text": final_text,
        "stop_reason": stop_reason,
        "turns": turns,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "completion_tokens": completion_tokens,
        "kv_cache_hit_pct": _compute_kv_cache_hit_pct(prompt_tokens, cached_tokens),
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "tool_error_samples": tool_error_samples,
        "turn1_prompt_tokens": turn1_prompt_tokens,
        "turn1_cached_tokens": turn1_cached_tokens,
        "tool_trace": tool_trace,
        "loop_aborted": loop_aborted,
        "timed_out_event": timed_out_event,
        "sampling_params": {},
        "harness_error": harness_error,
    }


def resolve_mcode_launch() -> tuple[list[str] | None, str]:
    """Resolve mcode command prefix and display path (local cli.js, local wrapper, or PATH)."""
    if MCODE_CLI_JS.is_file():
        return ["node", str(MCODE_CLI_JS)], str(MCODE_CLI_JS)
    if MCODE_CMD.is_file():
        return [str(MCODE_CMD)], str(MCODE_CMD)
    on_path = shutil.which("mcode")
    if on_path:
        return [on_path], on_path
    return None, str(MCODE_CLI_JS)


def _mcode_base_cmd() -> list[str]:
    """Prefer direct `node <cli.js>` to avoid Windows cmd.exe metacharacter/newline mangling."""
    cmd, _ = resolve_mcode_launch()
    if cmd is not None:
        return cmd
    raise FileNotFoundError(
        f"mcode binary not found at {MCODE_CLI_JS}, {MCODE_CMD}, or on PATH"
    )


class McodeRunner:
    name = "mcode"

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "local",
        timeout_s: float = 300.0,
        max_steps: int = 40,
        prompt_mode: str = "coding",
        context_mode: str = "standard",
        context_limit: int = 131072,
        disable_web: bool = True,
        sampling_params: Mapping[str, object] | None = None,
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.max_steps = max_steps
        self.prompt_mode = prompt_mode
        self.context_mode = context_mode
        self.context_limit = context_limit
        self.disable_web = bool(disable_web)
        self.sampling_params = {
            str(k): v for k, v in (sampling_params or {}).items() if v is not None
        }
        self._provider_home_ctx: tempfile.TemporaryDirectory[str] | None = None
        self._provider_home: Path | None = None
        self._template_lock = threading.Lock()

    def _ensure_provider_template(self) -> Path:
        with self._template_lock:
            if self._provider_home is not None and self._provider_home.is_dir():
                return self._provider_home
            self._provider_home_ctx = tempfile.TemporaryDirectory(prefix="mcode_provider_tpl_")
            tpl_home = Path(self._provider_home_ctx.name)
            env = os.environ.copy()
            env["HOME"] = str(tpl_home)
            env["USERPROFILE"] = str(tpl_home)
            env["MCODE_LOCAL_KEY"] = self.api_key

            cmd = [
                *_mcode_base_cmd(),
                "provider",
                "add",
                "--name",
                "local-strata",
                "--base-url",
                self.base_url,
                "--api-format",
                "openai-completions",
                "--model",
                self.model,
                "--api-key-env",
                "MCODE_LOCAL_KEY",
                "--context-limit",
                str(self.context_limit),
                "--use",
            ]
            rc, stdout, stderr, timed_out, _ = _run_subprocess(
                cmd,
                cwd=tpl_home,
                env=env,
                timeout_s=min(90.0, max(30.0, self.timeout_s)),
            )
            if timed_out or rc != 0:
                raise RuntimeError(
                    f"mcode provider add failed (rc={rc}, timed_out={timed_out}): "
                    f"stdout={stdout[-400:]!r} stderr={stderr[-400:]!r}"
                )
            self._provider_home = tpl_home
            return tpl_home

    def close(self) -> None:
        if self._provider_home_ctx is not None:
            self._provider_home_ctx.cleanup()
            self._provider_home_ctx = None
            self._provider_home = None

    def run_task(
        self,
        task: TaskSpec,
        *,
        artifact_dir: Path,
        artifact_stem: str | None = None,
    ) -> RunMetrics:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        stem = artifact_stem or f"{self.name}__{task.id}"
        tpl_home = self._ensure_provider_template()

        with tempfile.TemporaryDirectory(prefix=f"mcode_bench_{task.id}_") as tmp:
            tmp_root = Path(tmp)
            sandbox = tmp_root / "sandbox"
            sandbox.mkdir(parents=True, exist_ok=True)
            iso_home = tmp_root / "home"
            iso_home.mkdir(parents=True, exist_ok=True)

            # Copy configured ~/.minimax provider profile into per-task isolated HOME
            tpl_minimax = tpl_home / ".minimax"
            if tpl_minimax.is_dir():
                shutil.copytree(tpl_minimax, iso_home / ".minimax")

            task.prepare_sandbox(sandbox)
            initial_solution = _read_solution_bytes(sandbox)
            initial_files = _capture_sandbox_text_files(sandbox)

            env = os.environ.copy()
            if self.disable_web:
                for key in STRIPPED_SEARCH_ENV_KEYS | _PENNA_SEARCH_ENV_NAMES:
                    env.pop(key, None)
            env["HOME"] = str(iso_home)
            env["USERPROFILE"] = str(iso_home)
            env["MCODE_LOCAL_KEY"] = self.api_key

            cmd = [
                *_mcode_base_cmd(),
                "exec",
                "--cwd",
                str(sandbox),
                "--permission",
                "full",
                "--prompt-mode",
                self.prompt_mode,
                "--mode",
                self.context_mode,
                "--max-steps",
                str(self.max_steps),
                "--timeout",
                f"{int(self.timeout_s)}s",
                "--output-format",
                "stream-json",
                task.prompt,
            ]

            # Add slight grace buffer on subprocess kill so mcode's own --timeout can flush turn.failed JSON
            rc, stdout, stderr, sub_timed_out, elapsed_s = _run_subprocess(
                cmd,
                cwd=sandbox,
                env=env,
                timeout_s=self.timeout_s + 15.0,
            )

            raw_stdout_path = artifact_dir / f"{stem}.stream.jsonl"
            raw_stdout_path.write_text(stdout, encoding="utf-8", errors="replace")

            stdout_events = _parse_jsonl_lines(stdout)
            tel = parse_mcode_telemetry(stdout_events)
            timed_out = sub_timed_out or bool(tel["timed_out_event"])
            deliverable_path = _snapshot_deliverable(
                stem, sandbox, artifact_dir, initial_bytes=initial_solution
            )
            snapshot_path = _snapshot_workspace_files(
                stem, sandbox, artifact_dir, initial_files=initial_files
            )

            grade = _evaluate_strict(
                task,
                sandbox,
                final_text=tel["final_text"],
                tool_trace=tel["tool_trace"],
                rc=rc,
                timed_out=timed_out,
                timeout_s=self.timeout_s,
                harness_error=tel["harness_error"],
            )
            grade_details = dict(grade.details)
            if self.sampling_params:
                grade_details["mcode_sampling_unverified"] = True

            metrics = RunMetrics(
                harness=self.name,
                task_id=task.id,
                axis=task.axis,
                source_dataset=task.source_dataset,
                passed=grade.passed,
                grade_reason=grade.reason,
                grade_details=grade_details,
                elapsed_s=elapsed_s,
                rc=rc,
                timed_out=timed_out,
                turns=tel["turns"],
                prompt_tokens=tel["prompt_tokens"],
                cached_tokens=tel["cached_tokens"],
                completion_tokens=tel["completion_tokens"],
                kv_cache_hit_pct=tel["kv_cache_hit_pct"],
                tool_calls=tel["tool_calls"],
                tool_errors=tel["tool_errors"],
                tool_error_samples=tel["tool_error_samples"],
                turn1_prompt_tokens=tel["turn1_prompt_tokens"],
                turn1_cached_tokens=tel["turn1_cached_tokens"],
                loop_aborted=tel["loop_aborted"],
                sampling_params=tel["sampling_params"],
                final_text=tel["final_text"],
                stop_reason=tel["stop_reason"],
                web_disabled=self.disable_web,
                raw_events_path=_relative_artifact_path(artifact_dir, raw_stdout_path),
                stderr_tail=stderr[-1000:],
                deliverable_path=deliverable_path,
                snapshot_path=snapshot_path,
            )
            return _finalize_run_metrics(metrics, model=self.model, tool_trace=tel["tool_trace"])


# ---------------------------------------------------------------------------
# OpenAI-Compatible Baseline Helpers (`raw` & `minimal`)
# ---------------------------------------------------------------------------

RAW_SYSTEM_PROMPT = (
    "You are a helpful assistant. Follow the user's instructions carefully "
    "and provide the final answer in the requested format."
)

MINIMAL_SYSTEM_PROMPT = (
    "You are a coding assistant working in a sandboxed workspace.\n"
    "Use read_file to inspect files and bash to run commands inside the workspace.\n"
    "Complete the user's task and respond with your final answer in the requested format."
)

MINIMAL_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a UTF-8 text file inside the workspace sandbox.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string", "description": "Relative path inside the workspace."}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Execute a shell command inside the workspace sandbox.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string", "description": "Shell command to run."}},
                "required": ["command"],
            },
        },
    },
]

_MAX_MINIMAL_OUTPUT_CHARS = 200_000

_MINIMAL_STRIPPED_ENV_NAMES = frozenset({
    "HF_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "SEARXNG_URL",
    "BRAVE_API_KEY",
    "TAVILY_API_KEY",
})


def _url_opener(url: str) -> urllib.request.OpenerDirector:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener()


def probe_endpoint(
    base_url: str,
    model: str = "",
    api_key: str = "local",
    timeout_s: float = 15.0,
) -> tuple[bool, str]:
    """Verify endpoint reachability and advertised model availability before running tasks.

    Queries ``GET {base_url}/models`` first; falls back to a 1-token
    ``POST {base_url}/chat/completions`` probe if ``/models`` returns 404 or 405.
    """
    base = base_url.strip().rstrip("/")
    parsed_url = urllib.parse.urlparse(base)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        return False, f"invalid base_url: {base_url!r}"

    models_url = f"{base}/models"
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(models_url, headers=headers, method="GET")
    opener = _url_opener(models_url)
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 405):
            if not model:
                return False, f"/models returned HTTP {exc.code} and no model was specified for /chat/completions probe"
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
            }
            body, err, _ = _post_chat_completions(
                base_url=base,
                api_key=api_key,
                payload=payload,
                timeout_s=timeout_s,
            )
            if body is not None:
                return True, f"/chat/completions probe ok (model={model!r})"
            return False, f"/models returned HTTP {exc.code} and /chat/completions probe failed: {err}"
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return False, f"GET {models_url} failed with HTTP {exc.code}: {err_body[:200]}"
    except (TimeoutError, socket.timeout):
        return False, f"GET {models_url} timed out after {timeout_s:.1f}s"
    except urllib.error.URLError as exc:
        return False, f"GET {models_url} failed: {exc.reason}"
    except OSError as exc:
        return False, f"GET {models_url} failed: {exc}"

    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        return False, f"invalid JSON from {models_url}: {exc}"
    if not isinstance(parsed, dict) or not isinstance(parsed.get("data"), list):
        return False, f"unexpected /models response shape from {models_url}"

    ids = [
        str(item["id"])
        for item in parsed["data"]
        if isinstance(item, dict) and item.get("id")
    ]
    if model and ids and model not in ids:
        return False, f"model {model!r} not found in /models: {ids[:10]}"
    return True, f"/models ok ({len(ids)} advertised, model={model!r})"


def _build_chat_payload(
    *,
    model: str,
    messages: list[dict[str, Any]],
    sampling_params: dict[str, Any],
    tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"model": model, "messages": messages}
    for k, v in sampling_params.items():
        if v is None:
            continue
        if k == "extra_body" and isinstance(v, dict):
            for ek, ev in v.items():
                if ek not in ("model", "messages", "tools", "tool_choice"):
                    payload[ek] = ev
        elif k not in ("model", "messages", "tools", "tool_choice"):
            payload[k] = v
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    return payload


def _post_chat_completions(
    *,
    base_url: str,
    api_key: str,
    payload: dict[str, Any],
    timeout_s: float,
) -> tuple[dict[str, Any] | None, str, bool]:
    """POST {base_url}/chat/completions via stdlib urllib. Returns (json_body, error, timed_out)."""
    if timeout_s <= 0:
        return None, f"timeout ({timeout_s:.1f}s remaining)", True
    url = f"{base_url.rstrip('/')}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    opener = _url_opener(url)
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return None, f"HTTP {exc.code}: {body[:400]}", False
    except (TimeoutError, socket.timeout):
        return None, f"request timeout ({timeout_s:.1f}s)", True
    except urllib.error.URLError as exc:
        is_to = isinstance(exc.reason, (TimeoutError, socket.timeout))
        return None, f"URLError: {exc.reason}", is_to
    except OSError as exc:
        return None, f"OSError: {exc}", False

    try:
        obj = json.loads(raw)
    except ValueError as exc:
        return None, f"invalid_json_response: {exc}: {raw[:200]}", False
    if not isinstance(obj, dict):
        return None, f"unexpected_response_type: {type(obj).__name__}", False
    return obj, "", False


def _extract_openai_usage(resp: dict[str, Any]) -> tuple[int, int, int]:
    usage = resp.get("usage") or {}
    if not isinstance(usage, dict):
        return 0, 0, 0
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    details = usage.get("prompt_tokens_details")
    cached_tokens = 0
    if isinstance(details, dict) and details.get("cached_tokens") is not None:
        cached_tokens = int(details.get("cached_tokens") or 0)
    elif usage.get("cached_tokens") is not None:
        cached_tokens = int(usage.get("cached_tokens") or 0)
    return prompt_tokens, cached_tokens, completion_tokens


def _write_jsonl(path: Path, events: list[dict[str, Any]]) -> None:
    text = "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events)
    path.write_text((text + "\n") if text else "", encoding="utf-8", errors="replace")


def _resolve_in_sandbox(sandbox: Path, raw_path: str) -> Path:
    root = sandbox.resolve()
    target = Path(raw_path)
    candidate = target.resolve() if target.is_absolute() else (root / target).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise PermissionError(f"path escapes sandbox: {raw_path!r}") from exc
    return candidate


def _find_bash_prefix() -> list[str]:
    if sys.platform == "win32":
        for candidate in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files (x86)\Git\bin\bash.exe",
        ):
            if os.path.isfile(candidate):
                return [candidate, "-c"]
        found = shutil.which("bash")
        if found and "system32\\bash.exe" not in found.lower():
            return [found, "-c"]
        return ["cmd.exe", "/c"]
    return [shutil.which("bash") or "/bin/sh", "-c"]


def _execute_minimal_tool(
    name: str,
    args: dict[str, Any],
    *,
    sandbox: Path,
    timeout_s: float,
) -> tuple[str, bool, int | None]:
    if name == "read_file":
        raw_path = args.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return "error: 'path' must be a non-empty string", True, None
        try:
            target = _resolve_in_sandbox(sandbox, raw_path)
            if not target.is_file():
                return f"error: file not found: {raw_path}", True, None
            content = target.read_text(encoding="utf-8", errors="replace")
        except (OSError, PermissionError) as exc:
            return f"error: {exc}", True, None
        if len(content) > _MAX_MINIMAL_OUTPUT_CHARS:
            return content[:_MAX_MINIMAL_OUTPUT_CHARS] + "\n...[truncated]", False, 0
        return content, False, 0

    if name == "bash":
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            return "error: 'command' must be a non-empty string", True, None
        cmd_timeout = max(1.0, min(60.0, timeout_s))
        prefix = _find_bash_prefix()
        env = os.environ.copy()
        for key in _MINIMAL_STRIPPED_ENV_NAMES:
            env.pop(key, None)
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        rc, stdout, stderr, timed_out, _ = _run_subprocess(
            [*prefix, command],
            cwd=sandbox,
            env=env,
            timeout_s=cmd_timeout,
        )
        parts: list[str] = []
        if stdout:
            parts.append(stdout)
        if stderr:
            parts.append(f"[stderr]\n{stderr}")
        if timed_out:
            parts.append(f"[error] command timed out after {cmd_timeout:.1f}s")
        parts.append(f"[exit_code={rc}]")
        out = "\n".join(parts)
        if len(out) > _MAX_MINIMAL_OUTPUT_CHARS:
            out = out[:_MAX_MINIMAL_OUTPUT_CHARS] + "\n...[truncated]"
        return out, (timed_out or rc != 0), rc

    return f"error: unknown tool {name!r}", True, None


# ---------------------------------------------------------------------------
# Raw Model Baseline Runner (`raw`)
# ---------------------------------------------------------------------------

class RawModelRunner:
    name = "raw"

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "local",
        timeout_s: float = 300.0,
        sampling_params: dict[str, Any] | None = None,
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.sampling_params = {k: v for k, v in (sampling_params or {}).items() if v is not None}

    def run_task(
        self,
        task: TaskSpec,
        *,
        artifact_dir: Path,
        artifact_stem: str | None = None,
    ) -> RunMetrics:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        stem = artifact_stem or f"{self.name}__{task.id}"
        started = time.perf_counter()
        events: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory(prefix=f"raw_bench_{task.id}_") as tmp:
            sandbox = Path(tmp) / "sandbox"
            sandbox.mkdir(parents=True, exist_ok=True)
            task.prepare_sandbox(sandbox)
            initial_solution = _read_solution_bytes(sandbox)
            initial_files = _capture_sandbox_text_files(sandbox)

            messages = [
                {"role": "system", "content": RAW_SYSTEM_PROMPT},
                {"role": "user", "content": task.prompt},
            ]
            payload = _build_chat_payload(
                model=self.model,
                messages=messages,
                sampling_params=self.sampling_params,
            )
            events.append({"type": "request", "turn": 1, "payload": payload})
            resp, err, timed_out = _post_chat_completions(
                base_url=self.base_url,
                api_key=self.api_key,
                payload=payload,
                timeout_s=self.timeout_s,
            )
            elapsed_s = round(time.perf_counter() - started, 3)

            prompt_tokens = cached_tokens = completion_tokens = 0
            final_text = ""
            stop_reason = ""
            rc = 0
            harness_error = err

            if resp is not None:
                events.append({"type": "response", "turn": 1, "body": resp})
                prompt_tokens, cached_tokens, completion_tokens = _extract_openai_usage(resp)
                choices = resp.get("choices") or []
                if choices and isinstance(choices[0], dict):
                    msg = choices[0].get("message") or {}
                    content = msg.get("content")
                    final_text = content if isinstance(content, str) else ""
                    stop_reason = str(choices[0].get("finish_reason") or "")
                else:
                    rc = -1
                    harness_error = "missing_choices"
            else:
                events.append({"type": "error", "turn": 1, "message": err, "timed_out": timed_out})
                rc = -1

            raw_path = artifact_dir / f"{stem}.stream.jsonl"
            _write_jsonl(raw_path, events)
            deliverable_path = _snapshot_deliverable(
                stem, sandbox, artifact_dir, initial_bytes=initial_solution
            )
            snapshot_path = _snapshot_workspace_files(
                stem, sandbox, artifact_dir, initial_files=initial_files
            )

            grade = _evaluate_strict(
                task,
                sandbox,
                final_text=final_text,
                tool_trace=[],
                rc=rc,
                timed_out=timed_out,
                timeout_s=self.timeout_s,
                harness_error=harness_error,
            )
            metrics = RunMetrics(
                harness=self.name,
                task_id=task.id,
                axis=task.axis,
                source_dataset=task.source_dataset,
                passed=grade.passed,
                grade_reason=grade.reason,
                grade_details=grade.details,
                elapsed_s=elapsed_s,
                rc=rc,
                timed_out=timed_out,
                turns=1,
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
                completion_tokens=completion_tokens,
                turn1_prompt_tokens=prompt_tokens,
                turn1_cached_tokens=cached_tokens,
                kv_cache_hit_pct=_compute_kv_cache_hit_pct(prompt_tokens, cached_tokens),
                tool_calls=0,
                tool_errors=0,
                loop_aborted=False,
                sampling_params=dict(self.sampling_params),
                final_text=final_text,
                stop_reason=stop_reason,
                web_disabled=True,
                raw_events_path=_relative_artifact_path(artifact_dir, raw_path),
                stderr_tail=harness_error[-1000:],
                deliverable_path=deliverable_path,
                snapshot_path=snapshot_path,
            )
            return _finalize_run_metrics(metrics, model=self.model)


# ---------------------------------------------------------------------------
# Minimal Tool Loop Runner (`minimal`)
# ---------------------------------------------------------------------------

class MinimalLoopRunner:
    name = "minimal"

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "local",
        timeout_s: float = 300.0,
        sampling_params: dict[str, Any] | None = None,
        max_steps: int = 20,
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.sampling_params = {k: v for k, v in (sampling_params or {}).items() if v is not None}
        self.max_steps = max_steps

    def run_task(
        self,
        task: TaskSpec,
        *,
        artifact_dir: Path,
        artifact_stem: str | None = None,
    ) -> RunMetrics:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        stem = artifact_stem or f"{self.name}__{task.id}"
        started = time.perf_counter()
        deadline = started + self.timeout_s
        events: list[dict[str, Any]] = []
        tool_trace: list[dict[str, Any]] = []
        tool_error_samples: list[str] = []
        prompt_tokens = cached_tokens = completion_tokens = 0
        turn1_prompt_tokens = turn1_cached_tokens = 0
        turns = tool_calls = tool_errors = 0
        final_text = ""
        stop_reason = ""
        harness_error = ""
        timed_out = False
        loop_aborted = False
        rc = 0

        with tempfile.TemporaryDirectory(prefix=f"minimal_bench_{task.id}_") as tmp:
            sandbox = Path(tmp) / "sandbox"
            sandbox.mkdir(parents=True, exist_ok=True)
            task.prepare_sandbox(sandbox)
            initial_solution = _read_solution_bytes(sandbox)
            initial_files = _capture_sandbox_text_files(sandbox)

            messages: list[dict[str, Any]] = [
                {"role": "system", "content": MINIMAL_SYSTEM_PROMPT},
                {"role": "user", "content": task.prompt},
            ]

            for step in range(1, self.max_steps + 1):
                remaining = deadline - time.perf_counter()
                if remaining <= 0:
                    timed_out = True
                    rc = -1
                    stop_reason = "timeout"
                    break

                payload = _build_chat_payload(
                    model=self.model,
                    messages=messages,
                    sampling_params=self.sampling_params,
                    tools=MINIMAL_TOOLS,
                )
                events.append({"type": "request", "turn": step, "payload": payload})
                resp, err, req_to = _post_chat_completions(
                    base_url=self.base_url,
                    api_key=self.api_key,
                    payload=payload,
                    timeout_s=remaining,
                )
                if resp is None:
                    events.append({"type": "error", "turn": step, "message": err, "timed_out": req_to})
                    harness_error = err
                    timed_out = req_to
                    rc = -1
                    stop_reason = "timeout" if req_to else "error"
                    break

                events.append({"type": "response", "turn": step, "body": resp})
                turns += 1
                p_tok, c_tok, o_tok = _extract_openai_usage(resp)
                if turns == 1:
                    turn1_prompt_tokens = p_tok
                    turn1_cached_tokens = c_tok
                prompt_tokens += p_tok
                cached_tokens += c_tok
                completion_tokens += o_tok

                choices = resp.get("choices") or []
                if not choices or not isinstance(choices[0], dict):
                    harness_error = "missing_choices"
                    rc = -1
                    stop_reason = "error"
                    break

                choice = choices[0]
                msg = choice.get("message") or {}
                content = msg.get("content") if isinstance(msg.get("content"), str) else ""
                req_tool_calls = msg.get("tool_calls") or []
                stop_reason = str(choice.get("finish_reason") or "")
                if content:
                    final_text = content

                if not req_tool_calls:
                    break

                assistant_msg: dict[str, Any] = {"role": "assistant", "content": content, "tool_calls": req_tool_calls}
                messages.append(assistant_msg)

                for tc in req_tool_calls:
                    tc_id = str(tc.get("id") or f"call_{tool_calls}")
                    fn = tc.get("function") or {}
                    t_name = str(fn.get("name") or "")
                    raw_args = fn.get("arguments")
                    tool_calls += 1
                    try:
                        parsed_args = raw_args if isinstance(raw_args, dict) else json.loads(raw_args or "{}")
                        if not isinstance(parsed_args, dict):
                            raise ValueError("arguments must be a JSON object")
                    except ValueError as exc:
                        result_text, is_err, exit_code = f"error: invalid JSON arguments: {exc}", True, None
                        parsed_args = {}
                    else:
                        rem = deadline - time.perf_counter()
                        if rem <= 0:
                            timed_out = True
                            rc = -1
                            stop_reason = "timeout"
                            break
                        result_text, is_err, exit_code = _execute_minimal_tool(
                            t_name, parsed_args, sandbox=sandbox, timeout_s=rem
                        )
                    if is_err:
                        tool_errors += 1
                        if len(tool_error_samples) < _MAX_TOOL_ERROR_SAMPLES:
                            tool_error_samples.append(_format_tool_error_sample(t_name, result_text))
                    tc_ev = {"event": "tool_call", "id": tc_id, "name": t_name, "args": parsed_args}
                    tr_ev = {
                        "event": "tool_result",
                        "id": tc_id,
                        "name": t_name,
                        "is_error": is_err,
                        "exit_code": exit_code,
                    }
                    tool_trace.extend((tc_ev, tr_ev))
                    events.append({"type": "tool_call", "turn": step, **tc_ev})
                    events.append({"type": "tool_result", "turn": step, **tr_ev, "content": result_text})
                    messages.append({"role": "tool", "tool_call_id": tc_id, "content": result_text})

                if timed_out:
                    break
            else:
                loop_aborted = True
                stop_reason = "max_steps"

            elapsed_s = round(time.perf_counter() - started, 3)
            raw_path = artifact_dir / f"{stem}.stream.jsonl"
            _write_jsonl(raw_path, events)
            deliverable_path = _snapshot_deliverable(
                stem, sandbox, artifact_dir, initial_bytes=initial_solution
            )
            snapshot_path = _snapshot_workspace_files(
                stem, sandbox, artifact_dir, initial_files=initial_files
            )

            grade = _evaluate_strict(
                task,
                sandbox,
                final_text=final_text,
                tool_trace=tool_trace,
                rc=rc,
                timed_out=timed_out,
                timeout_s=self.timeout_s,
                harness_error=harness_error,
            )
            metrics = RunMetrics(
                harness=self.name,
                task_id=task.id,
                axis=task.axis,
                source_dataset=task.source_dataset,
                passed=grade.passed,
                grade_reason=grade.reason,
                grade_details=grade.details,
                elapsed_s=elapsed_s,
                rc=rc,
                timed_out=timed_out,
                turns=turns,
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
                completion_tokens=completion_tokens,
                kv_cache_hit_pct=_compute_kv_cache_hit_pct(prompt_tokens, cached_tokens),
                tool_calls=tool_calls,
                tool_errors=tool_errors,
                tool_error_samples=tool_error_samples,
                turn1_prompt_tokens=turn1_prompt_tokens,
                turn1_cached_tokens=turn1_cached_tokens,
                loop_aborted=loop_aborted,
                sampling_params=dict(self.sampling_params),
                final_text=final_text,
                stop_reason=stop_reason,
                web_disabled=True,
                raw_events_path=_relative_artifact_path(artifact_dir, raw_path),
                stderr_tail=harness_error[-1000:],
                deliverable_path=deliverable_path,
                snapshot_path=snapshot_path,
            )
            return _finalize_run_metrics(metrics, model=self.model, tool_trace=tool_trace)


# ---------------------------------------------------------------------------
# External Local Peer CLI Runner
# ---------------------------------------------------------------------------

def _as_int_metric(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _as_float_metric(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _parse_peer_cli_telemetry(raw_stdout: str) -> dict[str, object]:
    """Extract normalized metrics from external peer CLI JSONL or plain-text stdout."""
    events = _parse_jsonl_lines(raw_stdout)
    final_text = ""
    last_text = ""
    stop_reason = ""
    harness_error = ""
    turns = 0
    prompt_tokens = 0
    cached_tokens = 0
    completion_tokens = 0
    turn1_prompt_tokens = 0
    turn1_cached_tokens = 0
    saw_turn1_usage = False
    cost_usd: float | None = None
    tool_calls = 0
    tool_errors = 0
    tool_error_samples: list[str] = []
    tool_trace: list[dict[str, object]] = []

    for ev in events:
        etype = str(ev.get("type") or "").strip().lower()

        raw_usage = ev.get("usage")
        if isinstance(raw_usage, Mapping):
            p_tok = _as_int_metric(
                raw_usage.get("input_tokens")
                or raw_usage.get("prompt_tokens")
                or raw_usage.get("inputTokens")
            )
            c_tok = _as_int_metric(
                raw_usage.get("cached_input_tokens")
                or raw_usage.get("cache_read_input_tokens")
                or raw_usage.get("cached_tokens")
                or raw_usage.get("cacheReadTokens")
            )
            o_tok = _as_int_metric(
                raw_usage.get("output_tokens")
                or raw_usage.get("completion_tokens")
                or raw_usage.get("outputTokens")
            )
            if p_tok or c_tok or o_tok:
                if not saw_turn1_usage:
                    turn1_prompt_tokens = p_tok
                    turn1_cached_tokens = c_tok
                    saw_turn1_usage = True
                prompt_tokens += p_tok
                cached_tokens += c_tok
                completion_tokens += o_tok

        for cost_key in ("cost_usd", "total_cost_usd", "cost"):
            parsed_cost = _as_float_metric(ev.get(cost_key))
            if parsed_cost is not None:
                cost_usd = parsed_cost
                break

        if etype in ("turn.completed", "turn_end", "step_finish"):
            turns += 1
        elif etype == "result":
            turns = max(turns, _as_int_metric(ev.get("num_turns"), turns))
            res_text = ev.get("result") or ev.get("final_text") or ev.get("message")
            if isinstance(res_text, str) and res_text.strip():
                final_text = res_text.strip()
            st = str(ev.get("stop_reason") or ev.get("subtype") or "").strip()
            if st:
                stop_reason = st
            if bool(ev.get("is_error")):
                harness_error = str(ev.get("error") or res_text or "peer CLI reported error")
        elif etype in ("done", "completed", "exec.completed"):
            res = ev.get("result")
            if isinstance(res, Mapping):
                out = res.get("output") or res.get("final_text")
                if isinstance(out, str) and out.strip():
                    final_text = out.strip()
                st = str(res.get("status") or "").strip()
                if st:
                    stop_reason = st
            else:
                out = ev.get("final_text") or ev.get("text")
                if isinstance(out, str) and out.strip():
                    final_text = out.strip()
                st = str(ev.get("stop_reason") or "").strip()
                if st:
                    stop_reason = st
        elif etype in ("tool_call", "tool_use"):
            tool_calls += 1
            t_name = str(ev.get("name") or ev.get("tool") or "")
            tool_trace.append({"event": "tool_call", "name": t_name})
        elif etype == "tool_result":
            is_err = bool(ev.get("is_error") or ev.get("error"))
            if is_err:
                tool_errors += 1
                t_name = str(ev.get("name") or ev.get("tool") or "tool")
                if len(tool_error_samples) < _MAX_TOOL_ERROR_SAMPLES:
                    tool_error_samples.append(
                        _format_tool_error_sample(t_name, ev.get("error") or ev.get("content"))
                    )
        elif etype in ("item.completed", "message", "assistant"):
            item = ev.get("item")
            if isinstance(item, Mapping):
                itype = str(item.get("type") or "").lower()
                if itype in ("agent_message", "message", "text"):
                    txt = item.get("text") or item.get("content")
                    if isinstance(txt, str) and txt.strip():
                        last_text = txt.strip()
                elif itype in ("command_execution", "tool_call", "mcp_tool_call"):
                    tool_calls += 1
                    t_name = str(item.get("name") or itype)
                    exit_code = item.get("exit_code")
                    is_err = bool(item.get("error")) or (
                        isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code != 0
                    )
                    if is_err:
                        tool_errors += 1
                        if len(tool_error_samples) < _MAX_TOOL_ERROR_SAMPLES:
                            tool_error_samples.append(
                                _format_tool_error_sample(t_name, item.get("error") or item.get("aggregated_output"))
                            )
                    tool_trace.append({"event": "tool_call", "name": t_name, "is_error": is_err})
            else:
                txt = ev.get("text") or ev.get("content")
                if isinstance(txt, str) and txt.strip():
                    last_text = txt.strip()
        elif etype == "error":
            harness_error = str(ev.get("message") or ev.get("error") or "peer CLI error")

    if not final_text:
        final_text = last_text if last_text else ("" if events else raw_stdout.strip())
    if turns == 0 and (final_text or events):
        turns = 1

    return {
        "final_text": final_text,
        "stop_reason": stop_reason,
        "harness_error": harness_error,
        "turns": turns,
        "prompt_tokens": prompt_tokens,
        "cached_tokens": cached_tokens,
        "completion_tokens": completion_tokens,
        "turn1_prompt_tokens": turn1_prompt_tokens,
        "turn1_cached_tokens": turn1_cached_tokens,
        "cost_usd": cost_usd,
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "tool_error_samples": tool_error_samples,
        "tool_trace": tool_trace,
    }


def _pin_host_uv_dirs(
    env: dict[str, str],
    *,
    platform: str = sys.platform,
    host_env: Mapping[str, str] | None = None,
    host_home: Path | None = None,
) -> None:
    """Keep POSIX uvx cache and managed Python dirs on the host instead of disposable iso_home."""
    if platform == "win32":
        return
    src_env = os.environ if host_env is None else host_env
    home = Path.home() if host_home is None else host_home
    if not env.get("UV_CACHE_DIR", "").strip():
        xdg_cache = src_env.get("XDG_CACHE_HOME", "").strip()
        if xdg_cache:
            env["UV_CACHE_DIR"] = str(Path(xdg_cache) / "uv")
        elif platform == "darwin":
            env["UV_CACHE_DIR"] = str(home / "Library" / "Caches" / "uv")
        else:
            env["UV_CACHE_DIR"] = str(home / ".cache" / "uv")
    if not env.get("UV_PYTHON_INSTALL_DIR", "").strip():
        xdg_data = src_env.get("XDG_DATA_HOME", "").strip()
        host_data = Path(xdg_data) if xdg_data else (home / ".local" / "share")
        env["UV_PYTHON_INSTALL_DIR"] = str(host_data / "uv" / "python")


class ExternalPeerCliRunner:
    """Benchmark runner launching an isolated external peer coding harness CLI."""

    def __init__(
        self,
        *,
        peer_name: str,
        base_url: str,
        model: str,
        api_key: str = "local",
        timeout_s: float = 300.0,
        sampling_params: Mapping[str, object] | None = None,
        disable_web: bool = True,
        executable_override: str | None = None,
    ) -> None:
        key = peer_name.strip().lower()
        if key not in LOCAL_PEER_HARNESSES:
            valid = ", ".join(repr(n) for n in LOCAL_PEER_HARNESSES)
            raise ValueError(f"Unsupported local peer harness {peer_name!r}; expected one of {valid}")
        self.name = key
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.sampling_params: dict[str, object] = {
            str(k): v for k, v in (sampling_params or {}).items() if v is not None
        }
        self.disable_web = bool(disable_web)
        self.executable_override = (executable_override or "").strip() or None

    def _resolve_executable(self, default_bin: str, env: Mapping[str, str]) -> str | None:
        candidate = (self.executable_override or default_bin).strip()
        if not candidate:
            return None
        cand_path = Path(candidate)
        if cand_path.is_file():
            return str(cand_path.resolve())
        return shutil.which(candidate, path=env.get("PATH"))

    def run_task(
        self,
        task: TaskSpec,
        *,
        artifact_dir: Path,
        artifact_stem: str | None = None,
    ) -> RunMetrics:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        stem = artifact_stem or f"{self.name}__{task.id}"

        with tempfile.TemporaryDirectory(prefix=f"peer_bench_{self.name}_{task.id}_") as tmp:
            tmp_root = Path(tmp)
            sandbox = tmp_root / "sandbox"
            sandbox.mkdir(parents=True, exist_ok=True)
            iso_home = tmp_root / "home"
            iso_home.mkdir(parents=True, exist_ok=True)

            task.prepare_sandbox(sandbox)
            initial_solution = _read_solution_bytes(sandbox)
            initial_files = _capture_sandbox_text_files(sandbox)

            cmd, env = build_local_peer_command(
                self.name,
                prompt=task.prompt,
                workdir=sandbox,
                base_url=self.base_url,
                model=self.model,
                api_key=self.api_key,
                sandbox_home=iso_home,
                disable_web=self.disable_web,
            )
            default_bin = cmd[0]
            resolved_exe = self._resolve_executable(default_bin, env)
            run_cmd: list[str] | None = (
                [resolved_exe, *cmd[1:]] if resolved_exe is not None else None
            )
            if run_cmd is None and self.executable_override is None:
                ephem = build_ephemeral_peer_spec(
                    self.name,
                    prompt=task.prompt,
                    workdir=sandbox,
                    base_url=self.base_url,
                    model=self.model,
                    api_key=self.api_key,
                )
                if ephem.mode == "ephemeral_uvx" and ephem.command:
                    uvx_exe = self._resolve_executable(ephem.command[0], env)
                    if uvx_exe is not None:
                        for env_key, env_val in ephem.env_overrides.items():
                            if env_key == "UV_PYTHON" and env.get(env_key, "").strip():
                                continue
                            env[env_key] = env_val
                        _pin_host_uv_dirs(env)
                        run_cmd = [uvx_exe, *ephem.command[1:]]
            raw_stdout_path = artifact_dir / f"{stem}.stream.jsonl"

            if run_cmd is None:
                missing_msg = f"peer_binary_missing: {default_bin!r} not found on PATH for harness {self.name!r}"
                raw_stdout_path.write_text("", encoding="utf-8")
                metrics = RunMetrics(
                    harness=self.name,
                    task_id=task.id,
                    axis=task.axis,
                    source_dataset=task.source_dataset,
                    passed=False,
                    grade_reason=missing_msg,
                    grade_details={"missing_binary": default_bin},
                    elapsed_s=0.0,
                    rc=-1,
                    timed_out=False,
                    turns=0,
                    prompt_tokens=0,
                    cached_tokens=0,
                    completion_tokens=0,
                    kv_cache_hit_pct=0.0,
                    tool_calls=0,
                    tool_errors=0,
                    loop_aborted=False,
                    sampling_params=dict(self.sampling_params),
                    final_text="",
                    stop_reason="binary_missing",
                    web_disabled=self.disable_web,
                    raw_events_path=_relative_artifact_path(artifact_dir, raw_stdout_path),
                    stderr_tail=missing_msg,
                )
                return _finalize_run_metrics(metrics, model=self.model)

            rc, stdout, stderr, timed_out, elapsed_s = _run_subprocess(
                run_cmd,
                cwd=sandbox,
                env=env,
                timeout_s=self.timeout_s,
            )
            raw_stdout_path.write_text(stdout, encoding="utf-8", errors="replace")

            tel = _parse_peer_cli_telemetry(stdout)
            raw_trace = tel["tool_trace"]
            tool_trace: list[dict[str, Any]] = [
                dict(entry) for entry in raw_trace if isinstance(entry, Mapping)
            ] if isinstance(raw_trace, list) else []
            deliverable_path = _snapshot_deliverable(
                stem, sandbox, artifact_dir, initial_bytes=initial_solution
            )
            snapshot_path = _snapshot_workspace_files(
                stem, sandbox, artifact_dir, initial_files=initial_files
            )

            grade = _evaluate_strict(
                task,
                sandbox,
                final_text=str(tel["final_text"]),
                tool_trace=tool_trace,
                rc=rc,
                timed_out=timed_out,
                timeout_s=self.timeout_s,
                harness_error=str(tel["harness_error"]),
            )

            prompt_tokens = _as_int_metric(tel["prompt_tokens"])
            cached_tokens = _as_int_metric(tel["cached_tokens"])
            completion_tokens = _as_int_metric(tel["completion_tokens"])
            raw_err_samples = tel["tool_error_samples"]
            err_samples = [str(s) for s in raw_err_samples] if isinstance(raw_err_samples, list) else []

            metrics = RunMetrics(
                harness=self.name,
                task_id=task.id,
                axis=task.axis,
                source_dataset=task.source_dataset,
                passed=grade.passed,
                grade_reason=grade.reason,
                grade_details=grade.details,
                elapsed_s=elapsed_s,
                rc=rc,
                timed_out=timed_out,
                turns=_as_int_metric(tel["turns"]),
                prompt_tokens=prompt_tokens,
                cached_tokens=cached_tokens,
                completion_tokens=completion_tokens,
                kv_cache_hit_pct=_compute_kv_cache_hit_pct(prompt_tokens, cached_tokens),
                tool_calls=_as_int_metric(tel["tool_calls"]),
                tool_errors=_as_int_metric(tel["tool_errors"]),
                tool_error_samples=err_samples,
                turn1_prompt_tokens=_as_int_metric(tel["turn1_prompt_tokens"]),
                turn1_cached_tokens=_as_int_metric(tel["turn1_cached_tokens"]),
                loop_aborted=False,
                sampling_params=dict(self.sampling_params),
                final_text=str(tel["final_text"]),
                stop_reason=str(tel["stop_reason"]),
                web_disabled=self.disable_web,
                raw_events_path=_relative_artifact_path(artifact_dir, raw_stdout_path),
                stderr_tail=stderr[-1000:],
                deliverable_path=deliverable_path,
                snapshot_path=snapshot_path,
            )
            finalized = _finalize_run_metrics(metrics, model=self.model, tool_trace=tool_trace)
            emitted_cost = _as_float_metric(tel["cost_usd"])
            if emitted_cost is not None:
                finalized.cost_usd = emitted_cost
            return finalized


# ---------------------------------------------------------------------------
# Runner Registry
# ---------------------------------------------------------------------------

RunnerFactory = Callable[[RunnerConfig], BenchmarkRunner]

RUNNER_REGISTRY: dict[str, RunnerFactory] = {
    "raw": lambda cfg: RawModelRunner(
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
    ),
    "minimal": lambda cfg: MinimalLoopRunner(
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        max_steps=cfg.minimal_max_steps,
    ),
    "penna": lambda cfg: PennaRunner(
        name="penna",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
        context_tokens=cfg.context_tokens,
    ),
    "penna_no_memory": lambda cfg: PennaRunner(
        name="penna_no_memory",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
        context_tokens=cfg.context_tokens,
        auto_memory=False,
        memory_recall="index_only",
        allow_memory_write=False,
    ),
    "penna_no_compact": lambda cfg: PennaRunner(
        name="penna_no_compact",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
        context_tokens=cfg.context_tokens,
        compaction_strategy="sync",
        compact_threshold=1.0,
        compact_clear_ratio=1.0,
    ),
    "penna_compact_stress": lambda cfg: PennaRunner(
        name="penna_compact_stress",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
        context_tokens=cfg.context_tokens if cfg.context_tokens is not None else 12000,
        compaction_strategy="sync",
        compact_threshold=0.60,
        compact_clear_ratio=0.45,
    ),
    "penna_no_guard": lambda cfg: PennaRunner(
        name="penna_no_guard",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
        context_tokens=cfg.context_tokens,
        loop_guard_enabled=False,
    ),
    "penna_no_subagent": lambda cfg: PennaRunner(
        name="penna_no_subagent",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
        context_tokens=cfg.context_tokens,
        disable_subagents=True,
    ),
    "penna_eager_tools": lambda cfg: PennaRunner(
        name="penna_eager_tools",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
        context_tokens=cfg.context_tokens,
        eager_tools=True,
    ),
    "mcode": lambda cfg: McodeRunner(
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        max_steps=cfg.mcode_max_steps,
        prompt_mode=cfg.mcode_prompt_mode,
        context_mode=cfg.mcode_context_mode,
        disable_web=cfg.disable_web,
        sampling_params=cfg.sampling_params,
    ),
    "opencode": lambda cfg: ExternalPeerCliRunner(
        peer_name="opencode",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
    ),
    "codex": lambda cfg: ExternalPeerCliRunner(
        peer_name="codex",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
    ),
    "claude-code": lambda cfg: ExternalPeerCliRunner(
        peer_name="claude-code",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
    ),
    "mini-swe-agent": lambda cfg: ExternalPeerCliRunner(
        peer_name="mini-swe-agent",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
    ),
    "aider": lambda cfg: ExternalPeerCliRunner(
        peer_name="aider",
        base_url=cfg.base_url,
        model=cfg.model,
        api_key=cfg.api_key,
        timeout_s=cfg.timeout_s,
        sampling_params=cfg.sampling_params,
        disable_web=cfg.disable_web,
    ),
}


def build_runner(
    harness: str,
    *,
    base_url: str,
    model: str,
    api_key: str = "local",
    timeout_s: float = 300.0,
    sampling_params: dict[str, Any] | None = None,
    disable_web: bool = True,
    mcode_prompt_mode: str = "coding",
    mcode_context_mode: str = "standard",
    mcode_max_steps: int = 40,
    minimal_max_steps: int = 20,
    context_tokens: int | None = None,
) -> BenchmarkRunner:
    h = harness.strip().lower()
    factory = RUNNER_REGISTRY.get(h)
    if factory is None:
        valid = ", ".join(repr(k) for k in sorted(RUNNER_REGISTRY))
        raise ValueError(f"Unknown harness {harness!r}; expected one of {valid}")
    cfg = RunnerConfig(
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout_s=timeout_s,
        sampling_params=dict(sampling_params) if sampling_params else {},
        disable_web=disable_web,
        mcode_prompt_mode=mcode_prompt_mode,
        mcode_context_mode=mcode_context_mode,
        mcode_max_steps=mcode_max_steps,
        minimal_max_steps=minimal_max_steps,
        context_tokens=context_tokens,
    )
    return factory(cfg)
