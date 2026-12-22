from __future__ import annotations

import asyncio
import codecs
import itertools
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from penna.config.defaults import float_constant, int_constant
from penna.sandbox.sandbox import (
    SandboxedProcessTree,
    SandboxPolicy,
    spawn_sandboxed_shell,
)
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.tools.remote.transport import RemoteConnectionError, RemoteRpcError
from penna.utils.humanize import fmt_bytes
from penna.utils.shell import (
    MAX_STREAM_BYTES,
    PIPE_CLOSE_GRACE_S,
    PROGRESS_STEP_BYTES,
    ProcessTree,
    collect,
    current_shell,
    decode,
    wait_exited,
)

SHUTDOWN_WAIT_SECONDS = 0.4
FINISHED_JOBS_KEPT = 32
JOB_OUTPUT_LIMIT = 1_000_000

MONITOR_BATCH_S = 0.2                  # stdout lines that arrive within this time of the first one go in one notice
MONITOR_RATE_LIMIT = 30                # more than this many events in MONITOR_RATE_WINDOW_S stops the monitor
MONITOR_RATE_WINDOW_S = 60.0
MONITOR_LINE_CHARS = 1000
MONITOR_DEFAULT_TIMEOUT_MS = 300_000
MONITOR_MAX_TIMEOUT_MS = 1_800_000


@dataclass
class Monitor:
    """A job whose stdout lines are events. stderr is not an event: it only goes to the job output (BashOutput)."""
    description: str
    timeout_s: float
    events: int = 0
    partial: str = ""                  # the last stdout line, still without its newline
    pending: list[str] = field(default_factory=list)
    recent: deque[float] = field(default_factory=deque)
    stop_reason: str = ""              # "timeout" or "rate" when this module stopped it
    flush_timer: asyncio.TimerHandle | None = None
    timeout_timer: asyncio.TimerHandle | None = None
    attached: bool = False             # True when attached to an existing background Bash job
    agent: str = ""                    # notice recipient override (defaults to job.agent)


@dataclass
class Job:
    id: str
    command: str
    agent: str
    proc: asyncio.subprocess.Process
    tree: ProcessTree | SandboxedProcessTree
    read_pos: int = 0
    unseen_dropped: int = 0
    done: bool = False
    notify: bool = True
    task: asyncio.Task[None] | None = None
    wal: Callable[..., None] | None = None
    monitor: Monitor | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    _chunks: deque[str] = field(default_factory=deque, init=False, repr=False, compare=False)
    _output_len: int = field(default=0, init=False, repr=False, compare=False)
    _joined_cache: str | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def output(self) -> str:
        if not self._chunks:
            return ""
        if len(self._chunks) == 1:
            return self._chunks[0]
        if self._joined_cache is None:
            self._joined_cache = "".join(self._chunks)
        return self._joined_cache

    @output.setter
    def output(self, value: str) -> None:
        self._chunks = deque((value,)) if value else deque()
        self._output_len = len(value)
        self._joined_cache = None

    def append_output(self, text: str) -> None:
        if not text:
            return
        self._chunks.append(text)
        self._output_len += len(text)
        self._joined_cache = None
        if self._output_len <= 2 * JOB_OUTPUT_LIMIT:
            return
        cut = self._output_len - JOB_OUTPUT_LIMIT
        self.unseen_dropped += max(0, cut - self.read_pos)
        self.read_pos = max(0, self.read_pos - cut)
        while cut and self._chunks:
            head = self._chunks[0]
            if len(head) <= cut:
                self._chunks.popleft()
                cut -= len(head)
                self._output_len -= len(head)
            else:
                self._chunks[0] = head[cut:]
                self._output_len -= cut
                cut = 0

    def tail(self, max_chars: int) -> str:
        if max_chars <= 0 or not self._chunks:
            return ""
        if self._output_len <= max_chars:
            return self.output
        parts: list[str] = []
        need = max_chars
        for chunk in reversed(self._chunks):
            if len(chunk) >= need:
                parts.append(chunk[-need:])
                break
            parts.append(chunk)
            need -= len(chunk)
        parts.reverse()
        return "".join(parts)

    def tail_lines(self, limit: int) -> tuple[str, ...]:
        if limit <= 0 or not self._chunks:
            return ()
        parts: list[str] = []
        breaks = 0
        next_starts_lf = False
        threshold = limit + 2
        for chunk in reversed(self._chunks):
            parts.append(chunk)
            c_breaks = chunk.count("\n") + chunk.count("\r") - chunk.count("\r\n")
            if next_starts_lf and chunk.endswith("\r"):
                c_breaks -= 1
            next_starts_lf = chunk.startswith("\n")
            breaks += c_breaks
            if breaks >= threshold:
                joined = "".join(reversed(parts))
                lines = joined.splitlines()
                if len(lines) > limit + 1:
                    return tuple(lines[-limit:])
                threshold = breaks + (limit + 2)
        return tuple("".join(reversed(parts)).splitlines()[-limit:])

    def read_new(self) -> str:
        pos = self.read_pos
        total = self._output_len
        self.read_pos = total
        if pos >= total or not self._chunks:
            return ""
        if pos == 0:
            return self.output
        if self._joined_cache is not None:
            return self._joined_cache[pos:]
        if pos > total // 2:
            return self.tail(total - pos)
        parts: list[str] = []
        skip = pos
        for chunk in self._chunks:
            if skip >= len(chunk):
                skip -= len(chunk)
                continue
            parts.append(chunk[skip:] if skip else chunk)
            skip = 0
        return parts[0] if len(parts) == 1 else "".join(parts)


