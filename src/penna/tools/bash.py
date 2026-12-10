from __future__ import annotations

import asyncio
import codecs
import itertools
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from ..config.defaults import float_constant, int_constant
from ..utils.humanize import fmt_bytes
from .base import Tool, ToolContext, ToolOutput, obj
from .shell import PIPE_CLOSE_GRACE_S, ProcessTree, collect, current_shell, decode, spawn, wait_exited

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


@dataclass
class Job:
    id: str
    command: str
    agent: str
    proc: asyncio.subprocess.Process
    tree: ProcessTree
    output: str = ""
    read_pos: int = 0
    unseen_dropped: int = 0
    done: bool = False
    notify: bool = True
    task: asyncio.Task | None = None
    wal: Callable[..., None] | None = None
    monitor: Monitor | None = None

    def append_output(self, text: str) -> None:
        self.output += text
        if len(self.output) <= 2 * JOB_OUTPUT_LIMIT:
            return
        cut = len(self.output) - JOB_OUTPUT_LIMIT
        self.unseen_dropped += max(0, cut - self.read_pos)
        self.output = self.output[cut:]
        self.read_pos = max(0, self.read_pos - cut)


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
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))
    _reserved_slots: int = 0

    def live_count(self) -> int:
        return sum(1 for j in self.jobs.values() if not j.done) + self._reserved_slots

    async def start(self, command: str, cwd, agent: str, env: dict[str, str], *,
                    limit: int | None = None, wal: Callable[..., None] | None = None,
                    monitor: Monitor | None = None) -> Job:
        limit = int_constant("MAX_BACKGROUND_JOBS") if limit is None else limit
        if self.live_count() >= limit:
            raise JobLimitError(f"{self.live_count()} background jobs are already running (limit {limit}); "
                                "wait for one to finish or stop one with KillShell first")
        self._reserved_slots += 1
        try:
            proc, tree = await spawn(command, cwd, env=env, separate_stderr=monitor is not None)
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
        return job

    def kill_owned_by(self, agent: str) -> list[str]:
        ids = [j.id for j in self.jobs.values() if j.agent == agent and not j.done]
        for job_id in ids:
            self.jobs[job_id].notify = False
            self.jobs[job_id].tree.kill()
        self.notices = [n for n in self.notices if n.agent != agent]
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
                text = dec.decode(chunk)
                job.append_output(text)
                if job.monitor is not None:
                    self._monitor_text(job, text)

        async def read_stderr(stream: asyncio.StreamReader) -> None:   # a monitor's stderr: output only, no events
            err_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
            while chunk := await stream.read(4096):
                job.append_output(err_dec.decode(chunk))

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
            tail = dec.decode(b"", final=True)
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
        if job.notify:
            self.notices.append(self._final_notice(job))
        self._evict_finished()

    def _final_notice(self, job: Job) -> JobNotice:
        m = job.monitor
        if m is None:
            return JobNotice(job.id, job.command, job.proc.returncode, job.agent, job.output[-2000:])
        n = f"{m.events} event{'' if m.events == 1 else 's'}"
        if m.stop_reason == "timeout":
            status = f"stopped: it timed out after {m.timeout_s:g}s ({n}). Start it again if you still need it."
        elif m.stop_reason == "rate":
            status = (f"stopped: it printed more than {MONITOR_RATE_LIMIT} lines in {MONITOR_RATE_WINDOW_S:g}s ({n}). "
                      "Start it again with a narrower filter, for example grep --line-buffered for only the lines "
                      "you need.")
        else:
            status = f"ended: the command exited with code {job.proc.returncode} ({n})."
        return JobNotice(job.id, job.command, job.proc.returncode, job.agent, status, monitor=m.description, final=True)

    def _monitor_text(self, job: Job, text: str) -> None:
        m = job.monitor
        assert m is not None
        lines = (m.partial + text).split("\n")
        m.partial = lines.pop()
        for line in lines:
            self._monitor_line(job, line.rstrip("\r"))
        if len(m.partial) > 4 * MONITOR_LINE_CHARS:   # no newline in a long stretch: an event now, not an unbounded buffer
            partial, m.partial = m.partial, ""
            self._monitor_line(job, partial)

    def _monitor_line(self, job: Job, line: str) -> None:
        m = job.monitor
        assert m is not None
        if not line.strip() or m.stop_reason:
            return
        now = time.monotonic()
        m.recent.append(now)
        while now - m.recent[0] > MONITOR_RATE_WINDOW_S:
            m.recent.popleft()
        m.events += 1
        m.pending.append(line[:MONITOR_LINE_CHARS])
        if len(m.recent) > MONITOR_RATE_LIMIT:
            m.stop_reason = "rate"
            job.tree.kill()
        elif m.flush_timer is None:
            m.flush_timer = asyncio.get_running_loop().call_later(MONITOR_BATCH_S, self._monitor_flush, job)

    def _monitor_flush(self, job: Job) -> None:
        m = job.monitor
        assert m is not None
        if m.flush_timer is not None:
            m.flush_timer.cancel()
            m.flush_timer = None
        if m.pending and job.notify:
            self.notices.append(JobNotice(job.id, job.command, None, job.agent, "\n".join(m.pending),
                                          monitor=m.description))
        m.pending = []

    def _monitor_end(self, job: Job, tail: str) -> None:
        m = job.monitor
        assert m is not None
        if m.timeout_timer is not None:
            m.timeout_timer.cancel()
        self._monitor_text(job, tail + "\n" if m.partial or tail else "")   # a last line without its newline is an event
        self._monitor_flush(job)

    def _monitor_timeout(self, job: Job) -> None:
        if not job.done and job.monitor is not None and not job.monitor.stop_reason:
            job.monitor.stop_reason = "timeout"
            job.tree.kill()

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
        new = job.output[job.read_pos:]
        job.read_pos = len(job.output)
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


