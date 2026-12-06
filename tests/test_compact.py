"""上下文壓縮、token 預算、重複失敗提醒、一律允許建議（全部用假模型）。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from penna.runtime import events as ev
from penna.context.compact import (CLEARED, CompactionConfig, clear_old_tool_outputs, estimate_tokens, is_cleared,
                                   is_context_overflow)
from penna.runtime.loop import PermissionResult, compact_now, query
from penna.context.session import Session

from .fake import FakeModel, call, text
from .agent_factory import make_agent



def make(tmp_path: Path, model, **cfg):
    ctx = make_agent(tmp_path, model, compaction=CompactionConfig(**cfg), session=Session.create(tmp_path))
    return ctx, ctx.scope.session


async def collect(gen):
    return [e async for e in gen]


def of(events, cls):
    return [e for e in events if isinstance(e, cls)]


def test_estimate_counts_cjk_heavier():
    assert estimate_tokens([{"role": "user", "content": "中" * 400}]) > estimate_tokens(
        [{"role": "user", "content": "a" * 400}])


def test_clear_keeps_recent_tool_outputs():
    msgs = [{"role": "tool", "tool_call_id": str(i), "content": "x" * 500} for i in range(5)]
    msgs.append({"role": "tool", "tool_call_id": "short", "content": "ok"})
    assert len(clear_old_tool_outputs(msgs, keep=2)) == 4
    assert [m["content"] == CLEARED for m in msgs] == [True, True, True, True, False, False]


def test_overflow_detection():
    class E(Exception):
        status_code = 400
    assert is_context_overflow(E("This model's maximum context length is 131072 tokens"))
    assert is_context_overflow(E("the request exceeds the available context size, try increasing it"))
    assert not is_context_overflow(E("invalid tool schema"))


def test_thresholds_follow_small_windows():
    c = CompactionConfig.for_window(32_768)
    assert c.clear_at == 16_384 and c.summarize_at == 26_214
    c = CompactionConfig.for_window(250_000)
    assert c.clear_at == 64_000 and c.summarize_at == 100_000


@pytest.mark.asyncio
async def test_clear_layer_replaces_old_tool_outputs(tmp_path):
    (tmp_path / "big.txt").write_text("y" * 3000, encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "big.txt"}, "c1"),
                      call("Read", {"file_path": "big.txt"}, "c2"),
                      text("讀完了"))
    ctx, s = make(tmp_path, model, clear_at=10**9, summarize_at=10**9, keep_tool_results=1)
    base = estimate_tokens([{"role": "system", "content": ctx.system_prompt()}])
    ctx.reconfigure(compaction=CompactionConfig(clear_at=base + 1100, summarize_at=10**9, keep_tool_results=1))
    events = await collect(query("讀兩次", ctx))
    assert of(events, ev.CompactionStarted)[0].kind == "clear"
    done = of(events, ev.CompactionDone)[0]
    assert done.tokens_after < done.tokens_before
    last_req_tools = [m["content"] for m in model.requests[-1] if m["role"] == "tool"]
    assert is_cleared(last_req_tools[0]) and "yyy" in last_req_tools[1]
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
async def test_summary_layer_and_resume_from_compact_record(tmp_path):
    # 兩輪工具呼叫：第一輪比尾段預算（4000 token）長，摘要取代它，尾段留下第二輪。
    # 只有一輪時尾段會整輪保留，摘要不會讓對話變短，會被保留原訊息的防護擋下
    (tmp_path / "big.txt").write_text("z" * 20_000, encoding="utf-8")
    (tmp_path / "small.txt").write_text("s" * 1200, encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "big.txt"}, "c1"),
                      call("Read", {"file_path": "small.txt"}, "c2"),
                      text("摘要：使用者要讀 big.txt，已讀完。"),   # 摘要用的那一次呼叫
                      text("繼續完成"))
    ctx, s = make(tmp_path, model, clear_at=10**9, summarize_at=10**9)
    base = estimate_tokens([{"role": "system", "content": ctx.system_prompt()}])
    ctx.reconfigure(compaction=CompactionConfig(clear_at=base + 5400, summarize_at=base + 5400))
    events = await collect(query("讀 big.txt", ctx))
    kinds = [e.kind for e in of(events, ev.CompactionStarted)]
    assert "summary" in kinds
    summary_req = model.requests[2]
    assert model.tools[2] == [] and summary_req[1]["content"] == "讀 big.txt"
    assert not any("small.txt" in str(m.get("tool_calls") or "") for m in summary_req)   # 第二輪在尾段，不送去摘要
    assert any("big.txt" in str(m.get("tool_calls") or "") for m in summary_req)          # 第一輪的讀檔呼叫送去摘要
    assert any(m["role"] == "tool" and "z" * 100 in str(m["content"]) for m in summary_req)   # 連同它的輸出
    final_req = model.requests[3]
    # 只有一則 user 訊息時，尾段改從工具呼叫的輪次切：最近一輪（Read 與它的結果）保留下來（P0-3）
    assert [m["role"] for m in final_req] == ["system", "user", "assistant", "tool"]
    assert "<conversation-summary>" in final_req[1]["content"] and "讀 big.txt" in final_req[1]["content"]
    assert events[-1].final_text == "繼續完成"
    # 載入存檔時從 compact 紀錄重新開始
    resumed = Session.load(tmp_path, s.id)
    assert resumed.messages[0]["content"].startswith("<conversation-summary>")
    assert [m["role"] for m in resumed.messages] == ["user", "assistant", "tool", "assistant"]


@pytest.mark.asyncio
async def test_overflow_error_forces_compaction_and_retries_once(tmp_path):
    class Overflow(Exception):
        status_code = 400

    class M(FakeModel):
        async def stream(self, messages, tools):
            self.requests.append(messages)
            self.tools.append(tools)
            if len(self.requests) in (1, 4):
                raise Overflow("maximum context length exceeded: too many tokens")
            for e in self.turns.pop(0):
                yield e

    model = M(text("摘要"), text("好了"))
    ctx, s = make(tmp_path, model)
    events = await collect(query("hi", ctx))
    assert of(events, ev.CompactionStarted)[0].reason == "overflow"
    assert events[-1].final_text == "好了" and events[-1].stop_reason == "end_turn"
    # 第二次超長就不再重試，變成錯誤
    model.turns = [text("摘要2")]
    events = await collect(query("again", ctx))
    assert events[-1].stop_reason == "error"


@pytest.mark.asyncio
async def test_summary_failure_falls_back_to_current_request(tmp_path):
    class M(FakeModel):
        async def stream(self, messages, tools):
            self.requests.append(messages)
            if not tools:
                raise RuntimeError("summary too long")
            for e in self.turns.pop(0):
                yield e

    ctx, s = make(tmp_path, M(text("ok")))
    s.append({"role": "user", "content": "舊" * 2000})
    s.append({"role": "assistant", "content": "舊回答"})
    ctx.reconfigure(compaction=replace(ctx.config.compaction, clear_at=100, summarize_at=100))
    events = await collect(query("新問題", ctx))
    assert "摘要失敗" in of(events, ev.CompactionDone)[0].detail
    assert "新問題" in s.messages[0]["content"] and events[-1].final_text == "ok"


@pytest.mark.asyncio
async def test_manual_compact(tmp_path):
    ctx, s = make(tmp_path, FakeModel(text("手動摘要")))
    s.append({"role": "user", "content": "hello"})
    s.append({"role": "assistant", "content": "hi " + "x" * 8000})   # 對話要比摘要長，摘要才會取代它
    events = await collect(compact_now(ctx))
    assert of(events, ev.CompactionStarted)[0].reason == "manual"
    assert len(s.messages) == 1 and "手動摘要" in s.messages[0]["content"]


@pytest.mark.asyncio
async def test_summary_keeps_open_tasks(tmp_path):
    from penna.task.store import TaskStore
    ctx, s = make(tmp_path, FakeModel(text("摘要"), text("摘要2")))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "default"), 0)
    ctx.services.tasks.create("修 add")
    s.append({"role": "user", "content": "hello " + "x" * 8000})   # 對話要比摘要長，摘要才會取代它
    await collect(compact_now(ctx))
    assert "<current-tasks>" in s.messages[0]["content"] and "#1 修 add" in s.messages[0]["content"]
    ctx.services.tasks.update("1", agent="lead", status="in_progress")
    ctx.services.tasks.update("1", status="completed")
    await collect(compact_now(ctx))
    assert "<current-tasks>" not in s.messages[0]["content"]       # 全部完成就不附


@pytest.mark.asyncio
async def test_token_budget_stops_query(tmp_path):
    turns = [call("Glob", {"pattern": "*"}, f"c{i}") + [ev.Usage(prompt_tokens=600, completion_tokens=10,
                                                                total_tokens=610)] for i in range(5)]
    ctx, s = make(tmp_path, FakeModel(*turns))
    ctx.reconfigure(token_budget=1000)
    events = await collect(query("x", ctx))
    assert events[-1].stop_reason == "token_budget" and events[-1].turns == 2


@pytest.mark.asyncio
async def test_the_same_failing_call_is_refused_after_three_failures(tmp_path):
    bad = {"file_path": "missing.txt", "old_string": "a", "new_string": "b"}
    model = FakeModel(*[call("Edit", bad, f"c{i}") for i in range(4)], text("放棄"))
    ctx, s = make(tmp_path, model)
    ctx.reconfigure(mode="acceptEdits")
    await collect(query("改檔", ctx))
    tool_msgs = [m["content"] for m in s.messages if m["role"] == "tool"]
    assert all("[circuit_open]" not in m for m in tool_msgs[:3])     # 前三次真的執行了（都失敗）
    assert tool_msgs[3].startswith("Error: [circuit_open] tool=Edit consecutive_failures=3")


@pytest.mark.asyncio
async def test_permission_request_carries_always_suggestion(tmp_path):
    model = FakeModel(call("Bash", {"command": "git commit -m x"}), text("ok"))
    ctx, s = make(tmp_path, model)
    ctx.services.permissions.local_settings = tmp_path / ".agent/settings.local.json"
    seen = []

    async def answer(req):
        seen.append(req)
        return PermissionResult(True, remember=True)

    await collect(query("commit", ctx, can_use_tool=answer))
    assert seen[0].suggestion == ["Bash(git commit:*)"] and seen[0].persist
    assert "git commit:*" in (tmp_path / ".agent/settings.local.json").read_text(encoding="utf-8")
