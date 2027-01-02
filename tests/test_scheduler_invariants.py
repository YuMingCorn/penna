"""Property-based and matrix invariant tests for ADR 0002 scheduling and stream lifecycle."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from itertools import product

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from penna.model.dialect import DIALECTS
from penna.model.dispatch import evaluate_slot_memory_policy
from penna.model.endpoint import Endpoint
from penna.model.node_config import ModelNodeConfig, RoleRouting
from penna.model.pool import ModelPool
from penna.model.prefix_affinity import PrefixAffinityIndex, compute_prefix_hashes
from penna.model.scheduler import EndpointScheduler, Priority, scheduler_endpoint_key
from penna.utils import events as ev

_PROPS = settings(max_examples=40, deadline=None)
_ScriptedStream = Callable[[list[dict[str, object]], list[dict[str, object]]], AsyncIterator[ev.Event]]


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, delta: float) -> None:
        self.now += delta


class _FakeModel:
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
        self.endpoint.semaphore.set_limit(concurrency)
        self.endpoint.subagent_semaphore.set_limit(concurrency)
        self.endpoint.background_subagent_semaphore.set_limit(max(1, concurrency - 1))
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


class _RaisingIterStream(AsyncIterator[ev.Event]):
    """AsyncIterator whose synchronous __aiter__() raises while exposing an async aclose() spy."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc
        self.closed = False

    def __aiter__(self) -> AsyncIterator[ev.Event]:
        raise self._exc

    async def __anext__(self) -> ev.Event:
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self.closed = True


def _local_node(
    name: str,
    port: int,
    *,
    tier: str = "tier1",
    slots: int = 1,
    context_tokens: int = 32768,
    stream_fn: _ScriptedStream | None = None,
) -> tuple[ModelNodeConfig, _FakeModel]:
    url = f"http://127.0.0.1:{port}/v1"
    cfg = ModelNodeConfig(
        name=name,
        base_url=url,
        model=f"model-{name}",
        api_key="local",
        engine="llamacpp",
        tier=tier,
        max_concurrency=slots,
        context_tokens=context_tokens,
    )
    model = _FakeModel(
        f"model-{name}",
        url,
        dialect_name="llamacpp",
        concurrency=slots,
        context_tokens=context_tokens,
        stream_fn=stream_fn,
    )
    return cfg, model


def _cloud_node(
    name: str,
    *,
    tier: str = "tier2",
    slots: int = 8,
    context_tokens: int = 128000,
) -> tuple[ModelNodeConfig, _FakeModel]:
    url = f"https://api.example.invalid/{name}/v1"
    cfg = ModelNodeConfig(
        name=name,
        base_url=url,
        model=f"cloud-{name}",
        api_key="sk-test",
        provider="anthropic",
        tier=tier,
        max_concurrency=slots,
        context_tokens=context_tokens,
    )
    model = _FakeModel(
        f"cloud-{name}",
        url,
        dialect_name="vllm",
        concurrency=slots,
        context_tokens=context_tokens,
    )
    return cfg, model


def _build_pool(
    nodes: list[tuple[ModelNodeConfig, _FakeModel]],
    *,
    routing: RoleRouting | None = None,
    clock: _FakeClock | None = None,
) -> ModelPool:
    return ModelPool(
        {cfg.name: cfg for cfg, _ in nodes},
        routing=routing,
        instances={cfg.name: model for cfg, model in nodes},
        clock=clock or _FakeClock(),
    )


def _trip_breaker(pool: ModelPool, name: str, count: int = 5) -> None:
    br = pool.breaker(name)
    for _ in range(count):
        ticket = br.begin()
        br.failure(ticket)


# ---------------------------------------------------------------------------
# Class 1: Origin vs Effective State Isolation
# ---------------------------------------------------------------------------


