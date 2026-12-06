"""取消時溫和結束子行程（tools/shell.py 的 ProcessTree.terminate 與 collect 的取消路徑）。

POSIX 對行程群組送 SIGTERM，Windows 對行程群組送 CTRL_BREAK；有處理訊號的程式能收尾，整棵樹結束就返回，
不理訊號的等到時限才硬殺，最上層已經結束的不送訊號也不等。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from penna.tools.shell import collect, spawn_tree


def handler(action: str) -> str:
    return ("import signal\n"
            f"def _h(*a): {action}\n"
            "signal.signal(getattr(signal, 'SIGBREAK', signal.SIGTERM), _h)\n"
            "signal.signal(signal.SIGTERM, _h)\n")


def child(tmp: Path, name: str, on_signal: str) -> str:
    """寫下 pid，每 0.1 秒醒一次（Windows 上長的 sleep 收不到 CTRL_BREAK），收到訊號時 finally 留下記號。"""
    return (handler(on_signal) +
            "import os, time, pathlib\n"
            f"p = pathlib.Path(r'{tmp}')\n"
            f"(p / '{name}.pid').write_text(str(os.getpid()))\n"
            "try:\n"
            "    while True: time.sleep(0.1)\n"
            "finally:\n"
            f"    (p / '{name}.cleanup').write_text('ran')\n")


def parent(tmp: Path, on_signal: str, *, leader_exits: bool = False) -> str:
    grand = child(tmp, "grand", on_signal)
    tail = "sys.exit(0)\n" if leader_exits else child(tmp, "parent", on_signal)
    return f"import subprocess, sys\nsubprocess.Popen([sys.executable, '-c', {grand!r}])\n" + tail


def alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, errors="replace").stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


async def started(code: str, tmp: Path, *names: str):
    proc, tree = await spawn_tree(sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE,
                                  stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL)
    for _ in range(200):
        if all((tmp / f"{n}.pid").exists() for n in names):
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)
    return proc, tree, [int((tmp / f"{n}.pid").read_text(encoding="utf-8")) for n in names]


def console_signals_work() -> bool:
    """Windows 的 CTRL_BREAK 要有主控台才送得出去（沒有主控台時 terminate 直接硬殺）。"""
    if os.name != "nt":
        return True
    import ctypes
    return bool(ctypes.windll.kernel32.GetConsoleWindow()) or bool(os.environ.get("PENNA_FORCE_CONSOLE_TESTS"))


@pytest.mark.asyncio
@pytest.mark.skipif(not console_signals_work(), reason="Windows 沒有主控台，送不出 CTRL_BREAK")
async def test_cancelling_a_command_lets_the_tree_clean_up_and_returns_once_it_is_gone(tmp_path):
    proc, tree, pids = await started(parent(tmp_path, "raise KeyboardInterrupt"), tmp_path, "parent", "grand")
    task = asyncio.create_task(collect(proc, tree, timeout=120))
    await asyncio.sleep(0.1)
    t0 = time.perf_counter()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    took = time.perf_counter() - t0
    assert (tmp_path / "parent.cleanup").exists() and (tmp_path / "grand.cleanup").exists()
    assert took < 2.5
    assert not any(alive(pid) for pid in pids)


@pytest.mark.asyncio
@pytest.mark.skipif(not console_signals_work(), reason="Windows 沒有主控台，送不出 CTRL_BREAK")
async def test_a_child_that_ignores_the_signal_is_killed_at_the_grace_limit(tmp_path):
    proc, tree, pids = await started(parent(tmp_path, "pass"), tmp_path, "parent", "grand")
    t0 = time.perf_counter()
    await tree.terminate(grace=0.6)
    took = time.perf_counter() - t0
    assert 0.5 <= took < 2.0
    await asyncio.sleep(0.3)
    assert not any(alive(pid) for pid in pids)
    assert not (tmp_path / "parent.cleanup").exists()


@pytest.mark.asyncio
async def test_an_exited_leader_gets_no_signal_and_no_wait_but_the_tree_still_dies(tmp_path):
    proc, tree, [grand] = await started(parent(tmp_path, "raise KeyboardInterrupt", leader_exits=True), tmp_path,
                                        "grand")
    for _ in range(100):
        if proc.returncode is not None:
            break
        await asyncio.sleep(0.05)
    assert proc.returncode is not None
    t0 = time.perf_counter()
    await tree.terminate(grace=5)
    assert time.perf_counter() - t0 < 0.5
    await asyncio.sleep(0.3)
    assert not alive(grand) and not (tmp_path / "grand.cleanup").exists()


@pytest.mark.asyncio
@pytest.mark.skipif(not console_signals_work(), reason="Windows 沒有主控台，送不出 CTRL_BREAK")
async def test_cancelling_the_bash_tool_reaches_the_graceful_stop_through_the_real_shell(tmp_path):
    """走 Bash 工具本身（spawn → 偵測到的 shell → 指令），不是直接呼叫 collect。"""
    from types import SimpleNamespace

    from penna.tools.bash import _bash

    script = tmp_path / "child.py"
    script.write_text(child(tmp_path, "parent", "raise KeyboardInterrupt"), encoding="utf-8")
    py = Path(sys.executable).as_posix()
    ctx = SimpleNamespace(workdir=tmp_path,
                          child_env=SimpleNamespace(environ_without_secrets=lambda: dict(os.environ)))
    task = asyncio.create_task(_bash({"command": f'"{py}" "{script.as_posix()}"'}, ctx))
    for _ in range(200):
        if (tmp_path / "parent.pid").exists():
            break
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)
    pid = int((tmp_path / "parent.pid").read_text(encoding="utf-8"))
    t0 = time.perf_counter()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert time.perf_counter() - t0 < 2.5
    assert (tmp_path / "parent.cleanup").exists()
    assert not alive(pid)
