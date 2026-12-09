"""再探測在背景（Phase 1c）：第一個回應之後的那一次 /api/ps 不拖慢這一回合，做完才更新視窗，
收尾時不留任務。用 FakeOllama 外面包一層可以卡住的 /api/ps（httpx.MockTransport），不連網、不睡覺。"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from penna.context.compact import CompactionConfig
from penna.model.client import OpenAIModel
from penna.model.pool import ModelPool
from penna.runtime import events as ev
from penna.runtime.loop import query

from .helpers.window_fact import MODEL, URL, FakeOllama
from .agent_factory import make_agent
from penna.config.defaults import int_constant

DEFAULT_CONTEXT_TOKENS = int_constant("DEFAULT_CONTEXT_WINDOW")



@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))


class GatedOllama:
    """FakeOllama 外面包一層：開啟 gated 之後，/api/ps 要等 gate 放行才回應（模擬一個很慢的探測）。"""

    def __init__(self, engine: FakeOllama) -> None:
        self.engine, self.gate, self.gated = engine, asyncio.Event(), False
        self.inner = engine.transport()

    def transport(self) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            if self.gated and request.url.path == "/api/ps":
                await self.gate.wait()
            return await self.inner.handle_async_request(request)
        return httpx.MockTransport(handler)

    def model(self) -> OpenAIModel:
        return OpenAIModel(base_url=URL, api_key="local", model=MODEL, transport=self.transport())


def lead_ctx(tmp_path, model: OpenAIModel) -> Agent:
    pool = ModelPool.single(model)
    return make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False, compaction=CompactionConfig.for_window(DEFAULT_CONTEXT_TOKENS, 64_000, 100_000))


async def query_events(ctx: Agent, tmp_path, prompt: str = "hi") -> list[ev.Event]:
    return [e async for e in query(prompt, ctx)]


def update_notices(events) -> list[str]:
    return [e.text for e in events if isinstance(e, ev.Notice) and "上下文長度更新為" in e.text]


@pytest.mark.asyncio
async def test_the_turn_ends_without_waiting_for_a_slow_reprobe_and_the_window_updates_when_it_finishes(tmp_path):
    slow = GatedOllama(FakeOllama(loaded=None, loaded_after_chat=4096))
    m = slow.model()
    ctx = lead_ctx(tmp_path, m)
    await m.probe_context_window()
    assert ctx.window_tokens() == 131072
    slow.gated = True                                   # 再探測的 /api/ps 會一直等
    events = await asyncio.wait_for(query_events(ctx, tmp_path), timeout=10)     # 若在串流裡等它，這裡會逾時
    assert any(isinstance(e, ev.Done) for e in events) and update_notices(events) == []
    assert len(m._background) == 1 and ctx.window_tokens() == 131072             # 任務還在跑，視窗還是舊的
    slow.gate.set()
    await m.settle_background()
    assert ctx.window_tokens() == 4096 and m._background == set()
    second = await query_events(ctx, tmp_path, "again")                          # 通知在下一次請求的第一輪送出
    assert len(update_notices(second)) == 1 and "4,096" in update_notices(second)[0]


@pytest.mark.asyncio
async def test_an_unchanged_window_leaves_no_notice():
    engine = FakeOllama(loaded=None)                    # 回應之後還是沒載入
    m = engine.model_client()
    await m.probe_context_window()
    async for _ in m.stream([{"role": "user", "content": "hi"}], []):
        pass
    await m.settle_background()
    assert m.drain_notices() == [] and len(engine.to("/api/ps")) == 2


@pytest.mark.asyncio
async def test_closing_the_context_cancels_a_pending_reprobe_and_leaves_no_task(tmp_path):
    slow = GatedOllama(FakeOllama(loaded=None, loaded_after_chat=4096))
    m = slow.model()
    ctx = lead_ctx(tmp_path, m)
    await m.probe_context_window()
    slow.gated = True
    await query_events(ctx, tmp_path)
    task = next(iter(m._background))
    await ctx.services.aclose()
    assert task.cancelled() and m._background == set()
    assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("reprobe-")]
    assert m.drain_notices() == []                                               # 被取消：沒有留下通知


@pytest.mark.asyncio
async def test_a_subagent_holds_no_teardown_of_the_leads_reprobe(tmp_path):
    slow = GatedOllama(FakeOllama(loaded=None, loaded_after_chat=4096))
    m = slow.model()
    lead = lead_ctx(tmp_path, m)
    await m.probe_context_window()
    slow.gated = True
    await query_events(lead, tmp_path)
    child = lead.spawn_child("child")
    assert child.services is lead.services and not hasattr(child, "aclose")   # 只有建立服務的人收，子 agent 沒有自己的收尾
    assert len(m._background) == 1 and not next(iter(m._background)).done()
    slow.gate.set()
    await m.settle_background()
    assert lead.window_tokens() == 4096


@pytest.mark.asyncio
async def test_a_reprobe_result_for_a_model_that_was_switched_away_is_discarded():
    slow = GatedOllama(FakeOllama(loaded=None, loaded_after_chat=4096))
    m = slow.model()
    await m.probe_context_window()
    slow.gated = True
    async for _ in m.stream([{"role": "user", "content": "hi"}], []):
        pass
    assert len(m._background) == 1
    m.name = "another:model"                             # 探測還沒回來，使用者換了模型
    slow.gate.set()
    await m.settle_background()
    assert m.last_probe is None and m.drain_notices() == []        # 舊模型的探測結果沒有套在新模型上


@pytest.mark.asyncio
async def test_a_pending_notice_about_the_old_model_is_dropped_when_the_model_changes():
    engine = FakeOllama(loaded=None, loaded_after_chat=4096)
    m = engine.model_client()
    await m.probe_context_window()
    async for _ in m.stream([{"role": "user", "content": "hi"}], []):
        pass
    await m.settle_background()
    assert len(m.pending_notices) == 1
    m.name = "another:model"
    assert m.drain_notices() == []


@pytest.mark.asyncio
async def test_two_streams_finishing_together_start_only_one_reprobe():
    slow = GatedOllama(FakeOllama(loaded=None, loaded_after_chat=4096))
    m = slow.model()
    await m.probe_context_window()
    slow.gated = True

    async def one():
        async for _ in m.stream([{"role": "user", "content": "hi"}], []):
            pass

    await asyncio.gather(one(), one())
    assert len(m._background) == 1
    slow.gate.set()
    await m.settle_background()
    assert len(slow.engine.to("/api/ps")) == 2


@pytest.mark.asyncio
async def test_a_failing_background_probe_keeps_the_current_window_and_raises_nothing():
    engine = FakeOllama(loaded=None, loaded_after_chat=4096)
    m = engine.model_client()
    await m.probe_context_window()
    before = m.window

    async def boom(timeout: float = 3.0):
        raise RuntimeError("probe exploded")

    m.probe_engine = boom                                # type: ignore[method-assign]
    async for _ in m.stream([{"role": "user", "content": "hi"}], []):
        pass
    await m.settle_background()
    assert m.window == before and m.drain_notices() == []
