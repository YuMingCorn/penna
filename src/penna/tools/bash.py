"""Bash 工具與背景工作。

`run_in_background=true` 時立刻回傳工作 id；工作結束後 JobManager 產生通知，
Agent 迴圈在下一輪開始時把通知注入上下文，模型不必自己輪詢。
"""

from __future__ import annotations

import asyncio
import codecs
import itertools
from collections.abc import Callable
from dataclasses import dataclass, field

from .base import DEFAULT_BACKGROUND_JOBS, Tool, ToolContext, ToolOutput, obj
from .shell import LINGER_SECONDS, ProcessTree, collect, current_shell, decode, spawn

# 背景工作收尾時，等輸出讀取工作結束的上限；到了就取消，shutdown 才能在 1 秒內返回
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
    wal: Callable[..., None] | None = None   # 對話存檔的 log：寫背景工作的開始與結束紀錄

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


BASH_MAX_TIMEOUT = 600   # 指令自己的 timeout 參數上限（秒）
# 執行器的時間上限：指令最長的 timeout，加上結束整棵行程樹後等管線關閉與行程結束的時間，再留一點餘裕
BASH_TOOL_TIMEOUT = BASH_MAX_TIMEOUT + 2 * LINGER_SECONDS + 30


class JobLimitError(RuntimeError):
    """同時在跑的背景 Bash 已達上限。"""


@dataclass
class JobManager:
    """整個會話的背景 Bash。同時在跑的數量有上限（start 的 limit）；派出它的子 agent 結束時由 kill_owned_by 收掉。"""
    jobs: dict[str, Job] = field(default_factory=dict)
    notices: list[JobNotice] = field(default_factory=list)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))
    _starting: int = 0   # 已通過上限檢查、還在啟動行程的數量：同時啟動的呼叫也不會超過上限

    def live_count(self) -> int:
        return sum(1 for j in self.jobs.values() if not j.done) + self._starting

    async def start(self, command: str, cwd, agent: str, env: dict[str, str], *,
                    limit: int = DEFAULT_BACKGROUND_JOBS, wal: Callable[..., None] | None = None) -> Job:
        if self.live_count() >= limit:
            raise JobLimitError(f"{self.live_count()} background jobs are already running (limit {limit}); "
                                "wait for one to finish or stop one with KillShell first")
        self._starting += 1
        try:
            proc, tree = await spawn(command, cwd, env=env)
        finally:
            self._starting -= 1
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
        """結束 agent 派出、還在跑的背景工作（整棵行程樹），回傳它們的 id。"""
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
        assert job.proc.stdout
        dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            while chunk := await job.proc.stdout.read(4096):
                job.append_output(dec.decode(chunk))
            job.append_output(dec.decode(b"", final=True))
            await job.proc.wait()
        finally:
            job.tree.kill()   # 輸出已關閉：結束還在跑的後代，並釋放 Windows 的 job
            if job.wal is not None:
                code = job.proc.returncode
                job.wal("bg_task_finished", task_id=job.id, state="killed" if code is None else f"exited {code}")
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
        return f"[{job_id} {status}]\n{body}"   # 過長時由執行器保留頭尾

    def kill(self, job_id: str) -> str:
        job = self.jobs.get(job_id)
        if not job:
            return f"Error: no background job {job_id}"
        if job.done:
            return f"{job_id} already exited with code {job.proc.returncode}"
        job.tree.kill()   # shell 已結束也一樣：孫行程還握著輸出時，整棵樹一起結束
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


async def _bash(args: dict, ctx: ToolContext) -> ToolOutput:
    command = args["command"]
    if args.get("run_in_background"):
        try:
            job = await ctx.jobs.start(command, ctx.workdir, ctx.agent_name, ctx.child_env.build(),
                                       limit=ctx.max_background_jobs,
                                       wal=ctx.session.log if ctx.session is not None else None)
        except JobLimitError as e:
            return ToolOutput(f"Error: {e}", True)
        return ToolOutput(f"Started background job {job.id}. You will be notified when it finishes; "
                          f"use BashOutput(job_id=\"{job.id}\") to check output earlier.")
    timeout = max(1, min(int(args.get("timeout") or 120), BASH_MAX_TIMEOUT))
    proc, tree = await spawn(command, ctx.workdir, env=ctx.child_env.build())
    res = await collect(proc, tree, timeout)   # 邊跑邊收：逾時被砍掉時，已經印出的內容還在
    text = decode(res.stdout).strip() or "(no output)"
    if res.timed_out:
        return ToolOutput(f"Error: command timed out after {timeout}s and was killed. "
                          f"Output before the timeout:\n{text}", True)
    if res.lingered:
        text += ("\n(Processes still running when the command ended were stopped. "
                 "Use run_in_background=true for servers and other long-running commands.)")
    if proc.returncode:   # 過長時由執行器保留頭尾，完整輸出在 trace
        return ToolOutput(f"[exit code {proc.returncode}]\n{text}", True, exit_code=proc.returncode)
    return ToolOutput(text, exit_code=0)


async def _bash_output(args: dict, ctx: ToolContext) -> str:
    return ctx.jobs.read(args["job_id"])


async def _kill_shell(args: dict, ctx: ToolContext) -> str:
    return ctx.jobs.kill(args["job_id"])


def bash_tools() -> list[Tool]:
    return [
        Tool("Bash", f"Run a shell command in the workspace directory and return stdout+stderr. "
                     f"The shell is {current_shell().label}; use its syntax. "
                     "Set run_in_background=true for long-running commands (dev servers, long test suites); "
                     "processes a foreground command leaves running are stopped when it ends.",
             obj({"command": {"type": "string"},
                  "timeout": {"type": "integer", "description": "Seconds before the command is killed (default 120, max 600)."},
                  "run_in_background": {"type": "boolean"}}, ["command"]),
             _bash, kind="bash", timeout_s=BASH_TOOL_TIMEOUT),
        Tool("BashOutput", "Read new output from a background job started with Bash run_in_background.",
             obj({"job_id": {"type": "string"}}, ["job_id"]),
             _bash_output, read_only=True, auto_allow=True, needs="Bash"),
        Tool("KillShell", "Kill a running background job.",
             obj({"job_id": {"type": "string"}}, ["job_id"]),
             _kill_shell, auto_allow=True, needs="Bash"),
    ]
