"""Helpers moved out of tests/test_mcp_process_tree.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from pathlib import Path

from penna.task.store import _process_gone
from penna.tools.mcp import MCPClient


# 假伺服器：先啟動一個永遠睡覺的孫行程（它自己寫下 pid，避免 venv 啟動器多一層行程造成誤判），
# 再依 mode 處理 stdin EOF：hang = 不理會、繼續跑；orphan = 正常結束（孫行程變孤兒）。
FAKE_SERVER = r'''
import json, os, subprocess, sys, time

mode, pid_file, tools_file = sys.argv[1], sys.argv[2], sys.argv[3]
SLEEPER = ("import os, sys, time\n"
           "p = sys.argv[1]\n"
           "open(p + '.tmp', 'w').write(str(os.getpid()))\n"
           "os.replace(p + '.tmp', p)\n"
           "while True: time.sleep(60)\n")
subprocess.Popen([sys.executable, "-c", SLEEPER, pid_file])
while not os.path.exists(pid_file):
    time.sleep(0.02)
tools = json.load(open(tools_file, encoding="utf-8"))

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        continue
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": msg["params"]["protocolVersion"],
            "capabilities": {"tools": {}}, "serverInfo": {"name": "fake", "version": "1"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}})
    elif method == "tools/call":
        text = msg["params"]["arguments"].get("text", "")
        time.sleep(0.05)
        send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}]}})
    else:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found"}})

while mode == "hang":
    time.sleep(60)
'''

PLAIN_TOOL = {"name": "echo", "description": "Echo", "inputSchema": {"type": "object", "properties": {}}}


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        return not _process_gone(pid)
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"   # 殭屍行程已經不算活著
    except (FileNotFoundError, IndexError):
        pass
    except OSError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _force_kill(pid: int) -> None:
    if _alive(pid):
        try:
            os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))   # Windows 上等同 TerminateProcess
        except OSError:
            pass


async def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        await asyncio.sleep(0.05)
    return not _alive(pid)


async def _start(tmp_path: Path, mode: str, tools=(PLAIN_TOOL,), **kwargs) -> tuple[MCPClient, int]:
    script, tools_file, pid_file = tmp_path / "fake_server.py", tmp_path / "tools.json", tmp_path / "grandchild.pid"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    tools_file.write_text(json.dumps(list(tools)), encoding="utf-8")
    client = MCPClient("fake", sys.executable, ("-u", str(script), mode, str(pid_file), str(tools_file)),
                       timeout=15, **kwargs)
    try:
        await client.initialize()
        return client, int(pid_file.read_text(encoding="utf-8"))
    except BaseException:   # 啟動到一半失敗也不能留下睡不醒的行程
        await client.close()
        if pid_file.exists():
            _force_kill(int(pid_file.read_text(encoding="utf-8")))
        raise
