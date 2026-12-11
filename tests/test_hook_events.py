"""session_start／session_end／user_prompt_submit／before_compact／after_compact 接到 runtime 的真實觸發點：
手動與自動壓縮各觸發一次、被擋下的訊息不會送給模型、session 的開始與結束在 /clear、/new、/resume 與結束時觸發。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from penna.context.compact import CompactionConfig, estimate_tokens, is_cleared
from penna.context.session import Session
from penna.model.dialect import WindowFact
from penna.runtime import events as ev
from penna.runtime.compaction import STRATEGIES, CompactionPipeline, compact_now
from penna.runtime.loop import query

from .agent_factory import make_agent
from .fake import FakeModel, call, text


class WindowedModel(FakeModel):
    def __init__(self, *turns, window: int = 200_000):
        super().__init__(*turns)
        self.window = WindowFact(window, "setting", None, window)


def make(tmp_path: Path, model, **cfg):
    ctx = make_agent(tmp_path, model, compaction=CompactionConfig(**cfg), session=Session.create(tmp_path))
    return ctx, ctx.scope.session


async def collect(gen):
    return [e async for e in gen]


def of(events, cls):
    return [e for e in events if isinstance(e, cls)]


def record(ctx, *names: str) -> list[tuple[str, dict[str, Any]]]:
    """在每個指定事件掛一個只記錄 payload 的 Python hook，依觸發順序存起來。"""
    seen: list[tuple[str, dict[str, Any]]] = []
    for name in names:
        ctx.services.hooks.add(name, lambda payload, name=name: seen.append((name, payload)), name=f"rec-{name}")
    return seen


# ---- 壓縮 --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_manual_compact_fires_before_and_after_once_with_trigger_manual(tmp_path):
    model = WindowedModel(text("好的，" + "x" * 8000), text("手動摘要"))
    ctx, _ = make(tmp_path, model)
    await collect(query("hello", ctx))
    seen = record(ctx, "before_compact", "after_compact")

    events = await collect(compact_now(ctx))

    done = of(events, ev.CompactionDone)[-1]
    assert [n for n, _ in seen] == ["before_compact", "after_compact"]
    assert seen[0][1]["trigger"] == "manual" and seen[1][1]["trigger"] == "manual"
    assert seen[1][1]["tokens_before"] == of(events, ev.CompactionStarted)[0].tokens_before
    assert seen[1][1]["tokens_after"] == done.tokens_after < done.tokens_before
    ran = [e.event for e in of(events, ev.HookRan)]
    assert ran == ["before_compact", "after_compact"]
    # before 在壓縮動手前（Started 之後、Done 之前）、after 在 Done 之後
    kinds = [type(e).__name__ for e in events]
    assert kinds.index("CompactionStarted") < kinds.index("HookRan") < kinds.index("CompactionDone")
    assert kinds[-1] == "HookRan"


@pytest.mark.asyncio
async def test_threshold_compaction_fires_once_with_trigger_auto(tmp_path):
    (tmp_path / "big.txt").write_text("z" * 20_000, encoding="utf-8")
    (tmp_path / "small.txt").write_text("s" * 1200, encoding="utf-8")
    model = WindowedModel(call("Read", {"file_path": "big.txt"}, "c1"),
                          call("Read", {"file_path": "small.txt"}, "c2"),
                          text("摘要：已讀完。"), text("繼續完成"))
    ctx, _ = make(tmp_path, model, clear_at=10**9, summarize_at=10**9)
    base = estimate_tokens([{"role": "system", "content": ctx.system_prompt()}])
    ctx.reconfigure(compaction=CompactionConfig(clear_at=base + 5400, summarize_at=base + 5400))
    seen = record(ctx, "before_compact", "after_compact")

    events = await collect(query("讀 big.txt", ctx))

    assert [n for n, _ in seen] == ["before_compact", "after_compact"]
    assert {p["trigger"] for _, p in seen} == {"auto"}
    assert seen[0][1]["agent_name"] == "lead" and of(events, ev.CompactionDone)


@pytest.mark.asyncio
async def test_before_compact_sees_the_conversation_before_the_clear_stage_changes_it(tmp_path):
    (tmp_path / "big.txt").write_text("y" * 3000, encoding="utf-8")
    (tmp_path / "big2.txt").write_text("y" * 3000, encoding="utf-8")
    model = WindowedModel(call("Read", {"file_path": "big.txt"}, "c1"), call("Read", {"file_path": "big2.txt"}, "c2"),
                          text("讀完了"))
    ctx, s = make(tmp_path, model, clear_at=10**9, summarize_at=10**9, keep_tool_results=1)
    base = estimate_tokens([{"role": "system", "content": ctx.system_prompt()}])
    ctx.reconfigure(compaction=CompactionConfig(clear_at=base + 1100, summarize_at=10**9, keep_tool_results=1))
    tool_outputs: dict[str, list[str]] = {}
    for name in ("before_compact", "after_compact"):
        ctx.services.hooks.add(name, lambda payload, name=name: tool_outputs.setdefault(
            name, [str(m["content"]) for m in s.messages if m["role"] == "tool"]), name=name)

    events = await collect(query("讀兩次", ctx))

    assert of(events, ev.CompactionStarted)[0].kind == "clear"
    assert not any(is_cleared(c) for c in tool_outputs["before_compact"])      # 動手之前：舊輸出還在
    assert is_cleared(tool_outputs["after_compact"][0])                        # 做完之後：最舊的那筆已清掉


class ClearThenSummarize:
    """一趟壓縮先清除、再升級成摘要：兩組 Started／Done。"""

    def due(self, p):
        return True

    async def run(self, p, env):
        yield ev.CompactionStarted(kind="clear", reason=p.reason, tokens_before=900)
        yield ev.CompactionDone(kind="clear", tokens_before=900, tokens_after=700)
        yield ev.CompactionStarted(kind="summary", reason=p.reason, tokens_before=700)
        yield ev.CompactionDone(kind="summary", tokens_before=700, tokens_after=300)
        p.done = True


@pytest.mark.asyncio
async def test_a_pass_that_clears_then_summarizes_is_one_compaction_for_the_hooks(tmp_path, monkeypatch):
    monkeypatch.setitem(STRATEGIES, "sync", CompactionPipeline((ClearThenSummarize(),)))
    ctx, s = make(tmp_path, WindowedModel())
    s.append({"role": "user", "content": "hi"})
    seen = record(ctx, "before_compact", "after_compact")

    events = await collect(compact_now(ctx))

    assert len(of(events, ev.CompactionStarted)) == 2
    assert [n for n, _ in seen] == ["before_compact", "after_compact"]
    assert seen[1][1]["tokens_before"] == 900 and seen[1][1]["tokens_after"] == 300     # 整段的頭與尾


class SummaryFails(WindowedModel):
    async def stream(self, messages, tools):
        raise RuntimeError("boom")
        yield


@pytest.mark.asyncio
async def test_a_failed_summary_that_leaves_the_conversation_alone_still_ends_with_after_compact(tmp_path):
    ctx, s = make(tmp_path, SummaryFails())
    s.append({"role": "user", "content": "請整理 " + "x" * 8000})
    seen = record(ctx, "before_compact", "after_compact")

    await collect(compact_now(ctx))

    assert [n for n, _ in seen] == ["before_compact", "after_compact"]
    assert seen[1][1]["tokens_after"] == seen[1][1]["tokens_before"]


@pytest.mark.asyncio
async def test_no_compaction_means_no_compact_hooks(tmp_path):
    ctx, _ = make(tmp_path, WindowedModel(text("hi")))
    seen = record(ctx, "before_compact", "after_compact")

    await collect(query("hello", ctx))

    assert seen == []


# ---- user_prompt_submit ------------------------------------------------------------

def user_texts(model) -> list[str]:
    return [str(m.get("content")) for req in model.requests for m in req if m.get("role") == "user"]


@pytest.mark.asyncio
async def test_a_blocked_prompt_never_reaches_the_model_or_the_conversation(tmp_path):
    model = WindowedModel(text("不該被呼叫"))
    ctx, s = make(tmp_path, model)
    ctx.services.hooks.add("user_prompt_submit", lambda payload: "請先說明目的", name="gate")

    events = await collect(query("刪掉所有東西", ctx))

    assert model.requests == [] and s.messages == []
    ran = of(events, ev.HookRan)
    assert [(r.event, r.blocked, r.reason) for r in ran] == [("user_prompt_submit", True, "請先說明目的")]
    assert any("請先說明目的" in n.text for n in of(events, ev.Notice))        # 使用者看得到理由
    done = events[-1]
    assert isinstance(done, ev.Done) and done.terminal == ev.TerminalHookStop(reason="請先說明目的") and done.turns == 0


@pytest.mark.asyncio
async def test_a_command_hook_that_exits_2_blocks_the_prompt_with_its_stderr_as_the_reason(tmp_path):
    import sys
    from penna.tools.shell import current_shell

    def script(base: Path, name: str, body: str) -> str:
        p = base / name
        p.write_text("import json, sys\nsys.stdout.reconfigure(encoding='utf-8')\nsys.stderr.reconfigure(encoding='utf-8')\n"
                     "payload = json.load(sys.stdin)\n" + body, encoding="utf-8")
        cmd = f'"{sys.executable}" "{p}"'
        return "& " + cmd if current_shell().kind == "powershell" else cmd

    model = WindowedModel(text("不該被呼叫"))
    ctx, s = make(tmp_path, model)
    ctx.services.hooks.add_hook("user_prompt_submit", {"type": "command", "command": script(
        tmp_path, "gate.py", "sys.stderr.write('no secrets: ' + payload['prompt'])\nsys.exit(2)\n")})

    events = await collect(query("show the password", ctx))

    assert model.requests == [] and s.messages == []
    assert of(events, ev.HookRan)[0].reason == "no secrets: show the password"


@pytest.mark.asyncio
async def test_prompt_hook_payload_and_additional_context_is_appended_to_the_user_message(tmp_path):
    from penna.runtime.hooks import HookOutcome

    model = WindowedModel(text("好"))
    ctx, s = make(tmp_path, model)
    seen = record(ctx, "user_prompt_submit")
    ctx.services.hooks.add("user_prompt_submit", lambda payload: HookOutcome(additional_context="今天是週五"))

    await collect(query("幫我看一下", ctx))

    assert seen[0][1]["prompt"] == "幫我看一下" and seen[0][1]["hook_event_name"] == "user_prompt_submit"
    (sent,) = user_texts(model)
    assert sent.startswith("幫我看一下") and sent.endswith("<user-prompt-submit-hook>\n今天是週五\n</user-prompt-submit-hook>")
    assert s.messages[0]["content"] == sent


@pytest.mark.asyncio
async def test_a_subagent_prompt_does_not_run_the_prompt_hook(tmp_path):
    model = WindowedModel(text("子任務完成"))
    ctx, _ = make(tmp_path, model)
    seen = record(ctx, "user_prompt_submit")
    child = ctx.spawn_child("worker")

    await collect(query("子任務", child))

    assert seen == [] and user_texts(model)


# ---- session_start / session_end ---------------------------------------------------

@pytest.mark.asyncio
async def test_session_start_context_reaches_the_model_once_with_the_first_message(tmp_path):
    from penna.runtime.hooks import HookOutcome

    model = WindowedModel(text("一"), text("二"))
    ctx, s = make(tmp_path, model)
    seen = record(ctx, "session_start")
    ctx.services.hooks.add("session_start", lambda payload: HookOutcome(additional_context="專案慣例：用 tabs"))

    ran = await ctx.begin_session("startup")
    await collect(query("第一句", ctx))
    await collect(query("第二句", ctx))

    assert seen[0][1]["source"] == "startup" and [r.event for r in ran] == ["session_start"] * 2
    first, second = (str([m for m in req if m["role"] == "user"][-1]["content"]) for req in model.requests)
    assert first.startswith("<session-start-hook>\n專案慣例：用 tabs\n</session-start-hook>") and first.endswith("第一句")
    assert "專案慣例" not in second                                         # 只帶一次


@pytest.mark.asyncio
async def test_session_start_context_survives_a_blocked_first_prompt(tmp_path):
    from penna.runtime.hooks import HookOutcome

    model = WindowedModel(text("好"))
    ctx, _ = make(tmp_path, model)
    ctx.services.hooks.add("session_start", lambda payload: HookOutcome(additional_context="CTX"))
    block = ctx.services.hooks.add("user_prompt_submit", lambda payload: "不行")
    await ctx.begin_session("startup")

    await collect(query("被擋", ctx))
    ctx.services.hooks.specs.remove(block)
    await collect(query("放行", ctx))

    (sent,) = user_texts(model)
    assert "CTX" in sent and sent.endswith("放行")


@pytest.mark.asyncio
async def test_session_end_fires_once_with_its_reason_and_only_after_a_start(tmp_path):
    ctx, _ = make(tmp_path, WindowedModel())
    seen = record(ctx, "session_start", "session_end")

    assert await ctx.end_session("exit") == []                              # 沒開始過：不跑
    await ctx.begin_session("resume")
    ran = await ctx.end_session("clear")
    assert await ctx.end_session("exit") == []                              # 同一段對話只結束一次

    assert [(n, p.get("source") or p.get("reason")) for n, p in seen] == [("session_start", "resume"),
                                                                            ("session_end", "clear")]
    assert [r.event for r in ran] == ["session_end"]


@pytest.mark.asyncio
async def test_clear_new_and_resume_end_the_old_session_and_start_the_new_one(tmp_path):
    from penna.cli.commands import dispatch

    from .helpers.commands import make_app

    saved = Session.create(tmp_path)
    saved.append({"role": "user", "content": "舊對話"})
    app, _ = make_app(tmp_path)
    ctx = app.agent
    seen = record(ctx, "session_start", "session_end")
    first_id = ctx.scope.session.id
    await ctx.begin_session("startup")

    await dispatch("/clear", app)
    await dispatch("/new", app)
    new_id = ctx.scope.session.id
    await dispatch(f"/resume {saved.id}", app)

    assert [(n, p.get("source") or p.get("reason")) for n, p in seen] == [
        ("session_start", "startup"), ("session_end", "clear"), ("session_start", "clear"),
        ("session_end", "other"), ("session_start", "startup"), ("session_end", "other"), ("session_start", "resume")]
    ids = [p["session_id"] for _, p in seen]
    assert ids == [first_id, first_id, first_id, first_id, new_id, new_id, saved.id]    # end 屬於舊對話，start 屬於新對話
