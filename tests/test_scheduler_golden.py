"""Deterministic golden differential tests for EndpointScheduler ordering, aging, and idle policy."""

from __future__ import annotations

import ast
import asyncio
import json
from dataclasses import dataclass
from pathlib import Path

from penna.model.scheduler import (
    EndpointScheduler,
    Priority,
    SchedulerEvent,
    scheduler_endpoint_key,
)
from penna.model.scheduler_core import (
    QueueCapacityState,
    can_accept_non_lead,
    can_acquire_immediately,
    can_acquire_slot,
    is_idle_eligible,
    p2_p3_selection_key,
    pick_next_waiter,
    soonest_idle_delay_s,
)

GOLDEN_PATH = Path(__file__).parent / "fixtures" / "golden" / "scheduler_ordering.golden.json"


class _SeededClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


@dataclass(frozen=True)
class _WaitSpec:
    name: str
    priority: Priority
    prefix_hash: str = ""
    enqueued_delay: float = 0.0
    session_boundary: bool = False
    idle_threshold_s: float = 300.0


def _capture_endpoint_keys() -> list[dict[str, str]]:
    urls = [
        "",
        "   ",
        "http://localhost:8080/v1",
        "HTTP://127.0.0.1:8080/v1/chat/completions",
        "http://[::1]:8080/v1",
        "http://0.0.0.0:8080",
        "http://localhost/v1",
        "https://Example.COM/v1",
        "https://example.com:8443/v1",
        "127.0.0.1:11434",
        "example.org/api",
        "http://[2001:db8::1]:9000/v1",
        "custom://host.internal/v1",
        "http://localhost:badport/v1",
    ]
    return [{"input": url, "key": scheduler_endpoint_key(url)} for url in urls]


def _capture_selection_keys() -> list[dict[str, object]]:
    cases = [
        ("resumed_beats_all", True, 99.0, "other", 5, 100.0, 10.0, "warm"),
        ("aged_exact_boundary", False, 90.0, "other", 4, 100.0, 10.0, "warm"),
        ("just_below_aging_prefix_match", False, 90.1, "warm", 3, 100.0, 10.0, "warm"),
        ("just_below_aging_other", False, 90.1, "other", 2, 100.0, 10.0, "warm"),
        ("empty_prefix_no_match", False, 95.0, "", 1, 100.0, 10.0, ""),
        ("empty_last_prefix_no_match", False, 95.0, "warm", 6, 100.0, 10.0, ""),
    ]
    out: list[dict[str, object]] = []
    for label, resumed, enqueued_at, prefix_hash, seq, now, aging_s, last_px in cases:
        bucket, out_seq = p2_p3_selection_key(
            resumed=resumed,
            enqueued_at=enqueued_at,
            prefix_hash=prefix_hash,
            seq=seq,
            now=now,
            aging_threshold_s=aging_s,
            last_prefix_hash=last_px,
        )
        out.append({"case": label, "key": [bucket, out_seq]})
    return out


async def _run_ordering_trace(
    *,
    capacity: int,
    aging_s: float,
    holder_prefix: str,
    specs: list[_WaitSpec],
    release_advance: float = 0.0,
) -> dict[str, object]:
    clock = _SeededClock(start=100.0)
    sched = EndpointScheduler(
        clock=clock, aging_threshold_s=aging_s, idle_threshold_s=300.0, kv_hot_window_s=0.0
    )
    events: list[SchedulerEvent] = []
    sched.add_listener(events.append)
    key = "http://127.0.0.1:8080"
    order: list[str] = []
    held = asyncio.Event()
    release = asyncio.Event()

    async def _holder() -> None:
        async with sched.acquire(
            key, capacity=capacity, priority=Priority.P0, prefix_hash=holder_prefix, task_id="holder"
        ):
            held.set()
            await release.wait()

    async def _waiter(spec: _WaitSpec) -> None:
        async with sched.acquire(
            key,
            capacity=capacity,
            priority=spec.priority,
            prefix_hash=spec.prefix_hash,
            task_id=spec.name,
            session_boundary=spec.session_boundary,
            idle_threshold_s=spec.idle_threshold_s,
        ):
            order.append(spec.name)

    holder_task = asyncio.create_task(_holder())
    await held.wait()
    tasks: list[asyncio.Task[None]] = []
    for spec in specs:
        if spec.enqueued_delay:
            clock.advance(spec.enqueued_delay)
        tasks.append(asyncio.create_task(_waiter(spec)))
        await asyncio.sleep(0)
    if release_advance:
        clock.advance(release_advance)
    release.set()
    await asyncio.gather(holder_task, *tasks)
    return {
        "order": order,
        "events": [
            {
                "kind": e.kind,
                "priority": e.priority,
                "task_id": e.task_id,
                "resumed": e.resumed,
                "queue_depth": e.queue_depth,
            }
            for e in events
        ],
    }


