"""Harness adapters for executing benchmark tasks against `penna` and `mcode`.

Each runner executes inside a fresh per-task sandbox and isolated HOME/USERPROFILE
directory, captures raw stream-json + trace telemetry, enforces strict zero-trust
failure handling (timeouts, non-zero exit codes, harness errors, and grader
exceptions always score FAIL), and returns a structured RunMetrics record.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .tasks import GradeResult, TaskSpec

BENCH_ROOT = Path(__file__).resolve().parent
MCODE_CLI_JS = BENCH_ROOT / ".tools" / "node_modules" / "@minimax-ai" / "code" / "cli.js"
MCODE_CMD = BENCH_ROOT / ".tools" / "node_modules" / ".bin" / ("mcode.cmd" if sys.platform == "win32" else "mcode")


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
    grade_details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _compute_kv_cache_hit_pct(prompt_tokens: int, cached_tokens: int) -> float:
    if cached_tokens <= 0:
        return 0.0
    denom = prompt_tokens if prompt_tokens >= cached_tokens else (prompt_tokens + cached_tokens)
    if denom <= 0:
        return 0.0
    return round(100.0 * cached_tokens / denom, 2)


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

def _find_latest_penna_trace(penna_home: Path, sandbox: Path) -> Path | None:
    candidates: list[Path] = []
    for root in (penna_home / "projects", sandbox / ".penna" / "traces"):
        if root.is_dir():
            candidates.extend(root.rglob("events.jsonl"))
    if not candidates:
        return None
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return candidates[0]


def parse_penna_telemetry(
    stdout_events: list[dict[str, Any]],
    trace_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Extract normalized metrics from Penna stream-json + trace events.jsonl."""
    final_text = ""
    text_chunks: list[str] = []
    stop_reason = ""
    turns = 0
    tool_calls = 0
    tool_errors = 0
    tool_trace: list[dict[str, Any]] = []
    loop_aborted = False
    harness_error = ""

    # Parse stdout stream-json for execution flow, final_text, tool trace, errors
    for ev in stdout_events:
        etype = str(ev.get("type") or "")
        if etype == "text_delta":
            text_chunks.append(str(ev.get("text") or ""))
        elif etype == "stream_restart":
            text_chunks.clear()
        elif etype == "tool_call":
            tool_calls += 1
            tool_trace.append({
                "event": "tool_call",
                "id": ev.get("id", ""),
                "name": ev.get("name", ""),
                "args": ev.get("args", {}),
            })
        elif etype == "tool_result":
            is_err = bool(ev.get("is_error"))
            if is_err:
                tool_errors += 1
            tool_trace.append({
                "event": "tool_result",
                "id": ev.get("tool_call_id", ""),
                "name": ev.get("name", ""),
                "is_error": is_err,
                "exit_code": ev.get("exit_code"),
            })
        elif etype == "turn_end":
            t = int(ev.get("turn") or 0) + 1
            turns = max(turns, t)
        elif etype == "repetition_warning":
            loop_aborted = True
        elif etype == "notice":
            ntext = str(ev.get("text") or "")
            if "[circuit_open]" in ntext or "loop" in ntext.lower() and "abort" in ntext.lower():
                loop_aborted = True
        elif etype == "error":
            harness_error = str(ev.get("message") or "penna error")
        elif etype == "done":
            final_text = str(ev.get("final_text") or "")
            stop_reason = str(ev.get("stop_reason") or "")
            if int(ev.get("turns") or 0) > 0:
                turns = int(ev["turns"])
            if stop_reason in ("max_turns", "token_budget"):
                loop_aborted = True
            elif stop_reason == "error":
                term = ev.get("terminal") or {}
                harness_error = str(term.get("message") or harness_error or "stop_reason=error")

    if not final_text and text_chunks:
        final_text = "".join(text_chunks)

    # Parse real usage & sampling from trace events.jsonl (preferred), falling back to stdout stream-json
    prompt_tokens = 0
    cached_tokens = 0
    completion_tokens = 0
    sampling_params: dict[str, Any] = {}

    trace_usage_rows = [e for e in trace_events if e.get("type") == "usage"]
    trace_model_calls = [e for e in trace_events if e.get("type") == "model_call"]

    for mc in trace_model_calls:
        if isinstance(mc.get("sampling"), dict) and mc["sampling"]:
            # Prefer lead turn sampling over aux roles
            if mc.get("role") == "turn" or not sampling_params:
                sampling_params = dict(mc["sampling"])

    if trace_usage_rows:
        for u in trace_usage_rows:
            prompt_tokens += int(u.get("prompt_tokens") or 0)
            cached_tokens += int(u.get("cached_tokens") or 0)
            completion_tokens += int(u.get("completion_tokens") or 0)
    elif trace_model_calls:
        for mc in trace_model_calls:
            u = mc.get("usage") or {}
            prompt_tokens += int(u.get("prompt_tokens") or 0)
            cached_tokens += int(u.get("cached_tokens") or 0)
            completion_tokens += int(u.get("completion_tokens") or 0)
    else:
        for ev in stdout_events:
            if ev.get("type") == "usage":
                prompt_tokens += int(ev.get("prompt_tokens") or 0)
                cached_tokens += int(ev.get("cached_tokens") or 0)
                completion_tokens += int(ev.get("completion_tokens") or 0)

    # Also check trace for circuit_open / repetition warnings if stdout missed them
    for ev in trace_events:
        if ev.get("type") == "repetition_warning":
            loop_aborted = True
        elif ev.get("type") == "notice" and "[circuit_open]" in str(ev.get("text") or ""):
            loop_aborted = True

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
        "tool_trace": tool_trace,
        "loop_aborted": loop_aborted,
        "sampling_params": sampling_params,
        "harness_error": harness_error,
    }