async def _bash(args: dict, ctx: ToolContext) -> ToolOutput:
    out = await _run_bash(args, ctx)
    m = _LONG_SLEEP.match(str(args.get("command", "")))
    if m and float(m.group(1)) > _LONG_SLEEP_SECONDS and not args.get("run_in_background"):
        out.content += (f"\n(Note: `sleep {m.group(1)}` blocks this call. To wait for something, start it with "
                        "run_in_background=true and poll it with BashOutput(job_id=...); you are also notified when "
                        "a background job finishes.)")
    return out


async def _start_job(command: str, ctx: ToolContext, monitor: Monitor | None = None) -> Job:
    return await ctx.jobs.start(command, ctx.workdir, ctx.agent_name, ctx.child_env.environ_without_secrets(),
                                limit=ctx.max_background_jobs,
                                wal=ctx.session.log if ctx.session is not None else None, monitor=monitor)


async def _monitor(args: dict, ctx: ToolContext) -> ToolOutput:
    description = " ".join(str(args["description"]).split())
    timeout_ms = max(1000, min(int(args.get("timeout_ms") or MONITOR_DEFAULT_TIMEOUT_MS), MONITOR_MAX_TIMEOUT_MS))
    try:
        job = await _start_job(args["command"], ctx, Monitor(description, timeout_ms / 1000))
    except JobLimitError as e:
        return ToolOutput(f"Error: {e}", True)
    return ToolOutput(f"Started monitor {job.id} ({description}). Each line the command prints to stdout arrives as a "
                      f"<monitor-event> notice; it stops when the command exits, after {timeout_ms // 1000}s, or "
                      f"with KillShell(job_id=\"{job.id}\"). stderr is not an event: read it with "
                      f"BashOutput(job_id=\"{job.id}\").")