async def _run_cancel_and_soft_yield_trace() -> dict[str, object]:
    clock = _SeededClock(start=200.0)
    sched = EndpointScheduler(clock=clock, aging_threshold_s=10.0, kv_hot_window_s=0.0)
    events: list[SchedulerEvent] = []
    sched.add_listener(events.append)
    key = "http://127.0.0.1:8080"

    bg1_in = asyncio.Event()
    lead_waiting = asyncio.Event()
    bg1_yielded = asyncio.Event()
    cancel_waiting = asyncio.Event()
    timeline: list[str] = []

    async def _bg1() -> None:
        async with sched.acquire(key, capacity=1, priority=Priority.P2, prefix_hash="pxA", task_id="bg1") as lease:
            timeline.append("bg1:turn1")
            bg1_in.set()
            await lead_waiting.wait()
            yielded = await lease.maybe_yield(
                on_yield=lambda: (timeline.append("bg1:yield"), bg1_yielded.set()),
                on_resume=lambda: timeline.append("bg1:resume"),
            )
            assert yielded is True
            timeline.append("bg1:turn2")

    async def _lead() -> None:
        await bg1_in.wait()
        async with sched.acquire(
            key,
            capacity=1,
            priority=Priority.P0,
            prefix_hash="pxL",
            task_id="lead",
            on_waiting=lead_waiting.set,
        ):
            timeline.append("lead:run")
            await cancel_waiting.wait()
            clock.advance(0.25)

    async def _cancelled_bg() -> None:
        await bg1_yielded.wait()
        async with sched.acquire(
            key,
            capacity=1,
            priority=Priority.P2,
            prefix_hash="pxC",
            task_id="bg_cancel",
            on_waiting=cancel_waiting.set,
        ):
            timeline.append("bg_cancel:unreachable")

    t_bg1 = asyncio.create_task(_bg1())
    t_lead = asyncio.create_task(_lead())
    t_cancel = asyncio.create_task(_cancelled_bg())
    await cancel_waiting.wait()
    t_cancel.cancel()
    try:
        await t_cancel
    except asyncio.CancelledError:
        timeline.append("bg_cancel:cancelled")
    await asyncio.gather(t_bg1, t_lead)
    return {
        "timeline": timeline,
        "events": [
            {
                "kind": e.kind,
                "priority": e.priority,
                "task_id": e.task_id,
                "resumed": e.resumed,
                "queue_depth": e.queue_depth,
            }
            for e in events
        ],
    }


