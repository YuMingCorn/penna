"""Loop-level interrupts: cancel query() at an exact moment and prove the conversation stays valid."""

from __future__ import annotations

import asyncio
import json

import pytest

from agent_harness.context.compact import CompactionConfig
from agent_harness.context.session import INTERRUPTED, Session
from agent_harness.context.state import reset_state
from agent_harness.model.client import OpenAIModel
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import INTERRUPTED_NOTE, AgentContext, query

from .fake import call, text
from .interrupt_helpers import (Gate, GatedModel, assert_clean_teardown, assert_valid_history, cancel_at,
                                gated_tool, spawn_query)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _fresh_state():
    reset_state()
    yield
    reset_state()


def make(tmp_path, model, *tools, subagents: bool = False):
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path, mode="bypassPermissions"))
    if tools:
        ctx.tools.add(*tools)
    if subagents:
        ctx.enable_subagents()
    return ctx, Session.create(tmp_path)


def tool_messages(session: Session) -> dict[str, str]:
    return {m["tool_call_id"]: m["content"] for m in session.messages if m["role"] == "tool"}


# ---- assert_valid_history ---------------------------------------------------------------

def _asst(*ids: str) -> dict:
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": i, "type": "function", "function": {"name": "T", "arguments": "{}"}} for i in ids]}


def _tool(i: str) -> dict:
    return {"role": "tool", "tool_call_id": i, "content": "r"}


USER = {"role": "user", "content": "q"}


@pytest.mark.parametrize("history", [
    [],
    [USER, {"role": "assistant", "content": "hi"}],
    [USER, _asst("a"), _tool("a"), {"role": "assistant", "content": "done"}],
    [USER, _asst("a", "b"), _tool("b"), _tool("a"), USER, _asst("c"), _tool("c")],
])
async def test_valid_histories_pass(history):
    assert_valid_history(history)


@pytest.mark.parametrize("history, why", [
    ([USER, _asst("a"), _tool("a"), _asst("a"), _tool("a")], "not unique"),
    ([USER, _asst("a", "b"), _tool("a")], "never answered"),
    ([USER, _asst("a"), USER, _tool("a")], "unanswered"),
    ([USER, _asst("a"), _tool("a"), USER, _tool("a")], "more than once"),
    ([USER, _tool("a"), _asst("a")], "no matching earlier"),
    ([USER, _tool("zzz")], "no matching earlier"),
    ([USER, _asst("a"), _tool("a"), _tool("a")], "more than once"),
    ([USER, _asst("a"), _tool("a"), _asst("b"), USER, _tool("b")], "unanswered"),
])
async def test_invalid_histories_fail(history, why):
    with pytest.raises(AssertionError, match=why):
        assert_valid_history(history)


# ---- 1. model streaming, real OpenAIModel against a local streaming server ----------------

def _sse_chunk(content: str) -> bytes:
    body = {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}]}
    data = f"data: {json.dumps(body)}\n\n".encode()
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


async def test_cancel_while_real_client_is_streaming(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    baseline = set(asyncio.all_tasks())
    server_gate = Gate()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = next(int(line.split(b":")[1]) for line in head.split(b"\r\n")
                          if line.lower().startswith(b"content-length"))
            await reader.readexactly(length)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                         b"Transfer-Encoding: chunked\r\n\r\n" + _sse_chunk("partial answer"))
            await writer.drain()
            await server_gate.wait()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    model = OpenAIModel(base_url=f"http://127.0.0.1:{port}/v1", api_key="k", model="m", max_concurrency=1)
    ctx, session = make(tmp_path, model)
    got_text = asyncio.Event()
    task, _ = spawn_query(query, "hello", ctx=ctx, session=session,
                          on_event=lambda e: got_text.set() if isinstance(e, ev.TextDelta) else None)
    try:
        await asyncio.wait_for(got_text.wait(), 5)       # the client has consumed the partial answer
        await cancel_at(server_gate, task)
        assert task.cancelled()
    finally:
        server_gate.release.set()
        server.close()
        await server.wait_closed()
        await model.http.aclose()

    assert session.messages[1:] == [{"role": "assistant", "content": INTERRUPTED_NOTE}]      # the half-written answer is dropped; the stop is noted
    assert_valid_history(session.messages)
    await assert_clean_teardown(session=session, baseline_tasks=baseline, semaphores={model.semaphore: 1})


