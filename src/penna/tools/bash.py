from __future__ import annotations

import asyncio
import codecs
import itertools
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from ..config.defaults import float_constant, int_constant
from ..utils.humanize import fmt_bytes
from .base import Tool, ToolContext, ToolOutput, obj
from .shell import PIPE_CLOSE_GRACE_S, ProcessTree, collect, current_shell, decode, spawn, wait_exited

SHUTDOWN_WAIT_SECONDS = 0.4
FINISHED_JOBS_KEPT = 32
JOB_OUTPUT_LIMIT = 1_000_000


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
                    limit: int | None = None, wal: Callable[..., None] | None = None) -> Job:
        limit = int_constant("MAX_BACKGROUND_JOBS") if limit is None else limit
        if self.live_count() >= limit:
            raise JobLimitError(f"{self.live_count()} background jobs are already running (limit {limit}); "
                                "wait for one to finish or stop one with KillShell first")
        self._reserved_slots += 1
        try:
            proc, tree = await spawn(command, cwd, env=env)
        finally:
            self._reserved_slots -= 1
        job = Job(id=f"bg_{next(self._ids)}", command=command, agent=agent, proc=proc, tree=tree, wal=wal)
        try:
            if wal is not None:
                wal("bg_task_started", task_id=job.id, task_kind="bash", name=command[:200])
            job.task = asyncio.create_task(self._pump(job))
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
                job.append_output(dec.decode(chunk))

        reader = asyncio.ensure_future(read())
        stopped = False
        try:
            # 等殼層本身結束（不用 proc.wait()：3.12 起它要等管線關閉）。之後若還有後代握著管線，
            # 就永遠讀不到 EOF：寬限 PIPE_CLOSE_GRACE_S 秒後結束整棵樹，和前景指令的 collect 一樣。
            await wait_exited(job.proc)
            _, lingering = await asyncio.wait({reader}, timeout=PIPE_CLOSE_GRACE_S)
            if lingering:
                stopped = True
                job.tree.kill()
                await asyncio.wait({reader}, timeout=PIPE_CLOSE_GRACE_S)
        finally:
            job.tree.kill()
            reader.cancel()
            job.append_output(dec.decode(b"", final=True))
            if stopped:
                job.append_output("\n(Processes still running when the command ended were stopped.)")
            if job.wal is not None:
                code = job.proc.returncode
                job.wal("bg_task_finished", task_id=job.id, state="killed" if code is None else f"exited {code}")
            await asyncio.gather(reader, return_exceptions=True)   # 取回 reader 的結果，不留未取回的例外
        job.done = True
        if job.notify:
            self.notices.append(JobNotice(job.id, job.command, job.proc.returncode, job.agent,
                                          job.output[-2000:]))
        self._evict_finished()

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


async def _run_bash(args: dict, ctx: ToolContext) -> ToolOutput:
    command = args["command"]
    if args.get("run_in_background"):
        try:
            job = await ctx.jobs.start(command, ctx.workdir, ctx.agent_name, ctx.child_env.environ_without_secrets(),
                                       limit=ctx.max_background_jobs,
                                       wal=ctx.session.log if ctx.session is not None else None)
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
        Tool("BashOutput", "Read new output from a background job started with Bash run_in_background.",
             obj({"job_id": {"type": "string"}}, ["job_id"]),
             _bash_output, read_only=True, auto_allow=True, needs="Bash"),
        Tool("KillShell", "Kill a running background job.",
             obj({"job_id": {"type": "string"}}, ["job_id"]),
             _kill_shell, auto_allow=True, needs="Bash"),
    ]