@_PROPS
@given(origin=st.sampled_from([Priority.P1, Priority.P2, Priority.P3]))
def test_promoted_non_p0_never_mutates_p0_kv_hot_window(origin: Priority) -> None:
    async def _run() -> None:
        ep = "http://127.0.0.1:8080"

        # Case A: promoted non-P0 on a cold queue never sets _last_p0_finish_at / is_p0_kv_hot.
        cold_clock = _FakeClock(200.0)
        cold_sched = EndpointScheduler(clock=cold_clock, kv_hot_window_s=15.0)
        async with cold_sched.acquire(ep, capacity=1, priority=Priority.P2) as holder:
            waiter_ready = asyncio.Event()

            async def _wait_and_hold() -> None:
                async with cold_sched.acquire(ep, capacity=1, priority=origin, task_id="promo") as pl:
                    assert pl.priority == Priority.P0
                    assert not cold_sched.is_p0_kv_hot(ep)
                    waiter_ready.set()

            t = asyncio.create_task(_wait_and_hold())
            await asyncio.sleep(0)
            assert cold_sched.promote_waiter(ep, "promo", priority=Priority.P0)
            holder.release()
            await asyncio.sleep(0)
            await t
            assert waiter_ready.is_set()
        assert not cold_sched.is_p0_kv_hot(ep)
        q_cold = cold_sched._queues[(cold_sched.generation_for(ep), ep)]
        assert q_cold._last_p0_finish_at is None

        # Case B: promoted non-P0 calling human_wait(grace_s=0.0) never clears an existing P0 hot timestamp.
        hot_clock = _FakeClock(300.0)
        hot_sched = EndpointScheduler(clock=hot_clock, kv_hot_window_s=20.0)
        async with hot_sched.acquire(ep, capacity=1, priority=Priority.P0):
            pass
        assert hot_sched.is_p0_kv_hot(ep)
        q_hot = hot_sched._queues[(hot_sched.generation_for(ep), ep)]
        expected_p0_finish = q_hot._last_p0_finish_at
        assert expected_p0_finish == 300.0

        async with hot_sched.acquire(ep, capacity=1, priority=Priority.P1) as hold2:
            promo_lease_box: list[object] = []

            async def _acquire_promo() -> None:
                async with hot_sched.acquire(ep, capacity=1, priority=origin, task_id="promo2") as pl:
                    promo_lease_box.append(pl)
                    assert pl.priority == Priority.P0
                    async with pl.human_wait(grace_s=0.0):
                        pass

            t2 = asyncio.create_task(_acquire_promo())
            await asyncio.sleep(0)
            assert hot_sched.promote_waiter(ep, "promo2", priority=Priority.P0)
            hold2.release()
            await t2
            assert promo_lease_box

        assert q_hot._last_p0_finish_at == expected_p0_finish
        assert hot_sched.is_p0_kv_hot(ep)

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("memory_role", "compact_role", "local_slots", "cloud_slots"),
    list(product((None, "local", "cloud"), (None, "local", "cloud"), (1, 2), (1, 8))),
)
def test_slot_memory_policy_cartesian_matrix(
    memory_role: str | None,
    compact_role: str | None,
    local_slots: int,
    cloud_slots: int,
) -> None:
    local_cfg, local_model = _local_node("local", 8080, tier="tier1", slots=local_slots)
    cloud_cfg, cloud_model = _cloud_node("cloud", tier="tier2", slots=cloud_slots)
    routing = RoleRouting(
        memory=memory_role or "",
        compact=compact_role or "",
    )
    pool = _build_pool([(local_cfg, local_model), (cloud_cfg, cloud_model)], routing=routing)

    effective_memory_slots = local_slots + (cloud_slots if memory_role == "cloud" else 0)
    effective_compact_slots = local_slots + (cloud_slots if compact_role == "cloud" else 0)

    policy = evaluate_slot_memory_policy(
        pool,
        memory_recall="auto",
        memory_select=True,
        memory_extraction=True,
    )
    assert policy.disabled_llm_compaction == (effective_compact_slots <= 1)
    assert policy.single_slot_limited == (effective_memory_slots <= 1)