# ---- 2. one tool executing ------------------------------------------------------------------

async def test_cancel_while_one_tool_executes(tmp_path):
    baseline = set(asyncio.all_tasks())
    gate, log = Gate(), []
    model = GatedModel(call("Slow", {}, "c1"), text("never"))
    ctx, session = make(tmp_path, model, gated_tool("Slow", gate, result="never", log=log))
    task, _ = spawn_query(query, "go", ctx=ctx, session=session)
    await cancel_at(gate, task)

    assert task.cancelled() and log == ["start Slow"]
    assert tool_messages(session) == {"c1": INTERRUPTED}
    assert_valid_history(session.messages)
    await assert_clean_teardown(session=session, baseline_tasks=baseline)


# ---- 3. parallel read-only batch ------------------------------------------------------------

async def test_cancel_during_parallel_read_only_batch(tmp_path):
    baseline = set(asyncio.all_tasks())
    gates = [Gate() for _ in range(3)]
    log: list[str] = []
    tools = [gated_tool(f"R{i}", g, read_only=True, log=log) for i, g in enumerate(gates)]
    turn = []
    for i in range(3):
        turn += call(f"R{i}", {}, f"c{i}", index=i)
    ctx, session = make(tmp_path, GatedModel(turn, text("never")), *tools)
    task, _ = spawn_query(query, "go", ctx=ctx, session=session)
    await asyncio.wait_for(asyncio.gather(*(g.reached.wait() for g in gates)), 5)   # all three are running
    await cancel_at(gates[-1], task)

    assert task.cancelled() and sorted(log) == ["start R0", "start R1", "start R2"]
    assert tool_messages(session) == {"c0": INTERRUPTED, "c1": INTERRUPTED, "c2": INTERRUPTED}
    assert_valid_history(session.messages)
    await assert_clean_teardown(session=session, baseline_tasks=baseline)


async def test_cancel_in_parallel_batch_keeps_the_result_of_the_call_that_finished(tmp_path):
    baseline = set(asyncio.all_tasks())
    gate, log = Gate(), []
    turn = call("R0", {}, "c0", index=0) + call("R1", {}, "c1", index=1)
    ctx, session = make(tmp_path, GatedModel(turn, text("never")),
                        gated_tool("R0", result="R0-REAL-RESULT", read_only=True, log=log),
                        gated_tool("R1", gate, result="never", read_only=True, log=log))
    task, _ = spawn_query(query, "go", ctx=ctx, session=session)
    await asyncio.wait_for(gate.reached.wait(), 5)          # R1 is running and will not finish
    for _ in range(200):                                    # loop turns, not time: let R0's call finish
        if "end R0" in log:
            break
        await asyncio.sleep(0)
    assert "end R0" in log
    for _ in range(20):
        await asyncio.sleep(0)
    await cancel_at(gate, task)

    assert task.cancelled() and "end R1" not in log
    assert tool_messages(session) == {"c0": "R0-REAL-RESULT", "c1": INTERRUPTED}
    assert_valid_history(session.messages)
    await assert_clean_teardown(session=session, baseline_tasks=baseline)


# ---- 4. foreground sub-agent running --------------------------------------------------------

async def test_cancel_while_foreground_subagent_runs(tmp_path):
    baseline = set(asyncio.all_tasks())
    child_gate = Gate()
    model = GatedModel(call("Agent", {"description": "child", "prompt": "work"}, "a1"),
                       [child_gate, *text("child done")])
    ctx, session = make(tmp_path, model, subagents=True)
    task, _ = spawn_query(query, "go", ctx=ctx, session=session)
    await cancel_at(child_gate, task)

    assert task.cancelled()
    assert tool_messages(session) == {"a1": INTERRUPTED}
    assert_valid_history(session.messages)
    child_file = session.path.with_name(f"{session.id}.sub1.jsonl")
    assert child_file.is_file()
    child = Session.load(tmp_path, child_file.stem)
    assert child.messages[0]["role"] == "user" and "work" in child.messages[0]["content"]
    assert_valid_history(child.messages)
    await assert_clean_teardown(session=session, baseline_tasks=baseline)


