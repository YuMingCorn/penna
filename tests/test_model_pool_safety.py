"""Regression tests for CircuitBreaker generation tokens, atomic reload, and snapshot dispatch."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

import penna.model.pool as pool_mod
from penna.config.defaults import set_constant_overrides
from penna.context.settings import Settings
from penna.model.breaker import BreakerTicket, CircuitBreaker
from penna.model.client import ModelHTTPError, OpenAIModel
from penna.model.dispatch import build_dispatch_snapshot
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.model.providers import make_model
from penna.utils import events as ev


def _sse_response(text: str) -> httpx.Response:
    chunk = {
        "id": "chatcmpl-test",
        "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}],
    }
    end_chunk = {
        "id": "chatcmpl-test",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
    }
    body = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(end_chunk)}\n\ndata: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode("utf-8"))


def _make_node(
    name: str,
    url: str,
    *,
    tier: str = "tier1",
    max_concurrency: int = 2,
    context_tokens: int = 32768,
) -> ModelNodeConfig:
    return ModelNodeConfig(
        name=name,
        base_url=url,
        model=f"model-{name}",
        api_key="local",
        max_concurrency=max_concurrency,
        context_tokens=context_tokens,
        tier=tier,
    )


def _open_half_open_breaker(clock: list[float]) -> CircuitBreaker:
    set_constant_overrides({"MODEL_BREAKER_FAILURES": 1, "MODEL_BREAKER_COOLDOWN_S": 10.0})
    cb = CircuitBreaker(lambda: clock[0])
    assert cb.failure() is True
    assert cb.state() == "open"
    clock[0] += 10.0
    assert cb.state() == "half-open"
    return cb


def test_breaker_overlapping_begin_ignores_none_token() -> None:
    try:
        clock = [0.0]
        cb = _open_half_open_breaker(clock)

        t1 = cb.begin()
        assert isinstance(t1, BreakerTicket)
        assert t1.admitted is True
        assert t1.is_trial is True
        assert cb.trial_in_flight is True
        assert cb.usable() is False

        t2 = cb.begin()
        assert isinstance(t2, BreakerTicket)
        assert t2.admitted is False
        assert t2.is_trial is False

        cb.release(t2)
        assert cb.trial_in_flight is True
        assert cb.failure(t2) is False
        assert cb.state() == "half-open"
        assert cb.trial_in_flight is True
        assert cb.success(t2) is False
        assert cb.state() == "half-open"
        assert cb.trial_in_flight is True

        assert cb.success(t1) is True
        assert cb.state() == "closed"
        assert cb.trial_in_flight is False
    finally:
        set_constant_overrides({})


def test_breaker_stale_generation_token_cannot_corrupt_newer_trial() -> None:
    try:
        clock = [0.0]
        cb = _open_half_open_breaker(clock)

        t1 = cb.begin()
        assert isinstance(t1, BreakerTicket)
        assert t1.admitted is True
        assert t1.is_trial is True
        cb.release(t1)
        assert cb.trial_in_flight is False

        t2 = cb.begin()
        assert isinstance(t2, BreakerTicket)
        assert t2.admitted is True
        assert t2.is_trial is True
        assert t2.generation > t1.generation

        cb.release(t1)
        assert cb.trial_in_flight is True
        assert cb.failure(t1) is False
        assert cb.state() == "half-open"
        assert cb.trial_in_flight is True
        assert cb.success(t1) is False
        assert cb.state() == "half-open"
        assert cb.trial_in_flight is True

        assert cb.failure(t2) is False
        assert cb.state() == "open"
        assert cb.trial_in_flight is False

        clock[0] += 10.0
        assert cb.state() == "half-open"
        t3 = cb.begin()
        assert isinstance(t3, BreakerTicket)
        assert t3.admitted is True
        assert t3.is_trial is True
        assert t3.generation > t2.generation
        assert cb.success(t1) is False
        assert cb.success(t2) is False
        assert cb.state() == "half-open"
        assert cb.trial_in_flight is True

        assert cb.success(t3) is True
        assert cb.state() == "closed"
        assert cb.trial_in_flight is False
    finally:
        set_constant_overrides({})


def test_stream_chain_secondary_half_open_failure_preserves_active_probe() -> None:
    async def run() -> None:
        clock = [0.0]
        probe_entered = asyncio.Event()
        release_probe = asyncio.Event()
        calls = 0

        async def handler(_request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                probe_entered.set()
                await release_probe.wait()
                return _sse_response("recovered")
            return httpx.Response(503, json={"error": "still down"})

        transport = httpx.MockTransport(handler)
        model = make_model(
            "openai",
            base_url="http://127.0.0.1:9101/v1",
            api_key="local",
            model="m1",
            transport=transport,
        )
        cfg = _make_node("primary", "http://127.0.0.1:9101/v1")
        pool = ModelPool({"primary": cfg}, RoleRouting(lead="primary"), instances={"primary": model}, clock=lambda: clock[0])
        pool.stream_retries = 0
        br = pool.breaker("primary")
        assert br.failure() is True
        clock[0] += 10.0
        assert br.state() == "half-open"

        async def consume(stream_iter: object) -> list[ev.Event]:
            assert hasattr(stream_iter, "__aiter__")
            out: list[ev.Event] = []
            async for item in stream_iter:
                out.append(item)
            return out

        probe_task = asyncio.create_task(consume(pool.stream_role("lead", [{"role": "user", "content": "hi"}], [])))
        await probe_entered.wait()
        assert br.trial_in_flight is True

        with pytest.raises(ModelHTTPError):
            await consume(pool.stream_role("lead", [{"role": "user", "content": "second"}], []))

        # Secondary stream had token=None, so its 503 must not clear or reopen the active probe.
        assert br.state() == "half-open"
        assert br.trial_in_flight is True

        release_probe.set()
        events = await probe_task
        assert any(isinstance(e, ev.Notice) and "已恢復" in e.text for e in events)
        assert br.state() == "closed"
        assert br.trial_in_flight is False

    set_constant_overrides({"MODEL_BREAKER_FAILURES": 1, "MODEL_BREAKER_COOLDOWN_S": 10.0})
    try:
        asyncio.run(run())
    finally:
        set_constant_overrides({})


def test_reload_from_settings_rolls_back_cleanly_on_build_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg1 = _make_node("n1", "http://127.0.0.1:9201/v1", max_concurrency=2)
    cfg2 = _make_node("n2", "http://127.0.0.1:9202/v1", max_concurrency=2)
    pool = ModelPool(
        {"n1": cfg1, "n2": cfg2},
        RoleRouting(lead="n1", subagent="n2"),
        fallback_order=["n2"],
        global_concurrency=4,
    )
    orig_n1_model = pool.models["n1"]
    orig_n2_model = pool.models["n2"]
    assert isinstance(orig_n1_model, OpenAIModel)
    assert isinstance(orig_n2_model, OpenAIModel)
    orig_n1_members = list(orig_n1_model.endpoint.members)
    orig_n2_members = list(orig_n2_model.endpoint.members)
    orig_configs = dict(pool.configs)
    orig_routing = pool.routing.to_dict()
    orig_fallback = list(pool.fallback_order)
    orig_errors = list(pool.errors)
    orig_warnings = list(pool.warnings)
    orig_n2_breaker = pool.breaker("n2")
    orig_lead_view = pool.role_model("lead", "n1")

    slot_events = 0

    def _on_slots() -> None:
        nonlocal slot_events
        slot_events += 1

    pool.add_slot_listener(_on_slots)

    orig_make_model = pool_mod.make_model
    built_urls: list[str] = []

    def _failing_make_model(provider: str, **kwargs: object) -> OpenAIModel:
        base_url = str(kwargs.get("base_url", ""))
        built_urls.append(base_url)
        if "9203" in base_url:
            raise RuntimeError("boom building n3")
        return orig_make_model(provider, **kwargs)

    monkeypatch.setattr(pool_mod, "make_model", _failing_make_model)

    settings = Settings(
        nodes={
            "n1": {"base_url": "http://127.0.0.1:9201/v1", "model": "model-n1-updated", "max_concurrency": 5},
            "n3": {"base_url": "http://127.0.0.1:9203/v1", "model": "model-n3", "max_concurrency": 3},
        },
        routing={"lead": "n3", "subagent": "n1"},
        fallback_order=["n1"],
    )

    with pytest.raises(RuntimeError, match="boom building n3"):
        pool.reload_from_settings(settings, global_concurrency=9)

    assert len(built_urls) == 2
    assert pool.configs == orig_configs
    assert pool.models["n1"] is orig_n1_model
    assert pool.models["n2"] is orig_n2_model
    assert set(pool.models) == {"n1", "n2"}
    assert pool.routing.to_dict() == orig_routing
    assert pool.fallback_order == orig_fallback
    assert pool.global_concurrency == 4
    assert pool.breaker("n2") is orig_n2_breaker
    assert pool.role_model("lead", "n1") is orig_lead_view
    assert pool.errors == orig_errors
    assert pool.warnings == orig_warnings
    assert orig_n1_model.endpoint.members == orig_n1_members
    assert orig_n2_model.endpoint.members == orig_n2_members
    assert slot_events == 0


def test_reload_from_settings_notifies_slot_listeners_once() -> None:
    cfg1 = _make_node("n1", "http://127.0.0.1:9211/v1", max_concurrency=2)
    pool = ModelPool({"n1": cfg1}, RoleRouting(lead="n1"))
    slot_events = 0

    def _on_slots() -> None:
        nonlocal slot_events
        slot_events += 1

    pool.add_slot_listener(_on_slots)
    settings = Settings(
        nodes={
            "n2": {"base_url": "http://127.0.0.1:9212/v1", "model": "m2", "max_concurrency": 2},
            "n3": {"base_url": "http://127.0.0.1:9213/v1", "model": "m3", "max_concurrency": 3},
        },
        routing={"lead": "n2"},
        fallback_order=["n3"],
    )

    changes = pool.reload_from_settings(settings, global_concurrency=6)
    assert changes
    assert set(pool.models) == {"n2", "n3"}
    assert pool.routing.lead == "n2"
    assert pool.fallback_order == ["n3"]
    assert pool.global_concurrency == 6
    assert slot_events == 1


def test_add_node_rolls_back_on_build_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg1 = _make_node("n1", "http://127.0.0.1:9221/v1", max_concurrency=2)
    pool = ModelPool({"n1": cfg1}, RoleRouting(lead="n1"))
    orig_model = pool.models["n1"]
    orig_cfg = pool.configs["n1"]
    orig_view = pool.role_model("lead", "n1")
    slot_events = 0

    def _on_slots() -> None:
        nonlocal slot_events
        slot_events += 1

    pool.add_slot_listener(_on_slots)

    def _boom(*_args: object, **_kwargs: object) -> OpenAIModel:
        raise RuntimeError("boom add_node")

    monkeypatch.setattr(pool_mod, "make_model", _boom)

    with pytest.raises(RuntimeError, match="boom add_node"):
        pool.add_node(_make_node("n1", "http://127.0.0.1:9221/v1", max_concurrency=6))

    assert pool.models["n1"] is orig_model
    assert pool.configs["n1"] == orig_cfg
    assert pool.role_model("lead", "n1") is orig_view
    assert slot_events == 0


def test_dispatch_auxiliary_reserves_slots_and_preview_does_not_consume() -> None:
    nodes = {
        "t1_a": _make_node("t1_a", "http://127.0.0.1:9301/v1", tier="tier1"),
        "t1_b": _make_node("t1_b", "http://127.0.0.1:9302/v1", tier="tier1"),
        "t2_a": _make_node("t2_a", "http://127.0.0.1:9303/v1", tier="tier2"),
        "t2_b": _make_node("t2_b", "http://127.0.0.1:9304/v1", tier="tier2"),
    }
    pool = ModelPool(nodes, RoleRouting(lead="t1_a"))
    models: dict[str, OpenAIModel] = {}
    for idx, name in enumerate(nodes, start=1):
        model = pool.models[name]
        assert isinstance(model, OpenAIModel)
        model.endpoint.record_latency(0.05 * idx)
        models[name] = model

    decision = asyncio.run(pool.dispatch_auxiliary("memory", deferrable=True, background=True, probe_slots=False))
    assert decision is not None
    assert decision.node_name == "t1_a"
    assert decision.reservation is not None
    assert {name: m.endpoint.reserved for name, m in models.items()} == {
        "t1_a": 1,
        "t1_b": 0,
        "t2_a": 0,
        "t2_b": 0,
    }

    preview = pool.preview_auxiliary("summary", deferrable=False, background=True)
    assert preview is not None
    assert preview.node_name == "t1_a"
    assert preview.reservation is None
    assert {name: m.endpoint.reserved for name, m in models.items()} == {
        "t1_a": 1,
        "t1_b": 0,
        "t2_a": 0,
        "t2_b": 0,
    }

    decision.reservation.release()
    assert {name: m.endpoint.reserved for name, m in models.items()} == {
        "t1_a": 0,
        "t1_b": 0,
        "t2_a": 0,
        "t2_b": 0,
    }

    chosen = pool.for_subagent(background=True)
    assert getattr(chosen, "base", chosen) is models["t1_a"]
    assert {name: m.endpoint.reserved for name, m in models.items()} == {
        "t1_a": 0,
        "t1_b": 0,
        "t2_a": 0,
        "t2_b": 0,
    }


def test_dispatch_snapshot_wait_ms_uses_captured_state() -> None:
    nodes = {
        "a": _make_node("a", "http://127.0.0.1:9311/v1", tier="tier1", max_concurrency=4),
        "b": _make_node("b", "http://127.0.0.1:9312/v1", tier="tier1", max_concurrency=4),
    }
    pool = ModelPool(nodes, RoleRouting(lead="a"))
    ma = pool.models["a"]
    mb = pool.models["b"]
    assert isinstance(ma, OpenAIModel)
    assert isinstance(mb, OpenAIModel)
    ma.endpoint.record_latency(0.1)
    mb.endpoint.record_latency(0.2)

    snap = build_dispatch_snapshot(pool, background=False)
    speed_map = snap.speed_map_for(["a", "b"])
    assert speed_map is not None
    wait_a_before = snap.wait_ms("a", speed_map)

    # Mutate live endpoint reservation and latency after the snapshot was captured.
    res = ma.endpoint.reserve()
    ma.endpoint.record_latency(2.0, alpha=1.0)
    try:
        assert snap.wait_ms("a", speed_map) == wait_a_before
        assert snap.in_flight["a"] == 0
    finally:
        res.release()