@dataclass(frozen=True)
class JobSnapshot:
    """Read-only point-in-time view of a background shell job or monitor for UI panels."""
    job_id: str
    command: str
    description: str
    agent: str
    running: bool
    exit_code: int | None
    is_monitor: bool
    started_at: float
    finished_at: float | None = None
    tail_lines: tuple[str, ...] = ()
    attached: bool = False


@dataclass
class JobNotice:
    job_id: str
    command: str
    exit_code: int | None
    agent: str
    tail: str
    monitor: str | None = None         # a monitor's description: tail is then event lines, or the final status if `final`
    final: bool = False



class JobLimitError(RuntimeError):
    ...


@dataclass
class JobManager:
    jobs: dict[str, Job] = field(default_factory=dict)
    notices: list[JobNotice] = field(default_factory=list)
    sandbox_policy: SandboxPolicy | None = None
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))
    _reserved_slots: int = 0
    _listeners: list[Callable[[], None]] = field(default_factory=list, init=False, repr=False, compare=False)

    def add_listener(self, cb: Callable[[], None]) -> Callable[[], None]:
        if cb not in self._listeners:
            self._listeners.append(cb)
        return lambda: self._listeners.remove(cb) if cb in self._listeners else None

    def _notify(self) -> None:
        for cb in list(self._listeners):
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass

    def live_count(self) -> int:
        return sum(1 for j in self.jobs.values() if not j.done) + self._reserved_slots

    async def start(self, command: str, cwd: str | Path, agent: str, env: dict[str, str], *,
                    limit: int | None = None, wal: Callable[..., None] | None = None,
                    monitor: Monitor | None = None,
                    sandbox_policy: SandboxPolicy | None = None) -> Job:
        limit = int_constant("MAX_BACKGROUND_JOBS") if limit is None else limit
        if self.live_count() >= limit:
            raise JobLimitError(f"{self.live_count()} background jobs are already running (limit {limit}); "
                                "wait for one to finish or stop one with KillShell first")
        effective_policy = self.sandbox_policy if sandbox_policy is None else sandbox_policy
        self._reserved_slots += 1
        try:
            proc, tree = await spawn_sandboxed_shell(
                command,
                cwd,
                env=env,
                policy=effective_policy,
                separate_stderr=monitor is not None,
            )
        finally:
            self._reserved_slots -= 1
        job = Job(id=f"bg_{next(self._ids)}", command=command, agent=agent, proc=proc, tree=tree, wal=wal,
                  monitor=monitor)
        try:
            if wal is not None:
                wal("bg_task_started", task_id=job.id, task_kind="bash", name=command[:200])
            job.task = asyncio.create_task(self._pump(job))
            if monitor is not None:
                monitor.timeout_timer = asyncio.get_running_loop().call_later(monitor.timeout_s,
                                                                              self._monitor_timeout, job)
        except BaseException:
            tree.kill()
            raise
        self.jobs[job.id] = job
        self._notify()
        return job

    def kill_owned_by(self, agent: str) -> list[str]:
        ids = [j.id for j in self.jobs.values() if j.agent == agent and not j.done]
        for job_id in ids:
            self.jobs[job_id].notify = False
            self.jobs[job_id].tree.kill()
        self.notices = [n for n in self.notices if n.agent != agent]
        if ids:
            self._notify()
        return ids

    def _evict_finished(self) -> None:
        finished = [job_id for job_id, job in self.jobs.items() if job.done]
        for job_id in finished[:-FINISHED_JOBS_KEPT]:
            del self.jobs[job_id]

    async def _pump(self, job: Job) -> None:
        stdout = job.proc.stdout
        assert stdout is not None
        dec = codecs.getincrementaldecoder("utf-8")(errors="replace")

        async def read() -> None:
            while chunk := await stdout.read(4096):
                text = dec.decode(chunk).replace("\x00", "")
                job.append_output(text)
                if job.monitor is not None:
                    self._monitor_text(job, text)

        async def read_stderr(stream: asyncio.StreamReader) -> None:   # a monitor's stderr: output only, no events
            err_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while chunk := await stream.read(4096):
                job.append_output(err_dec.decode(chunk).replace("\x00", ""))

        reader = asyncio.ensure_future(read())
        readers = {reader}
        if job.monitor is not None and job.proc.stderr is not None:
            readers.add(asyncio.ensure_future(read_stderr(job.proc.stderr)))
        stopped = False
        try:
            # 等殼層本身結束（不用 proc.wait()：3.12 起它要等管線關閉）。之後若還有後代握著管線，
            # 就永遠讀不到 EOF：寬限 PIPE_CLOSE_GRACE_S 秒後結束整棵樹，和前景指令的 collect 一樣。
            await wait_exited(job.proc)
            _, lingering = await asyncio.wait(readers, timeout=PIPE_CLOSE_GRACE_S)
            if lingering:
                stopped = True
                job.tree.kill()
                await asyncio.wait(readers, timeout=PIPE_CLOSE_GRACE_S)
        finally:
            job.tree.kill()
            for r in readers:
                r.cancel()
            tail = dec.decode(b"", final=True).replace("\x00", "")
            job.append_output(tail)
            if job.monitor is not None:
                self._monitor_end(job, tail)
            if stopped:
                job.append_output("\n(Processes still running when the command ended were stopped.)")
            if job.wal is not None:
                code = job.proc.returncode
                job.wal("bg_task_finished", task_id=job.id, state="killed" if code is None else f"exited {code}")
            for r in readers:   # 取回 reader 的結果，不留未取回的例外
                await asyncio.gather(r, return_exceptions=True)
        job.done = True
        job.finished_at = time.time()
        if job.notify:
            self.notices.append(self._final_notice(job))
        self._evict_finished()
        self._notify()

    def attach_monitor(self, job_id: str, description: str, timeout_s: float, *, agent: str = "") -> Job:
        """Attach a Monitor watcher to an already-running background job without restarting it."""
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(f"no background job {job_id}")
        if job.done:
            raise ValueError(f"background job {job_id} already exited with code {job.proc.returncode}")
        if job.monitor is not None and not job.monitor.stop_reason:
            raise ValueError(f"background job {job_id} is already being monitored ({job.monitor.description})")
        monitor = Monitor(description=description, timeout_s=timeout_s, attached=True, agent=agent or job.agent)
        job.monitor = monitor
        monitor.timeout_timer = asyncio.get_running_loop().call_later(timeout_s, self._monitor_timeout, job)
        self._notify()
        return job

    def _detach_monitor(self, job: Job, *, emit_notice: bool = True) -> None:
        """Detach an attached monitor while letting the underlying job keep running."""
        m = job.monitor
        if m is None:
            return
        if m.timeout_timer is not None:
            m.timeout_timer.cancel()
            m.timeout_timer = None
        if m.flush_timer is not None:
            m.flush_timer.cancel()
            m.flush_timer = None
        if emit_notice:
            self._monitor_flush(job)
            if job.notify:
                self.notices.append(self._final_notice(job))
        else:
            m.pending = []
        job.monitor = None
        self._notify()

    def detach_monitor(self, job_id: str) -> tuple[bool, str]:
        """Detach an attached Monitor Stream from a running background job without killing the process."""
        job = self.jobs.get(job_id)
        if job is None:
            return False, f"找不到背景作業 {job_id}"
        if job.done:
            return False, f"{job_id} 已經結束"
        if job.monitor is None:
            return False, f"{job_id} 目前沒有掛載 Monitor"
        if not job.monitor.attached:
            return False, f"{job_id} 是獨立 Monitor，請用 x 中止行程"
        self._detach_monitor(job, emit_notice=False)
        return True, f"已解除掛載監看 {job_id}，原背景 Shell 作業持續執行"

    def _final_notice(self, job: Job) -> JobNotice:
        m = job.monitor
        if m is None:
            return JobNotice(job.id, job.command, job.proc.returncode, job.agent, job.tail(2000))
        n = f"{m.events} event{'' if m.events == 1 else 's'}"
        if m.stop_reason == "timeout":
            status = f"stopped: it timed out after {m.timeout_s:g}s ({n}). Start it again if you still need it."
        elif m.stop_reason == "rate":
            status = (f"stopped: it printed more than {MONITOR_RATE_LIMIT} lines in {MONITOR_RATE_WINDOW_S:g}s ({n}). "
                      "Start it again with a narrower filter, for example grep --line-buffered for only the lines "
                      "you need.")
        else:
            status = f"ended: the command exited with code {job.proc.returncode} ({n})."
        return JobNotice(job.id, job.command, job.proc.returncode, m.agent or job.agent, status,
                         monitor=m.description, final=True)

    def _monitor_text(self, job: Job, text: str) -> None:
        m = job.monitor
        if m is None:
            return
        lines = (m.partial + text).split("\n")
        m.partial = lines.pop()
        for line in lines:
            if job.monitor is not m:
                return
            self._monitor_line(job, line.rstrip("\r"))
        if job.monitor is m and len(m.partial) > 4 * MONITOR_LINE_CHARS:   # no newline in a long stretch: an event now, not an unbounded buffer
            partial, m.partial = m.partial, ""
            self._monitor_line(job, partial)

    def _monitor_line(self, job: Job, line: str) -> None:
        m = job.monitor
        if m is None or not line.strip() or m.stop_reason:
            return
        now = time.monotonic()
        m.recent.append(now)
        while now - m.recent[0] > MONITOR_RATE_WINDOW_S:
            m.recent.popleft()
        m.events += 1
        m.pending.append(line[:MONITOR_LINE_CHARS])
        if len(m.recent) > MONITOR_RATE_LIMIT:
            m.stop_reason = "rate"
            if m.attached:
                self._detach_monitor(job)
            else:
                job.tree.kill()
        elif m.flush_timer is None:
            m.flush_timer = asyncio.get_running_loop().call_later(MONITOR_BATCH_S, self._monitor_flush, job)

    def _monitor_flush(self, job: Job) -> None:
        m = job.monitor
        if m is None:
            return
        if m.flush_timer is not None:
            m.flush_timer.cancel()
            m.flush_timer = None
        if m.pending and job.notify:
            self.notices.append(JobNotice(job.id, job.command, None, m.agent or job.agent, "\n".join(m.pending),
                                          monitor=m.description))
        m.pending = []

    def _monitor_end(self, job: Job, tail: str) -> None:
        m = job.monitor
        if m is None:
            return
        if m.timeout_timer is not None:
            m.timeout_timer.cancel()
            m.timeout_timer = None
        self._monitor_text(job, tail + "\n" if m.partial or tail else "")   # a last line without its newline is an event
        self._monitor_flush(job)

    def _monitor_timeout(self, job: Job) -> None:
        m = job.monitor
        if not job.done and m is not None and not m.stop_reason:
            m.stop_reason = "timeout"
            if m.attached:
                self._detach_monitor(job)
            else:
                job.tree.kill()

    def job_snapshot(self, job_id: str, *, tail_lines: int = 40) -> JobSnapshot | None:
        """Return a live snapshot of a single job, or None if not found."""
        job = self.jobs.get(job_id)
        if job is None:
            return None
        lines = job.tail_lines(tail_lines)
        return JobSnapshot(
            job_id=job.id,
            command=job.command,
            description=job.monitor.description if job.monitor is not None else "",
            agent=job.agent,
            running=not job.done,
            exit_code=job.proc.returncode if job.done else None,
            is_monitor=job.monitor is not None,
            started_at=job.started_at,
            finished_at=job.finished_at,
            tail_lines=lines,
            attached=bool(job.monitor.attached) if job.monitor is not None else False,
        )

    def list_jobs(self, *, include_finished: bool = True, tail_lines: int = 20) -> list[JobSnapshot]:
        """Return snapshots of running (and optionally recently finished) jobs for TUI inspection."""
        ordered = sorted(
            (j for j in self.jobs.values() if include_finished or not j.done),
            key=lambda j: (j.done, -j.started_at if j.done else j.started_at),
        )
        out: list[JobSnapshot] = []
        for job in ordered:
            snap = self.job_snapshot(job.id, tail_lines=tail_lines)
            if snap is not None:
                out.append(snap)
        return out

    def has_notices(self, agent: str) -> bool:
        return any(n.agent == agent for n in self.notices)

    def drain(self, agent: str) -> list[JobNotice]:
        mine = [n for n in self.notices if n.agent == agent]
        self.notices = [n for n in self.notices if n.agent != agent]
        return mine

    def read(self, job_id: str) -> str:
        job = self.jobs.get(job_id)
        if not job:
            return f"Error: no background job {job_id}"
        new = job.read_new()
        dropped, job.unseen_dropped = job.unseen_dropped, 0
        status = f"exited with code {job.proc.returncode}" if job.done else "running"
        body = new.strip() or "(no new output)"
        if dropped:
            body = f"[{dropped} characters of earlier output were dropped]\n{body}"
        return f"[{job_id} {status}]\n{body}"

    def kill(self, job_id: str) -> str:
        job = self.jobs.get(job_id)
        if not job:
            return f"Error: no background job {job_id}"
        if job.done:
            return f"{job_id} already exited with code {job.proc.returncode}"
        if job.monitor is not None:
            job.notify = False     # the model asked for this stop: no "monitor ended" notice (it would wake an idle TUI)
        job.tree.kill()
        self._notify()
        return f"Killed {job_id}"

    async def shutdown(self) -> None:
        for job in self.jobs.values():
            job.tree.kill()
        tasks = [j.task for j in self.jobs.values() if j.task and not j.task.done()]
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=SHUTDOWN_WAIT_SECONDS)
        for task in pending:   # 逃出行程群組的後代還握著管線：放棄讀取
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=SHUTDOWN_WAIT_SECONDS)