# ---------------------------------------------------------------------------
# Class 2: Query / Action Single Source of Truth Parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("capacity", "session_boundary", "hot_window_active", "queued_higher_waiter", "idle_elapsed"),
    list(product((1, 2), (False, True), (False, True), (False, True), (0.5, 5.0, 350.0))),
)
def test_can_run_idle_matches_try_acquire_idle_matrix(
    capacity: int,
    session_boundary: bool,
    hot_window_active: bool,
    queued_higher_waiter: bool,
    idle_elapsed: float,
) -> None:
    async def _run() -> None:
        clock = _FakeClock(1000.0)
        sched = EndpointScheduler(clock=clock, idle_threshold_s=300.0, kv_hot_window_s=15.0)
        ep = "http://127.0.0.1:9001"

        if hot_window_active:
            async with sched.acquire(ep, capacity=capacity, priority=Priority.P0):
                pass
        else:
            async with sched.acquire(ep, capacity=capacity, priority=Priority.P2):
                pass

        pending_fut: asyncio.Future[None] | None = None
        if queued_higher_waiter:
            q = sched._get_queue(sched.generation_for(ep), ep, capacity)
            pending_fut = asyncio.get_running_loop().create_future()
            # Enqueue a pending P1 waiter directly (no active slot needed to test query/action parity).
            from penna.model.scheduler_queue import _Waiter

            q.waiters.append(
                _Waiter(
                    priority=Priority.P1,
                    seq=1,
                    enqueued_at=clock.now,
                    prefix_hash="",
                    resumed=False,
                    task_id="hi-waiter",
                    future=pending_fut,
                )
            )

        clock.advance(idle_elapsed)
        q_before = sched._queues.get((sched.generation_for(ep), ep))
        waiter_ids_before = [id(w) for w in q_before.waiters] if q_before is not None else []

        predicted = sched.can_run_idle(ep, session_boundary=session_boundary)
        # can_run_idle must stay strictly read-only.
        q_after = sched._queues.get((sched.generation_for(ep), ep))
        waiter_ids_after = [id(w) for w in q_after.waiters] if q_after is not None else []
        assert waiter_ids_after == waiter_ids_before

        lease = sched.try_acquire_idle(ep, capacity=capacity, session_boundary=session_boundary)
        actual = lease is not None
        if lease is not None:
            lease.release()
        if pending_fut is not None and not pending_fut.done():
            pending_fut.cancel()

        assert predicted == actual, (
            f"Mismatch for cap={capacity} boundary={session_boundary} hot={hot_window_active} "
            f"waiter={queued_higher_waiter} elapsed={idle_elapsed}: "
            f"can_run_idle={predicted} vs try_acquire_idle={actual}"
        )

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("local_t2_state", "cloud_t2_present", "allow_cloud"),
    list(product(("healthy", "breaker_open", "undersized"), (False, True), (False, True))),
)
def test_strict_local_first_parity_aux_and_subagent(
    local_t2_state: str,
    cloud_t2_present: bool,
    allow_cloud: bool,
) -> None:
    async def _run() -> None:
        local_t1 = _local_node("local_t1", 8081, tier="tier1", slots=1, context_tokens=32768)
        local_t2_ctx = 4096 if local_t2_state == "undersized" else 32768
        local_t2 = _local_node("local_t2", 8082, tier="tier2", slots=1, context_tokens=local_t2_ctx)
        nodes = [local_t1, local_t2]
        if cloud_t2_present:
            nodes.append(_cloud_node("cloud_t2", tier="tier2", slots=8, context_tokens=128000))
        pool = _build_pool(nodes)
        if local_t2_state == "breaker_open":
            _trip_breaker(pool, "local_t2")

        min_ctx = 16384 if local_t2_state == "undersized" else 0
        decision = await pool.dispatch_auxiliary(
            "subagent",
            explicit="tier2",
            deferrable=False,
            min_context_tokens=min_ctx,
            allow_cloud=allow_cloud,
            probe_slots=False,
        )
        assert decision is not None
        if decision.reservation is not None:
            decision.reservation.release()
        sub_model = pool.for_subagent(explicit="tier2", allow_cloud=allow_cloud)
        sub_name = next(name for name, model in pool.models.items() if model is sub_model)

        if not allow_cloud:
            assert decision.node_name != "cloud_t2"
            assert sub_name != "cloud_t2"
            assert pool.is_node_local(decision.node_name)
            assert pool.is_node_local(sub_name)
        elif cloud_t2_present:
            # With allow_cloud=True, cloud_t2 (8 free slots) is eligible for both dispatchers.
            assert decision.node_name == "cloud_t2"
            if local_t2_state in ("healthy", "breaker_open"):
                assert sub_name == "cloud_t2"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Class 3: 5-Path Async Stream Lifecycle Cleanup Matrix