# ---- 5. summary compaction ------------------------------------------------------------------

async def test_cancel_while_summary_model_call_runs(tmp_path):
    baseline = set(asyncio.all_tasks())
    gate = Gate()
    model = GatedModel([gate, *text("a summary")], text("never"))
    ctx, session = make(tmp_path, model)
    ctx.compaction = CompactionConfig(clear_at=50, summarize_at=100)
    for i in range(4):
        session.append({"role": "user", "content": f"question {i} " + "x" * 300})
        session.append({"role": "assistant", "content": f"answer {i} " + "y" * 300})
    history = [dict(m) for m in session.messages]
    task, events = spawn_query(query, "go on", ctx=ctx, session=session)
    await cancel_at(gate, task)

    assert task.cancelled()
    assert any(isinstance(e, ev.CompactionStarted) and e.kind == "summary" for e in events)   # the gate was the summary call
    assert session.messages[:len(history)] == history and session.messages[-2]["content"] == "go on" and session.messages[-1] == {"role": "assistant", "content": INTERRUPTED_NOTE}
    assert_valid_history(session.messages)
    await assert_clean_teardown(session=session, baseline_tasks=baseline)


# ---- 6. A finished, B running, C queued -----------------------------------------------------

async def test_cancel_keeps_finished_result_and_interrupts_running_and_queued(tmp_path):
    baseline = set(asyncio.all_tasks())
    b_gate, log = Gate(), []
    turn = call("A", {}, "ca", 0) + call("B", {}, "cb", 1) + call("C", {}, "cc", 2)
    ctx, session = make(tmp_path, GatedModel(turn, text("never")),
                        gated_tool("A", result="A-REAL-RESULT", log=log),
                        gated_tool("B", b_gate, result="never", log=log),
                        gated_tool("C", result="never", log=log))
    task, _ = spawn_query(query, "go", ctx=ctx, session=session)
    await cancel_at(b_gate, task)

    assert task.cancelled()
    assert log == ["start A", "end A", "start B"]            # C never ran
    assert tool_messages(session) == {"ca": "A-REAL-RESULT", "cb": INTERRUPTED, "cc": INTERRUPTED}
    assert_valid_history(session.messages)
    await assert_clean_teardown(session=session, baseline_tasks=baseline)


# ---- 7. cancel while the model streams a later turn: earlier results are not written twice ------

async def test_cancel_in_later_model_stream_does_not_repeat_earlier_tool_results(tmp_path):
    baseline = set(asyncio.all_tasks())
    stream_gate = Gate()
    model = GatedModel(call("A", {}, "ca"), call("B", {}, "cb"), [stream_gate, *text("never")])
    ctx, session = make(tmp_path, model,
                        gated_tool("A", result="A-REAL-RESULT"), gated_tool("B", result="B-REAL-RESULT"))
    task, _ = spawn_query(query, "go", ctx=ctx, session=session)
    await cancel_at(stream_gate, task)

    assert task.cancelled()
    assert [m["tool_call_id"] for m in session.messages if m["role"] == "tool"] == ["ca", "cb"]
    assert tool_messages(session) == {"ca": "A-REAL-RESULT", "cb": "B-REAL-RESULT"}
    assert_valid_history(session.messages)
    await assert_clean_teardown(session=session, baseline_tasks=baseline)



@pytest.mark.asyncio
async def test_a_stop_after_the_answer_is_complete_adds_no_note(tmp_path):
    """回答已經寫進對話才停止（例如 Stop hook 還在跑）：不加中斷說明，不會有兩則連續的 assistant 訊息。"""
    from .fake import FakeModel

    session = Session.create(tmp_path)
    gen = query("q1", ctx=AgentContext(workdir=tmp_path, model=FakeModel(text("42"))), session=session)
    async for e in gen:
        if isinstance(e, ev.TurnEnd):
            await gen.aclose()
            break
    assert [m["role"] for m in session.messages] == ["user", "assistant"]
    assert session.messages[-1]["content"] == "42"
