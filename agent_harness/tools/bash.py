"""Bash 工具與背景工作。

`run_in_background=true` 時立刻回傳工作 id；工作結束後 JobManager 產生通知，
Agent 迴圈在下一輪開始時把通知注入上下文，模型不必自己輪詢。
"""

from __future__ import annotations

import asyncio
import codecs
import itertools
from dataclasses import dataclass, field

from .base import Tool, ToolContext, ToolOutput, obj, truncate
from .shell import current_shell, decode, kill_tree, spawn


@dataclass
class Job:
    id: str
    command: str
    agent: str
    proc: asyncio.subprocess.Process
    output: str = ""
    read_pos: int = 0
    done: bool = False
    task: asyncio.Task | None = None


@dataclass
class JobNotice:
    job_id: str
    command: str
    exit_code: int | None
    agent: str
    tail: str


@dataclass
class JobManager:
    jobs: dict[str, Job] = field(default_factory=dict)
    notices: list[JobNotice] = field(default_factory=list)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))

    async def start(self, command: str, cwd, agent: str) -> Job:
        proc = await spawn(command, cwd)
        job = Job(id=f"bg_{next(self._ids)}", command=command, agent=agent, proc=proc)
        job.task = asyncio.create_task(self._pump(job))
        self.jobs[job.id] = job
        return job

    async def _pump(self, job: Job) -> None:
        assert job.proc.stdout
        dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while chunk := await job.proc.stdout.read(4096):
            job.output += dec.decode(chunk)
        job.output += dec.decode(b"", final=True)
        await job.proc.wait()
        job.done = True
        self.notices.append(JobNotice(job.id, job.command, job.proc.returncode, job.agent,
                                      job.output[-2000:]))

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
        status = f"exited with code {job.proc.returncode}" if job.done else "running"
        return truncate(f"[{job_id} {status}]\n{new.strip() or '(no new output)'}")

    def kill(self, job_id: str) -> str:
        job = self.jobs.get(job_id)
        if not job:
            return f"Error: no background job {job_id}"
        if job.done:
            return f"{job_id} already exited with code {job.proc.returncode}"
        kill_tree(job.proc)
        return f"Killed {job_id}"

    async def shutdown(self) -> None:
        for job in self.jobs.values():
            kill_tree(job.proc)
        tasks = [j.task for j in self.jobs.values() if j.task]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def _bash(args: dict, ctx: ToolContext) -> ToolOutput:
    command = args["command"]
    if args.get("run_in_background"):
        job = await ctx.jobs.start(command, ctx.workdir, ctx.agent_name)
        return ToolOutput(f"Started background job {job.id}. You will be notified when it finishes; "
                          f"use BashOutput(job_id=\"{job.id}\") to check output earlier.")
    timeout = max(1, min(int(args.get("timeout") or 120), 600))
    proc = await spawn(command, ctx.workdir)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        kill_tree(proc)
        await proc.wait()
        return ToolOutput(f"Error: command timed out after {timeout}s", True)
    except asyncio.CancelledError:
        kill_tree(proc)
        raise
    text = decode(out).strip() or "(no output)"
    if proc.returncode:
        return ToolOutput(truncate(f"[exit code {proc.returncode}]\n{text}"), True)
    return ToolOutput(truncate(text))


async def _bash_output(args: dict, ctx: ToolContext) -> str:
    return ctx.jobs.read(args["job_id"])


async def _kill_shell(args: dict, ctx: ToolContext) -> str:
    return ctx.jobs.kill(args["job_id"])


def bash_tools() -> list[Tool]:
    return [
        Tool("Bash", f"Run a shell command in the workspace directory and return stdout+stderr. "
                     f"The shell is {current_shell().label}; use its syntax. "
                     "Set run_in_background=true for long-running commands (dev servers, long test suites).",
             obj({"command": {"type": "string"},
                  "timeout": {"type": "integer", "description": "Seconds before the command is killed (default 120, max 600)."},
                  "run_in_background": {"type": "boolean"}}, ["command"]),
             _bash, kind="bash"),
        Tool("BashOutput", "Read new output from a background job started with Bash run_in_background.",
             obj({"job_id": {"type": "string"}}, ["job_id"]),
             _bash_output, read_only=True, auto_allow=True, needs="Bash"),
        Tool("KillShell", "Kill a running background job.",
             obj({"job_id": {"type": "string"}}, ["job_id"]),
             _kill_shell, auto_allow=True, needs="Bash"),
    ]
