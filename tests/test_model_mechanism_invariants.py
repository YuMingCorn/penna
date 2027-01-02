"""Deterministic invariant and regression tests for src/penna/model/ mechanisms (zero real LLM)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest

from penna.config.defaults import float_constant, int_constant
from penna.context.settings import Settings
from penna.model.breaker import CircuitBreaker, is_failover_error
from penna.model.capabilities import capabilities_for_node
from penna.model.client import (
    _CONNECT_RETRY_BUDGET_OVERRIDE,
    ModelContentError,
    ModelHTTPError,
    OpenAIModel,
    bind_connect_retry_budget,
    is_endpoint_failure,
)
from penna.model.dialect import DIALECTS
from penna.model.endpoint import Endpoint, endpoint_key
from penna.model.node_config import ModelNodeConfig, RoleRouting
from penna.model.pool import ModelPool
from penna.model.pricing import estimate_cost_usd, format_rate_per_mtok, lookup_pricing
from penna.model.providers.anthropic import AnthropicModel
from penna.model.providers.codex import CodexModel
from penna.model.providers.gemini import GeminiModel
from penna.model.sampling import Sampling, sanitize_extra_body
from penna.model.scheduler import EndpointScheduler, Priority
from penna.model.scheduler_queue import bind_current_task_lease
from penna.model.structured import extract_structured_json
from penna.utils import events as ev

# ---------------------------------------------------------------------------
# 1. CircuitBreaker seqcount tickets, zero-arg admin calls, and all-open fallback
# ---------------------------------------------------------------------------


def test_breaker_seqcount_ignores_stale_ticket_after_generation_advance() -> None:
    now = 100.0
    cb = CircuitBreaker(lambda: now)
    stale = cb.begin()
    # A concurrent success advances breaker.generation, making `stale` obsolete.
    cb.success(cb.begin())
    # Stale failures from before the generation advance must not open or increment failures.
    for _ in range(int_constant("MODEL_BREAKER_FAILURES") + 1):
        assert cb.failure(stale) is False
    assert cb.state() == "closed"


def test_breaker_release_frees_half_open_trial_slot() -> None:
    now = 100.0
    cb = CircuitBreaker(lambda: now)
    threshold = int_constant("MODEL_BREAKER_FAILURES")
    for idx in range(threshold):
        tripped = cb.failure(cb.begin())
        assert tripped is (idx == threshold - 1)
    assert cb.state() == "open"

    now += float_constant("MODEL_BREAKER_COOLDOWN_S") + 1.0
    assert cb.state() == "half-open"
    trial1 = cb.begin()
    assert trial1.is_trial is True
    assert trial1.admitted is True
    # Concurrent second caller sees trial already in flight.
    contender = cb.begin()
    assert contender.admitted is False
    # Cancelled first trial releases the gate so a new caller can run the trial.
    cb.release(trial1)
    trial2 = cb.begin()
    assert trial2.is_trial is True
    assert trial2.admitted is True
    assert cb.success(trial2) is True
    assert cb.state() == "closed"


def test_breaker_zero_arg_admin_calls_work_during_half_open_trial() -> None:
    now = 100.0
    cb = CircuitBreaker(lambda: now)
    threshold = int_constant("MODEL_BREAKER_FAILURES")
    for idx in range(threshold):
        assert cb.failure() is (idx == threshold - 1)
    assert cb.state() == "open"

    now += float_constant("MODEL_BREAKER_COOLDOWN_S") + 1.0
    trial = cb.begin()
    assert trial.is_trial is True
    # Zero-arg admin success closes the breaker and clears the in-flight trial.
    assert cb.success() is True
    assert cb.state() == "closed"
    # Stale trial ticket from before admin success cannot re-open or corrupt state.
    assert cb.failure(trial) is False
    assert cb.state() == "closed"


def test_breaker_allow_open_records_recovery_for_forced_fallback() -> None:
    now = 100.0
    cb = CircuitBreaker(lambda: now)
    threshold = int_constant("MODEL_BREAKER_FAILURES")
    for _ in range(threshold):
        cb.failure(cb.begin())
    assert cb.state() == "open"

    forced = cb.begin(allow_open=True)
    assert forced.admitted is True
    assert cb.success(forced) is True
    assert cb.state() == "closed"


def test_breaker_concurrent_failure_storm_in_closed_state_opens_breaker() -> None:
    now = 100.0
    cb = CircuitBreaker(lambda: now)
    threshold = int_constant("MODEL_BREAKER_FAILURES")
    # Multiple concurrent requests all acquire tickets in closed generation 0.
    tickets = [cb.begin() for _ in range(threshold + 3)]
    results = [cb.failure(t) for t in tickets]
    assert cb.state() == "open"
    assert results[:threshold] == [False] * (threshold - 1) + [True]
    # Trailing failures from the pre-open generation are ignored once breaker opens.
    assert results[threshold:] == [False, False, False]


# ---------------------------------------------------------------------------
# 2. ModelContentError never trips breaker or triggers failover
# ---------------------------------------------------------------------------


class _ContentErrorModel:
    name = "primary-model"

    def __init__(self, exc: Exception) -> None:
        self._exc = exc
        self.calls = 0

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> AsyncIterator[ev.Event]:
        del messages, tools
        self.calls += 1
        raise self._exc
        yield ev.TextDelta(text="")  # pragma: no cover - makes function an async generator


class _OkModel:
    name = "backup-model"

    def __init__(self) -> None:
        self.calls = 0

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> AsyncIterator[ev.Event]:
        del messages, tools
        self.calls += 1
        yield ev.TextDelta(text="backup-ok")


def test_model_content_error_does_not_failover_or_trip_breaker() -> None:
    err = ModelContentError(400, "blocked by safety filter")
    assert is_endpoint_failure(err) is False
    assert is_failover_error(err) is False

    primary = _ContentErrorModel(err)
    backup = _OkModel()
    pool = ModelPool(
        {
            "p": ModelNodeConfig(name="p", base_url="http://127.0.0.1:8080/v1", model="m1"),
            "b": ModelNodeConfig(name="b", base_url="http://127.0.0.1:8081/v1", model="m2"),
        },
        RoleRouting(lead="p"),
        fallback_order=["b"],
        instances={"p": primary, "b": backup},
    )

    async def _run() -> None:
        with pytest.raises(ModelContentError, match="safety filter"):
            async for _ in pool.stream_role("lead", [{"role": "user", "content": "hi"}], []):
                pass

    asyncio.run(_run())
    assert primary.calls == 1
    assert backup.calls == 0
    assert pool.breaker("p").state() == "closed"


# ---------------------------------------------------------------------------
# 3. HTTP semaphore released across retry sleep + task-local connect budget
# ---------------------------------------------------------------------------


def test_http_semaphore_released_during_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    release_sleep = asyncio.Event()
    entered_sleep = asyncio.Event()
    req_b_completed = False
    calls = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls, req_b_completed
        payload = json.loads(request.content.decode("utf-8"))
        user_msg = str(payload["messages"][0]["content"])
        if user_msg == "req-a":
            calls += 1
            if calls == 1:
                return httpx.Response(503, text="overloaded", request=request)
            body = 'data: {"choices":[{"delta":{"content":"a-ok"}}]}\n\ndata: [DONE]\n\n'
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"}, request=request)
        req_b_completed = True
        body = 'data: {"choices":[{"delta":{"content":"b-ok"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"}, request=request)

    async def _fake_sleep(delay: float) -> None:
        del delay
        entered_sleep.set()
        await release_sleep.wait()

    monkeypatch.setattr("penna.model.client.asyncio.sleep", _fake_sleep)

    async def _run() -> None:
        model = OpenAIModel(
            base_url="http://127.0.0.1:9999/v1",
            api_key="local",
            model="test-model",
            max_concurrency=1,
            transport=httpx.MockTransport(_handler),
        )
        try:
            async def _drain(label: str) -> str:
                chunks: list[str] = []
                async for event in model.stream([{"role": "user", "content": label}], []):
                    if isinstance(event, ev.TextDelta):
                        chunks.append(event.text)
                return "".join(chunks)

            task_a = asyncio.create_task(_drain("req-a"))
            await asyncio.wait_for(entered_sleep.wait(), timeout=2.0)
            # While req-a is sleeping in retry backoff, the 1-slot HTTP semaphore must be free.
            assert model.endpoint.semaphore.active == 0
            out_b = await asyncio.wait_for(_drain("req-b"), timeout=2.0)
            assert out_b == "b-ok"
            assert req_b_completed is True
            release_sleep.set()
            out_a = await asyncio.wait_for(task_a, timeout=2.0)
            assert out_a == "a-ok"
        finally:
            await model.aclose()

    asyncio.run(_run())


def test_bind_connect_retry_budget_is_task_local_and_non_mutating() -> None:
    model = OpenAIModel(base_url="http://127.0.0.1:9998/v1", api_key="local", model="m")
    err = httpx.ConnectError("refused")
    assert model.connect_retry_budget_s is None
    with bind_connect_retry_budget(0.0):
        assert model._connect_retry_budget(err) == 0.0
        assert model.connect_retry_budget_s is None
    assert model._connect_retry_budget(err) > 0.0


def test_acquire_stream_releases_semaphore_when_resp_aclose_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _handler(request: httpx.Request) -> httpx.Response:
        body = 'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"}, request=request)

    async def _run() -> None:
        model = OpenAIModel(
            base_url="http://127.0.0.1:9997/v1",
            api_key="local",
            model="m",
            max_concurrency=1,
            transport=httpx.MockTransport(_handler),
        )
        try:
            with pytest.raises(asyncio.CancelledError):
                async with model._acquire_stream({"model": "m", "messages": [], "stream": True}) as resp:
                    async def _cancel_close() -> None:
                        raise asyncio.CancelledError

                    monkeypatch.setattr(resp, "aclose", _cancel_close)
            assert model.endpoint.semaphore.active == 0
        finally:
            await model.aclose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Endpoint.refresh_live_slots watermark ABA race & keyword-only timeout_s
# ---------------------------------------------------------------------------


def test_endpoint_refresh_live_slots_watermark_prevents_aba_race() -> None:
    ep = Endpoint()
    ep.semaphore.set_limit(2)
    ep.subagent_semaphore.set_limit(2)
    r_a = ep.reserve()
    probe_started = asyncio.Event()
    allow_probe_return = asyncio.Event()
    received_timeout: list[float] = []

    async def _probe(*, timeout_s: float = 0.3) -> tuple[int | None, bool]:
        received_timeout.append(timeout_s)
        probe_started.set()
        await allow_probe_return.wait()
        # Server reports 1 idle slot (from before r_b existed, while r_a was active); unsupported=False.
        return 1, False

    async def _run() -> None:
        task = asyncio.create_task(ep.refresh_live_slots(_probe, ttl_s=5.0, timeout_s=1.5))
        await asyncio.wait_for(probe_started.wait(), timeout=2.0)
        # ABA sequence during in-flight probe: r_a releases, r_b acquires a fresh reservation.
        r_a.release()
        r_b = ep.reserve()
        allow_probe_return.set()
        idle = await asyncio.wait_for(task, timeout=2.0)
        assert idle == 1
        assert received_timeout == [1.5]
        # Only r_b post-dates probe_watermark, so reserved_since_snapshot must be 1 and free bg slots 0.
        assert ep.slots_cache.reserved_since_snapshot == 1
        assert ep.free_slots_for_bg(shared_with_lead=False) == 0
        r_b.release()
        assert ep.slots_cache.reserved_since_snapshot == 0
        assert ep.free_slots_for_bg(shared_with_lead=False) == 1

    asyncio.run(_run())


def test_endpoint_key_normalizes_loopback_and_default_ports_preserving_path() -> None:
    assert endpoint_key("http://localhost:80/v1/") == endpoint_key("http://127.0.0.1/v1")
    assert endpoint_key("https://api.example.com:443/custom/v1") == endpoint_key("https://api.example.com/custom/v1/")
    assert endpoint_key("http://127.0.0.1:8080/a") != endpoint_key("http://127.0.0.1:8080/b")


def test_clear_slots_cache_preserves_monotonic_reservation_ids() -> None:
    ep = Endpoint()
    ep.semaphore.set_limit(2)
    ep.subagent_semaphore.set_limit(2)
    r1 = ep.reserve()
    ep.clear_slots_cache()
    r2 = ep.reserve()

    # Simulate snapshot taken right before r2 (watermark before r2)
    ep.slots_cache.server_free = 1
    ep.slots_cache.fetched_at = 1_000_000_000.0
    ep.slots_cache.snapshot_reservation_watermark = r1._reservation_id
    assert r2._reservation_id > r1._reservation_id
    assert ep.slots_cache.reserved_since_snapshot == 1
    assert ep.free_slots_for_bg(shared_with_lead=False, now=1_000_000_000.0) == 0
    # Releasing pre-clear r1 must NEVER collide with or discard post-clear r2.
    r1.release()
    assert ep.slots_cache.reserved_since_snapshot == 1
    assert ep.free_slots_for_bg(shared_with_lead=False, now=1_000_000_000.0) == 0
    r2.release()
    assert ep.slots_cache.reserved_since_snapshot == 0


# ---------------------------------------------------------------------------
# 5. EndpointScheduler per-endpoint generation isolation & read-only is_busy
# ---------------------------------------------------------------------------


def test_scheduler_per_endpoint_generation_and_monotonic_global_advance() -> None:
    sched = EndpointScheduler()
    assert sched.generation == 0
    assert sched.generation_for("ep_a") == 0
    assert sched.generation_for("ep_b") == 0

    g1 = sched.advance_generation(["ep_a"])
    assert g1 == 1
    assert sched.generation == 1
    assert sched.generation_for("ep_a") == 1
    assert sched.generation_for("ep_b") == 0

    # Advancing a different endpoint must return 2 (not stale 1).
    g2 = sched.advance_generation(["ep_b"])
    assert g2 == 2
    assert sched.generation == 2
    assert sched.generation_for("ep_a") == 1
    assert sched.generation_for("ep_b") == 2

    # Global advance moves both endpoints and global generation to 3.
    g3 = sched.advance_generation()
    assert g3 == 3
    assert sched.generation == 3
    assert sched.generation_for("ep_a") == 3
    assert sched.generation_for("ep_b") == 3


def test_scheduler_is_busy_is_strictly_read_only() -> None:
    sched = EndpointScheduler()

    async def _run() -> None:
        async with sched.acquire("ep_ro", capacity=2, priority=Priority.P1):
            q = sched._queues[(0, "ep_ro")]
            assert q.capacity == 2
            # Calling is_busy with a different capacity hint must not mutate queue.capacity.
            assert sched.is_busy("ep_ro", priority=Priority.P0, capacity=1) is False
            assert q.capacity == 2

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. TaskLease maybe_yield non-deadlock & human_wait P0 default vs override
# ---------------------------------------------------------------------------


def test_task_lease_maybe_yield_and_human_wait_priority_contract() -> None:
    async def _run() -> None:
        sched = EndpointScheduler(kv_hot_window_s=0.0)
        order: list[str] = []

        # Part A: human_wait() defaults to P0 even for a P2 lease, beating a queued P1 waiter.
        p1_waiting = asyncio.Event()
        release_p0_blocker = asyncio.Event()

        async with sched.acquire("ep_hw", capacity=1, priority=Priority.P2, task_id="bg") as bg_lease:
            async def _p1_waiter() -> None:
                p1_waiting.set()
                async with sched.acquire("ep_hw", capacity=1, priority=Priority.P1, task_id="sync"):
                    order.append("p1")

            async def _blocker() -> None:
                async with sched.acquire("ep_hw", capacity=1, priority=Priority.P0, task_id="blk"):
                    await release_p0_blocker.wait()

            async with bg_lease.human_wait(grace_s=0.0):
                blk_task = asyncio.create_task(_blocker())
                await asyncio.sleep(0)
                p1_task = asyncio.create_task(_p1_waiter())
                await p1_waiting.wait()
                await asyncio.sleep(0)
                # Exiting human_wait enqueues bg_lease at default P0 before releasing blk.
                async def _unblock() -> None:
                    await asyncio.sleep(0.02)
                    release_p0_blocker.set()

                unblock_task = asyncio.create_task(_unblock())
            order.append("bg-reacquired-p0")
            await unblock_task
            await blk_task
        await p1_task
        assert order == ["bg-reacquired-p0", "p1"]

        # Part B: explicit reacquire_priority=Priority.P2 yields to a queued P1 waiter.
        order.clear()
        release_blocker2 = asyncio.Event()
        async with sched.acquire("ep_hw2", capacity=1, priority=Priority.P2, task_id="bg2") as bg_lease2:
            async def _blocker2() -> None:
                async with sched.acquire("ep_hw2", capacity=1, priority=Priority.P0, task_id="blk2"):
                    await release_blocker2.wait()

            async def _p1_waiter2() -> None:
                async with sched.acquire("ep_hw2", capacity=1, priority=Priority.P1, task_id="sync2"):
                    order.append("p1-first")

            async with bg_lease2.human_wait(grace_s=0.0, reacquire_priority=Priority.P2):
                blk_task2 = asyncio.create_task(_blocker2())
                await asyncio.sleep(0)
                p1_task2 = asyncio.create_task(_p1_waiter2())
                await asyncio.sleep(0)

                async def _unblock2() -> None:
                    await asyncio.sleep(0.02)
                    release_blocker2.set()

                unblock_task2 = asyncio.create_task(_unblock2())
            order.append("bg2-after-p1")
            await unblock_task2
            await blk_task2
            await p1_task2
        assert order == ["p1-first", "bg2-after-p1"]

    asyncio.run(_run())


def test_task_lease_maybe_yield_survives_generation_advance() -> None:
    async def _run() -> None:
        sched = EndpointScheduler(kv_hot_window_s=0.0)
        order: list[str] = []
        p0_entered = asyncio.Event()

        async with sched.acquire("ep_yield", capacity=1, priority=Priority.P2, task_id="bg") as bg_lease:
            async def _p0_waiter() -> None:
                async with sched.acquire("ep_yield", capacity=1, priority=Priority.P0, task_id="lead"):
                    p0_entered.set()
                    order.append("p0")

            p0_task = asyncio.create_task(_p0_waiter())
            await asyncio.sleep(0)
            # Advance generation for ep_yield before maybe_yield so bg_lease must re-acquire on new generation.
            new_gen = sched.advance_generation(["ep_yield"])
            assert bg_lease.yield_requested is True
            yielded = await asyncio.wait_for(bg_lease.maybe_yield(), timeout=2.0)
            assert yielded is True
            assert bg_lease.generation == new_gen
            assert bg_lease.holding_slot is True
            await asyncio.wait_for(p0_task, timeout=2.0)
            assert p0_entered.is_set()
            order.append("bg-resumed")

        assert order == ["p0", "bg-resumed"]

    asyncio.run(_run())


def test_task_lease_cross_generation_yield_and_reacquire_preserve_new_capacity() -> None:
    async def _run() -> None:
        sched = EndpointScheduler(kv_hot_window_s=0.0)

        # Part A: Shrink 4 -> 1 across generation advance. Old-gen lease calling maybe_yield()
        # must NOT overwrite new-gen queue capacity back to 4 or wake waiting tasks into oversell.
        async with sched.acquire("ep_shrink", capacity=4, priority=Priority.P2, task_id="old_bg") as old_bg:
            new_gen = sched.advance_generation(["ep_shrink"])
            async with sched.acquire("ep_shrink", capacity=1, priority=Priority.P0, task_id="new_lead"):
                new_q = sched._queues[(new_gen, "ep_shrink")]
                assert new_q.capacity == 1
                old_bg.yield_requested = True
                yield_task = asyncio.create_task(old_bg.maybe_yield())
                await asyncio.sleep(0.02)
                # New queue must stay at capacity 1 (not overwritten to 4) and old_bg must wait.
                assert new_q.capacity == 1
                assert yield_task.done() is False
            # Once new_lead releases, old_bg acquires on new_q with synced capacity == 1.
            # Note: on capacity=1, P2 can acquire when queue is idle.
            yielded = await asyncio.wait_for(yield_task, timeout=2.0)
            assert yielded is True
            assert old_bg.generation == new_gen
            assert old_bg.capacity == 1
            assert new_q.capacity == 1

        # Part B: Expand 1 -> 4 across generation advance. Old-gen lease exiting human_wait()
        # must NOT shrink new-gen queue capacity back to 1 or block behind another active lease.
        async with sched.acquire("ep_expand", capacity=1, priority=Priority.P0, task_id="old_lead") as old_lead:
            async with old_lead.human_wait(grace_s=0.0):
                exp_gen = sched.advance_generation(["ep_expand"])
                holder_ready = asyncio.Event()
                release_holder = asyncio.Event()

                async def _holder() -> None:
                    async with sched.acquire("ep_expand", capacity=4, priority=Priority.P0, task_id="new_lead"):
                        holder_ready.set()
                        await release_holder.wait()

                holder_task = asyncio.create_task(_holder())
                await asyncio.wait_for(holder_ready.wait(), timeout=2.0)
                exp_q = sched._queues[(exp_gen, "ep_expand")]
                assert exp_q.capacity == 4
            # Exiting human_wait must immediately re-acquire one of the 3 free slots on exp_q!
            assert old_lead.generation == exp_gen
            assert old_lead.capacity == 4
            assert exp_q.capacity == 4
            release_holder.set()
            await asyncio.wait_for(holder_task, timeout=2.0)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. ModelPool open-fallback connect retry budget, lease release on sleep, FailoverModel unwrap
# ---------------------------------------------------------------------------


def test_pool_open_fallback_preserves_connect_retry_budget_on_sole_usable_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("transient connect refused", request=request)
        body = 'data: {"choices":[{"delta":{"content":"recovered"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"}, request=request)

    async def _noop_sleep(delay: float) -> None:
        del delay

    monkeypatch.setattr("penna.model.client.asyncio.sleep", _noop_sleep)

    async def _run() -> None:
        primary = OpenAIModel(
            base_url="http://127.0.0.1:9911/v1",
            api_key="local",
            model="m-primary",
            transport=httpx.MockTransport(_handler),
        )
        backup = OpenAIModel(
            base_url="http://127.0.0.1:9912/v1",
            api_key="local",
            model="m-backup",
            transport=httpx.MockTransport(_handler),
        )
        pool = ModelPool(
            {
                "primary": ModelNodeConfig(name="primary", base_url="http://127.0.0.1:9911/v1", model="m-primary"),
                "backup": ModelNodeConfig(name="backup", base_url="http://127.0.0.1:9912/v1", model="m-backup"),
            },
            RoleRouting(lead="primary"),
            fallback_order=["backup"],
            instances={"primary": primary, "backup": backup},
        )
        # Trip backup breaker so only primary is usable (len(chain) == 1).
        br_backup = pool.breaker("backup")
        for _ in range(3):
            br_backup.failure()
        assert br_backup.usable() is False

        try:
            chunks: list[str] = []
            async for event in pool.stream_role("lead", [{"role": "user", "content": "hi"}], []):
                if isinstance(event, ev.TextDelta):
                    chunks.append(event.text)
            assert "".join(chunks) == "recovered"
            # Primary must have retried the ConnectError via its connect retry budget instead of failing fast at 0.0.
            assert attempts == 2
            assert primary.connect_retry_budget_s is None
        finally:
            await pool.aclose()

    asyncio.run(_run())


def test_pool_sleep_releases_active_scheduler_lease_and_node_of_unwraps_failover() -> None:
    class _FlakyModel:
        name = "flaky"
        base_url = "http://127.0.0.1:9913/v1"
        dialect = DIALECTS["llamacpp"]

        def __init__(self) -> None:
            self.calls = 0

        async def stream(
            self,
            messages: list[dict[str, object]],
            tools: list[dict[str, object]],
        ) -> AsyncIterator[ev.Event]:
            del messages, tools
            self.calls += 1
            if self.calls == 1:
                raise ModelHTTPError(503, "busy")
            yield ev.TextDelta(text="ok")

    flaky = _FlakyModel()
    pool = ModelPool(
        {"n1": ModelNodeConfig(name="n1", base_url="http://127.0.0.1:9913/v1", model="flaky", engine="llamacpp")},
        RoleRouting(lead="n1"),
        instances={"n1": flaky},
    )
    wrapped = pool.failover(pool.for_role("lead"), role="lead")
    assert pool.node_of(wrapped) == "n1"

    holding_during_sleep: list[bool] = []
    target_key, target_cap, target_iso = pool.scheduler_target_for(flaky)
    assert target_iso is False

    async def _run() -> None:
        async with pool.scheduler.acquire(target_key, capacity=target_cap, priority=Priority.P2, task_id="t1") as lease:
            async def _spy_sleep(delay: float) -> None:
                del delay
                holding_during_sleep.append(lease.holding_slot)

            pool.sleep = _spy_sleep
            with bind_current_task_lease(lease):
                out: list[str] = []
                async for event in pool.stream_role("lead", [{"role": "user", "content": "hi"}], []):
                    if isinstance(event, ev.TextDelta):
                        out.append(event.text)
                assert "".join(out) == "ok"
                assert lease.holding_slot is True

    asyncio.run(_run())
    assert holding_during_sleep == [False]


def test_pool_reload_from_settings_reloads_role_sampling() -> None:
    pool = ModelPool(
        {"n1": ModelNodeConfig(name="n1", base_url="http://127.0.0.1:9914/v1", model="m")},
        RoleRouting(lead="n1"),
    )
    lead_before = pool.for_role("lead")
    assert getattr(lead_before, "overrides", Sampling()).top_p is None

    settings = Settings(
        nodes={"n1": {"base_url": "http://127.0.0.1:9914/v1", "model": "m"}},
        routing={"lead": "n1"},
        role_sampling={"lead": {"top_p": 0.75}},
    )
    changes = pool.reload_from_settings(settings)
    assert any("角色取樣" in c for c in changes)
    lead_after = pool.for_role("lead")
    assert getattr(lead_after, "overrides", Sampling()).top_p == 0.75


def test_pool_stream_chain_does_not_leak_connect_budget_contextvar_across_yield() -> None:
    class _TwoEventModel:
        name = "m"

        async def stream(
            self,
            messages: list[dict[str, object]],
            tools: list[dict[str, object]],
        ) -> AsyncIterator[ev.Event]:
            del messages, tools
            assert _CONNECT_RETRY_BUDGET_OVERRIDE.get() == 0.0
            yield ev.TextDelta(text="chunk1")
            yield ev.TextDelta(text="chunk2")

    pool = ModelPool(
        {
            "p": ModelNodeConfig(name="p", base_url="http://127.0.0.1:9915/v1", model="m1"),
            "b": ModelNodeConfig(name="b", base_url="http://127.0.0.1:9916/v1", model="m2"),
        },
        RoleRouting(lead="p"),
        fallback_order=["b"],
        instances={"p": _TwoEventModel(), "b": _OkModel()},
    )

    async def _run() -> None:
        observed_in_caller: list[float | None] = []
        stream = pool.stream_role("lead", [{"role": "user", "content": "hi"}], [])
        async for event in stream:
            if isinstance(event, ev.TextDelta):
                observed_in_caller.append(_CONNECT_RETRY_BUDGET_OVERRIDE.get())
                break
        # Even after early break before exhausting/closing the generator, ContextVar must not leak.
        assert observed_in_caller == [None]
        assert _CONNECT_RETRY_BUDGET_OVERRIDE.get() is None
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            await aclose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. Capabilities, Sampling, Pricing, and Structured JSON deduplication
# ---------------------------------------------------------------------------


def test_capabilities_delegates_to_provider_classmethods() -> None:
    assert capabilities_for_node("anthropic", model_name="claude-opus-4-6").supported_decoding_params == (
        AnthropicModel.capabilities_for("claude-opus-4-6")[0]
    )
    assert capabilities_for_node("gemini", model_name="gemini-3.8-flash").effort_levels == (
        GeminiModel.capabilities_for("gemini-3.8-flash")[1]
    )
    assert capabilities_for_node("codex", model_name="gpt-6.2-sol").supported_decoding_params == (
        CodexModel.capabilities_for("gpt-6.2-sol")[0]
    )


def test_sampling_deep_merges_extra_body_and_blocks_provider_reserved_keys() -> None:
    base = Sampling(extra_body={"reasoning": {"summary": "auto"}, "custom": 1})
    override = Sampling(extra_body={"reasoning": {"effort": "high"}})
    merged = override.over(base)
    assert merged.extra_body == {"reasoning": {"summary": "auto", "effort": "high"}, "custom": 1}
    assert base.extra_body == {"reasoning": {"summary": "auto"}, "custom": 1}

    cleaned = sanitize_extra_body({"input": "evil", "contents": [], "messages": [], "seed": 42, "ok": True})
    assert cleaned == {"seed": 42, "ok": True}


def test_pricing_prefers_local_markers_and_prices_claude_opus_4_6_to_4_8() -> None:
    assert lookup_pricing("qwen3-coder-q4_k_m.gguf") is None
    assert estimate_cost_usd("qwen3-coder-q4_k_m.gguf", 1000, 1000) == 0.0
    assert "local" in format_rate_per_mtok("ollama/llama-3.3")

    for model_name in ("claude-opus-4-6", "claude-opus-4-7", "claude-opus-4-8"):
        price = lookup_pricing(model_name)
        assert price is not None
        assert (price.input_per_mtok, price.output_per_mtok) == (5.0, 25.0)


def test_extract_structured_json_delegates_to_extract_json_value() -> None:
    assert extract_structured_json('Here:\n```json\n{"k": [1, 2,],}\n```') == {"k": [1, 2]}
    assert extract_structured_json(json.dumps('{"nested": true}')) == {"nested": True}
    with pytest.raises(ValueError):
        extract_structured_json("plain text only")