class PennaRunner:
    name = "penna"

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "local",
        timeout_s: float = 300.0,
        python_exe: str = sys.executable,
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.python_exe = python_exe

    def run_task(self, task: TaskSpec, *, artifact_dir: Path) -> RunMetrics:
        artifact_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f"penna_bench_{task.id}_") as tmp:
            tmp_root = Path(tmp)
            sandbox = tmp_root / "sandbox"
            sandbox.mkdir(parents=True, exist_ok=True)
            iso_home = tmp_root / "home"
            iso_home.mkdir(parents=True, exist_ok=True)
            penna_home = iso_home / ".penna"

            task.prepare_sandbox(sandbox)

            env = os.environ.copy()
            env["HOME"] = str(iso_home)
            env["USERPROFILE"] = str(iso_home)
            env["PENNA_HOME"] = str(penna_home)
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            env["AGENT_TUI"] = "0"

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
                "--output-format",
                "stream-json",
                "-p",
                task.prompt,
            ]

            rc, stdout, stderr, timed_out, elapsed_s = _run_subprocess(
                cmd,
                cwd=sandbox,
                env=env,
                timeout_s=self.timeout_s,
            )

            raw_stdout_path = artifact_dir / f"{self.name}__{task.id}.stream.jsonl"
            raw_stdout_path.write_text(stdout, encoding="utf-8", errors="replace")

            trace_events: list[dict[str, Any]] = []
            trace_file = _find_latest_penna_trace(penna_home, sandbox)
            if trace_file is not None and trace_file.is_file():
                trace_copy = artifact_dir / f"{self.name}__{task.id}.trace.jsonl"
                shutil.copy2(trace_file, trace_copy)
                trace_events = _parse_jsonl_lines(trace_copy.read_text("utf-8", errors="replace"))

            stdout_events = _parse_jsonl_lines(stdout)
            tel = parse_penna_telemetry(stdout_events, trace_events)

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

            return RunMetrics(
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
                turns=tel["turns"],
                prompt_tokens=tel["prompt_tokens"],
                cached_tokens=tel["cached_tokens"],
                completion_tokens=tel["completion_tokens"],
                kv_cache_hit_pct=tel["kv_cache_hit_pct"],
                tool_calls=tel["tool_calls"],
                tool_errors=tel["tool_errors"],
                loop_aborted=tel["loop_aborted"],
                sampling_params=tel["sampling_params"],
                final_text=tel["final_text"],
                stop_reason=tel["stop_reason"],
                raw_events_path=str(raw_stdout_path),
                stderr_tail=stderr[-1000:],
            )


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
    assistant_steps: set[str] = set()
    turn_events = 0
    seen_tool_ids: set[str] = set()
    tool_calls = 0
    tool_errors = 0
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
                    if is_err:
                        tool_errors += 1
                    tool_trace.append({
                        "event": "tool_call",
                        "id": tc_id,
                        "name": str(tc.get("name") or tc.get("toolName") or ""),
                        "is_error": is_err,
                        "status": status,
                    })
        elif etype == "turn.completed":
            turn_events += 1
            if isinstance(ev.get("usage"), dict) and ev["usage"]:
                usage_dict = dict(ev["usage"])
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
        "tool_trace": tool_trace,
        "loop_aborted": loop_aborted,
        "timed_out_event": timed_out_event,
        "sampling_params": {},
        "harness_error": harness_error,
    }