async def _run_bash(args: dict, ctx: ToolContext) -> ToolOutput:
    command = args["command"]
    if args.get("run_in_background"):
        try:
            job = await _start_job(command, ctx)
        except JobLimitError as e:
            return ToolOutput(f"Error: {e}", True)
        return ToolOutput(f"Started background job {job.id}. You will be notified when it finishes; "
                          f"use BashOutput(job_id=\"{job.id}\") to check output earlier.")
    timeout = max(1, min(int(args.get("timeout") or 120), int_constant("BASH_MAX_TIMEOUT")))
    proc, tree = await spawn(command, ctx.workdir, env=ctx.child_env.environ_without_secrets())
    res = await collect(proc, tree, timeout, on_progress=lambda n: ctx.report_progress(f"已讀取 {fmt_bytes(n)}"))
    output = decode(res.stdout).strip()
    if res.timed_out:
        if not output:
            return ToolOutput(f"Error: command timed out after {timeout}s and was killed. It printed no output "
                              "before the timeout. A program that writes to a pipe may keep its output in a buffer "
                              "until it exits, or the command may still have been reading a large file or "
                              "directory tree. Limit the work (head, tail, or rg with a pattern and a path), or use "
                              "run_in_background=true and check the job with BashOutput.", True)
        return ToolOutput(f"Error: command timed out after {timeout}s and was killed. "
                          f"Output before the timeout:\n{output}\n{_BACKGROUND_HINT}", True)
    text = output or "(no output)"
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


async def _bash_output(args: dict, ctx: ToolContext) -> str:
    return ctx.jobs.read(args["job_id"])


async def _kill_shell(args: dict, ctx: ToolContext) -> str:
    return ctx.jobs.kill(args["job_id"])


_MONITOR_DESCRIPTION = (
    "Start a command in the background and get each line it prints to stdout as an event (a <monitor-event> notice) "
    "while you keep working. Use it to be told every time something happens: errors in a log, a file or PR changing "
    "state, build progress. If you need only ONE notification when something finishes, use Bash with "
    "run_in_background and a loop that exits when the condition is true; you are notified when that job exits. "
    "Lines that arrive within 200 ms come in one notice. Only stdout lines are events; stderr is kept for BashOutput. "
    f"The monitor stops when the command exits, after timeout_ms (default {MONITOR_DEFAULT_TIMEOUT_MS}, max "
    f"{MONITOR_MAX_TIMEOUT_MS}), when it prints more than {MONITOR_RATE_LIMIT} lines in a minute, or when you stop it "
    "with KillShell. Make the command line-buffered (grep --line-buffered) and make its filter match the failure "
    "states too (errors, crashes, the process exiting), or silence will look like success. Example: "
    "tail -f app.log | grep --line-buffered -E 'ERROR|Traceback|FAILED'.")


def bash_tools() -> list[Tool]:
    bash_max = int_constant("BASH_MAX_TIMEOUT")      # 工具逾時在建立工具時定下來，所以 BASH_MAX_TIMEOUT 是 restart_bound
    bash_tool_timeout = min(float_constant("MAX_TOOL_TIMEOUT"), bash_max + 2 * PIPE_CLOSE_GRACE_S + 30)
    return [
        Tool("Bash", f"Run a shell command in the workspace directory and return stdout+stderr. "
                     f"The shell is {current_shell().label}; use its syntax. "
                     "Set run_in_background=true for long-running commands (dev servers, long test suites); "
                     "processes a foreground command leaves running are stopped when it ends.",
             obj({"command": {"type": "string"},
                  "timeout": {"type": "integer", "description": f"Seconds before the command is killed (default 120, max {bash_max})."},
                  "run_in_background": {"type": "boolean"}}, ["command"]),
             _bash, kind="bash", timeout_s=bash_tool_timeout),
        Tool("BashOutput", "Read new output (stdout and stderr) from a background job started with Bash "
                           "run_in_background, or from a Monitor.",
             obj({"job_id": {"type": "string"}}, ["job_id"]),
             _bash_output, read_only=True, auto_allow=True, needs="Bash"),
        Tool("Monitor", _MONITOR_DESCRIPTION,
             obj({"command": {"type": "string", "description": "Shell command; each line it prints to stdout is an event."},
                  "description": {"type": "string", "description": "What is being watched; shown with every event."},
                  "timeout_ms": {"type": "integer", "description":
                                 f"Milliseconds before the monitor is stopped (default {MONITOR_DEFAULT_TIMEOUT_MS}, "
                                 f"max {MONITOR_MAX_TIMEOUT_MS})."}}, ["command", "description"]),
             _monitor, kind="bash", needs="Bash"),
        Tool("KillShell", "Kill a running background job or monitor.",
             obj({"job_id": {"type": "string"}}, ["job_id"]),
             _kill_shell, auto_allow=True, needs="Bash"),
    ]
