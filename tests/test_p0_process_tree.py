"""P0-2：Bash、背景工作、編輯後檢查與 command hook 都要結束整棵行程樹；Python hook 逾時要能放棄。

孫行程由 Python 啟動（不用 `sleep 47 &`），測試才不受機器上的 shell 種類影響。孫行程繼承 stdout 管線，
所以 shell 結束後管線仍不會關閉；這正是會讓工具卡住、留下孤兒行程的情況。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from penna.config.defaults import int_constant
from penna.config.primitives import ChildEnv
from penna.runtime.core import hooks
from penna.runtime.core.checks import EditCheck
from penna.runtime.core.checks import _run as run_check
from penna.tools.base import ToolContext
from penna.tools.bash import JobManager, _bash
from tests.helpers.mcp_process_tree import _force_kill, _wait_gone

LAUNCHER = textwrap.dedent('''
    import os, subprocess, sys, time
    pid_file = sys.argv[1]
    SLEEPER = ("import os, sys, time\\n"
               "p = sys.argv[1]\\n"
               "open(p + '.tmp', 'w').write(str(os.getpid()))\\n"
               "os.replace(p + '.tmp', p)\\n"
               "while True: time.sleep(60)\\n")
    subprocess.Popen([sys.executable, "-c", SLEEPER, pid_file], stdout=sys.stdout, stderr=sys.stderr)
    while not os.path.exists(pid_file):
        time.sleep(0.02)
    print("started", flush=True)
    while len(sys.argv) > 2:   # stay：啟動者自己也不結束（測逾時路徑）
        time.sleep(60)
''')


def _command(tmp_path: Path, stay: bool = False) -> tuple[str, Path]:
    """回傳 (shell 指令, 孫行程 pid 檔)。指令啟動一個持有 stdout 的孫行程後就結束；stay=True 時一直跑。"""
    script, pid_file = tmp_path / "launcher.py", tmp_path / "grandchild.pid"
    script.write_text(LAUNCHER, encoding="utf-8")
    exe = Path(sys.executable).as_posix()
    return f'"{exe}" "{script.as_posix()}" "{pid_file.as_posix()}"' + (" stay" if stay else ""), pid_file


async def _pid(pid_file: Path, timeout: float = 10.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pid_file.exists():
            return int(pid_file.read_text(encoding="utf-8"))
        await asyncio.sleep(0.05)
    raise AssertionError("孫行程沒有啟動")


def _ctx(tmp_path: Path, jobs=None) -> ToolContext:
    return ToolContext(workdir=tmp_path, agent_name="lead", jobs=jobs or JobManager())


@pytest.mark.asyncio
async def test_foreground_bash_kills_grandchild_and_does_not_hang(tmp_path):
    cmd, pid_file = _command(tmp_path)
    t0 = time.monotonic()
    out = await _bash({"command": cmd, "timeout": 30}, _ctx(tmp_path))
    elapsed = time.monotonic() - t0
    pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert await _wait_gone(pid, 3), "前景 Bash 結束後，孫行程還活著"
        assert elapsed < 10, f"shell 已結束，卻等孫行程等了 {elapsed:.1f} 秒"
        assert "started" in out.content
    finally:
        _force_kill(pid)


@pytest.mark.asyncio
async def test_foreground_bash_timeout_kills_grandchild(tmp_path):
    cmd, pid_file = _command(tmp_path, stay=True)
    out = await _bash({"command": cmd, "timeout": 1}, _ctx(tmp_path))
    pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert await _wait_gone(pid, 3), "逾時被終止後，孫行程還活著"
        assert "timed out" in out.content and "started" in out.content
    finally:
        _force_kill(pid)


@pytest.mark.asyncio
async def test_job_manager_shutdown_returns_within_one_second(tmp_path):
    cmd, pid_file = _command(tmp_path)
    jobs = JobManager()
    await jobs.start(cmd, tmp_path, "lead", ChildEnv().environ_without_secrets())
    pid = await _pid(pid_file)
    try:
        t0 = time.monotonic()
        await asyncio.wait_for(jobs.shutdown(), 3)
        assert time.monotonic() - t0 < 1.0, "JobManager.shutdown() 超過 1 秒"
        assert await _wait_gone(pid, 3), "shutdown 之後孫行程還活著"
    finally:
        _force_kill(pid)


@pytest.mark.asyncio
async def test_kill_shell_kills_grandchild_after_shell_exited(tmp_path):
    cmd, pid_file = _command(tmp_path)
    jobs = JobManager()
    job = await jobs.start(cmd, tmp_path, "lead", ChildEnv().environ_without_secrets())
    pid = await _pid(pid_file)
    try:
        # shell 已結束，孫行程仍握著管線。不能等 proc.wait()：Python 3.12 起它要等管線關閉
        deadline = time.monotonic() + 10
        while job.proc.returncode is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert job.proc.returncode is not None
        jobs.kill(job.id)
        assert await _wait_gone(pid, 3), "KillShell 之後孫行程還活著"
    finally:
        _force_kill(pid)
        await asyncio.wait_for(jobs.shutdown(), 3)


@pytest.mark.asyncio
async def test_edit_check_kills_grandchild(tmp_path):
    cmd, pid_file = _command(tmp_path)
    msg = await asyncio.wait_for(run_check(EditCheck("*", cmd, 1), "a.py", tmp_path, ChildEnv()), 10)
    pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert await _wait_gone(pid, 3), "編輯後檢查結束後，孫行程還活著"
        assert msg == "" or "已中止" in msg
    finally:
        _force_kill(pid)


@pytest.mark.asyncio
async def test_command_hook_kills_grandchild(tmp_path):
    cmd, pid_file = _command(tmp_path)
    mgr = hooks.HookDispatcher(workdir=tmp_path)
    spec = mgr.add_hook("before_tool", {"type": "command", "command": cmd, "timeout": 1})
    await asyncio.wait_for(mgr._run_command(spec, {}), 10)
    pid = int(pid_file.read_text(encoding="utf-8"))
    try:
        assert await _wait_gone(pid, 3), "command hook 結束後，孫行程還活著"
    finally:
        _force_kill(pid)


@pytest.mark.asyncio
async def test_async_python_hook_times_out(tmp_path):
    mgr = hooks.HookDispatcher(workdir=tmp_path)

    async def stuck(payload):
        await asyncio.Event().wait()

    mgr.add("before_tool", stuck, timeout=1)
    t0 = time.monotonic()
    gate, ran = await asyncio.wait_for(mgr.before_tool(hooks.HookOrigin(None, "lead"), "Bash", {}), 5)
    assert time.monotonic() - t0 < 3
    assert "逾時" in ran[0].error and not gate.blocked


STUCK_SYNC_HOOK = textwrap.dedent('''
    import asyncio, threading, time
    from pathlib import Path
    from penna.runtime.core import hooks

    async def main():
        mgr = hooks.HookDispatcher(Path("."))
        mgr.add("before_tool", lambda payload: threading.Event().wait(), timeout=1)
        t0 = time.monotonic()
        gate, ran = await mgr.before_tool(hooks.HookOrigin(None, "lead"), "Bash", {})
        print("ERROR=" + ran[0].error, flush=True)
        print("ELAPSED=%.2f" % (time.monotonic() - t0), flush=True)

    asyncio.run(main())
''')


def test_blocking_sync_python_hook_is_abandoned_and_process_can_exit(tmp_path):
    """同步 hook 卡在事件迴圈執行緒上時，wait_for 救不了；要能放棄它，而且行程仍能正常結束。"""
    script = tmp_path / "stuck_hook.py"
    script.write_text(STUCK_SYNC_HOOK, encoding="utf-8")
    root = Path(__file__).resolve().parents[1] / "src"
    try:
        done = subprocess.run([sys.executable, str(script)], cwd=root, capture_output=True, text=True,
                              encoding="utf-8", timeout=20, env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    except subprocess.TimeoutExpired:
        pytest.fail("同步 Python hook 卡住後，行程沒有在 20 秒內結束")
    assert done.returncode == 0, done.stderr
    assert "逾時" in done.stdout
    elapsed = float(done.stdout.split("ELAPSED=")[1].split()[0])
    assert elapsed < 3, done.stdout


def test_hook_add_accepts_timeout(tmp_path):
    mgr = hooks.HookDispatcher(tmp_path)
    assert mgr.add("before_tool", lambda p: None, timeout=7).timeout == 7
    assert mgr.add("before_tool", lambda p: None).timeout == int_constant("HOOK_DEFAULT_TIMEOUT_S")


def test_edit_check_hook_timeout_covers_the_longest_check():
    from penna.runtime.core.checks import edit_check_timeout
    assert edit_check_timeout([EditCheck("*", "a", 300), EditCheck("*", "b", 5)]) > 300