async def _run_reacquire_and_switch_trace() -> dict[str, object]:
    clock = _SeededClock(start=300.0)
    sched = EndpointScheduler(clock=clock, aging_threshold_s=10.0, kv_hot_window_s=0.0)
    events: list[SchedulerEvent] = []
    sched.add_listener(events.append)
    key_a = "http://127.0.0.1:8081"
    key_b = "http://127.0.0.1:8082"

    a_bg_in = asyncio.Event()
    a_bg_release = asyncio.Event()
    b_held = asyncio.Event()
    b_release = asyncio.Event()
    timeline: list[str] = []

    async def _a_bg_holder() -> None:
        async with sched.acquire(key_a, capacity=1, priority=Priority.P2, task_id="a_bg"):
            a_bg_in.set()
            await a_bg_release.wait()

    async def _b_holder() -> None:
        async with sched.acquire(key_b, capacity=1, priority=Priority.P0, task_id="b_hold"):
            b_held.set()
            await b_release.wait()

    async def _lead_flow() -> None:
        async with sched.acquire(key_a, capacity=1, priority=Priority.P0, prefix_hash="pxA", task_id="lead") as lease:
            timeline.append("lead:a_acquired")
            bg_task = asyncio.create_task(_a_bg_holder())
            await asyncio.sleep(0)
            async with lease.human_wait(grace_s=0.0):
                timeline.append("lead:human_released")
                await a_bg_in.wait()
                # Release a_bg only after lead enters _reacquire_as_p0 wait queue.
                asyncio.get_running_loop().call_soon(a_bg_release.set)
            await bg_task
            timeline.append("lead:a_reacquired")
            await b_held.wait()
            asyncio.get_running_loop().call_soon(b_release.set)
            await lease.switch_endpoint(key_b, 1, kv_isolated=False)
            timeline.append("lead:b_switched")

    t_b = asyncio.create_task(_b_holder())
    t_lead = asyncio.create_task(_lead_flow())
    await asyncio.gather(t_b, t_lead)
    return {
        "timeline": timeline,
        "events": [
            {
                "kind": e.kind,
                "endpoint_key": e.endpoint_key,
                "priority": e.priority,
                "task_id": e.task_id,
                "resumed": e.resumed,
                "queue_depth": e.queue_depth,
            }
            for e in events
        ],
    }


def _build_snapshot() -> dict[str, object]:
    async def _run_all() -> dict[str, object]:
        prio_trace = await _run_ordering_trace(
            capacity=1,
            aging_s=15.0,
            holder_prefix="pxA",
            specs=[
                _WaitSpec("p3_bound", Priority.P3, prefix_hash="pxA", session_boundary=True),
                _WaitSpec("p2_cold", Priority.P2, prefix_hash="pxB"),
                _WaitSpec("p2_warm", Priority.P2, prefix_hash="pxA", enqueued_delay=1.0),
                _WaitSpec("p1_first", Priority.P1, prefix_hash="pxZ"),
                _WaitSpec("p0_first", Priority.P0, prefix_hash="pxZ"),
                _WaitSpec("p0_second", Priority.P0, prefix_hash="pxA"),
            ],
        )
        affinity_trace = await _run_ordering_trace(
            capacity=1,
            aging_s=15.0,
            holder_prefix="pxA",
            specs=[
                _WaitSpec("p2_cold", Priority.P2, prefix_hash="pxB"),
                _WaitSpec("p2_warm", Priority.P2, prefix_hash="pxA", enqueued_delay=1.0),
            ],
        )
        aging_trace = await _run_ordering_trace(
            capacity=1,
            aging_s=10.0,
            holder_prefix="pxA",
            specs=[
                _WaitSpec("p2_old_cold", Priority.P2, prefix_hash="pxB"),
                _WaitSpec("p2_fresh_warm", Priority.P2, prefix_hash="pxA", enqueued_delay=10.0),
            ],
        )
        yield_cancel_trace = await _run_cancel_and_soft_yield_trace()
        reacquire_switch_trace = await _run_reacquire_and_switch_trace()
        return {
            "endpoint_keys": _capture_endpoint_keys(),
            "selection_keys": _capture_selection_keys(),
            "priority_and_affinity_trace": prio_trace,
            "prefix_affinity_beats_fifo_trace": affinity_trace,
            "aging_beats_affinity_trace": aging_trace,
            "soft_yield_and_cancel_trace": yield_cancel_trace,
            "reacquire_and_switch_trace": reacquire_switch_trace,
        }

    return asyncio.run(_run_all())


