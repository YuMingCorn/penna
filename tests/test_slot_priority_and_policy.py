"""Tests for Workstream B:
1. ResizableSemaphore priority queue ordering, FIFO tie-breaking, cancellation, and ContextVar binding.
2. ProviderModel.probe_engine allowing placeholder API keys on custom/local/LAN endpoints while rejecting official default.
3. Total slot count check, single-slot warning, runtime force-disable of LLM memory recall & memory extraction,
   and automatic restoration when total slots >= 2.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from penna.cli.app import _apply_slot_memory_policy
from penna.context.config import Config
from penna.context.memory.store import FileMemoryStore, MemoryHeader, MemorySelection
from penna.context.project import ProjectContext
from penna.model.endpoint import (
    PRIORITY_BACKGROUND,
    PRIORITY_FOREGROUND,
    PRIORITY_LEAD,
    PRIORITY_LOW,
    Endpoint,
    ResizableSemaphore,
    bind_slot_priority,
    current_slot_priority,
)
from penna.model.pool import (
    SINGLE_SLOT_MEMORY_WARNING,
    ModelNodeConfig,
    ModelPool,
    RoleRouting,
    evaluate_slot_memory_policy,
)
from penna.model.providers.anthropic import AnthropicModel
from penna.runtime.agent.agent import Agent
from penna.runtime.agent.config import RunConfig, enforce_single_slot_memory_policy
from penna.runtime.core.loop import query
from penna.runtime.core.turn_inputs import select_memories
from tests.agent_factory import make_agent
from tests.fake import FakeModel, text


@pytest.mark.asyncio
async def test_resizable_semaphore_priority_and_fifo() -> None:
    sem = ResizableSemaphore(1)
    await sem.acquire()  # hold the single slot

    order: list[str] = []

    async def waiter(label: str, priority: int) -> None:
        await sem.acquire(priority)
        try:
            order.append(label)
        finally:
            sem.release()

    t_low = asyncio.create_task(waiter("low", PRIORITY_LOW))
    await asyncio.sleep(0)
    t_bg1 = asyncio.create_task(waiter("bg1", PRIORITY_BACKGROUND))
    await asyncio.sleep(0)
    t_fg1 = asyncio.create_task(waiter("fg1", PRIORITY_FOREGROUND))
    await asyncio.sleep(0)
    t_bg2 = asyncio.create_task(waiter("bg2", PRIORITY_BACKGROUND))
    await asyncio.sleep(0)
    t_lead1 = asyncio.create_task(waiter("lead1", PRIORITY_LEAD))
    await asyncio.sleep(0)
    t_lead2 = asyncio.create_task(waiter("lead2", PRIORITY_LEAD))
    await asyncio.sleep(0)
    t_fg2 = asyncio.create_task(waiter("fg2", PRIORITY_FOREGROUND))
    await asyncio.sleep(0)

    sem.release()
    await asyncio.gather(t_low, t_bg1, t_fg1, t_bg2, t_lead1, t_lead2, t_fg2)
    assert order == ["lead1", "lead2", "fg1", "fg2", "bg1", "bg2", "low"]


@pytest.mark.asyncio
async def test_resizable_semaphore_cancellation_keeps_queue_healthy() -> None:
    sem = ResizableSemaphore(1)
    await sem.acquire()

    order: list[str] = []

    async def waiter(label: str, priority: int) -> None:
        await sem.acquire(priority)
        try:
            order.append(label)
        finally:
            sem.release()

    t_bg = asyncio.create_task(waiter("bg", PRIORITY_BACKGROUND))
    await asyncio.sleep(0)
    t_cancelled = asyncio.create_task(waiter("cancelled_lead", PRIORITY_LEAD))
    await asyncio.sleep(0)
    t_lead = asyncio.create_task(waiter("lead", PRIORITY_LEAD))
    await asyncio.sleep(0)

    t_cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_cancelled

    sem.release()
    await asyncio.gather(t_bg, t_lead)
    assert order == ["lead", "bg"]
    assert sem.active == 0


@pytest.mark.asyncio
async def test_resizable_semaphore_reads_contextvar_priority_and_reservation_hold() -> None:
    assert current_slot_priority() == PRIORITY_FOREGROUND
    ep = Endpoint()
    ep.semaphore.set_limit(1)
    ep.subagent_semaphore.set_limit(1)
    ep.background_subagent_semaphore.set_limit(1)

    await ep.semaphore.acquire()
    order: list[str] = []

    async def bg_via_hold() -> None:
        res = ep.reserve()
        async with res.hold(shared_with_lead=False, background=True):
            assert current_slot_priority() == PRIORITY_BACKGROUND
            await ep.semaphore.acquire()
            try:
                order.append("bg")
            finally:
                ep.semaphore.release()

    async def lead_via_ctx() -> None:
        with bind_slot_priority(PRIORITY_LEAD):
            async with ep.semaphore:
                order.append("lead")

    t_bg = asyncio.create_task(bg_via_hold())
    await asyncio.sleep(0)
    t_lead = asyncio.create_task(lead_via_ctx())
    await asyncio.sleep(0)

    ep.semaphore.release()
    await asyncio.gather(t_bg, t_lead)
    assert order == ["lead", "bg"]
    assert current_slot_priority() == PRIORITY_FOREGROUND


def test_endpoint_single_slot_free_for_bg_is_zero() -> None:
    ep = Endpoint()
    ep.semaphore.set_limit(1)
    ep.subagent_semaphore.set_limit(1)
    ep.background_subagent_semaphore.set_limit(1)
    assert ep.free_slots_for_bg(shared_with_lead=True) == 0
    assert ep.free_subagent_slots(shared_with_lead=True, background=True) == 0


@pytest.mark.asyncio
async def test_lead_role_model_binds_lead_priority() -> None:
    seen_priorities: list[int] = []

    class _PriorityRecorder(FakeModel):
        async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *,
                         sampling: Any = None, output_schema: Any = None) -> Any:
            seen_priorities.append(current_slot_priority())
            async for event in super().stream(messages, tools):
                yield event

    pool = ModelPool(
        {"main": ModelNodeConfig(name="main", base_url="http://127.0.0.1:8080/v1", model="m1", max_concurrency=1)},
        RoleRouting(lead="main"),
        instances={"main": _PriorityRecorder(text("ok"))},  # type: ignore[dict-item]
    )
    lead = pool.for_role("lead")
    async for _ in lead.stream([], []):
        pass
    assert seen_priorities == [PRIORITY_LEAD]
    assert current_slot_priority() == PRIORITY_FOREGROUND


@pytest.mark.asyncio
async def test_probe_engine_allows_placeholder_key_on_custom_and_local_endpoints() -> None:
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, json={"data": [{"id": "qwen4-4090"}]})

    transport = httpx.MockTransport(handler)
    for base_url in (
        "http://127.0.0.1:8080/v1",
        "http://192.168.1.50:8080/v1",
        "https://my-claude-proxy.example.com/v1",
    ):
        model = AnthropicModel(base_url=base_url, api_key="local", model="qwen4-4090", transport=transport)
        probe = await model.probe_engine(timeout=2.0)
        assert probe.healthy is True, f"expected healthy for {base_url}, got {probe.error}"
        assert probe.error == ""
        assert probe.models == ("qwen4-4090",)
    assert len(seen_urls) == 3


@pytest.mark.asyncio
async def test_probe_engine_rejects_placeholder_key_on_official_default() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"data": []})

    model = AnthropicModel(
        base_url="https://api.anthropic.com/v1",
        api_key="local",
        model="claude-sonnet-4-5",
        transport=httpx.MockTransport(handler),
    )
    probe = await model.probe_engine(timeout=2.0)
    assert probe.healthy is False
    assert probe.error == "缺少 API Key"
    assert called is False


def test_total_slots_and_slot_memory_policy_single_vs_multi() -> None:
    empty_pool = ModelPool({}, RoleRouting())
    assert empty_pool.total_slots() == 0
    empty_policy = evaluate_slot_memory_policy(empty_pool, memory_recall="llm", memory_extraction=True)
    assert empty_policy.single_slot_limited is False
    assert empty_policy.warning == ""

    single_pool = ModelPool(
        {"only": ModelNodeConfig(name="only", base_url="http://127.0.0.1:18080/v1", model="m1", max_concurrency=1)},
        RoleRouting(lead="only"),
    )
    assert single_pool.total_slots() == 1
    assert single_pool.has_known_slots() is True
    single_policy = evaluate_slot_memory_policy(single_pool, memory_recall="llm", memory_extraction=True)
    assert single_policy.single_slot_limited is True
    assert single_policy.disabled_llm_recall is True
    assert single_policy.resolved_recall == "keyword"
    assert single_policy.disabled_memory_extraction is False
    assert single_policy.disabled_turn_batch_extraction is True
    assert single_policy.warning == SINGLE_SLOT_MEMORY_WARNING

    cfg = RunConfig(memory_recall="llm", memory_select=True, memory_extraction=True)
    enforced = enforce_single_slot_memory_policy(cfg, single_policy)
    assert enforced.effective_memory_recall() == "keyword"
    assert enforced.memory_select is True
    assert enforced.memory_extraction is True

    two_slot_pool = ModelPool(
        {"only": ModelNodeConfig(name="only", base_url="http://127.0.0.1:18080/v1", model="m1", max_concurrency=2)},
        RoleRouting(lead="only"),
    )
    assert two_slot_pool.total_slots() == 2
    two_policy = evaluate_slot_memory_policy(two_slot_pool, memory_recall="auto", memory_extraction=True)
    assert two_policy.single_slot_limited is False
    assert two_policy.resolved_recall == "llm"

    two_node_pool = ModelPool(
        {
            "a": ModelNodeConfig(name="a", base_url="http://127.0.0.1:18081/v1", model="m1", max_concurrency=1),
            "b": ModelNodeConfig(name="b", base_url="http://127.0.0.1:18082/v1", model="m2", max_concurrency=1),
        },
        RoleRouting(lead="a"),
    )
    assert two_node_pool.total_slots() == 2
    assert evaluate_slot_memory_policy(two_node_pool, memory_recall="llm", memory_extraction=True).single_slot_limited is False


def test_total_slots_deduplicates_shared_endpoint_and_falls_back_when_unhealthy() -> None:
    shared_url = "http://127.0.0.1:18083/v1"
    pool = ModelPool(
        {
            "a": ModelNodeConfig(name="a", base_url=shared_url, model="m1", max_concurrency=1),
            "b": ModelNodeConfig(name="b", base_url=shared_url, model="m2", max_concurrency=1),
        },
        RoleRouting(lead="a"),
    )
    # Same endpoint URL shares one Endpoint -> total slots is 1, not 2.
    assert pool.total_slots() == 1
    assert evaluate_slot_memory_policy(pool, memory_recall="llm", memory_extraction=True).single_slot_limited is True

    # Even if breaker marks both unhealthy, fallback counts unique configured endpoints.
    pool.breaker("a").failure()
    pool.breaker("b").failure()
    assert pool.total_slots() == 1


def _make_cfg(tmp_path: Path) -> Config:
    return Config(
        base_url="http://127.0.0.1:18090/v1",
        api_key="local",
        model="m1",
        temperature=0.0,
        mode="default",
        workdir=tmp_path,
        context_tokens=32_768,
        max_turns=5,
        max_concurrent_model_calls=None,
        auto_memory=True,
        memory_select=True,
        memory_recall="llm",
        memory_extraction=True,
    )


def test_apply_slot_memory_policy_enforces_and_restores_without_mutating_cfg(tmp_path: Path) -> None:
    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:18090/v1", model="m1", max_concurrency=1)},
        RoleRouting(lead="lead"),
    )
    agent: Agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool)
    agent.reconfigure(memory_recall="llm", memory_select=True, memory_extraction=True)
    cfg = _make_cfg(tmp_path)

    warn = _apply_slot_memory_policy(agent, cfg, force_warn=False)
    assert warn == SINGLE_SLOT_MEMORY_WARNING
    assert agent.config.effective_memory_recall() == "keyword"
    assert agent.config.memory_select is True
    assert agent.config.memory_extraction is True
    # Persisted cfg must remain untouched.
    assert cfg.memory_recall == "llm"
    assert cfg.memory_select is True
    assert cfg.memory_extraction is True

    # Expanding to 2 slots automatically restores desired runtime settings and clears warning.
    pool.models["lead"].endpoint.semaphore.set_limit(2)
    assert _apply_slot_memory_policy(agent, cfg, force_warn=True) is None
    assert agent.config.effective_memory_recall() == "llm"
    assert agent.config.memory_select is True
    assert agent.config.memory_extraction is True


@pytest.mark.asyncio
async def test_loop_select_memories_blocks_llm_recall_on_single_slot_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mem_dir = tmp_path / "memories"
    mem_dir.mkdir()
    mem_file = mem_dir / "note.md"
    mem_file.write_text("---\nname: note\ndescription: alpha\n---\n\nImportant alpha note.\n", encoding="utf-8")
    store = FileMemoryStore(scope="project", root=mem_dir)
    header = MemoryHeader(scope="project", rel="note.md", name="note", description="alpha", type="project", mtime=0.0)

    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:18091/v1", model="m1", max_concurrency=1)},
        RoleRouting(lead="lead"),
    )
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool)
    agent.reconfigure(memory_recall="llm", memory_select=True, memory_extraction=True)
    proj = ProjectContext.load(tmp_path)
    proj.memory_stores = [store]
    agent.use_project(proj)

    monkeypatch.setattr(proj, "rescan_memories", lambda: [header])

    seen_models: list[Any] = []

    async def fake_select(headers: Any, prompt: Any, model: Any = None, *args: Any, **kwargs: Any) -> MemorySelection:
        seen_models.append(model)
        return MemorySelection(headers=[header], method="keyword")

    import penna.runtime.core.turn_inputs as turn_inputs_mod

    monkeypatch.setattr(turn_inputs_mod, "select_relevant_memories", fake_select)

    block, events = await select_memories(agent, "tell me about alpha")
    # Single-slot degrades llm -> zero-slot keyword (model=None), never invoking an LLM slot.
    assert seen_models == [None]
    assert "Important alpha note." in block
    assert "historical hint" in block
    assert len(events) == 1
    assert events[0].method == "keyword"


@pytest.mark.asyncio
async def test_loop_query_skips_memory_extraction_on_single_slot_and_allows_on_multi_slot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled: list[str] = []

    class _EndpointFakeModel(FakeModel):
        def __init__(self, limit: int, *turns: list[Any]) -> None:
            super().__init__(*turns)
            self.endpoint = Endpoint()
            self.endpoint.semaphore.set_limit(limit)
            self.endpoint.subagent_semaphore.set_limit(limit)
            self.endpoint.background_subagent_semaphore.set_limit(max(1, limit - 1))

        def derived_concurrency(self) -> int:
            return self.endpoint.semaphore.limit

        async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], *,
                         sampling: Any = None, output_schema: Any = None) -> Any:
            async for event in super().stream(messages, tools):
                yield event

    async def _run_turn(max_concurrency: int) -> int:
        fake = _EndpointFakeModel(max_concurrency, text("done"))
        pool = ModelPool(
            {"lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:18092/v1", model="m1", max_concurrency=max_concurrency)},
            RoleRouting(lead="lead"),
            instances={"lead": fake},  # type: ignore[dict-item]
        )
        agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool)
        agent.reconfigure(memory_recall="index_only", memory_select=False, memory_extraction=True)
        monkeypatch.setattr(agent, "schedule_memory_extraction", lambda boundary: scheduled.append(boundary))
        async for _ in query("hello", agent):
            pass
        return pool.total_slots()

    assert await _run_turn(1) == 1
    assert scheduled == []

    assert await _run_turn(2) == 2
    assert scheduled == ["turn_batch"]
