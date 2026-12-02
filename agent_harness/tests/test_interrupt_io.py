"""Scenarios 7 to 9: hard-cancel giga while it waits on I/O, and prove the state stays truthful.

7. waiting for a permission answer (real make_permission_prompt and real InputRouter, non-TTY path).
   The prompt_toolkit path is NOT covered: the package is not installed in this environment.
8. a running Bash command whose process tree has two processes.
9. a git merge that runs inside asyncio.to_thread.
The interrupt is task.cancel() on the task that consumes query(), as the CLI does on the first Ctrl-C.
The moment is chosen by events, never by sleeps.
"""

from __future__ import annotations

import asyncio
import io
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from rich.console import Console

from agent_harness.cli.app import make_permission_prompt
from agent_harness.cli.input_layer import InputRouter
from agent_harness.cli.render import Renderer
from agent_harness.context.session import INTERRUPTED, Session
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime.loop import AgentContext, PermissionResult, query
from agent_harness.task.worktree import WorktreeManager
from agent_harness.task.store import TaskStore
from agent_harness.tools.shell import current_shell

from .fake import FakeModel, call, text
from .interrupt_helpers import Gate, assert_clean_teardown, assert_valid_history, cancel_at

pytestmark = pytest.mark.asyncio


def run_query(prompt: str, ctx, session, can_use_tool=None) -> asyncio.Task:
    async def drain():
        return [e async for e in query(prompt, ctx=ctx, session=session, can_use_tool=can_use_tool)]
    return asyncio.create_task(drain())


def tool_message(session: Session, call_id: str) -> str:
    msgs = [m for m in session.messages if m.get("role") == "tool" and m.get("tool_call_id") == call_id]
    assert len(msgs) == 1, session.messages
    return msgs[0]["content"]


# ---- 7. waiting for a permission answer ------------------------------------

async def test_cancel_while_waiting_for_permission_answer_keeps_next_line_as_prompt(tmp_path):
    baseline = set(asyncio.all_tasks())
    target = tmp_path / "must_not_exist.txt"
    model = FakeModel(call("Write", {"file_path": str(target), "content": "x"}, "c1"), text("never reached"))
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine.from_strings(tmp_path, "default"))
    session = Session.create(tmp_path)

    console = Console(file=io.StringIO(), force_terminal=False, width=120)
    router = InputRouter(console, force_fallback=True)
    router._loop = asyncio.get_running_loop()      # start() would also start the stdin reader thread
    can_use_tool = make_permission_prompt(console, Renderer(console), router)

    gate = Gate()
    real_ask = router.ask

    async def ask(prompt: str) -> str:
        gate.reached.set()                   # the question is about to wait for one line of input
        return await real_ask(prompt)

    router.ask = ask
    task = run_query("write the file", ctx, session, can_use_tool)
    await cancel_at(gate, task)
    assert task.cancelled()

    # What the reader thread does when the user types the next line.
    router._deliver("next question")
    assert not target.exists(), "the cancelled tool call must not run"
    assert router.prompts.qsize() == 1, "the typed line must wait as the next prompt, not answer the dead question"
    assert await asyncio.wait_for(router.next_prompt(), 1) == "next question"
    assert not [w for w in router._waiters if not w.done()]
    assert not target.exists()
    assert_valid_history(session.messages)
    assert tool_message(session, "c1") == INTERRUPTED
    await assert_clean_teardown(session=session, baseline_tasks=baseline)


# ---- 8. running Bash command -------------------------------------------------

def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            return bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():                      # a zombie is dead for our purpose
        return stat.read_text(encoding="utf-8").rsplit(")", 1)[1].split()[0] != "Z"
    return True


def kill_pid(pid: int) -> None:
    if not pid_alive(pid):
        return
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True, check=False)
        else:
            os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


PARENT_SCRIPT = """
import os, subprocess, sys, time
d = sys.argv[1]
open(os.path.join(d, "parent.pid"), "w").write(str(os.getpid()))
child = subprocess.Popen([sys.executable, os.path.join(d, "child.py"), d])
child.wait()
"""
CHILD_SCRIPT = """
import os, sys, time
open(os.path.join(sys.argv[1], "child.pid"), "w").write(str(os.getpid()))
time.sleep(60)
"""


def shell_command(*argv: str) -> str:
    kind = current_shell().kind
    if kind in ("sh", "bash"):
        return " ".join("'" + a.replace("\\", "/") + "'" for a in argv)
    if kind == "powershell":
        return "& " + " ".join("'" + a + "'" for a in argv)
    return " ".join('"' + a + '"' for a in argv)