# ---------------------------------------------------------------------------


def test_stream_chain_five_exit_paths_cleanup_matrix() -> None:
    async def _run() -> None:
        # Path 1: Normal finish with Usage -> TTFT recorded once, reconcile_usage called.
        clock1 = _FakeClock(10.0)
        closed1 = False

        def _normal_stream(_m: list[dict[str, object]], _t: list[dict[str, object]]) -> AsyncIterator[ev.Event]:
            async def _gen() -> AsyncIterator[ev.Event]:
                nonlocal closed1
                try:
                    clock1.advance(0.25)
                    yield ev.TextDelta(text="hello")
                    yield ev.Usage(prompt_tokens=300, cached_tokens=280, completion_tokens=5, total_tokens=305)
                    yield ev.StreamDone(finish_reason="stop")
                finally:
                    closed1 = True

            return _gen()

        cfg1, m1 = _local_node("n1", 8101, stream_fn=_normal_stream)
        pool1 = _build_pool([(cfg1, m1)], clock=clock1)
        events1 = [e async for e in pool1._stream_chain("n1", None, [{"role": "user", "content": "a" * 300}], [], None, None, "lead")]
        assert any(isinstance(e, ev.Usage) for e in events1)
        assert closed1 is True
        assert m1.endpoint.estimated_ttft_ms() == pytest.approx(250.0)
        assert len(m1.endpoint.prefix_index) > 0

        # Path 2: Pre-output Notice / StreamRestart then fatal error -> TTFT NOT recorded, prefix rolled back.
        clock2 = _FakeClock(20.0)
        closed2 = False

        def _pre_output_fail(_m: list[dict[str, object]], _t: list[dict[str, object]]) -> AsyncIterator[ev.Event]:
            async def _gen() -> AsyncIterator[ev.Event]:
                nonlocal closed2
                try:
                    yield ev.Notice(text="warming")
                    yield ev.StreamRestart(attempt=1, node="n2", reason="retry")
                    raise ValueError("fatal pre-output")
                finally:
                    closed2 = True

            return _gen()

        cfg2, m2 = _local_node("n2", 8102, stream_fn=_pre_output_fail)
        pool2 = _build_pool([(cfg2, m2)], clock=clock2)
        with pytest.raises(ValueError, match="fatal pre-output"):
            async for _ in pool2._stream_chain("n2", None, [{"role": "user", "content": "b" * 300}], [], None, None, "lead"):
                pass
        assert closed2 is True
        assert m2.endpoint._peak_ewma_ttft_ms is None
        assert len(m2.endpoint.prefix_index) == 0

        # Path 3: Mid-stream exception after output -> TTFT preserved, prefix not rolled back.
        clock3 = _FakeClock(30.0)
        closed3 = False

        def _mid_stream_fail(_m: list[dict[str, object]], _t: list[dict[str, object]]) -> AsyncIterator[ev.Event]:
            async def _gen() -> AsyncIterator[ev.Event]:
                nonlocal closed3
                try:
                    clock3.advance(0.1)
                    yield ev.TextDelta(text="partial")
                    raise RuntimeError("mid-stream boom")
                finally:
                    closed3 = True

            return _gen()

        cfg3, m3 = _local_node("n3", 8103, stream_fn=_mid_stream_fail)
        pool3 = _build_pool([(cfg3, m3)], clock=clock3)
        with pytest.raises(RuntimeError, match="mid-stream boom"):
            async for _ in pool3._stream_chain("n3", None, [{"role": "user", "content": "c" * 300}], [], None, None, "lead"):
                pass
        assert closed3 is True
        assert m3.endpoint.estimated_ttft_ms() == pytest.approx(100.0)
        assert len(m3.endpoint.prefix_index) > 0

        # Path 4: CancelledError before output -> synchronous rollback + inner stream closed.
        clock4 = _FakeClock(40.0)
        closed4 = False

        def _cancel_stream(_m: list[dict[str, object]], _t: list[dict[str, object]]) -> AsyncIterator[ev.Event]:
            async def _gen() -> AsyncIterator[ev.Event]:
                nonlocal closed4
                try:
                    raise asyncio.CancelledError()
                    yield ev.TextDelta(text="unreachable")  # pragma: no cover
                finally:
                    closed4 = True

            return _gen()

        cfg4, m4 = _local_node("n4", 8104, stream_fn=_cancel_stream)
        pool4 = _build_pool([(cfg4, m4)], clock=clock4)
        with pytest.raises(asyncio.CancelledError):
            async for _ in pool4._stream_chain("n4", None, [{"role": "user", "content": "d" * 300}], [], None, None, "lead"):
                pass
        assert closed4 is True
        assert m4.endpoint._peak_ewma_ttft_ms is None
        assert len(m4.endpoint.prefix_index) == 0

        # Path 5a: Caller early break / aclose() on Notice before output -> immediate rollback + stream closed.
        clock5a = _FakeClock(50.0)
        closed5a = False

        def _notice_then_hang(_m: list[dict[str, object]], _t: list[dict[str, object]]) -> AsyncIterator[ev.Event]:
            async def _gen() -> AsyncIterator[ev.Event]:
                nonlocal closed5a
                try:
                    yield ev.Notice(text="waiting for slot")
                    yield ev.TextDelta(text="late")
                finally:
                    closed5a = True

            return _gen()

        cfg5a, m5a = _local_node("n5a", 8105, stream_fn=_notice_then_hang)
        pool5a = _build_pool([(cfg5a, m5a)], clock=clock5a)
        chain_gen = pool5a._stream_chain("n5a", None, [{"role": "user", "content": "e" * 300}], [], None, None, "lead")
        try:
            first_ev = await chain_gen.__anext__()
            assert isinstance(first_ev, ev.Notice)
            # While paused on Notice, optimistic touch is present.
            assert len(m5a.endpoint.prefix_index) > 0
        finally:
            await chain_gen.aclose()
        assert closed5a is True
        assert m5a.endpoint._peak_ewma_ttft_ms is None
        assert len(m5a.endpoint.prefix_index) == 0

        # Path 5b: Synchronous exception raised inside stream.__aiter__() -> immediate rollback + stream.aclose().
        clock5b = _FakeClock(60.0)
        raising_stream = _RaisingIterStream(httpx.ReadError("sync aiter boom"))

        def _sync_aiter_fail(_m: list[dict[str, object]], _t: list[dict[str, object]]) -> AsyncIterator[ev.Event]:
            return raising_stream

        cfg5b, m5b = _local_node("n5b", 8106, stream_fn=_sync_aiter_fail)
        pool5b = _build_pool([(cfg5b, m5b)], clock=clock5b)
        with pytest.raises(httpx.ReadError, match="sync aiter boom"):
            async for _ in pool5b._stream_chain("n5b", None, [{"role": "user", "content": "f" * 300}], [], None, None, "lead"):
                pass
        assert raising_stream.closed is True
        assert m5b.endpoint._peak_ewma_ttft_ms is None
        assert len(m5b.endpoint.prefix_index) == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Class 4: Adversarial PrefixAffinityIndex Hypothesis Properties
