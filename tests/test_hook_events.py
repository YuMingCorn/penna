"""session_start／session_end／user_prompt_submit／before_compact／after_compact 接到 runtime 的真實觸發點：
手動與自動壓縮各觸發一次、被擋下的訊息不會送給模型、session 的開始與結束在 /clear、/new、/resume 與結束時觸發。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from penna.context.compact import CompactionConfig, estimate_tokens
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
