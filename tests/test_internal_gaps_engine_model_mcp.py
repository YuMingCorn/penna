"""internal/ 文件記錄的四個已知缺口，修好之後的行為。

1. 模型錯誤結束一次請求後，對話以 assistant 結尾：下一個請求不會送出兩則連續的 user 訊息（01-engine）。
2. 串流中途對方斷線（RemoteProtocolError）或連線被重設（ReadError）會切到備援節點重送（02-model）。
3. 「Read 之後檔案被外部改過」的檢查跨回合、跨請求都有效；子 agent 從空的記錄開始（03-tools）。
4. /mcp 的狀態反映伺服器行程已經結束；initialize 送出的 clientInfo.version 是 penna 的版本（04-mcp）。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
import pytest

from penna import __version__
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.runtime import events as ev
from penna.runtime.loop import ERROR_NOTE, query
from penna.tools.base import ToolRegistry
from penna.tools.mcp import MCPManager

from .agent_factory import make_agent
from .fake import FakeModel, call, chunk, text


async def _run(agent, prompt: str = "go") -> list[ev.Event]:
    return [e async for e in query(prompt, agent)]


def _results(events: list[ev.Event]) -> dict[str, ev.ToolResult]:
    return {e.tool_call_id: e for e in events if isinstance(e, ev.ToolResult)}


class _Scripted(FakeModel):
    """照腳本逐次回覆：腳本裡是 Exception 就在輸出任何東西之前丟出。"""

    async def stream(self, messages, tools):
        self.requests.append(messages)
        step = self.turns.pop(0)
        if isinstance(step, BaseException):
            raise step
        for e in step:
            yield e


class _Overflow(Exception):
    status_code = 400


# ---- 1. 模型錯誤後不留兩則連續的 user 訊息 -------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_request_after_a_model_error_never_sends_two_user_messages_in_a_row(tmp_path):
    model = _Scripted(RuntimeError("engine exploded"), text("recovered"))
    agent = make_agent(tmp_path, model, memory_select=False)

    first = await _run(agent, "first question")
    assert isinstance(first[-1].terminal, ev.TerminalError)
    assert agent.scope.session.messages[-1] == {"role": "assistant", "content": ERROR_NOTE}

    second = await _run(agent, "second question")
    assert second[-1].final_text == "recovered"
    roles = [m["role"] for m in model.requests[-1]]
    assert roles == ["system", "user", "assistant", "user"]
    assert all(not (a == b == "user") for a, b in zip(roles, roles[1:]))


@pytest.mark.asyncio
async def test_a_model_error_after_a_tool_turn_closes_the_conversation_after_the_tool_result(tmp_path):
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    model = _Scripted(call("Glob", {"pattern": "*"}), RuntimeError("dropped"))
    agent = make_agent(tmp_path, model, memory_select=False)
    await _run(agent)
    assert [m["role"] for m in agent.scope.session.messages] == ["user", "assistant", "tool", "assistant"]
    assert agent.scope.session.messages[-1]["content"] == ERROR_NOTE


@pytest.mark.asyncio
async def test_an_overflow_that_is_retried_leaves_no_error_note(tmp_path):
    model = _Scripted(_Overflow("maximum context length exceeded: too many tokens"), text("summary"), text("done"))
    agent = make_agent(tmp_path, model, memory_select=False)
    done = (await _run(agent))[-1]
    assert isinstance(done.terminal, ev.TerminalCompleted) and done.final_text == "done"
    assert not any(m.get("content") == ERROR_NOTE for m in agent.scope.session.messages)


@pytest.mark.asyncio
async def test_a_second_repetition_cut_keeps_its_own_cut_reply_as_the_last_message(tmp_path):
    from penna.model.client import REPETITION_ABORT

    looping = text("loop loop loop") + [ev.StreamDone(finish_reason=REPETITION_ABORT)]
    agent = make_agent(tmp_path, FakeModel(looping, looping), memory_select=False)
    done = (await _run(agent))[-1]
    assert isinstance(done.terminal, ev.TerminalError)
    last = agent.scope.session.messages[-1]
    assert last["role"] == "assistant" and "[penna] Output cut off" in last["content"]   # 不再多加一則錯誤說明


# ---- 2. 串流中途斷線切換到備援節點 ---------------------------------------------------------------------

class _DropAfterFirstChunk(httpx.AsyncByteStream):
    """送出一個 SSE chunk 之後連線斷掉。"""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def __aiter__(self):
        yield f"data: {json.dumps(chunk('partial '))}\n\n".encode()
        raise self.error


class _Backup:
    name = "b"
    base_url = "http://b.test/v1"

    def __init__(self) -> None:
        self.calls = 0

    async def stream(self, messages, tools, *, sampling=None):
        self.calls += 1
        yield ev.TextDelta(text="from backup")


def _dropping_pool(error: Exception) -> tuple[ModelPool, _Backup, list[float]]:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_DropAfterFirstChunk(error))

    primary = OpenAIModel(base_url="http://a.test/v1", api_key="local", model="a",
                          transport=httpx.MockTransport(handler))
    backup = _Backup()
    configs = {n: ModelNodeConfig(n, f"http://{n}.test/v1", model=n) for n in ("a", "b")}
    pool = ModelPool(configs, RoleRouting(lead="a"), fallback_order=["b"], instances={"a": primary, "b": backup})
    slept: list[float] = []

    async def no_sleep(seconds: float) -> None:
        slept.append(seconds)

    pool.sleep = no_sleep
    return pool, backup, slept


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.RemoteProtocolError("peer closed connection without sending complete message"),
                                   httpx.ReadError("connection reset by peer")], ids=lambda e: type(e).__name__)
async def test_a_mid_stream_drop_restarts_the_reply_on_the_backup_node(error):
    pool, backup, slept = _dropping_pool(error)
    try:
        got = [e async for e in pool.stream_with_fallback(pool.for_role("lead"), [{"role": "user", "content": "hi"}],
                                                          [], role="lead")]
    finally:
        await pool.aclose()
    texts = [e.text for e in got if isinstance(e, ev.TextDelta)]
    restarts = [e for e in got if isinstance(e, ev.StreamRestart)]
    assert texts == ["partial ", "from backup"] and backup.calls == 1
    assert [(r.attempt, r.node) for r in restarts] == [(1, "b")] and slept == [0.5]
    assert type(error).__name__ in restarts[0].reason


@pytest.mark.asyncio
async def test_the_agent_loop_keeps_only_the_backup_nodes_reply_after_a_mid_stream_drop(tmp_path):
    pool, backup, _ = _dropping_pool(httpx.RemoteProtocolError("peer closed connection"))
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False)
    try:
        done = (await _run(agent))[-1]
    finally:
        await pool.aclose()
    assert isinstance(done.terminal, ev.TerminalCompleted) and done.final_text == "from backup"
    assert agent.scope.session.messages[-1] == {"role": "assistant", "content": "from backup"}


# ---- 3. read_mtimes 跨回合、跨請求保留 ---------------------------------------------------------------

def _touch_later(path: Path) -> None:
    """模擬外部編輯器改了檔案：內容一樣，但修改時間往後推，比對一定看得出來。"""
    st = path.stat()
    os.utime(path, (st.st_atime, st.st_mtime + 5))


def _edit(path: Path, id_: str = "e1") -> list[ev.Event]:
    return call("Edit", {"file_path": str(path), "old_string": "hello", "new_string": "bye"}, id_)


class _ChangesFileBeforeSecondCall(FakeModel):
    """第二次呼叫模型之前（上一輪的 Read 已經做完），檔案被外部改了。"""

    def __init__(self, path: Path, *turns):
        super().__init__(*turns)
        self.path = path

    async def stream(self, messages, tools):
        if len(self.requests) == 1:
            _touch_later(self.path)
        async for e in super().stream(messages, tools):
            yield e


@pytest.mark.asyncio
async def test_an_edit_on_the_turn_after_the_read_sees_an_external_change(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("hello\n", encoding="utf-8")
    model = _ChangesFileBeforeSecondCall(f, call("Read", {"file_path": str(f)}, "r1"), _edit(f), text("done"))
    agent = make_agent(tmp_path, model, mode="bypassPermissions", memory_select=False)
    results = _results(await _run(agent))
    assert "modified externally" in results["e1"].content
    assert f.read_text(encoding="utf-8") == "hello\n"


@pytest.mark.asyncio
async def test_an_edit_in_the_next_request_sees_a_change_made_between_requests(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("hello\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": str(f)}, "r1"), text("read it"), _edit(f), text("done"))
    agent = make_agent(tmp_path, model, mode="bypassPermissions", memory_select=False)
    await _run(agent, "read a.txt")
    _touch_later(f)
    results = _results(await _run(agent, "now edit it"))
    assert "modified externally" in results["e1"].content
    assert f.read_text(encoding="utf-8") == "hello\n"


@pytest.mark.asyncio
async def test_an_unchanged_file_read_on_one_turn_is_edited_on_the_next(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("hello\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": str(f)}, "r1"), _edit(f), _edit(f, "e2"), text("done"))
    agent = make_agent(tmp_path, model, mode="bypassPermissions", memory_select=False)
    results = _results(await _run(agent))
    assert not results["e1"].is_error and f.read_text(encoding="utf-8") == "bye\n"
    assert "modified externally" not in results["e2"].content   # 自己改的檔案會更新記錄，不算外部修改


def test_a_child_agent_starts_with_its_own_empty_read_record(tmp_path):
    parent = make_agent(tmp_path, FakeModel(), memory_select=False)
    parent.scope.read_mtimes[(tmp_path / "seen.txt").resolve()] = 1.0
    child = parent.spawn_child("sub1")
    assert child.scope.read_mtimes == {} and child.scope.read_mtimes is not parent.scope.read_mtimes


# ---- 4. MCP 狀態與版本 ---------------------------------------------------------------------------------

EXITING_SERVER = r'''
import json, sys

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        continue
    if method == "initialize":
        with open(sys.argv[1], "w", encoding="utf-8") as f:
            json.dump(msg["params"]["clientInfo"], f)
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": msg["params"]["protocolVersion"], "capabilities": {"tools": {}},
            "serverInfo": {"name": "exiting", "version": "1"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [
            {"name": "quit", "description": "exit the server", "inputSchema": {"type": "object", "properties": {}}}]}})
    elif method == "tools/call":
        send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": "bye"}]}})
        sys.exit(0)
'''


@pytest.mark.asyncio
async def test_mcp_status_shows_a_server_that_exited_as_disconnected_and_initialize_sends_the_penna_version(tmp_path):
    script, info_file = tmp_path / "exiting_server.py", tmp_path / "client_info.json"
    script.write_text(EXITING_SERVER, encoding="utf-8")
    mgr = MCPManager({"srv": {"command": sys.executable, "args": ["-u", str(script), str(info_file)], "timeout": 15}},
                     workdir=tmp_path)
    registry = ToolRegistry()
    try:
        [started] = await mgr.start_all(registry)
        assert started.connected and started.tool_count == 1
        assert json.loads(info_file.read_text(encoding="utf-8")) == {"name": "penna", "version": __version__}
        assert [s.connected for s in mgr.status_list()] == [True]

        await mgr.clients["srv"].call_tool("quit", {})
        for _ in range(100):
            if not mgr.clients["srv"].running:
                break
            await asyncio.sleep(0.05)
        [now] = mgr.status_list()
        assert not now.connected and now.tool_count == 1 and "reconnect" in now.error
        assert mgr.statuses["srv"].connected   # 只是顯示即時狀態，不改記錄
    finally:
        await mgr.close_all()
