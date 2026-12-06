"""trace 可以拿來訓練：每次主對話的模型呼叫，請求加上模型的完整回應（文字、推理、工具呼叫）就是一筆樣本。

- 回應存成 messages/<sha>.json，model_call.response_sha 指向它；推理放 reasoning_content；
- 串流被重送時只留最後那次的回應，model_call.restarts 標出來；
- penna trace export 把一個 run 或整個 traces 目錄轉成 JSONL，每行 {messages, tools, meta}；
  樣本的 messages 去掉最後一則，就是模型那次真的收到的請求；
- 出錯的呼叫預設不匯出；找不到 trace 時結束碼是 1。
"""

from __future__ import annotations

import json

import pytest

from penna.cli import main as cli_main
from penna.context.config import traces_root
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.runtime.trace import Trace, trace_stream
from penna.runtime.trace_export import export, samples
from penna.tools.base import Tool, ToolOutput, obj

from .agent_factory import make_agent
from .fake import FakeModel, call, text


def _echo_tool() -> Tool:
    async def run(args, ctx):
        return ToolOutput(f"echo {args.get('x')}", False, exit_code=0)
    return Tool("Echo", "echoes", obj({"x": {"type": "string"}}), run, read_only=True, auto_allow=True)


async def _conversation(tmp_path) -> tuple[Session, FakeModel]:
    model = FakeModel([ev.ThinkingDelta(text="先叫工具"), *call("Echo", {"x": "hi"}, "c1")], text("done"))
    session = Session.create(tmp_path, traces_root=traces_root(tmp_path, "project"))
    agent = make_agent(tmp_path, model, session=session)
    agent.scope.tools.add(_echo_tool())
    [e async for e in query("go", agent)]
    return session, model


@pytest.mark.asyncio
async def test_each_lead_turn_exports_the_exact_request_plus_the_full_response(tmp_path):
    session, model = await _conversation(tmp_path)
    out = tmp_path / "train.jsonl"
    assert export(session.trace.root, out) == 2
    first, second = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]

    assert first["messages"][:-1] == model.requests[0] and second["messages"][:-1] == model.requests[1]
    assert first["messages"][-1] == {
        "role": "assistant", "content": None, "reasoning_content": "先叫工具",
        "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Echo", "arguments": '{"x": "hi"}'}}]}
    assert second["messages"][-1] == {"role": "assistant", "content": "done"}
    assert any(t["function"]["name"] == "Echo" for t in first["tools"])
    assert first["meta"]["agent"] == "lead" and first["meta"]["run_id"] == session.id and first["meta"]["restarts"] == 0


@pytest.mark.asyncio
async def test_the_cli_exports_every_run_under_a_traces_directory(tmp_path, capsys):
    session, _model = await _conversation(tmp_path)
    out = tmp_path / "all.jsonl"
    with pytest.raises(SystemExit) as done:
        cli_main(["trace", "export", str(session.traces_root), "-o", str(out)])
    assert done.value.code == 0 and "2" in capsys.readouterr().out
    assert len(out.read_text(encoding="utf-8").splitlines()) == 2
    with pytest.raises(SystemExit) as missing:
        cli_main(["trace", "export", str(tmp_path / "nowhere"), "-o", str(out)])
    assert missing.value.code == 1


async def _traced(trace: Trace, events: list[ev.Event], *, fail: bool = False) -> None:
    async def source():
        for e in events:
            yield e
        if fail:
            raise ConnectionError("server went away")

    stream = trace_stream(trace, source(), agent="lead", role="turn", model=FakeModel(),
                          messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "q"}],
                          tools=[], full_request=False)
    try:
        [e async for e in stream]
    except ConnectionError:
        pass


@pytest.mark.asyncio
async def test_a_restarted_stream_keeps_only_the_last_attempt_and_errors_are_skipped(tmp_path):
    trace = Trace(tmp_path / "run")
    (tmp_path / "run").mkdir()
    await _traced(trace, [*text("half an ans"), *call("Echo", {"x": "1"}), ev.StreamRestart(attempt=1, node="b", reason="cut"), *text("good")])
    await _traced(trace, [*text("partial")], fail=True)
    kept = list(samples(trace.root))
    assert len(kept) == 1
    assert kept[0]["messages"][-1] == {"role": "assistant", "content": "good"} and kept[0]["meta"]["restarts"] == 1
    with_errors = list(samples(trace.root, include_errors=True))
    assert len(with_errors) == 2 and "ConnectionError" in with_errors[1]["meta"]["error"]


@pytest.mark.asyncio
async def test_the_saved_response_equals_the_assistant_message_the_next_request_replays(tmp_path):
    signed = ev.ToolCallStart(index=0, id="c9", name="Echo", extra_content={"google": {"thought_signature": "sig"}})
    model = FakeModel([signed], text("ok"))                            # 沒有參數片段的工具呼叫
    session = Session.create(tmp_path, traces_root=traces_root(tmp_path, "project"))
    agent = make_agent(tmp_path, model, session=session)
    agent.scope.tools.add(_echo_tool())
    [e async for e in query("go", agent)]
    first = next(samples(session.trace.root))
    replayed = next(m for m in model.requests[1] if m["role"] == "assistant")
    assert first["messages"][-1] == replayed
