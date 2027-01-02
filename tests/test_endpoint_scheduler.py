"""Unit tests for the endpoint-scoped hybrid task-lease scheduler (#71 & #75B1)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from penna.context.memory.store import FileMemoryStore
from penna.context.memory.wal import defer_pre_compact_wal, has_deferred_wal
from penna.context.session import Session
from penna.context.settings import Settings
from penna.model.client import OpenAIModel
from penna.model.dialect import DIALECTS
from penna.model.endpoint import Endpoint
from penna.model.node_config import ModelNodeConfig, RoleRouting
from penna.model.pool import ModelPool
from penna.model.scheduler import (
    EndpointScheduler,
    Priority,
    SchedulerEvent,
    bind_scheduler_event_sink,
    bind_tool_timeout,
    current_task_lease,
    scheduler_endpoint_key,
)
from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
from penna.runtime.core.turn_lease import (
    drain_pending_memory_wal_p3,
    enter_fanout_group,
    pause_for_human_wait,
)
from penna.utils import events as ev


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


class _FakeStreamModel:
    def __init__(self, name: str, endpoint: Endpoint, base_url: str, *, dialect_name: str = "llamacpp") -> None:
        self.name = name
        self.endpoint = endpoint
        self.base_url = base_url
        self.dialect = DIALECTS[dialect_name]
        self.concurrency_setting: int | None = 1
        self.window_setting: int | None = None
        self.last_probe = None

    def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        output_schema: object = None,
        sampling: object = None,
    ) -> AsyncIterator[ev.Event]:
        _ = (messages, tools, output_schema, sampling)

        async def _gen() -> AsyncIterator[ev.Event]:
            yield ev.TextDelta(text='{"memories": []}')
            yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
            yield ev.StreamDone(finish_reason="stop")

        return _gen()


def test_endpoint_key_normalization() -> None:
    expected = "http://127.0.0.1:8080"
    assert scheduler_endpoint_key("http://localhost:8080/v1") == expected
    assert scheduler_endpoint_key("HTTP://127.0.0.1:8080/v1/chat/completions") == expected
    assert scheduler_endpoint_key("http://[::1]:8080/v1") == expected
    assert scheduler_endpoint_key("http://0.0.0.0:8080") == expected
    assert scheduler_endpoint_key("http://localhost/v1") == "http://127.0.0.1:80"
    assert scheduler_endpoint_key("https://Example.COM/v1") == "https://example.com:443"
    assert scheduler_endpoint_key("https://example.com:8443/v1") == "https://example.com:8443"
    assert scheduler_endpoint_key("") == ""


def test_kv_isolated_bypass_runs_concurrently() -> None:
    async def _run() -> None:
        sched = EndpointScheduler()
        gate = asyncio.Event()
        active = 0
        max_active = 0

        async def _worker(tid: str) -> float:
            nonlocal active, max_active
            async with sched.acquire(
                "http://127.0.0.1:8000",
                capacity=1,
                kv_isolated=True,
                priority=Priority.P2,
                task_id=tid,
            ) as lease:
                active += 1
                max_active = max(max_active, active)
                assert lease.is_bypass is True
                if active == 2:
                    gate.set()
                await gate.wait()
                active -= 1
                return lease.queue_wait_ms

        waits = await asyncio.gather(_worker("a"), _worker("b"))
        assert max_active == 2
        assert waits == [0.0, 0.0]

    asyncio.run(_run())


def test_n1_serialization_and_n_ge_2_lead_headroom() -> None:
    async def _run() -> None:
        sched = EndpointScheduler(kv_hot_window_s=0.0)
        key = "http://127.0.0.1:8080"

        order: list[str] = []
        first_in = asyncio.Event()
        release_first = asyncio.Event()

        async def _hold_n1(name: str, prio: Priority, wait_first: bool = False) -> None:
            if wait_first:
                await first_in.wait()
            async with sched.acquire(key, capacity=1, priority=prio, task_id=name):
                order.append(f"{name}:in")
                if name == "lead":
                    first_in.set()
                    await release_first.wait()
                order.append(f"{name}:out")

        t1 = asyncio.create_task(_hold_n1("lead", Priority.P0))
        t2 = asyncio.create_task(_hold_n1("bg", Priority.P2, wait_first=True))
        await first_in.wait()
        await asyncio.sleep(0)
        assert sched.active_count(key) == 1
        assert sched.queue_depth(key) == 1
        release_first.set()
        await asyncio.gather(t1, t2)
        assert order == ["lead:in", "lead:out", "bg:in", "bg:out"]

        key3 = "http://127.0.0.1:8083"
        two_in = asyncio.Event()
        p0_in = asyncio.Event()
        release_all = asyncio.Event()
        non_lead_active = 0
        max_non_lead = 0
        third_bg_entered = asyncio.Event()

        async def _bg(name: str) -> None:
            nonlocal non_lead_active, max_non_lead
            async with sched.acquire(key3, capacity=3, priority=Priority.P2, task_id=name):
                non_lead_active += 1
                max_non_lead = max(max_non_lead, non_lead_active)
                if name == "bg3":
                    third_bg_entered.set()
                if non_lead_active == 2:
                    two_in.set()
                await release_all.wait()
                non_lead_active -= 1

        b1 = asyncio.create_task(_bg("bg1"))
        b2 = asyncio.create_task(_bg("bg2"))
        await two_in.wait()
        b3 = asyncio.create_task(_bg("bg3"))
        await asyncio.sleep(0)
        assert not third_bg_entered.is_set()
        assert sched.queue_depth(key3) == 1

        async def _lead() -> None:
            async with sched.acquire(key3, capacity=3, priority=Priority.P0, task_id="lead"):
                p0_in.set()
                assert sched.active_count(key3) == 3

        lead_task = asyncio.create_task(_lead())
        await p0_in.wait()
        await lead_task
        assert not third_bg_entered.is_set()
        release_all.set()
        await asyncio.gather(b1, b2, b3)
        assert max_non_lead == 2

    asyncio.run(_run())


def test_priority_order_and_p0_fifo() -> None:
    async def _run() -> None:
        clock = _FakeClock()
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=0.0)
        key = "http://127.0.0.1:8080"
        order: list[str] = []
        held = asyncio.Event()
        release = asyncio.Event()

        async def _blocker() -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="blocker"):
                held.set()
                await release.wait()

        async def _waiter(name: str, prio: Priority, *, session_boundary: bool = False) -> None:
            async with sched.acquire(
                key,
                capacity=1,
                priority=prio,
                task_id=name,
                session_boundary=session_boundary,
            ):
                order.append(name)

        bt = asyncio.create_task(_blocker())
        await held.wait()
        tasks = [
            asyncio.create_task(_waiter("p3", Priority.P3, session_boundary=True)),
            asyncio.create_task(_waiter("p2", Priority.P2)),
            asyncio.create_task(_waiter("p1", Priority.P1)),
            asyncio.create_task(_waiter("p0_a", Priority.P0)),
            asyncio.create_task(_waiter("p0_b", Priority.P0)),
        ]
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(bt, *tasks)
        assert order == ["p0_a", "p0_b", "p1", "p2", "p3"]

    asyncio.run(_run())


def test_sync_handoff_and_nested_sync_zero_deadlock() -> None:
    async def _run() -> None:
        sched = EndpointScheduler()
        key = "http://127.0.0.1:8080"
        other_key = "http://127.0.0.1:8090"

        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead") as lead_lease:
            assert current_task_lease() is lead_lease
            async with sched.acquire(
                key, capacity=1, priority=Priority.P1, allow_handoff=True, task_id="sub1"
            ) as sub1:
                assert sub1.borrowed_from is lead_lease
                async with sched.acquire(
                    key, capacity=1, priority=Priority.P1, allow_handoff=True, task_id="sub2"
                ) as sub2:
                    assert sub2.borrowed_from is sub1
                    async with sched.acquire(
                        other_key, capacity=1, priority=Priority.P1, allow_handoff=True, task_id="sub_other"
                    ) as sub_other:
                        assert sub_other.borrowed_from is None
                        assert sub_other.endpoint_key == other_key
                assert current_task_lease() is sub1
            assert current_task_lease() is lead_lease
            assert lead_lease.active
        assert sched.active_count(key) == 0
        assert sched.active_count(other_key) == 0

    asyncio.run(_run())


def test_fanout_n1_prefix_affinity_aging_and_n_ge_2_cap() -> None:
    async def _run() -> None:
        clock = _FakeClock()
        sched = EndpointScheduler(clock=clock, aging_threshold_s=30.0)
        key = "http://127.0.0.1:8080"

        order: list[str] = []
        first_entered = asyncio.Event()
        release_first = asyncio.Event()

        async with sched.acquire(key, capacity=1, priority=Priority.P0, prefix_hash="pxA", task_id="lead") as lead_lease:
            async with sched.fanout_group(lead_lease, expected_count=4):
                async def _sib(name: str, px: str, wait_release: bool = False) -> None:
                    async with sched.acquire(
                        key, capacity=1, priority=Priority.P1, allow_handoff=True, prefix_hash=px, task_id=name
                    ):
                        order.append(name)
                        if wait_release:
                            first_entered.set()
                            await release_first.wait()

                s1 = asyncio.create_task(_sib("s1", "pxA", wait_release=True))
                await first_entered.wait()
                s_b = asyncio.create_task(_sib("s_b", "pxB"))
                await asyncio.sleep(0)
                s_a = asyncio.create_task(_sib("s_a", "pxA"))
                await asyncio.sleep(0)
                release_first.set()
                await asyncio.gather(s1, s_b, s_a)
                assert order == ["s1", "s_a", "s_b"]

                order.clear()
                first_entered.clear()
                release_first.clear()
                t_hold = asyncio.create_task(_sib("hold", "pxA", wait_release=True))
                await first_entered.wait()
                t_old = asyncio.create_task(_sib("old_b", "pxB"))
                await asyncio.sleep(0)
                clock.advance(31.0)
                t_match = asyncio.create_task(_sib("fresh_a", "pxA"))
                await asyncio.sleep(0)
                release_first.set()
                await asyncio.gather(t_hold, t_old, t_match)
                assert order == ["hold", "old_b", "fresh_a"]

        key3 = "http://127.0.0.1:8083"
        active = 0
        max_active = 0
        two_running = asyncio.Event()
        release_sibs = asyncio.Event()

        async with sched.acquire(key3, capacity=3, priority=Priority.P0, task_id="lead") as lead3:
            async with sched.fanout_group(lead3, expected_count=4):
                async def _sib3(name: str) -> None:
                    nonlocal active, max_active
                    async with sched.acquire(
                        key3, capacity=3, priority=Priority.P1, allow_handoff=True, task_id=name
                    ):
                        active += 1
                        max_active = max(max_active, active)
                        if active == 2:
                            two_running.set()
                        await release_sibs.wait()
                        active -= 1

                tasks = [asyncio.create_task(_sib3(f"s{i}")) for i in range(4)]
                await two_running.wait()
                await asyncio.sleep(0)
                assert active == 2
                release_sibs.set()
                await asyncio.gather(*tasks)
        assert max_active == 2
        assert sched.active_count(key3) == 0

    asyncio.run(_run())


def test_soft_yield_and_resumed_precedence_over_new_p2() -> None:
    async def _run() -> None:
        clock = _FakeClock()
        sched = EndpointScheduler(clock=clock, kv_hot_window_s=0.0)
        key = "http://127.0.0.1:8080"
        events: list[SchedulerEvent] = []
        sched.add_listener(events.append)

        timeline: list[str] = []
        bg1_ready = asyncio.Event()
        lead_enqueued = asyncio.Event()
        bg1_yielded = asyncio.Event()
        bg2_enqueued = asyncio.Event()
        waits: dict[str, float] = {}

        async def _bg1() -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P2, task_id="bg1") as lease:
                timeline.append("bg1:turn1")
                bg1_ready.set()
                await lead_enqueued.wait()
                assert lease.yield_requested is True
                clock.advance(0.25)
                yielded = await lease.maybe_yield(
                    on_yield=lambda: (timeline.append("bg1:yielded"), bg1_yielded.set()),
                    on_resume=lambda: timeline.append("bg1:resumed"),
                )
                assert yielded is True
                waits["bg1"] = lease.queue_wait_ms
                timeline.append("bg1:turn2")

        async def _lead() -> None:
            await bg1_ready.wait()
            flagged = False

            def _mark() -> None:
                nonlocal flagged
                if not flagged:
                    flagged = True
                    lead_enqueued.set()

            async with sched.acquire(
                key, capacity=1, priority=Priority.P0, task_id="lead", on_waiting=_mark
            ):
                timeline.append("lead:run")
                await bg2_enqueued.wait()
                clock.advance(0.5)

        async def _bg2() -> None:
            await bg1_yielded.wait()
            async with sched.acquire(
                key, capacity=1, priority=Priority.P2, task_id="bg2", on_waiting=bg2_enqueued.set
            ):
                timeline.append("bg2:run")

        await asyncio.gather(
            asyncio.create_task(_bg1()),
            asyncio.create_task(_lead()),
            asyncio.create_task(_bg2()),
        )

        assert timeline == ["bg1:turn1", "bg1:yielded", "lead:run", "bg1:resumed", "bg1:turn2", "bg2:run"]
        assert waits["bg1"] == pytest.approx(500.0)
        kinds = {e.kind for e in events}
        assert {"queue_enqueued", "queue_acquired", "queue_yielded", "queue_released"} <= kinds
        assert any(e.kind == "queue_acquired" and e.task_id == "bg1" and e.resumed for e in events)

    asyncio.run(_run())


def test_p2_p3_prefix_affinity_and_aging() -> None:
    async def _run() -> None:
        clock = _FakeClock()
        sched = EndpointScheduler(clock=clock, aging_threshold_s=10.0, kv_hot_window_s=0.0)
        key = "http://127.0.0.1:8080"
        order: list[str] = []

        held = asyncio.Event()
        release = asyncio.Event()

        async def _holder(px: str) -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P0, prefix_hash=px, task_id="lead"):
                held.set()
                await release.wait()

        async def _p2(name: str, px: str) -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P2, prefix_hash=px, task_id=name):
                order.append(name)

        h = asyncio.create_task(_holder("px1"))
        await held.wait()
        w1 = asyncio.create_task(_p2("other_old", "px2"))
        await asyncio.sleep(0)
        clock.advance(2.0)
        w2 = asyncio.create_task(_p2("match_new", "px1"))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(h, w1, w2)
        assert order == ["match_new", "other_old"]

        order.clear()
        held.clear()
        release.clear()
        h2 = asyncio.create_task(_holder("px1"))
        await held.wait()
        a1 = asyncio.create_task(_p2("aged_other", "px2"))
        await asyncio.sleep(0)
        clock.advance(10.5)
        a2 = asyncio.create_task(_p2("fresh_match", "px1"))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(h2, a1, a2)
        assert order == ["aged_other", "fresh_match"]

    asyncio.run(_run())


def test_human_wait_grace_retain_and_expire_reacquire() -> None:
    async def _run() -> None:
        sched = EndpointScheduler(kv_hot_window_s=0.0)
        key = "http://127.0.0.1:8080"
        events: list[str] = []

        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead") as lease:
            p2_ran = asyncio.Event()

            async def _p2() -> None:
                async with sched.acquire(key, capacity=1, priority=Priority.P2, task_id="bg"):
                    p2_ran.set()

            t_p2 = asyncio.create_task(_p2())
            await asyncio.sleep(0)
            async with lease.human_wait(grace_s=5.0, on_release=lambda: events.append("released")):
                assert not p2_ran.is_set()
            assert not p2_ran.is_set()
            assert events == []
        await t_p2
        assert p2_ran.is_set()

        released_ev = asyncio.Event()
        p2_started = asyncio.Event()
        allow_reply = asyncio.Event()
        reacquired_ev = asyncio.Event()

        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead2") as lease2:
            async def _p2_during_human() -> None:
                async with sched.acquire(key, capacity=1, priority=Priority.P2, task_id="bg2"):
                    p2_started.set()
                    allow_reply.set()

            t2 = asyncio.create_task(_p2_during_human())
            await asyncio.sleep(0)
            async with lease2.human_wait(
                grace_s=0.01,
                on_release=released_ev.set,
                on_reacquire=reacquired_ev.set,
            ):
                await released_ev.wait()
                await p2_started.wait()
                await allow_reply.wait()
            assert reacquired_ev.is_set()
            assert lease2.holding_slot is True
            assert lease2.resumed is True
        await t2
        assert sched.active_count(key) == 0

    asyncio.run(_run())


def test_tool_timeout_paused_while_queued() -> None:
    async def _run() -> None:
        sched = EndpointScheduler(kv_hot_window_s=0.0)
        key = "http://127.0.0.1:8080"
        hold_ready = asyncio.Event()
        release_hold = asyncio.Event()

        async def _blocker() -> None:
            async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead"):
                hold_ready.set()
                await release_hold.wait()

        bt = asyncio.create_task(_blocker())
        await hold_ready.wait()

        async def _release_later() -> None:
            await asyncio.sleep(0.45)
            release_hold.set()

        rt = asyncio.create_task(_release_later())

        async with asyncio.timeout(0.30) as to_ctx:
            with bind_tool_timeout(to_ctx):
                async with sched.acquire(key, capacity=1, priority=Priority.P2, task_id="bg") as lease:
                    assert lease.queue_wait_ms > 0.0
        await asyncio.gather(bt, rt)

    asyncio.run(_run())


def test_switch_endpoint_and_advance_generation_drain() -> None:
    async def _run() -> None:
        sched = EndpointScheduler()
        key_a = "http://127.0.0.1:8081"
        key_b = "http://127.0.0.1:8082"

        async with sched.acquire(key_a, capacity=1, priority=Priority.P0, task_id="lead") as lease:
            assert sched.active_count(key_a) == 1
            assert sched.active_count(key_b) == 0
            await lease.switch_endpoint(key_b, 1, kv_isolated=False)
            assert sched.active_count(key_a) == 0
            assert sched.active_count(key_b) == 1
        assert sched.active_count(key_b) == 0

        gen0_ready = asyncio.Event()
        release_gen0 = asyncio.Event()

        async def _old_req() -> None:
            async with sched.acquire(key_a, capacity=1, priority=Priority.P0, task_id="old"):
                gen0_ready.set()
                await release_gen0.wait()

        old_task = asyncio.create_task(_old_req())
        await gen0_ready.wait()
        new_gen = sched.advance_generation()
        assert new_gen == 1
        async with sched.acquire(key_a, capacity=1, priority=Priority.P0, task_id="new"):
            assert sched.active_count(key_a) == 1
        release_gen0.set()
        await old_task
        assert sched.active_count(key_a) == 0
        assert (0, key_a) not in sched._queues

    asyncio.run(_run())


def test_p3_idle_gating_and_wal_drain(tmp_path: Path) -> None:
    async def _run() -> None:
        clock = _FakeClock(start=500.0)
        sched = EndpointScheduler(clock=clock, idle_threshold_s=300.0)
        key = "http://127.0.0.1:8080"

        async with sched.acquire(key, capacity=1, priority=Priority.P0, task_id="lead"):
            assert not sched.can_run_idle(key, session_boundary=False)
            assert not sched.can_run_idle(key, session_boundary=True)

        assert not sched.can_run_idle(key, session_boundary=False)
        assert sched.can_run_idle(key, session_boundary=True)
        assert sched.can_run_idle(key, session_boundary=False, kv_isolated=True)
        clock.advance(301.0)
        assert sched.can_run_idle(key, session_boundary=False)

        mem_dir = tmp_path / ".penna" / "memory"
        mem_dir.mkdir(parents=True)
        store = FileMemoryStore(mem_dir, scope="project")
        ep = Endpoint()
        model = _FakeStreamModel("local", ep, "http://127.0.0.1:8080/v1", dialect_name="llamacpp")
        cfg = ModelNodeConfig(
            name="local",
            base_url="http://127.0.0.1:8080/v1",
            model="m",
            engine="llamacpp",
            max_concurrency=1,
        )
        pool = ModelPool(
            {"local": cfg},
            routing=RoleRouting(lead="local", memory="local"),
            instances={"local": model},
            clock=clock,
        )
        services = RuntimeServices.minimal(tmp_path, model_pool=pool)
        services.permissions.memory_stores = (store,)
        agent = Agent.create(
            tmp_path,
            model,
            Session(tmp_path / "wal.jsonl"),
            services=services,
            config=RunConfig(memory_extraction=True),
        )
        wrote = defer_pre_compact_wal(
            store,
            [{"role": "user", "content": "remember I prefer tabs"}],
            workdir=tmp_path,
        )
        assert wrote is True
        assert has_deferred_wal(store, workdir=tmp_path)

        async with pool.scheduler.acquire(key, capacity=1, priority=Priority.P0, task_id="lead"):
            res_busy = await drain_pending_memory_wal_p3(agent, session_boundary=False, idle_threshold_s=0.0)
            assert res_busy is None
        res_not_idle = await drain_pending_memory_wal_p3(agent, session_boundary=False, idle_threshold_s=300.0)
        assert res_not_idle is None
        res_boundary = await drain_pending_memory_wal_p3(agent, session_boundary=True, idle_threshold_s=300.0)
        assert res_boundary is not None
        assert not has_deferred_wal(store, workdir=tmp_path)
        await pool.aclose()

    asyncio.run(_run())


def test_bind_scheduler_event_sink_and_turn_helpers(tmp_path: Path) -> None:
    async def _run() -> None:
        sched = EndpointScheduler()
        captured: list[SchedulerEvent] = []
        with bind_scheduler_event_sink(captured.append):
            async with sched.acquire("http://127.0.0.1:8080", capacity=1, priority=Priority.P0, task_id="t0"):
                pass
        assert [e.kind for e in captured] == ["queue_acquired", "queue_released"]
        assert captured[0].priority == "P0"
        assert captured[0].endpoint_key == "http://127.0.0.1:8080"

        model = OpenAIModel(base_url="http://127.0.0.1:9/v1", api_key="k", model="m")
        agent = Agent.create(tmp_path, model, Session(tmp_path / "s.jsonl"))
        async with pause_for_human_wait(agent, grace_s=0.01):
            pass
        async with enter_fanout_group(agent, 2) as grp:
            assert grp is None
        await model.aclose()

    asyncio.run(_run())


def test_model_pool_reload_advances_scheduler_generation() -> None:
    pool = ModelPool(
        {"n1": ModelNodeConfig(name="n1", base_url="http://127.0.0.1:8080/v1", model="m", engine="llamacpp")},
    )
    assert pool.scheduler.generation == 0
    settings = Settings(
        nodes={
            "n1": {
                "base_url": "http://127.0.0.1:8080/v1",
                "model": "m",
                "engine": "llamacpp",
                "max_concurrency": 2,
            }
        },
        routing={"lead": "n1"},
    )
    pool.reload_from_settings(settings)
    assert pool.scheduler.generation >= 1
    assert isinstance(pool.models["n1"], OpenAIModel)