def test_scheduler_matches_golden_fixture() -> None:
    expected = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    actual = _build_snapshot()
    assert actual == expected


@dataclass(frozen=True)
class _PureWaiter:
    name: str
    priority: Priority
    seq: int
    enqueued_at: float
    prefix_hash: str = ""
    resumed: bool = False
    session_boundary: bool = False
    idle_threshold_s: float = 300.0


def test_scheduler_core_has_zero_async_or_io_imports() -> None:
    core_path = Path(__file__).resolve().parents[1] / "src" / "penna" / "model" / "scheduler_core.py"
    tree = ast.parse(core_path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not (imported & {"asyncio", "contextvars", "time", "logging", "penna"})


def test_scheduler_core_pure_idle_none_vs_zero_and_selection() -> None:
    never_active = QueueCapacityState(
        capacity=1, active_total=0, active_non_lead=0, active_foreground_count=0, last_activity_at=None
    )
    active_at_zero = QueueCapacityState(
        capacity=1, active_total=0, active_non_lead=0, active_foreground_count=0, last_activity_at=0.0
    )
    assert is_idle_eligible(0, None, now=10.0, session_boundary=False, idle_threshold_s=300.0) is True
    assert is_idle_eligible(0, 0.0, now=10.0, session_boundary=False, idle_threshold_s=300.0) is False
    assert is_idle_eligible(0, 0.0, now=300.0, session_boundary=False, idle_threshold_s=300.0) is True
    assert can_acquire_slot(Priority.P3, never_active, now=10.0, idle_threshold_s=300.0) is True
    assert can_acquire_slot(Priority.P3, active_at_zero, now=10.0, idle_threshold_s=300.0) is False
    assert can_accept_non_lead(capacity=3, active_total=2, active_non_lead=2) is False
    assert can_accept_non_lead(capacity=3, active_total=2, active_non_lead=1) is True

    p3_regular = _PureWaiter("p3_reg", Priority.P3, seq=1, enqueued_at=5.0, idle_threshold_s=300.0)
    p3_boundary = _PureWaiter("p3_bnd", Priority.P3, seq=2, enqueued_at=6.0, session_boundary=True)
    assert soonest_idle_delay_s([p3_regular], never_active, now=10.0) is None
    assert soonest_idle_delay_s([p3_regular], active_at_zero, now=10.0) == 290.0
    assert soonest_idle_delay_s([p3_regular, p3_boundary], active_at_zero, now=10.0) == 0.0

    p2_resumed = _PureWaiter("p2_res", Priority.P2, seq=4, enqueued_at=99.0, prefix_hash="x", resumed=True)
    p2_aged = _PureWaiter("p2_aged", Priority.P2, seq=1, enqueued_at=80.0, prefix_hash="x")
    p2_warm = _PureWaiter("p2_warm", Priority.P2, seq=2, enqueued_at=95.0, prefix_hash="pxA")
    p2_cold = _PureWaiter("p2_cold", Priority.P2, seq=3, enqueued_at=95.0, prefix_hash="pxB")
    assert (
        pick_next_waiter([p2_cold, p2_warm, p2_aged, p2_resumed], never_active, now=100.0, aging_threshold_s=15.0, last_prefix_hash="pxA")
        is p2_resumed
    )
    assert (
        pick_next_waiter([p2_cold, p2_warm, p2_aged], never_active, now=100.0, aging_threshold_s=15.0, last_prefix_hash="pxA")
        is p2_aged
    )
    assert (
        pick_next_waiter([p2_cold, p2_warm], never_active, now=100.0, aging_threshold_s=15.0, last_prefix_hash="pxA")
        is p2_warm
    )
    assert can_acquire_immediately(Priority.P2, never_active, [p2_cold], now=100.0) is False
    assert can_acquire_immediately(Priority.P0, never_active, [p2_cold], now=100.0) is True