_LONG_SLEEP = re.compile(r"^\s*sleep\s+(\d+(?:\.\d+)?)")
_LONG_SLEEP_SECONDS = 30
_BACKGROUND_HINT = ("Hint: for a command that may run long, use run_in_background=true and check the job with "
                    "BashOutput(job_id=...) instead of waiting.")
_REMOTE_BG_UNSUPPORTED = (
    "Error: Background shell jobs are not supported on remote SSH targets in v1 (ADR 0011)."
)
_REMOTE_BG_MONITOR_UNSUPPORTED = (
    "Error: Background shell jobs and monitor streams are not supported on remote SSH targets in v1 (ADR 0011)."
)


async def _bash(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
    out = await _run_bash(args, ctx)
    m = _LONG_SLEEP.match(str(args.get("command", "")))
    if m and float(m.group(1)) > _LONG_SLEEP_SECONDS and not args.get("run_in_background") and ctx.remote is None:
        out.content += (f"\n(Note: `sleep {m.group(1)}` blocks this call. To wait for something, start it with "
                        "run_in_background=true and poll it with BashOutput(job_id=...); you are also notified when "
                        "a background job finishes.)")
    return out


def _effective_bash_policy(args: dict[str, Any], ctx: ToolContext) -> SandboxPolicy | None:
    policy = ctx.sandbox_policy
    if policy is not None and bool(args.get("unsandboxed")):
        return replace(policy, unsandboxed=True)
    return policy


async def _start_job(command: str, ctx: ToolContext, monitor: Monitor | None = None,
                     *, sandbox_policy: SandboxPolicy | None = None) -> Job:
    policy = ctx.sandbox_policy if sandbox_policy is None else sandbox_policy
    return cast(Job, await ctx.jobs.start(command, ctx.workdir, ctx.agent_name, ctx.child_env.environ_without_secrets(),
                                limit=ctx.max_background_jobs,
                                wal=ctx.session.log if ctx.session is not None else None, monitor=monitor,
                                sandbox_policy=policy))


async def _monitor(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
    if ctx.remote is not None:
        return ToolOutput(_REMOTE_BG_MONITOR_UNSUPPORTED, is_error=True)
    description = " ".join(str(args["description"]).split())
    timeout_ms = max(1000, min(int(args.get("timeout_ms") or MONITOR_DEFAULT_TIMEOUT_MS), MONITOR_MAX_TIMEOUT_MS))
    command = str(args.get("command") or "").strip()
    job_id = str(args.get("job_id") or "").strip()
    if not command and not job_id:
        return ToolOutput("Error: Monitor requires either 'command' or 'job_id'.", True)
    if command and job_id:
        return ToolOutput("Error: Monitor accepts either 'command' or 'job_id', not both.", True)
    if job_id:
        if job_id.startswith("task_"):
            return ToolOutput(
                f"Error: {job_id} is a Background Subagent handle, not a Background Shell Job (bg_N). "
                "Monitor only watches Background Shell Job stdout streams; "
                f'use Agent(action="status", task_id="{job_id}") to check a subagent.',
                True,
            )
        job = ctx.jobs.jobs.get(job_id)
        if job is None:
            return ToolOutput(f"Error: no background shell job {job_id}", True)
        if job.done:
            tail = job.tail(2000).strip() or "(no output)"
            return ToolOutput(f"Background shell job {job_id} already exited with code {job.proc.returncode}.\n"
                              f"Recent output:\n{tail}")
        try:
            ctx.jobs.attach_monitor(job_id, description, timeout_ms / 1000, agent=ctx.agent_name)
        except (KeyError, ValueError) as e:
            return ToolOutput(f"Error: {e}", True)
        return ToolOutput(f"Attached Monitor stream to Background Shell Job {job.id} ({description}). Each new stdout line arrives as a "
                          f"<monitor-event> notice; it stops when the shell job exits, after {timeout_ms // 1000}s, or "
                          f"with KillShell(job_id=\"{job.id}\").")
    try:
        job = await _start_job(command, ctx, Monitor(description, timeout_ms / 1000))
    except JobLimitError as e:
        return ToolOutput(f"Error: {e}", True)
    return ToolOutput(f"Started Monitor stream on Background Shell Job {job.id} ({description}). Each line the shell command prints to stdout arrives as a "
                      f"<monitor-event> notice; it stops when the command exits, after {timeout_ms // 1000}s, or "
                      f"with KillShell(job_id=\"{job.id}\"). stderr is not an event: read it with "
                      f"BashOutput(job_id=\"{job.id}\").")


async def _run_bash_remote(command: str, timeout: int, ctx: ToolContext) -> ToolOutput:
    remote = ctx.remote
    if remote is None:
        return ToolOutput("Error: remote workspace is not configured", is_error=True)
    received = 0
    reported = 0
    last_report = 0.0

    def _on_chunk(chunk: str) -> None:
        nonlocal received, reported, last_report
        received += len(chunk.encode("utf-8", errors="replace"))
        now = time.monotonic()
        if received - reported >= PROGRESS_STEP_BYTES or (received > reported and now - last_report >= 0.5):
            reported = received
            last_report = now
            ctx.report_progress(f"已讀取 {fmt_bytes(received)}")

    try:
        res = await remote.run_bash(
            command,
            timeout=float(timeout),
            max_stream_bytes=MAX_STREAM_BYTES,
            on_chunk=_on_chunk,
        )
    except (RemoteConnectionError, RemoteRpcError) as err:
        return ToolOutput(f"Error: {err}", is_error=True)

    raw_output = res.output
    nul_count = raw_output.count("\x00")
    output = (raw_output.replace("\x00", "") if nul_count else raw_output).strip()
    if res.timed_out:
        if not output:
            return ToolOutput(
                f"Error: command timed out after {timeout}s and was killed. It printed no output before the timeout.",
                is_error=True,
                duration_s=res.duration_s,
            )
        return ToolOutput(
            f"Error: command timed out after {timeout}s and was killed.\nOutput before the timeout:\n{output}",
            is_error=True,
            duration_s=res.duration_s,
        )
    text = output or (f"(binary output: stripped {nul_count} NUL byte(s))" if nul_count else "(no output)")
    if res.output_truncated:
        return ToolOutput(
            f"[Output truncated: the command printed more than {fmt_bytes(res.bytes_read)}, so it "
            "was stopped there. Only the start of that output is shown below. For a "
            "large file or log, read only the part you need: head or tail, rg with a pattern, or "
            f"the Read tool with offset and limit.]\n{text}",
            duration_s=res.duration_s,
        )
    if res.exit_code is not None and res.exit_code != 0:
        return ToolOutput(
            f"[exit code {res.exit_code}]\n{text}",
            is_error=True,
            exit_code=res.exit_code,
            duration_s=res.duration_s,
        )
    return ToolOutput(
        text,
        exit_code=res.exit_code if res.exit_code is not None else 0,
        duration_s=res.duration_s,
    )


async def _run_bash(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
    command = args["command"]
    if ctx.remote is not None:
        if args.get("run_in_background"):
            return ToolOutput(_REMOTE_BG_UNSUPPORTED, is_error=True)
        timeout = max(1, min(int(args.get("timeout") or 120), int_constant("BASH_MAX_TIMEOUT")))
        return await _run_bash_remote(str(command), timeout, ctx)
    policy = _effective_bash_policy(args, ctx)
    if args.get("run_in_background"):
        try:
            job = await _start_job(command, ctx, sandbox_policy=policy)
        except JobLimitError as e:
            return ToolOutput(f"Error: {e}", True)
        return ToolOutput(f"Started background job {job.id}. You will be notified when it finishes; "
                          f"use BashOutput(job_id=\"{job.id}\") to check output earlier.")
    timeout = max(1, min(int(args.get("timeout") or 120), int_constant("BASH_MAX_TIMEOUT")))
    proc, tree = await spawn_sandboxed_shell(command, ctx.workdir, env=ctx.child_env.environ_without_secrets(),
                                             policy=policy)
    res = await collect(proc, cast(ProcessTree, tree), timeout,
                        on_progress=lambda n: ctx.report_progress(f"已讀取 {fmt_bytes(n)}"))
    raw_output = decode(res.stdout)
    nul_count = raw_output.count("\x00")
    output = (raw_output.replace("\x00", "") if nul_count else raw_output).strip()
    if res.timed_out:
        if not output:
            return ToolOutput(f"Error: command timed out after {timeout}s and was killed. It printed no output "
                              "before the timeout. A program that writes to a pipe may keep its output in a buffer "
                              "until it exits, or the command may still have been reading a large file or "
                              "directory tree. Limit the work (head, tail, or rg with a pattern and a path), or use "
                              "run_in_background=true and check the job with BashOutput.", True)
        return ToolOutput(f"Error: command timed out after {timeout}s and was killed. "
                          f"Output before the timeout:\n{output}\n{_BACKGROUND_HINT}", True)
    text = output or (f"(binary output: stripped {nul_count} NUL byte(s))" if nul_count else "(no output)")
    if res.killed_background_descendants:
        text += ("\n(Processes still running when the command ended were stopped. "
                 "Use run_in_background=true for servers and other long-running commands.)")
    if res.output_truncated:
        # 提示放最前面：之後 limit_output 只保留開頭與結尾，放後面可能被截掉。結束碼來自我們的強制結束，不回報
        return ToolOutput(f"[Output truncated: the command printed more than {fmt_bytes(res.total_bytes)}, so it "
                          "was stopped there. Only the start and the end of that output are shown below. For a "
                          "large file or log, read only the part you need: head or tail, rg with a pattern, or "
                          f"the Read tool with offset and limit.]\n{text}")
    if proc.returncode:
        return ToolOutput(f"[exit code {proc.returncode}]\n{text}", True, exit_code=proc.returncode)
    return ToolOutput(text, exit_code=0)


async def _bash_output(args: dict[str, Any], ctx: ToolContext) -> str | ToolOutput:
    if ctx.remote is not None:
        return ToolOutput(_REMOTE_BG_MONITOR_UNSUPPORTED, is_error=True)
    return str(ctx.jobs.read(args["job_id"]))


async def _kill_shell(args: dict[str, Any], ctx: ToolContext) -> str | ToolOutput:
    if ctx.remote is not None:
        return ToolOutput(_REMOTE_BG_MONITOR_UNSUPPORTED, is_error=True)
    jid = str(args.get("job_id") or "").strip()
    if jid.startswith("task_"):
        return (f"Error: {jid} is a Background Subagent handle, not a Background Shell Job (bg_N). "
                f'Use Agent(action="stop", task_id="{jid}") to stop a subagent.')
    return str(ctx.jobs.kill(jid))


_MONITOR_DESCRIPTION = (
    "Watch a Background Shell Job stdout event stream: either start a shell command in the background or attach to an "
    "existing running Background Shell Job via job_id (bg_N), and receive each stdout line as a <monitor-event> notice "
    "while you keep working. Strictly for Background Shell Jobs (do NOT pass a subagent task_id; use Agent(action='status') "
    "or Agent(action='stop') for Background Subagents). Use it to be told every time something happens in shell output: "
    "errors in a log, a file or PR changing state, build progress. Provide either 'command' or 'job_id' (not both). "
    "If you need only ONE notification when a shell job finishes, use Bash with run_in_background and a loop that exits "
    "when the condition is true; you are notified when that job exits. Lines that arrive within 200 ms come in one notice. "
    "Only stdout lines are events; stderr is kept for BashOutput. "
    f"The monitor stops when the shell command exits, after timeout_ms (default {MONITOR_DEFAULT_TIMEOUT_MS}, max "
    f"{MONITOR_MAX_TIMEOUT_MS}), when it prints more than {MONITOR_RATE_LIMIT} lines in a minute, or when you stop it "
    "with KillShell. Make the command line-buffered (grep --line-buffered) and make its filter match the failure "
    "states too (errors, crashes, the process exiting), or silence will look like success. Example: "
    "tail -f app.log | grep --line-buffered -E 'ERROR|Traceback|FAILED'.")


def bash_tools(*, is_remote: bool = False, shell_label: str | None = None) -> list[Tool]:
    bash_max = int_constant("BASH_MAX_TIMEOUT")      # 工具逾時在建立工具時定下來，所以 BASH_MAX_TIMEOUT 是 restart_bound
    bash_tool_timeout = min(float_constant("MAX_TOOL_TIMEOUT"), bash_max + 2 * PIPE_CLOSE_GRACE_S + 30)
    if is_remote:
        active_shell = (shell_label or "").strip() or "bash"
        bash_desc = (
            "Run a shell command in the remote SSH workspace directory and return stdout+stderr. "
            f"The remote POSIX shell is {active_shell}; use its syntax. "
            "Reserve Bash for git, running tests, builds, scripts, and legitimate shell pipelines. "
            "Do NOT use Bash for file search, directory listing, or file reading "
            "(avoid grep, rg, find, cat, head, tail, sed -n, ls): "
            "use Grep, Glob, and Read instead, and call them in parallel in the same turn when inspecting multiple files. "
            "Background shell jobs (run_in_background) are disabled on remote SSH targets in v1; "
            "commands run in the foreground and processes left running are stopped when the command ends."
        )
        bg_schema = {
            "type": "boolean",
            "description": "Disabled on remote SSH targets in v1.",
        }
    else:
        bash_desc = (
            f"Run a shell command in the workspace directory and return stdout+stderr. "
            f"The shell is {current_shell().label}; use its syntax. "
            "Reserve Bash for git, running tests, builds, scripts, and legitimate shell pipelines. "
            "Do NOT use Bash for file search, directory listing, or file reading "
            "(avoid grep, rg, find, cat, head, tail, sed -n, ls, Select-String, Get-ChildItem, Get-Content): "
            "use Grep, Glob, and Read instead, and call them in parallel in the same turn when inspecting multiple files. "
            "Set run_in_background=true for long-running commands (dev servers, long test suites); "
            "processes a foreground command leaves running are stopped when it ends."
        )
        bg_schema = {"type": "boolean"}
    return [
        Tool("Bash", bash_desc,
             obj({"command": {"type": "string"},
                  "timeout": {"type": "integer", "description": f"Seconds before the command is killed (default 120, max {bash_max})."},
                  "run_in_background": bg_schema,
                  "unsandboxed": {"type": "boolean", "description": "Request execution outside the OS sandbox (always escalates for explicit approval)."}}, ["command"]),
             _bash, kind="bash", timeout_s=bash_tool_timeout),
        Tool("BashOutput", "Read new output (stdout and stderr) from a background job started with Bash "
                           "run_in_background, or from a Monitor.",
             obj({"job_id": {"type": "string"}}, ["job_id"]),
             _bash_output, read_only=True, auto_allow=True, defer=True, needs="Bash"),
        Tool("Monitor", _MONITOR_DESCRIPTION,
             obj({"command": {"type": "string", "description": "Shell command to run as a Background Shell Job; each stdout line is an event (omit when attaching via job_id)."},
                  "job_id": {"type": "string", "description": "Existing running Background Shell Job id (bg_N) to attach this stdout monitor stream to (omit when passing command)."},
                  "description": {"type": "string", "description": "What is being watched in the shell stdout stream; shown with every event."},
                  "timeout_ms": {"type": "integer", "description":
                                 f"Milliseconds before the monitor is stopped (default {MONITOR_DEFAULT_TIMEOUT_MS}, "
                                 f"max {MONITOR_MAX_TIMEOUT_MS})."}}, ["description"]),
             _monitor, kind="bash", needs="Bash",
             changes_files_fn=lambda args, mode: not (bool(str(args.get("job_id") or "").strip())
                                                      and not str(args.get("command") or "").strip())),
        Tool("KillShell", "Kill a running background job or monitor.",
             obj({"job_id": {"type": "string"}}, ["job_id"]),
             _kill_shell, auto_allow=True, needs="Bash"),
    ]