# ---------------------------------------------------------------------------


@_PROPS
@given(
    max_entries=st.integers(min_value=2, max_value=12),
    seq_lengths=st.lists(st.integers(min_value=1, max_value=8), min_size=1, max_size=6),
)
def test_prefix_index_never_evicts_block0_while_deeper_sibling_cached(
    max_entries: int,
    seq_lengths: list[int],
) -> None:
    idx = PrefixAffinityIndex(max_entries=max_entries)
    sequences: list[tuple[int, ...]] = []
    next_hash = 1
    for length in seq_lengths:
        seq = tuple(range(next_hash, next_hash + length))
        next_hash += length
        sequences.append(seq)
        idx.touch_optimistic(seq, now=float(next_hash))
        for s in sequences:
            has_deeper = any(h in idx._entries for h in s[1:])
            if has_deeper:
                assert s[0] in idx._entries, f"Block 0 evicted while deeper block cached for {s} (max={max_entries})"


@_PROPS
@given(
    num_blocks=st.integers(min_value=1, max_value=16),
    tail_tokens=st.integers(min_value=0, max_value=190_000),
)
def test_prefix_index_long_tail_tokens_never_cause_false_eviction(
    num_blocks: int,
    tail_tokens: int,
) -> None:
    idx = PrefixAffinityIndex(max_entries=64)
    hashes = tuple(1000 + i for i in range(num_blocks))
    idx.touch_optimistic(hashes, now=1.0)
    covered = max(256, num_blocks * 96)
    prompt_tokens = max(256, covered + tail_tokens)
    cached_tokens = covered
    idx.reconcile_usage(
        hashes,
        predicted_ratio=1.0,
        prompt_tokens=prompt_tokens,
        cached_tokens=cached_tokens,
        now=2.0,
    )
    assert idx.match_ratio(hashes) == pytest.approx(1.0)


