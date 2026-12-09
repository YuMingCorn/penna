"""MCP stdio 伺服器的行程樹與 readOnlyHint。

- close() 之後，伺服器自己啟動的所有行程（孫行程）都要結束：伺服器卡住不理 stdin EOF，
  或伺服器已正常結束但孫行程還在（孤兒），兩種都要處理。
- annotations.readOnlyHint 只有「布林 true」、而且伺服器標了 trust 才讓工具變成唯讀（預設模式不再詢問）。
- 唯讀工具可能被執行器並行呼叫：同一個 client 的 request 必須序列化（stdio 與 HTTP 都一樣）。
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn

import pytest

from penna.permission.rules import parse_rule
from penna.task.store import _process_gone
from penna.tools import shell
from penna.tools.mcp import MCPClient, MCPHttpClient, mcp_tools_from_client
from .agent_factory import scoped_engine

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


# ---------- close() 結束整個行程樹 ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("mode, grace", [("hang", 0.3), ("orphan", 30.0)])
async def test_close_ends_every_process_the_server_started(tmp_path, mode, grace):
    client, grandchild = await _start(tmp_path, mode, exit_grace_s=grace)
    try:
        assert _alive(grandchild)   # 前提：孫行程確實在跑，測試才不是空轉
        started = time.monotonic()
        await client.close()
        elapsed = time.monotonic() - started
        assert await _wait_gone(grandchild), f"grandchild {grandchild} survived close() in {mode} mode"
        if mode == "orphan":
            assert elapsed < grace / 2, "the server should have left on stdin EOF, not been killed"
    finally:
        _force_kill(grandchild)
    assert not client.running


@pytest.mark.asyncio
async def test_close_is_idempotent_and_safe_after_server_exit(tmp_path):
    client, grandchild = await _start(tmp_path, "orphan", exit_grace_s=30.0)
    try:
        await client.close()
        await client.close()
        assert await _wait_gone(grandchild)
    finally:
        _force_kill(grandchild)


@pytest.mark.skipif(sys.platform != "win32", reason="Job Object 只在 Windows")
@pytest.mark.asyncio
async def test_windows_falls_back_to_taskkill_when_the_job_cannot_be_made(tmp_path, monkeypatch):
    monkeypatch.setattr(shell, "_new_job", lambda process: None)
    client, grandchild = await _start(tmp_path, "hang", exit_grace_s=0.3)
    try:
        await client.close()
        assert await _wait_gone(grandchild)   # 伺服器還活著時，taskkill /T 找得到整棵樹
    finally:
        _force_kill(grandchild)


@pytest.mark.skipif(sys.platform != "win32", reason="Job Object 只在 Windows")
@pytest.mark.asyncio
async def test_windows_server_is_held_until_it_is_in_the_job(tmp_path, monkeypatch):
    """asyncio 把行程交還給我們之前可能已經過了很久（事件迴圈忙時尤其）；伺服器在這段時間啟動的子行程
    不能漏在 job 外面。模擬：放進 job 之前慢 1 秒（伺服器若已在跑，孫行程早就生出來了）。"""
    real = shell._launch

    def slow_launch(pid):
        time.sleep(1.0)
        return real(pid)

    monkeypatch.setattr(shell, "_launch", slow_launch)
    client, grandchild = await _start(tmp_path, "orphan", exit_grace_s=30.0)
    try:
        await client.close()
        assert await _wait_gone(grandchild)
    finally:
        _force_kill(grandchild)


@pytest.mark.skipif(sys.platform != "win32", reason="Job Object 只在 Windows")
@pytest.mark.asyncio
async def test_windows_process_that_cannot_be_released_is_killed_not_left_suspended(monkeypatch):
    made = []
    real_exec = asyncio.create_subprocess_exec

    async def spy(*argv, **kw):
        made.append(await real_exec(*argv, **kw))
        return made[-1]

    monkeypatch.setattr(shell.asyncio, "create_subprocess_exec", spy)
    monkeypatch.setattr(shell._kernel32, "OpenProcess", lambda *a: None)
    try:
        with pytest.raises(OSError, match="cannot open process"):
            await shell.spawn_tree(sys.executable, "-c", "import time; time.sleep(60)")
        deadline = time.monotonic() + 5
        while made[0].returncode is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert made[0].returncode is not None
    finally:
        for proc in made:
            shell.kill_tree(proc)


@pytest.mark.skipif(sys.platform != "win32", reason="管線 transport 的收尾行為在 Windows 上驗證過")
def test_closing_then_exiting_at_once_leaves_no_unclosed_transport(tmp_path):
    """penna 結束時 close_all() 緊接著事件迴圈關閉：孫行程剛被殺、管線的 EOF 還沒處理完，
    要等到管線關閉才返回，否則結束時 stderr 會印出 unclosed transport 的例外。"""
    (tmp_path / "fake_server.py").write_text(FAKE_SERVER, encoding="utf-8")
    (tmp_path / "tools.json").write_text("[]", encoding="utf-8")
    script = (
        "import asyncio, sys\n"
        "from penna.tools.mcp import MCPClient\n"
        "async def main():\n"
        "    c = MCPClient('fake', sys.executable, ('-u', sys.argv[1], 'orphan', sys.argv[2], sys.argv[3]),\n"
        "                  timeout=15, exit_grace_s=30)\n"
        "    await c.initialize()\n"
        "    await c.close()\n"
        "asyncio.run(main())\n")
    pid_file = tmp_path / "grandchild.pid"
    try:
        done = subprocess.run([sys.executable, "-W", "default", "-c", script, str(tmp_path / "fake_server.py"),
                               str(pid_file), str(tmp_path / "tools.json")],
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    finally:
        if pid_file.exists():
            _force_kill(int(pid_file.read_text(encoding="utf-8")))
    assert done.returncode == 0 and done.stderr.strip() == ""


# ---------- readOnlyHint ----------

HINTED_TOOLS = [
    {"name": "reads", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
    {"name": "writes", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": False}},
    {"name": "plain", "inputSchema": {"type": "object"}},
    {"name": "string_true", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": "true"}},
    {"name": "number_one", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": 1}},
    {"name": "odd_annotations", "inputSchema": {"type": "object"}, "annotations": "readOnlyHint"},
    {"name": "null_annotations", "inputSchema": {"type": "object"}, "annotations": None},
    {"name": "other_hint", "inputSchema": {"type": "object"}, "annotations": {"idempotentHint": True}},
]


@pytest.mark.asyncio
async def test_on_a_trusted_server_only_a_boolean_true_read_only_hint_skips_the_permission_prompt(tmp_path):
    client, grandchild = await _start(tmp_path, "orphan", tools=HINTED_TOOLS, exit_grace_s=30.0)
    try:
        tools = {t.name.removeprefix("mcp__fake__"): t
                 for t in await mcp_tools_from_client(client, trusted=True)}
        engine = scoped_engine(tmp_path)   # 預設模式
        verdicts = {name: engine.check(tool, {}).verdict for name, tool in tools.items()}
        assert verdicts == {"reads": "allow", "writes": "ask", "plain": "ask", "string_true": "ask",
                            "number_one": "ask", "odd_annotations": "ask", "null_annotations": "ask",
                            "other_hint": "ask"}
        assert tools["reads"].is_read_only({}) and not tools["string_true"].is_read_only({})

        # 伺服器自己宣告的提示，擋不過使用者的 deny 規則
        denying = scoped_engine(tmp_path, deny=[parse_rule("mcp__fake__reads")])
        assert denying.check(tools["reads"], {}).verdict == "deny"
    finally:
        await client.close()
        _force_kill(grandchild)


# ---------- 並行呼叫 ----------

@pytest.mark.asyncio
async def test_stdio_requests_from_parallel_calls_are_serialized(tmp_path):
    client, grandchild = await _start(tmp_path, "orphan", exit_grace_s=30.0)
    try:
        results = await asyncio.gather(*(client.call_tool("echo", {"text": f"t{i}"}) for i in range(8)))
        assert [r["content"][0]["text"] for r in results] == [f"t{i}" for i in range(8)]
    finally:
        await client.close()
        _force_kill(grandchild)


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


@pytest.mark.asyncio
async def test_http_requests_from_parallel_calls_are_serialized():
    gauge = {"now": 0, "peak": 0}
    guard = threading.Lock()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            with guard:
                gauge["now"] += 1
                gauge["peak"] = max(gauge["peak"], gauge["now"])
            time.sleep(0.05)
            text = msg["params"]["arguments"]["text"]
            body = json.dumps({"jsonrpc": "2.0", "id": msg["id"],
                               "result": {"content": [{"type": "text", "text": text}]}}).encode()
            with guard:
                gauge["now"] -= 1
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = _ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    client = MCPHttpClient("http", f"http://127.0.0.1:{srv.server_address[1]}/mcp", timeout=10)
    try:
        await client.start()
        results = await asyncio.gather(*(client.call_tool("echo", {"text": f"t{i}"}) for i in range(6)))
        assert [r["content"][0]["text"] for r in results] == [f"t{i}" for i in range(6)]
        assert gauge["peak"] == 1
    finally:
        await client.close()
        srv.shutdown()