def _mcode_base_cmd() -> list[str]:
    """Prefer direct `node <cli.js>` to avoid Windows cmd.exe metacharacter/newline mangling."""
    if MCODE_CLI_JS.is_file():
        return ["node", str(MCODE_CLI_JS)]
    if MCODE_CMD.is_file():
        return [str(MCODE_CMD)]
    raise FileNotFoundError(f"Isolated mcode binary not found at {MCODE_CLI_JS} or {MCODE_CMD}")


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
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.max_steps = max_steps
        self.prompt_mode = prompt_mode
        self.context_mode = context_mode
        self.context_limit = context_limit
        self._provider_home_ctx: tempfile.TemporaryDirectory[str] | None = None
        self._provider_home: Path | None = None

    def _ensure_provider_template(self) -> Path:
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

    def run_task(self, task: TaskSpec, *, artifact_dir: Path) -> RunMetrics:
        artifact_dir.mkdir(parents=True, exist_ok=True)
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

            env = os.environ.copy()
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

            raw_stdout_path = artifact_dir / f"{self.name}__{task.id}.stream.jsonl"
            raw_stdout_path.write_text(stdout, encoding="utf-8", errors="replace")

            stdout_events = _parse_jsonl_lines(stdout)
            tel = parse_mcode_telemetry(stdout_events)
            timed_out = sub_timed_out or bool(tel["timed_out_event"])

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

            return RunMetrics(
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
                turns=tel["turns"],
                prompt_tokens=tel["prompt_tokens"],
                cached_tokens=tel["cached_tokens"],
                completion_tokens=tel["completion_tokens"],
                kv_cache_hit_pct=tel["kv_cache_hit_pct"],
                tool_calls=tel["tool_calls"],
                tool_errors=tel["tool_errors"],
                loop_aborted=tel["loop_aborted"],
                sampling_params=tel["sampling_params"],
                final_text=tel["final_text"],
                stop_reason=tel["stop_reason"],
                raw_events_path=str(raw_stdout_path),
                stderr_tail=stderr[-1000:],
            )


def build_runner(
    harness: str,
    *,
    base_url: str,
    model: str,
    api_key: str = "local",
    timeout_s: float = 300.0,
    mcode_prompt_mode: str = "coding",
    mcode_context_mode: str = "standard",
    mcode_max_steps: int = 40,
) -> PennaRunner | McodeRunner:
    h = harness.strip().lower()
    if h == "penna":
        return PennaRunner(base_url=base_url, model=model, api_key=api_key, timeout_s=timeout_s)
    if h == "mcode":
        return McodeRunner(
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout_s=timeout_s,
            max_steps=mcode_max_steps,
            prompt_mode=mcode_prompt_mode,
            context_mode=mcode_context_mode,
        )
    raise ValueError(f"Unknown harness {harness!r}; expected 'penna' or 'mcode'")