async def test_cancel_running_bash_kills_whole_process_tree(tmp_path):
    baseline = set(asyncio.all_tasks())
    (tmp_path / "parent.py").write_text(PARENT_SCRIPT, encoding="utf-8")
    (tmp_path / "child.py").write_text(CHILD_SCRIPT, encoding="utf-8")
    pid_files = [tmp_path / "parent.pid", tmp_path / "child.pid"]
    command = shell_command(sys.executable, str(tmp_path / "parent.py"), str(tmp_path))
    model = FakeModel(call("Bash", {"command": command}, "c1"), text("never reached"))
    ctx = AgentContext(workdir=tmp_path, model=model,
                       permissions=PermissionEngine.from_strings(tmp_path, "default", allow=["Bash"]))
    session = Session.create(tmp_path)
    pids: list[int] = []
    try:
        gate = Gate()

        async def watch_pid_files():
            deadline = time.monotonic() + 8
            while not all(p.is_file() and p.read_text(encoding="utf-8").strip() for p in pid_files):
                if time.monotonic() > deadline:
                    return
                await asyncio.sleep(0.01)
            gate.reached.set()

        watcher = asyncio.create_task(watch_pid_files())
        task = run_query("run it", ctx, session)
        await cancel_at(gate, task)
        await watcher
        pids = [int(p.read_text(encoding="utf-8")) for p in pid_files]
        assert all(pid > 0 for pid in pids) and len(set(pids)) == 2
        assert task.cancelled()
        deadline = time.monotonic() + 5
        while any(pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        alive = [pid for pid in pids if pid_alive(pid)]
        assert not alive, f"processes of the Bash tree survived the cancel: {alive}"
        assert_valid_history(session.messages)
        assert tool_message(session, "c1") == INTERRUPTED
        await assert_clean_teardown(session=session, baseline_tasks=baseline)
    finally:
        for p in pid_files:
            if p.is_file() and p.read_text(encoding="utf-8").strip().isdigit():
                kill_pid(int(p.read_text(encoding="utf-8")))


# ---- 9. git merge inside asyncio.to_thread -----------------------------------

pytestmark_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


def git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          encoding="utf-8").stdout


def make_repo(path: Path) -> None:
    git(path, "-c", "init.defaultBranch=main", "init", "-q")
    git(path, "config", "user.email", "t@example.com")
    git(path, "config", "user.name", "t")
    git(path, "config", "commit.gpgsign", "false")
    (path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "init")


@pytestmark_git
async def test_cancel_during_worktree_merge_thread_reports_what_git_did(tmp_path):
    baseline = set(asyncio.all_tasks())
    make_repo(tmp_path)
    mgr = WorktreeManager(tmp_path)
    store = TaskStore.for_workdir(tmp_path)
    task_rec = store.create("fix add", isolation="worktree")
    wt = mgr.ensure(task_rec.id)
    (wt.path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    git(wt.path, "commit", "-qam", "fix add")
    store.claim(task_rec.id, "lead")
    store.update(task_rec.id, status="completed")
    head_before = git(tmp_path, "rev-parse", "HEAD").strip()

    # Seam at the subprocess boundary: the merge command announces itself, then waits for the test.
    gate = Gate()
    loop = asyncio.get_running_loop()
    release_thread, thread_done = threading.Event(), threading.Event()
    real_git = mgr._git

    def seam(*args, **kwargs):
        if args and args[0] == "merge" and "--abort" not in args:
            loop.call_soon_threadsafe(gate.reached.set)
            assert release_thread.wait(10), "the test never released the merge thread"
            try:
                return real_git(*args, **kwargs)
            finally:
                thread_done.set()
        return real_git(*args, **kwargs)

    mgr._git = seam

    model = FakeModel(call("MergeTaskWorktree", {"taskId": task_rec.id}, "c1"), text("never reached"))
    ctx = AgentContext(workdir=tmp_path, model=model,
                       permissions=PermissionEngine.from_strings(tmp_path, "default"))
    ctx.use_tasks(store, 0)
    ctx.use_worktrees(mgr)
    session = Session.create(tmp_path)

    async def allow(req):
        return PermissionResult(True)

    try:
        task = run_query("merge it", ctx, session, allow)
        await asyncio.wait_for(gate.reached.wait(), 5)
        task.cancel()
        release_thread.set()     # a tool that waits for the merge can only end after the thread is released
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
    finally:
        release_thread.set()
    assert await asyncio.to_thread(thread_done.wait, 15), "the merge thread did not finish"

    head_after = git(tmp_path, "rev-parse", "HEAD").strip()
    merged = head_after != head_before
    message = tool_message(session, "c1")
    record = store.get(task_rec.id)
    worktree_exists = mgr.get(task_rec.id) is not None
    assert_valid_history(session.messages)

    if merged:
        assert "Merge task #1" in git(tmp_path, "log", "-1", "--format=%s")
        assert "a + b" in (tmp_path / "calc.py").read_text(encoding="utf-8")
        # Git has the merge. giga must not tell the model the call was only interrupted.
        assert message != INTERRUPTED and ("合併" in message or "merge" in message.lower()), (
            f"git merged, but the session records only: {message!r}")
        assert record.status == "completed" and "衝突" not in record.result
        # The registry must not claim a live worktree for a branch that is already merged and cleaned up
        # unless the message tells the model that the worktree is still there.
        assert not worktree_exists or "worktree" in message.lower()
    else:
        assert "a - b" in (tmp_path / "calc.py").read_text(encoding="utf-8")
        assert "合併" not in message and "merged" not in message.lower()
        assert record.status == "completed" and "衝突" not in record.result
        assert worktree_exists
    await assert_clean_teardown(session=session, baseline_tasks=baseline)
