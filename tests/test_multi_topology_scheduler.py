"""Deterministic zero-LLM tests for ADR 0002 multi-topology local-first scheduling and routing."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

import httpx
import pytest

from penna.context.settings import Settings
from penna.model.client import ModelContentError, OpenAIModel
from penna.model.dialect import DIALECTS
from penna.model.dispatch import (
    SINGLE_SLOT_MEMORY_WARNING,
    evaluate_slot_memory_policy,
    pick_subagent_node,
)
from penna.model.endpoint import Endpoint
from penna.model.node_config import ModelNodeConfig, RoleRouting, is_local_node
from penna.model.pool import ModelPool
from penna.model.prefix_affinity import PrefixAffinityIndex, compute_prefix_hashes
from penna.model.scheduler import EndpointScheduler, Priority, scheduler_endpoint_key
from penna.utils import events as ev


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


_ScriptedStream = Callable[[list[dict[str, object]], list[dict[str, object]]], AsyncIterator[ev.Event]]


class _FakeModel:
    """Minimal ModelClient double with an attached Endpoint for deterministic pool tests."""

    def __init__(
        self,
        name: str,
        base_url: str,
        *,
        dialect_name: str = "llamacpp",
        concurrency: int = 1,
        context_tokens: int = 32768,
        stream_fn: _ScriptedStream | None = None,
    ) -> None:
        self.name = name
        self.base_url = base_url
        self.api_key = "local"
        self.dialect = DIALECTS[dialect_name]
        self.endpoint = Endpoint()
        self.endpoint.detected_dialect = dialect_name
        self.endpoint.reported_slots = concurrency
        self.concurrency_setting: int | None = concurrency
        self.global_concurrency: int | None = None
        self.window_setting: int | None = context_tokens
        self.last_probe = None
        self._stream_fn = stream_fn

    def derived_concurrency(self) -> int:
        return self.concurrency_setting or 1

    def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        *,
        output_schema: object = None,
        sampling: object = None,
    ) -> AsyncIterator[ev.Event]:
        _ = (output_schema, sampling)
        if self._stream_fn is not None:
            return self._stream_fn(messages, tools)

        async def _gen() -> AsyncIterator[ev.Event]:
            yield ev.TextDelta(text="ok")
            yield ev.Usage(prompt_tokens=64, completion_tokens=4, total_tokens=68)
            yield ev.StreamDone(finish_reason="stop")

        return _gen()


@dataclass(frozen=True)
class _SimNode:
    cfg: ModelNodeConfig
    model: _FakeModel


class _SimCluster:
    """In-memory multi-node cluster wrapper over real ModelPool and FakeClock."""

    def __init__(
        self,
        nodes: list[tuple[ModelNodeConfig, _FakeModel]],
        *,
        routing: RoleRouting | None = None,
        fallback_order: list[str] | None = None,
        clock: _FakeClock | None = None,
    ) -> None:
        self.clock = clock or _FakeClock()
        self.nodes: dict[str, _SimNode] = {cfg.name: _SimNode(cfg, model) for cfg, model in nodes}
        self.pool = ModelPool(
            {cfg.name: cfg for cfg, _ in nodes},
            routing=routing,
            fallback_order=fallback_order,
            instances={cfg.name: model for cfg, model in nodes},
            clock=self.clock,
        )

    def endpoint(self, name: str) -> Endpoint:
        return self.nodes[name].model.endpoint

    def key(self, name: str) -> str:
        return str(scheduler_endpoint_key(self.nodes[name].cfg.base_url))

    def trip_breaker(self, name: str, count: int = 5) -> None:
        br = self.pool.breaker(name)
        for _ in range(count):
            t = br.begin()
            br.failure(t)


def _local_cfg(
    name: str,
    port: int,
    *,
    tier: str = "tier1",
    slots: int = 1,
    engine: str = "llamacpp",
    host: str = "127.0.0.1",
) -> tuple[ModelNodeConfig, _FakeModel]:
    url = f"http://{host}:{port}/v1"
    cfg = ModelNodeConfig(
        name=name,
        base_url=url,
        model=f"model-{name}",
        api_key="local",
        engine=engine,
        tier=tier,
        max_concurrency=slots,
    )
    model = _FakeModel(f"model-{name}", url, dialect_name=engine, concurrency=slots)
    return cfg, model


def _cloud_cfg(
    name: str,
    *,
    tier: str = "tier2",
    provider: str = "anthropic",
    base_url: str = "https://api.anthropic.com",
    slots: int = 8,
) -> tuple[ModelNodeConfig, _FakeModel]:
    cfg = ModelNodeConfig(
        name=name,
        base_url=base_url,
        model=f"cloud-{name}",
        api_key="sk-test",
        provider=provider,
        tier=tier,
        max_concurrency=slots,
    )
    model = _FakeModel(f"cloud-{name}", base_url, dialect_name="vllm", concurrency=slots)
    return cfg, model


def _make_messages(text: str) -> list[dict[str, object]]:
    return [{"role": "user", "content": text}]


# ---------------------------------------------------------------------------
# 1. Strict Local-First Isolation
# ---------------------------------------------------------------------------


def test_is_local_node_classification() -> None:
    local_urls = (
        "http://localhost:8080/v1",
        "http://127.0.0.1:8080/v1",
        "http://10.0.0.5:8000/v1",
        "http://192.168.1.20:11434/v1",
        "http://100.64.0.12:8080/v1",
    )
    for url in local_urls:
        assert is_local_node(ModelNodeConfig(name="n", base_url=url, provider="openai")) is True

    assert is_local_node(ModelNodeConfig(name="pub", base_url="https://api.openai.com/v1", provider="openai")) is False
    for provider in ("anthropic", "gemini", "codex"):
        assert (
            is_local_node(ModelNodeConfig(name=provider, base_url="http://127.0.0.1:8080/v1", provider=provider))
            is False
        )


def test_local_first_1n1s_saturated_never_overflows_to_cloud() -> None:
    async def _run() -> None:
        cluster = _SimCluster(
            [
                _local_cfg("local", 8080, tier="tier1", slots=1),
                _cloud_cfg("cloud", tier="tier2", slots=8),
            ],
            routing=RoleRouting(lead="local"),
        )
        res_deferred = await cluster.pool.dispatch_auxiliary(
            "memory", deferrable=True, background=True, probe_slots=False
        )
        assert res_deferred is None

        res_queued = await cluster.pool.dispatch_auxiliary(
            "memory", deferrable=False, background=True, probe_slots=False
        )
        assert res_queued is not None
        assert res_queued.node_name == "local"
        assert res_queued.overflowed is False
        if res_queued.reservation is not None:
            res_queued.reservation.release()

        picked = pick_subagent_node(
            cluster.pool,
            ["local", "cloud"],
            preferred_tiers=("tier1", "tier2"),
            background=True,
        )
        assert picked == "local"

    asyncio.run(_run())


def test_local_first_mnms_all_local_breakers_open_and_lead_pinned_to_cloud() -> None:
    async def _run() -> None:
        cluster = _SimCluster(
            [
                _local_cfg("local_a", 8081, tier="tier1", slots=4, engine="vllm"),
                _local_cfg("local_b", 8082, tier="tier2", slots=4, engine="vllm"),
                _cloud_cfg("cloud", tier="tier2", slots=8),
            ],
            routing=RoleRouting(lead="cloud"),
        )
        cluster.trip_breaker("local_a")
        cluster.trip_breaker("local_b")
        assert not cluster.pool.is_node_usable("local_a")
        assert not cluster.pool.is_node_usable("local_b")
        assert cluster.pool.is_node_usable("cloud")

        deferred = await cluster.pool.dispatch_auxiliary("memory", deferrable=True, probe_slots=False)
        assert deferred is None

        forced = await cluster.pool.dispatch_auxiliary("summary", deferrable=False, probe_slots=False)
        assert forced is not None
        assert forced.node_name in ("local_a", "local_b")
        if forced.reservation is not None:
            forced.reservation.release()

        assert cluster.pool.for_subagent(background=True) is not cluster.pool.models["cloud"]
        picked = pick_subagent_node(
            cluster.pool,
            ["local_a", "local_b", "cloud"],
            preferred_tiers=("tier1", "tier2"),
            background=True,
        )
        assert picked in ("local_a", "local_b")

    asyncio.run(_run())


def test_explicit_cloud_pinned_role_allow_cloud_and_cloud_only_pool() -> None:
    async def _run() -> None:
        cluster = _SimCluster(
            [
                _local_cfg("local", 8080, tier="tier1", slots=1),
                _cloud_cfg("cloud", tier="tier2", slots=8),
            ],
            routing=RoleRouting(lead="local"),
        )
        explicit_aux = await cluster.pool.dispatch_auxiliary(
            "memory", explicit="cloud", deferrable=False, probe_slots=False
        )
        assert explicit_aux is not None and explicit_aux.node_name == "cloud"
        if explicit_aux.reservation is not None:
            explicit_aux.reservation.release()

        assert cluster.pool.for_subagent(explicit="cloud") is cluster.pool.models["cloud"]
        assert cluster.pool.for_subagent(explicit="tier2") is cluster.pool.models["cloud"]

        allowed_aux = await cluster.pool.dispatch_auxiliary(
            "memory", deferrable=True, background=True, allow_cloud=True, probe_slots=False
        )
        assert allowed_aux is not None and allowed_aux.node_name == "cloud"
        if allowed_aux.reservation is not None:
            allowed_aux.reservation.release()

        pinned_cluster = _SimCluster(
            [
                _local_cfg("local", 8080, tier="tier1", slots=1),
                _cloud_cfg("cloud", tier="tier2", slots=8),
            ],
            routing=RoleRouting(lead="local", subagent="cloud", compact="cloud", memory="cloud"),
        )
        for workload in ("subagent", "summary", "memory"):
            dec = await pinned_cluster.pool.dispatch_auxiliary(workload, deferrable=False, probe_slots=False)
            assert dec is not None and dec.node_name == "cloud"
            if dec.reservation is not None:
                dec.reservation.release()

        cloud_only = _SimCluster(
            [_cloud_cfg("c1", tier="tier1", slots=4), _cloud_cfg("c2", tier="tier2", slots=4)],
            routing=RoleRouting(lead="c1"),
        )
        dec_c = await cloud_only.pool.dispatch_auxiliary("memory", deferrable=False, probe_slots=False)
        assert dec_c is not None and dec_c.node_name in ("c1", "c2")
        if dec_c.reservation is not None:
            dec_c.reservation.release()
        assert pick_subagent_node(cloud_only.pool, ["c1", "c2"], preferred_tiers=("tier1", "tier2"), background=True) in ("c1", "c2")

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. 1N×1S P0 kv_hot_window_s Protection & Automatic Wake Timer
# ---------------------------------------------------------------------------


def test_1n1s_kv_hot_window_blocks_p2_and_wakes_on_timer() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=10.0)
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=20.0)
        key = "http://127.0.0.1:8080"

        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead"):
            assert sched.is_p0_kv_hot(key) is True

        assert sched.active_count(key) == 0
        assert sched.is_p0_kv_hot(key) is True
        assert sched.is_busy(key, priority=Priority.P2, capacity=1) is True
        clock.advance(20.1)
        assert sched.is_p0_kv_hot(key) is False
        assert sched.is_busy(key, priority=Priority.P2, capacity=1) is False

        real_sched = EndpointScheduler(kv_hot_window_s=0.05)
        async with real_sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead_real"):
            pass
        assert real_sched.active_count(key) == 0
        assert real_sched.is_p0_kv_hot(key) is True

        p2_entered = asyncio.Event()

        async def _bg() -> None:
            async with real_sched.acquire(key, capacity=1, priority=Priority.P2, task_id="bg_wait"):
                p2_entered.set()

        t_bg = asyncio.create_task(_bg())
        await asyncio.sleep(0.01)
        assert not p2_entered.is_set()
        await asyncio.wait_for(t_bg, timeout=0.5)
        assert p2_entered.is_set()

    asyncio.run(_run())


def test_human_wait_clears_stale_p0_kv_hot_timestamp() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=50.0)
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=20.0)
        key = "http://127.0.0.1:8080"

        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="turn1"):
            pass
        assert sched.is_p0_kv_hot(key) is True

        p2_ran = asyncio.Event()
        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="turn2") as lease:
            async with lease.human_wait(grace_s=0.0):
                assert sched.is_p0_kv_hot(key) is False
                async with sched.acquire(key, capacity=1, priority=Priority.P2, task_id="bg_during_human"):
                    p2_ran.set()
        assert p2_ran.is_set()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. MN×1S Zero-Interference P2 Routing
# ---------------------------------------------------------------------------


def test_mn1s_p2_routes_away_from_p0_hot_local_node() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=100.0)
        cluster = _SimCluster(
            [
                _local_cfg("local_a", 8081, tier="tier1", slots=1, engine="llamacpp"),
                _local_cfg("local_b", 8082, tier="tier1", slots=1, engine="llamacpp"),
            ],
            routing=RoleRouting(lead="local_a"),
            clock=clock,
        )
        key_a = cluster.key("local_a")
        async with cluster.pool.scheduler.acquire(key_a, capacity=1, priority=Priority.P0, task_id="lead"):
            pass
        assert cluster.pool.is_node_p0_kv_hot("local_a") is True
        assert cluster.pool.is_node_p0_kv_hot("local_b") is False

        dec = await cluster.pool.dispatch_auxiliary(
            "memory", deferrable=False, background=True, probe_slots=False
        )
        assert dec is not None
        assert dec.node_name == "local_b"
        if dec.reservation is not None:
            dec.reservation.release()

        picked = pick_subagent_node(
            cluster.pool,
            ["local_a", "local_b"],
            preferred_tiers=("tier1",),
            background=True,
        )
        assert picked == "local_b"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Priority Inheritance (promote_waiter)
# ---------------------------------------------------------------------------


def test_promote_waiter_bypasses_hot_window_jumps_queue_and_no_yield_or_p0_stamp() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=200.0)
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=20.0)
        key = "http://127.0.0.1:8080"

        assert sched.promote_waiter(key, "") is False
        assert sched.promote_waiter(key, "nonexistent") is False

        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead"):
            pass
        assert sched.is_p0_kv_hot(key) is True

        bypassed = asyncio.Event()

        async def _hot_p2() -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P2, task_id="wait_hot"):
                bypassed.set()

        t_hot = asyncio.create_task(_hot_p2())
        await asyncio.sleep(0)
        assert not bypassed.is_set()
        assert sched.promote_waiter(key, "", priority=Priority.P0) is False
        assert sched.promote_waiter(key, "wait_hot", priority=Priority.P0) is True
        await asyncio.wait_for(t_hot, timeout=0.5)
        assert bypassed.is_set()

        # Ordering + post-acquire priority upgrade + no yield + no P0 hot stamp.
        order: list[str] = []
        clock.advance(25.0)
        assert sched.is_p0_kv_hot(key) is False
        held = asyncio.Event()
        release_held = asyncio.Event()

        async def _holder() -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P1, task_id="holder"):
                held.set()
                await release_held.wait()

        promoted_priority: list[Priority] = []
        yield_flags: list[bool] = []
        p1_queued = asyncio.Event()
        p2_entered = asyncio.Event()
        release_promoted = asyncio.Event()

        async def _p1_normal() -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P1, task_id="normal_p1"):
                order.append("normal_p1")

        async def _p2_normal() -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P2, task_id="normal_p2"):
                order.append("normal_p2")

        async def _p2_promoted() -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P2, task_id="promoted_p2") as lease:
                promoted_priority.append(lease.priority)
                order.append("promoted_p2")
                p2_entered.set()
                await p1_queued.wait()
                yield_flags.append(lease.yield_requested)
                await release_promoted.wait()

        t_hold = asyncio.create_task(_holder())
        await held.wait()
        t_p1 = asyncio.create_task(_p1_normal())
        t_p2_norm = asyncio.create_task(_p2_normal())
        t_p2_prom = asyncio.create_task(_p2_promoted())
        await asyncio.sleep(0)
        assert sched.promote_waiter(key, "promoted_p2", priority=Priority.P0) is True
        release_held.set()
        await p2_entered.wait()

        async def _late_p1() -> None:
            async with sched.acquire(
                key, capacity=1, priority=Priority.P1, task_id="late_p1", on_waiting=p1_queued.set
            ):
                order.append("late_p1")

        t_late_p1 = asyncio.create_task(_late_p1())
        await p1_queued.wait()
        release_promoted.set()
        await asyncio.gather(t_hold, t_p1, t_p2_norm, t_p2_prom, t_late_p1)

        assert promoted_priority == [Priority.P0]
        assert yield_flags == [False]
        assert order[0] == "promoted_p2"
        assert order.index("promoted_p2") < order.index("normal_p1")
        assert sched.is_p0_kv_hot(key) is False

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Anti-Starvation Quota (fair_every_n_hi)
# ---------------------------------------------------------------------------


def test_fair_every_n_hi_1nms_grants_p2_under_continuous_p1_and_preserves_p0() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=300.0)
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=0.0, fair_every_n_hi=3)
        key = "http://127.0.0.1:8083"

        p2_entered = asyncio.Event()
        order: list[str] = []
        hold_two = asyncio.Event()
        release_initial = asyncio.Event()

        async def _p1_blocker(tid: str) -> None:
            async with sched.acquire(key, capacity=3, priority=Priority.P1, task_id=tid):
                if sched.active_count(key) == 2:
                    hold_two.set()
                await release_initial.wait()

        b1 = asyncio.create_task(_p1_blocker("b1"))
        b2 = asyncio.create_task(_p1_blocker("b2"))
        await hold_two.wait()

        async def _starved_p2() -> None:
            async with sched.acquire(key, capacity=3, priority=Priority.P2, task_id="bg_p2"):
                order.append("bg_p2")
                p2_entered.set()

        t_p2 = asyncio.create_task(_starved_p2())
        await asyncio.sleep(0)
        assert not p2_entered.is_set()

        # P0 still acquires immediately using the reserved 3rd slot.
        async with sched.acquire(key, capacity=3, priority=Priority.P0, task_id="lead_headroom"):
            assert sched.active_count(key) == 3

        # After 3 high-priority grants (b1, b2, lead_headroom), P2 beats queued late_p1.
        async def _late_p1() -> None:
            async with sched.acquire(key, capacity=3, priority=Priority.P1, task_id="late_p1"):
                order.append("late_p1")

        assert sched.is_busy(key, priority=Priority.P1, capacity=3) is True
        t_late_p1 = asyncio.create_task(_late_p1())
        await asyncio.sleep(0)
        release_initial.set()
        await asyncio.wait_for(asyncio.gather(b1, b2, t_p2, t_late_p1), timeout=1.0)
        assert p2_entered.is_set()
        assert order == ["bg_p2", "late_p1"]

    asyncio.run(_run())


def test_fair_every_n_hi_1n1s_never_preempts_p0_and_respects_hot_window() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=350.0)
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=20.0, fair_every_n_hi=1)
        key = "http://127.0.0.1:8080"

        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead1"):
            pass
        assert sched.is_p0_kv_hot(key) is True

        p2_entered = asyncio.Event()

        async def _bg() -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P2, task_id="bg_p2"):
                p2_entered.set()

        t_bg = asyncio.create_task(_bg())
        await asyncio.sleep(0)
        assert not p2_entered.is_set()

        p0_entered = asyncio.Event()
        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead2"):
            p0_entered.set()
        assert p0_entered.is_set()
        assert not p2_entered.is_set()

        t_bg.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t_bg

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. SGLang Dual-Threshold Prefix Routing + Imbalance Override (MN×MS)
# ---------------------------------------------------------------------------


def test_sglang_prefix_routing_balanced_vs_imbalanced_and_multi_prefix() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=400.0)
        msgs = _make_messages("A" * 600)
        hashes = compute_prefix_hashes(msgs)
        assert len(hashes) >= 2

        balanced = _SimCluster(
            [
                _local_cfg("local_a", 8081, tier="tier1", slots=4, engine="vllm"),
                _local_cfg("local_b", 8082, tier="tier1", slots=4, engine="vllm"),
            ],
            routing=RoleRouting(lead="local_a"),
            clock=clock,
        )
        balanced.endpoint("local_a").prefix_index.touch_optimistic(hashes, now=clock())
        balanced.endpoint("local_a").record_ttft(0.1)
        balanced.endpoint("local_b").record_ttft(0.1)
        res_a = balanced.endpoint("local_a").reserve()
        try:
            picked_bal = pick_subagent_node(
                balanced.pool,
                ["local_a", "local_b"],
                preferred_tiers=("tier1",),
                background=False,
                prefix_hashes=hashes,
            )
            assert picked_bal == "local_a"
        finally:
            res_a.release()

        imbalanced = _SimCluster(
            [
                _local_cfg("local_a", 8081, tier="tier1", slots=8, engine="vllm"),
                _local_cfg("local_b", 8082, tier="tier1", slots=8, engine="vllm"),
            ],
            routing=RoleRouting(lead="local_a"),
            clock=clock,
        )
        imbalanced.endpoint("local_a").prefix_index.touch_optimistic(hashes, now=clock())
        imbalanced.endpoint("local_a").record_ttft(0.1)
        imbalanced.endpoint("local_b").record_ttft(0.1)
        res_list = [imbalanced.endpoint("local_a").reserve() for _ in range(6)]
        res_list.append(imbalanced.endpoint("local_b").reserve())
        try:
            picked_imb = pick_subagent_node(
                imbalanced.pool,
                ["local_a", "local_b"],
                preferred_tiers=("tier1",),
                background=False,
                prefix_hashes=hashes,
            )
            assert picked_imb == "local_b"
        finally:
            for r in res_list:
                r.release()

        # Multi-prefix tracking on 1N×MS keeps earlier resident prefix hot.
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=0.0, aging_threshold_s=60.0)
        key = "http://127.0.0.1:8084"
        order: list[str] = []
        two_ready = asyncio.Event()
        release_all = asyncio.Event()

        async def _hold(tid: str, px: str) -> None:
            async with sched.acquire(key, capacity=2, priority=Priority.P0, prefix_hash=px, task_id=tid):
                if sched.active_count(key) == 2:
                    two_ready.set()
                await release_all.wait()

        h1 = asyncio.create_task(_hold("h1", "px_first"))
        h2 = asyncio.create_task(_hold("h2", "px_second"))
        await two_ready.wait()

        async def _p2(tid: str, px: str) -> None:
            async with sched.acquire(key, capacity=2, priority=Priority.P2, prefix_hash=px, task_id=tid):
                order.append(tid)

        w_cold = asyncio.create_task(_p2("cold", "px_other"))
        await asyncio.sleep(0)
        w_warm = asyncio.create_task(_p2("warm_first", "px_first"))
        await asyncio.sleep(0)
        release_all.set()
        await asyncio.gather(h1, h2, w_cold, w_warm)
        assert order == ["warm_first", "cold"]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. cached_tokens Silent KV Eviction Decay + TTFT Peak EWMA Reroute
# ---------------------------------------------------------------------------


def test_cold_first_request_no_self_decay_and_warm_eviction_decays_and_reroutes() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=500.0)
        call_count = 0

        def _stream_evicted(
            _messages: list[dict[str, object]], _tools: list[dict[str, object]]
        ) -> AsyncIterator[ev.Event]:
            nonlocal call_count
            call_count += 1
            ttft_s = 0.05 if call_count == 1 else 0.8

            async def _gen() -> AsyncIterator[ev.Event]:
                yield ev.Notice(text="warming")
                clock.advance(5.0)
                clock.advance(ttft_s)
                yield ev.TextDelta(text="hi")
                yield ev.Usage(prompt_tokens=512, completion_tokens=8, total_tokens=520, cached_tokens=0)
                yield ev.StreamDone(finish_reason="stop")

            return _gen()

        cfg_a, model_a = _local_cfg("local_a", 8081, tier="tier1", slots=4, engine="vllm")
        model_a._stream_fn = _stream_evicted
        cfg_b, model_b = _local_cfg("local_b", 8082, tier="tier1", slots=4, engine="vllm")
        cluster = _SimCluster([(cfg_a, model_a), (cfg_b, model_b)], routing=RoleRouting(lead="local_a"), clock=clock)

        msgs = _make_messages("B" * 600)
        hashes = compute_prefix_hashes(msgs)

        async def _consume() -> None:
            async for _ in cluster.pool.stream_with_fallback(model_a, msgs, [], role="lead"):
                pass

        # Cold first request: predicted_ratio == 0.0 before touch, must NOT self-decay.
        await _consume()
        assert cluster.endpoint("local_a").prefix_index.match_ratio(hashes) == pytest.approx(1.0)

        # Warm request with cached_tokens=0: predicted_ratio == 1.0 -> decays to 0.3.
        await _consume()
        assert cluster.endpoint("local_a").prefix_index.match_ratio(hashes) == pytest.approx(0.3)

        # Notice did not record separately; verify asymmetric TTFT Peak EWMA directly.
        ep_t = Endpoint()
        ep_t.record_ttft(0.1)
        assert ep_t.estimated_ttft_ms() == pytest.approx(100.0)
        ep_t.record_ttft(0.5)
        assert ep_t.estimated_ttft_ms() == pytest.approx(300.0)  # alpha_up=0.5
        ep_t.record_ttft(0.1)
        assert ep_t.estimated_ttft_ms() == pytest.approx(260.0)  # alpha_down=0.2

        # With local_a decayed (< 0.5) and slower TTFT than local_b, pool reroutes to local_b.
        cluster.endpoint("local_b").record_ttft(0.05)
        picked = pick_subagent_node(
            cluster.pool,
            ["local_a", "local_b"],
            preferred_tiers=("tier1",),
            background=False,
            prefix_hashes=hashes,
        )
        assert picked == "local_b"

    asyncio.run(_run())


def test_notice_before_output_does_not_pollute_ttft_ewma() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=600.0)

        def _notice_then_output(
            _messages: list[dict[str, object]], _tools: list[dict[str, object]]
        ) -> AsyncIterator[ev.Event]:
            async def _gen() -> AsyncIterator[ev.Event]:
                clock.advance(10.0)
                yield ev.Notice(text="queued notice")
                yield ev.StreamDone(finish_reason="stop")

            return _gen()

        def _only_notice(
            _messages: list[dict[str, object]], _tools: list[dict[str, object]]
        ) -> AsyncIterator[ev.Event]:
            async def _gen() -> AsyncIterator[ev.Event]:
                clock.advance(5.0)
                yield ev.Notice(text="only notice")

            return _gen()

        cfg_a, model_a = _local_cfg("local_a", 8081, tier="tier1", slots=2, engine="vllm")
        model_a._stream_fn = _only_notice
        cluster = _SimCluster([(cfg_a, model_a)], routing=RoleRouting(lead="local_a"), clock=clock)
        msgs = _make_messages("C" * 300)
        async for _ in cluster.pool.stream_with_fallback(model_a, msgs, [], role="lead"):
            pass
        assert cluster.endpoint("local_a").estimated_ttft_ms() is None
        assert cluster.endpoint("local_a").prefix_index.match_ratio(compute_prefix_hashes(msgs)) == 0.0

        model_a._stream_fn = _notice_then_output
        async for _ in cluster.pool.stream_with_fallback(model_a, msgs, [], role="lead"):
            pass
        assert cluster.endpoint("local_a").estimated_ttft_ms() == pytest.approx(10000.0)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. Optimistic Prefix Rollback & Stale /slots Probe Anti-Oversell
# ---------------------------------------------------------------------------


def test_optimistic_prefix_rollback_on_errors_and_concurrent_version_guard() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=700.0)
        msgs = _make_messages("D" * 400)
        hashes = compute_prefix_hashes(msgs)

        def _fail_with(factory: Callable[[], BaseException]) -> _ScriptedStream:
            def _stream(
                _messages: list[dict[str, object]], _tools: list[dict[str, object]]
            ) -> AsyncIterator[ev.Event]:
                async def _gen() -> AsyncIterator[ev.Event]:
                    raise factory()
                    yield ev.StreamDone(finish_reason="stop")  # pragma: no cover

                return _gen()

            return _stream

        for exc_factory in (
            lambda: httpx.ConnectError("refused"),
            lambda: ModelContentError(400, "bad output"),
            lambda: asyncio.CancelledError(),
        ):
            cfg, model = _local_cfg("local", 8080, tier="tier1", slots=2, engine="vllm")
            model._stream_fn = _fail_with(exc_factory)
            cluster = _SimCluster([(cfg, model)], routing=RoleRouting(lead="local"), clock=clock)
            cluster.pool.stream_retries = 0
            with pytest.raises((httpx.ConnectError, ModelContentError, asyncio.CancelledError)):
                async for _ in cluster.pool.stream_with_fallback(model, msgs, [], role="lead"):
                    pass
            assert cluster.endpoint("local").prefix_index.match_ratio(hashes) == 0.0

        # Concurrent version-guarded rollback: stale A rollback does not clobber newer B touch.
        idx = PrefixAffinityIndex(clock=clock)
        touch_a = idx.touch_optimistic(hashes, now=clock())
        idx.touch_optimistic(hashes, now=clock() + 1.0)
        idx.rollback(touch_a)
        assert idx.match_ratio(hashes) == pytest.approx(1.0)

    asyncio.run(_run())


def test_stale_slots_probe_preserves_concurrent_reservations() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=800.0)
        ep = Endpoint()
        ep.semaphore.set_limit(4)
        ep.subagent_semaphore.set_limit(4)
        probe_started = asyncio.Event()
        finish_probe = asyncio.Event()

        async def _probe(*, timeout_s: float = 0.3) -> tuple[int | None, bool]:
            _ = timeout_s
            probe_started.set()
            await finish_probe.wait()
            return (4, False)

        task = asyncio.create_task(ep.refresh_live_slots(_probe, clock=clock))
        await probe_started.wait()
        r1 = ep.reserve()
        r2 = ep.reserve()
        finish_probe.set()
        assert await task == 4
        assert ep.free_slots_for_bg(now=clock()) == 2
        r1.release()
        r2.release()
        assert ep.reserved == 0
        # Reservations taken while the probe was active carry the new snapshot generation,
        # so releasing them restores free capacity immediately without waiting for TTL.
        assert ep.free_slots_for_bg(now=clock()) == 4
        clock.advance(2.1)
        assert ep.free_slots_for_bg(now=clock()) == 4

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 9. Per-Endpoint Generation Hot-Reload Scale-Down & Selective prefix_index Reset
# ---------------------------------------------------------------------------


def test_hot_reload_scale_down_drains_cleanly_and_preserves_untouched_generation() -> None:
    async def _run() -> None:
        pool = ModelPool(
            {
                "node_a": ModelNodeConfig(
                    name="node_a", base_url="http://127.0.0.1:8101/v1", model="m", engine="llamacpp", max_concurrency=2
                ),
                "node_b": ModelNodeConfig(
                    name="node_b", base_url="http://127.0.0.1:8102/v1", model="m", engine="llamacpp", max_concurrency=2
                ),
            },
            routing=RoleRouting(lead="node_a"),
        )
        key_a = scheduler_endpoint_key("http://127.0.0.1:8101/v1")
        key_b = scheduler_endpoint_key("http://127.0.0.1:8102/v1")
        gen_a_before = pool.scheduler.generation_for(key_a)
        gen_b_before = pool.scheduler.generation_for(key_b)

        ready = asyncio.Event()
        release = asyncio.Event()
        active_holders = 0

        async def _hold(key: str, cap: int, tid: str) -> None:
            nonlocal active_holders
            async with pool.scheduler.acquire(key, capacity=cap, priority=Priority.P0, task_id=tid):
                active_holders += 1
                if active_holders == 3:
                    ready.set()
                await release.wait()

        t1 = asyncio.create_task(_hold(key_a, 2, "a1"))
        t2 = asyncio.create_task(_hold(key_a, 2, "a2"))
        t3 = asyncio.create_task(_hold(key_b, 2, "b1"))
        await ready.wait()

        # Shrink node_a 2 -> 1 while leaving node_b untouched.
        pool.reload_from_settings(
            Settings(
                nodes={
                    "node_a": {
                        "base_url": "http://127.0.0.1:8101/v1",
                        "model": "m",
                        "engine": "llamacpp",
                        "max_concurrency": 1,
                    },
                    "node_b": {
                        "base_url": "http://127.0.0.1:8102/v1",
                        "model": "m",
                        "engine": "llamacpp",
                        "max_concurrency": 2,
                    },
                },
                routing={"lead": "node_a"},
            )
        )
        assert pool.scheduler.generation_for(key_a) > gen_a_before
        assert pool.scheduler.generation_for(key_b) == gen_b_before

        # Remove node_b (2N×2S -> 1N×1S) while in-flight leases are still active.
        pool.reload_from_settings(
            Settings(
                nodes={
                    "node_a": {
                        "base_url": "http://127.0.0.1:8101/v1",
                        "model": "m",
                        "engine": "llamacpp",
                        "max_concurrency": 1,
                    }
                },
                routing={"lead": "node_a"},
            )
        )
        release.set()
        await asyncio.gather(t1, t2, t3)
        assert pool.scheduler.active_count(key_a) == 0
        assert pool.scheduler.active_count(key_b) == 0
        for m in pool.models.values():
            if isinstance(m, OpenAIModel):
                assert m.endpoint.reserved >= 0
                assert m.endpoint.semaphore.active >= 0
        await pool.aclose()

    asyncio.run(_run())


def test_selective_prefix_index_reset_on_model_url_vs_params_reload() -> None:
    async def _run() -> None:
        pool = ModelPool(
            {
                "node_a": ModelNodeConfig(
                    name="node_a",
                    base_url="http://127.0.0.1:8201/v1",
                    model="model-v1",
                    engine="llamacpp",
                    max_concurrency=2,
                    temperature=0.0,
                )
            },
            routing=RoleRouting(lead="node_a"),
        )
        hashes = compute_prefix_hashes(_make_messages("E" * 400))
        model_a = pool.models["node_a"]
        assert isinstance(model_a, OpenAIModel)
        old_ep = model_a.endpoint
        old_ep.prefix_index.touch_optimistic(hashes)
        assert old_ep.prefix_index.match_ratio(hashes) == pytest.approx(1.0)

        # Temperature / max_concurrency-only reload preserves prefix_index.
        pool.reload_from_settings(
            Settings(
                nodes={
                    "node_a": {
                        "base_url": "http://127.0.0.1:8201/v1",
                        "model": "model-v1",
                        "engine": "llamacpp",
                        "max_concurrency": 4,
                        "temperature": 0.7,
                    }
                },
                routing={"lead": "node_a"},
            )
        )
        model_a2 = pool.models["node_a"]
        assert isinstance(model_a2, OpenAIModel)
        assert model_a2.endpoint.prefix_index.match_ratio(hashes) == pytest.approx(1.0)

        # Model name change clears prefix_index.
        pool.reload_from_settings(
            Settings(
                nodes={
                    "node_a": {
                        "base_url": "http://127.0.0.1:8201/v1",
                        "model": "model-v2",
                        "engine": "llamacpp",
                        "max_concurrency": 4,
                        "temperature": 0.7,
                    }
                },
                routing={"lead": "node_a"},
            )
        )
        model_a3 = pool.models["node_a"]
        assert isinstance(model_a3, OpenAIModel)
        assert model_a3.endpoint.prefix_index.match_ratio(hashes) == 0.0

        # URL change clears old endpoint prefix_index when no members remain.
        model_a3.endpoint.prefix_index.touch_optimistic(hashes)
        old_ep_url = model_a3.endpoint
        pool.reload_from_settings(
            Settings(
                nodes={
                    "node_a": {
                        "base_url": "http://127.0.0.1:8202/v1",
                        "model": "model-v2",
                        "engine": "llamacpp",
                        "max_concurrency": 4,
                        "temperature": 0.7,
                    }
                },
                routing={"lead": "node_a"},
            )
        )
        model_a4 = pool.models["node_a"]
        assert isinstance(model_a4, OpenAIModel)
        assert old_ep_url.prefix_index.match_ratio(hashes) == 0.0
        assert model_a4.endpoint.prefix_index.match_ratio(hashes) == 0.0
        await pool.aclose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 10. Regression Tests (linus-review & ponytail-audit fixes)
# ---------------------------------------------------------------------------


def test_human_wait_clear_p0_hot_false_and_p1_never_clear_p0_hot() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=1000.0)
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=20.0)
        key = "http://127.0.0.1:8080"

        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead"):
            pass
        assert sched.is_p0_kv_hot(key) is True

        # Retry-backoff path passes clear_p0_hot=False -> P0 hot window preserved.
        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead_retry") as p0_lease:
            async with p0_lease.human_wait(grace_s=0.0, clear_p0_hot=False):
                assert sched.is_p0_kv_hot(key) is True

        # Even after P0 exits, a P1 human_wait(clear_p0_hot=True) must never clear P0's timestamp.
        clock.advance(25.0)
        async with sched.acquire(key, capacity=2, priority=Priority.P0, task_id="lead_m"):
            pass
        # Switch to single-slot queue check using a fresh key where P0 finished and P1 runs after.
        key_p1 = "http://127.0.0.1:8090"
        sched2 = EndpointScheduler(clock=clock, kv_hot_window_s=20.0)
        async with sched2.acquire(key_p1, capacity=1, priority=Priority.P0, task_id="p0_first"):
            pass
        assert sched2.is_p0_kv_hot(key_p1) is True
        # Promote a P1 lease after hot window? Use detach directly on same queue via capacity=1 + promote.
        p1_entered = asyncio.Event()
        release_p1 = asyncio.Event()

        async def _p1_task() -> None:
            async with sched2.acquire(key_p1, capacity=1, priority=Priority.P1, task_id="p1_holder") as p1_lease:
                p1_entered.set()
                async with p1_lease.human_wait(grace_s=0.0, clear_p0_hot=True):
                    assert sched2.is_p0_kv_hot(key_p1) is True
                await release_p1.wait()

        t_p1 = asyncio.create_task(_p1_task())
        await p1_entered.wait()
        release_p1.set()
        await t_p1
        assert sched2.is_p0_kv_hot(key_p1) is True

    asyncio.run(_run())


def test_stale_lease_maybe_yield_and_reacquire_do_not_overwrite_new_generation_capacity() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=1100.0)
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=0.0)
        key = "http://127.0.0.1:8110"

        # Part A: maybe_yield from gen=0, capacity=4 into gen=1, capacity=1.
        async with sched.acquire(key, capacity=4, priority=Priority.P2, task_id="old_p2") as old_p2:
            assert old_p2.generation == 0
            assert old_p2.capacity == 4
            sched.advance_generation([key])
            async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="new_p0"):
                old_p2.yield_requested = True
                assert sched._get_queue(1, key, 1).capacity == 1
                yield_task = asyncio.create_task(old_p2.maybe_yield())
                await asyncio.sleep(0)
                assert sched._get_queue(1, key, 1, preserve_existing_capacity=True).capacity == 1
            await asyncio.wait_for(yield_task, timeout=0.5)
            assert old_p2.generation == 1
            assert old_p2.capacity == 1
            assert sched._get_queue(1, key, 1, preserve_existing_capacity=True).capacity == 1

        # Part B: _reacquire_as_p0 from gen=1, capacity=4 into gen=2, capacity=1.
        key2 = "http://127.0.0.1:8111"
        async with sched.acquire(key2, capacity=4, priority=Priority.P0, task_id="old_p0") as old_p0:
            async with old_p0.human_wait(grace_s=0.0):
                sched.advance_generation([key2])
                async with sched.acquire(key2, capacity=1, priority=Priority.P0, task_id="new_p0_holder"):
                    assert sched._get_queue(sched.generation_for(key2), key2, 1, preserve_existing_capacity=True).capacity == 1
            assert old_p0.generation == sched.generation_for(key2)
            assert old_p0.capacity == 1
            assert sched._get_queue(sched.generation_for(key2), key2, 1, preserve_existing_capacity=True).capacity == 1

    asyncio.run(_run())


def test_refresh_live_slots_aba_prevents_oversell() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=1200.0)
        ep = Endpoint()
        ep.semaphore.set_limit(4)
        ep.subagent_semaphore.set_limit(4)
        probe_started = asyncio.Event()
        finish_probe = asyncio.Event()

        async def _probe(*, timeout_s: float = 0.3) -> tuple[int | None, bool]:
            _ = timeout_s
            probe_started.set()
            await finish_probe.wait()
            return (1, False)

        r0 = ep.reserve()
        task = asyncio.create_task(ep.refresh_live_slots(_probe, clock=clock))
        await probe_started.wait()
        r0.release()
        r1 = ep.reserve()
        finish_probe.set()
        assert await task == 1
        assert ep.free_slots_for_bg(now=clock()) == 0
        r1.release()
        assert ep.free_slots_for_bg(now=clock()) == 1

    asyncio.run(_run())


def test_advance_generation_global_advances_locally_bumped_endpoint() -> None:
    sched = EndpointScheduler()
    key_a = "http://127.0.0.1:8120"
    assert sched.generation_for(key_a) == 0
    assert sched.advance_generation([key_a]) == 1
    assert sched.generation_for(key_a) == 1
    assert sched.advance_generation(None) == 2
    assert sched.generation_for(key_a) == 2


def test_p3_does_not_bypass_1n1s_p0_hot_window_unless_session_boundary() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=1300.0)
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=20.0, idle_threshold_s=1.0)
        key = "http://127.0.0.1:8130"

        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead"):
            pass
        assert sched.is_p0_kv_hot(key) is True
        clock.advance(2.0)  # Past idle_threshold_s (1.0), still inside kv_hot_window_s (20.0).

        assert sched.try_acquire_idle(key, capacity=1, idle_threshold_s=1.0, session_boundary=False) is None
        order: list[str] = []
        p2_entered = asyncio.Event()
        p3_entered = asyncio.Event()

        async def _p2() -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P2, task_id="p2"):
                order.append("p2")
                p2_entered.set()

        async def _p3() -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P3, idle_threshold_s=1.0, task_id="p3"):
                order.append("p3")
                p3_entered.set()

        t_p2 = asyncio.create_task(_p2())
        t_p3 = asyncio.create_task(_p3())
        await asyncio.sleep(0)
        assert not p2_entered.is_set()
        assert not p3_entered.is_set()

        # session_boundary=True can still run immediately during hot window.
        boundary_lease = sched.try_acquire_idle(key, capacity=1, idle_threshold_s=1.0, session_boundary=True)
        assert boundary_lease is not None
        boundary_lease.release()

        clock.advance(19.0)
        q = sched._get_queue(sched.generation_for(key), key, 1, preserve_existing_capacity=True)
        q.wake()
        await asyncio.wait_for(t_p2, timeout=0.5)
        assert order == ["p2"]
        assert not p3_entered.is_set()
        clock.advance(1.1)  # Idle threshold (1.0s) elapses after p2 finished.
        q.wake()
        await asyncio.wait_for(t_p3, timeout=0.5)
        assert order == ["p2", "p3"]

    asyncio.run(_run())


def test_evaluate_slot_memory_policy_hybrid_local_1n1s_plus_cloud() -> None:
    cluster = _SimCluster(
        [
            _local_cfg("local", 8080, tier="tier1", slots=1, engine="llamacpp"),
            _cloud_cfg("cloud", tier="tier2", provider="anthropic", slots=8),
        ],
        routing=RoleRouting(lead="local"),
    )
    policy = evaluate_slot_memory_policy(cluster.pool, memory_recall="auto", memory_extraction=True)
    assert policy.total_slots == 1
    assert policy.single_slot_limited is True
    assert policy.disabled_turn_batch_extraction is True
    assert policy.disabled_llm_compaction is True
    assert policy.warning == SINGLE_SLOT_MEMORY_WARNING


def test_reconcile_usage_long_prompt_does_not_falsely_decay_hot_prefix() -> None:
    clock = _FakeClock(start=1400.0)
    idx = PrefixAffinityIndex(clock=clock)
    hashes = compute_prefix_hashes(_make_messages("S" * 8192), block_chars=256, max_blocks=32)
    assert len(hashes) == 32
    idx.touch_optimistic(hashes, now=clock())
    idx.reconcile_usage(
        hashes,
        predicted_ratio=1.0,
        prompt_tokens=100_000,
        cached_tokens=2_000,
        now=clock(),
    )
    assert idx.match_ratio(hashes) == pytest.approx(1.0)


def test_prefix_affinity_lru_evicts_leaf_blocks_before_root_block() -> None:
    clock = _FakeClock(start=1500.0)
    idx = PrefixAffinityIndex(max_entries=64, clock=clock)
    prefix_a = tuple(range(1, 33))
    prefix_b = tuple(range(101, 133))
    prefix_c = (201,)
    idx.touch_optimistic(prefix_a, now=clock())
    idx.touch_optimistic(prefix_b, now=clock())
    idx.touch_optimistic(prefix_c, now=clock())
    assert idx.match_ratio(prefix_a) > 0.9
    assert idx.match_ratio(prefix_a) == pytest.approx(31 / 32)


def test_compute_prefix_hashes_distinguishes_tool_call_only_assistants() -> None:
    m1 = [{"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "Read", "arguments": '{"path":"a"}'}}]}]
    m2 = [{"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "Read", "arguments": '{"path":"b"}'}}]}]
    h1 = compute_prefix_hashes(m1)
    h2 = compute_prefix_hashes(m2)
    assert h1
    assert h2
    assert h1 != h2


def test_dispatch_auxiliary_explicit_tier2_prefers_local_under_strict_local_first() -> None:
    async def _run() -> None:
        cluster = _SimCluster(
            [
                _local_cfg("local_t1", 8080, tier="tier1", slots=1),
                _local_cfg("local_t2", 8081, tier="tier2", slots=2),
                _cloud_cfg("cloud_t2", tier="tier2", provider="anthropic", slots=8),
            ],
            routing=RoleRouting(lead="local_t1"),
        )
        dec = await cluster.pool.dispatch_auxiliary(
            "subagent", explicit="tier2", deferrable=False, probe_slots=False
        )
        assert dec is not None
        assert dec.node_name == "local_t2"
        if dec.reservation is not None:
            dec.reservation.release()

    asyncio.run(_run())


def test_promote_waiter_on_1nms_p1_jumps_ahead_of_older_p1() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=1600.0)
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=0.0)
        key = "http://127.0.0.1:8140"
        order: list[str] = []
        held_two = asyncio.Event()
        release_holders = asyncio.Event()

        async def _holder(tid: str) -> None:
            async with sched.acquire(key, capacity=3, priority=Priority.P1, task_id=tid):
                if sched.active_count(key) == 2:
                    held_two.set()
                await release_holders.wait()

        h1 = asyncio.create_task(_holder("h1"))
        h2 = asyncio.create_task(_holder("h2"))
        await held_two.wait()

        async def _waiter(tid: str, prio: Priority) -> None:
            async with sched.acquire(key, capacity=3, priority=prio, task_id=tid):
                order.append(tid)

        t_old_p1 = asyncio.create_task(_waiter("old_p1", Priority.P1))
        await asyncio.sleep(0)
        t_promoted = asyncio.create_task(_waiter("prom_p2", Priority.P2))
        await asyncio.sleep(0)
        assert sched.promote_waiter(key, "prom_p2", priority=Priority.P1) is True
        release_holders.set()
        await asyncio.wait_for(asyncio.gather(h1, h2, t_old_p1, t_promoted), timeout=0.5)
        assert order == ["prom_p2", "old_p1"]

    asyncio.run(_run())


def test_dispatch_auxiliary_explicit_tier2_strict_local_first_when_local_tier2_unusable() -> None:
    async def _run() -> None:
        cluster = _SimCluster(
            [
                _local_cfg("local_t1", 8080, tier="tier1", slots=1),
                _local_cfg("local_t2", 8081, tier="tier2", slots=2),
                _cloud_cfg("cloud_t2", tier="tier2", provider="anthropic", slots=8),
            ],
            routing=RoleRouting(lead="local_t1"),
        )
        cluster.trip_breaker("local_t2")

        dec_local_only = await cluster.pool.dispatch_auxiliary(
            "subagent", explicit="tier2", deferrable=False, allow_cloud=False, probe_slots=False
        )
        assert dec_local_only is not None
        assert dec_local_only.node_name == "local_t1"
        assert dec_local_only.node_name != "cloud_t2"
        subagent_model = cluster.pool.for_subagent(explicit="tier2")
        assert subagent_model is cluster.pool.models["local_t2"]
        assert subagent_model is not cluster.pool.models["cloud_t2"]
        if dec_local_only.reservation is not None:
            dec_local_only.reservation.release()

        dec_cloud_allowed = await cluster.pool.dispatch_auxiliary(
            "subagent", explicit="tier2", deferrable=False, allow_cloud=True, probe_slots=False
        )
        assert dec_cloud_allowed is not None
        assert dec_cloud_allowed.node_name == "cloud_t2"
        if dec_cloud_allowed.reservation is not None:
            dec_cloud_allowed.reservation.release()

        no_local_t2 = _SimCluster(
            [
                _local_cfg("local_t1", 8082, tier="tier1", slots=1),
                _cloud_cfg("cloud_t2", tier="tier2", provider="anthropic", slots=8),
            ],
            routing=RoleRouting(lead="local_t1"),
        )
        dec_no_local_t2 = await no_local_t2.pool.dispatch_auxiliary(
            "subagent", explicit="tier2", deferrable=False, allow_cloud=False, probe_slots=False
        )
        assert dec_no_local_t2 is not None
        assert dec_no_local_t2.node_name == "cloud_t2"
        if dec_no_local_t2.reservation is not None:
            dec_no_local_t2.reservation.release()

    asyncio.run(_run())


def test_evaluate_slot_memory_policy_separates_memory_and_compact_roles() -> None:
    local_node = _local_cfg("local", 8080, tier="tier1", slots=1, engine="llamacpp")
    cloud_node = _cloud_cfg("cloud", tier="tier2", provider="anthropic", slots=8)
    cloud_node[1].endpoint.semaphore.set_limit(8)
    nodes = [local_node, cloud_node]

    mem_cloud = _SimCluster(nodes, routing=RoleRouting(lead="local", memory="cloud"))
    p_mem = evaluate_slot_memory_policy(mem_cloud.pool, memory_recall="auto", memory_extraction=True)
    assert p_mem.total_slots == 9
    assert p_mem.single_slot_limited is False
    assert p_mem.resolved_recall == "llm"
    assert p_mem.disabled_turn_batch_extraction is False
    assert p_mem.disabled_llm_compaction is True
    assert p_mem.warning == ""

    compact_cloud = _SimCluster(nodes, routing=RoleRouting(lead="local", compact="cloud"))
    p_compact = evaluate_slot_memory_policy(compact_cloud.pool, memory_recall="auto", memory_extraction=True)
    assert p_compact.total_slots == 1
    assert p_compact.single_slot_limited is True
    assert p_compact.resolved_recall == "keyword"
    assert p_compact.disabled_turn_batch_extraction is True
    assert p_compact.disabled_llm_compaction is False
    assert p_compact.warning == SINGLE_SLOT_MEMORY_WARNING

    both_cloud = _SimCluster(nodes, routing=RoleRouting(lead="local", memory="cloud", compact="cloud"))
    p_both = evaluate_slot_memory_policy(both_cloud.pool, memory_recall="auto", memory_extraction=True)
    assert p_both.total_slots == 9
    assert p_both.single_slot_limited is False
    assert p_both.resolved_recall == "llm"
    assert p_both.disabled_turn_batch_extraction is False
    assert p_both.disabled_llm_compaction is False
    assert p_both.warning == ""


def test_can_run_idle_agrees_with_try_acquire_idle_during_p0_kv_hot_window() -> None:
    async def _run() -> None:
        clock = _FakeClock(start=1000.0)
        sched = EndpointScheduler(clock=clock, idle_threshold_s=1.0, kv_hot_window_s=20.0)
        key = "http://127.0.0.1:8150"

        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead"):
            pass

        clock.advance(2.0)  # Past idle_threshold_s=1.0, still inside kv_hot_window_s=20.0.
        assert sched.can_run_idle(key, session_boundary=False, idle_threshold_s=1.0) is False
        assert sched.try_acquire_idle(key, capacity=1, session_boundary=False, idle_threshold_s=1.0) is None

        assert sched.can_run_idle(key, session_boundary=True, idle_threshold_s=1.0) is True
        boundary_lease = sched.try_acquire_idle(key, capacity=1, session_boundary=True, idle_threshold_s=1.0)
        assert boundary_lease is not None
        boundary_lease.release()

        clock.advance(18.5)  # Total 20.5s elapsed, past kv_hot_window_s=20.0.
        assert sched.can_run_idle(key, session_boundary=False, idle_threshold_s=1.0) is True
        idle_lease = sched.try_acquire_idle(key, capacity=1, session_boundary=False, idle_threshold_s=1.0)
        assert idle_lease is not None
        idle_lease.release()

    asyncio.run(_run())

