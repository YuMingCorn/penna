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