@_PROPS
@given(
    name_a=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=12),
    name_b=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=1, max_size=12),
    args_a=st.text(alphabet="abc0123{}:\"", min_size=0, max_size=20),
    args_b=st.text(alphabet="abc0123{}:\"", min_size=0, max_size=20),
    tcid_a=st.text(alphabet="tc0123456789", min_size=1, max_size=10),
    tcid_b=st.text(alphabet="tc0123456789", min_size=1, max_size=10),
)
def test_distinct_tool_metadata_produces_distinct_prefix_hashes(
    name_a: str,
    name_b: str,
    args_a: str,
    args_b: str,
    tcid_a: str,
    tcid_b: str,
) -> None:
    if (name_a, args_a) != (name_b, args_b):
        msgs_a = [{"role": "assistant", "content": "", "tool_calls": [{"function": {"name": name_a, "arguments": args_a}}]}]
        msgs_b = [{"role": "assistant", "content": "", "tool_calls": [{"function": {"name": name_b, "arguments": args_b}}]}]
        assert compute_prefix_hashes(msgs_a) != compute_prefix_hashes(msgs_b)
    if tcid_a != tcid_b:
        tool_a = [{"role": "tool", "content": "ok", "tool_call_id": tcid_a}]
        tool_b = [{"role": "tool", "content": "ok", "tool_call_id": tcid_b}]
        assert compute_prefix_hashes(tool_a) != compute_prefix_hashes(tool_b)


# ---------------------------------------------------------------------------
# Class 5: promote_waiter() Current + Draining Queue Symmetry
# ---------------------------------------------------------------------------


def test_promote_waiter_promotes_both_draining_and_current_queues() -> None:
    async def _run() -> None:
        clock = _FakeClock(100.0)
        sched = EndpointScheduler(clock=clock)
        ep = scheduler_endpoint_key("http://127.0.0.1:8080/v1")

        async def _wait_and_hold() -> None:
            async with sched.acquire(ep, capacity=1, priority=Priority.P2, task_id="shared-task") as lease:
                assert lease.priority == Priority.P0

        # Acquire and hold on generation 0 (soon to be draining queue).
        async with sched.acquire(ep, capacity=1, priority=Priority.P2) as old_holder:
            old_waiter = asyncio.create_task(_wait_and_hold())
            await asyncio.sleep(0)

            # Advance generation for ep -> old queue becomes draining, new queue is current.
            sched.advance_generation([ep])
            async with sched.acquire(ep, capacity=1, priority=Priority.P2) as cur_holder:
                cur_waiter = asyncio.create_task(_wait_and_hold())
                await asyncio.sleep(0)

                assert sched.promote_waiter(ep, "shared-task", priority=Priority.P0) is True

                draining_q = sched._queues[(0, ep)]
                current_q = sched._queues[(1, ep)]
                assert all(
                    w.priority == Priority.P0 and w.promoted
                    for w in draining_q.waiters
                    if w.task_id == "shared-task"
                )
                assert all(
                    w.priority == Priority.P0 and w.promoted
                    for w in current_q.waiters
                    if w.task_id == "shared-task"
                )

                cur_holder.release()
                old_holder.release()
                await cur_waiter
                await old_waiter

    asyncio.run(_run())
