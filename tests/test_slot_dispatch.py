"""Comprehensive tests for ADR 0014: unified tier1/tier2 slot-aware overflow dispatch,
synchronous active pre-reservation, llama.cpp GET /slots short cache & degradation,
and subsystem consumers (subagent, memory, summary, recap, classifier).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from penna.context.compact import CompactionConfig
from penna.context.memory import FileMemoryStore, write_memory_checked
from penna.context.memory_extract import (
    MemoryExtractor,
    consolidate_project_store,
    resolve_extraction_route,
)
from penna.context.precompute import SidecarState, WindowTooSmallError, adapt_summary_messages, run_shards
from penna.context.recap import build_recap, dispatch_recap, pick_models
from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.model.dialect import EngineProbe, WindowFact
from penna.model.endpoint import Endpoint
from penna.model.pool import (
    MODEL_TIERS,
    VALID_ROLES,
    ModelNodeConfig,
    ModelPool,
    RoleRouting,
    normalize_tier,
)
from penna.runtime import events as ev
from penna.runtime.agent_defs import EXPLORE, GENERAL, PLAN, WORKER, builtin_agent_defs, definition_model_hint
from penna.runtime.compaction import Tokens, compact_context
from penna.runtime.loop import install_hook_runners
from tests.agent_factory import make_agent
from tests.fake import chunk, sse_transport


# ---- Helpers -----------------------------------------------------------------------------------------


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _LocalHTTPServer:
    """Minimal asyncio loopback HTTP server for testing real llama.cpp GET /slots + /props + /v1/models."""

    def __init__(self) -> None:
        self.slots_hits = 0
        self.slots_status = 200
        self.slots_payload: Any = [
            {"id": 0, "is_processing": False},
            {"id": 1, "is_processing": False},
            {"id": 2, "is_processing": True},
            {"id": 3, "is_processing": True},
        ]
        self.slots_delay_s = 0.0
        self.props_slots = 4
        self._server: asyncio.AbstractServer | None = None
        self.base_url = ""

    async def __aenter__(self) -> "_LocalHTTPServer":
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        port = sock.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}/v1"
        return self

    async def __aexit__(self, *args: Any) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=2.0)
        except Exception:
            writer.close()
            return
        first_line = raw.split(b"\r\n", 1)[0].decode("latin-1")
        parts = first_line.split(" ")
        path = parts[1] if len(parts) >= 2 else "/"

        status = 404
        body_bytes = b"{}"
        if path == "/slots":
            self.slots_hits += 1
            if self.slots_delay_s > 0:
                await asyncio.sleep(self.slots_delay_s)
            status = self.slots_status
            if isinstance(self.slots_payload, (dict, list)):
                body_bytes = json.dumps(self.slots_payload).encode("utf-8")
            else:
                body_bytes = str(self.slots_payload).encode("utf-8")
        elif path == "/v1/models":
            status = 200
            body_bytes = json.dumps({"data": [{"id": "qwen-32b"}]}).encode("utf-8")
        elif path == "/props":
            status = 200
            body_bytes = json.dumps({
                "total_slots": self.props_slots,
                "default_generation_settings": {"n_ctx": 32768},
            }).encode("utf-8")

        reason = {200: "OK", 404: "Not Found", 405: "Method Not Allowed", 500: "Error", 501: "Not Implemented"}.get(
            status, "Error"
        )
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: {len(body_bytes)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("latin-1")
        try:
            writer.write(header + body_bytes)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()


def _make_openai_node(
    name: str,
    port: int,
    *,
    tier: str = "tier1",
    slots: int = 2,
    engine: str = "generic",
    context_tokens: int = 32768,
    replies: list[Any] | None = None,
    requests: list[dict[str, Any]] | None = None,
) -> tuple[ModelNodeConfig, OpenAIModel]:
    cfg = ModelNodeConfig(
        name=name,
        base_url=f"http://127.0.0.1:{port}/v1",
        model=f"model-{name}",
        engine=engine,
        tier=tier,
        max_concurrency=slots,
        context_tokens=context_tokens,
    )
    transport = sse_transport(*(replies or [[chunk(f"ok-{name}"), chunk(finish="stop")]]), requests=requests)
    model = OpenAIModel(
        base_url=cfg.base_url,
        api_key="local",
        model=cfg.model,
        engine=cfg.engine,
        max_concurrency=slots,
        transport=transport,
    )
    return cfg, model


# ---- 1. Zero-oversell concurrency, lead_reserve, and reservation rollback ----------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("t1_slots,t2_slots,expected_t1,expected_t2", [
    (1, 2, 0, 2),
    (2, 2, 1, 2),
    (4, 2, 3, 2),
])
async def test_concurrent_burst_zero_oversell_and_lead_reserve(
    t1_slots: int, t2_slots: int, expected_t1: int, expected_t2: int
) -> None:
    c1, m1 = _make_openai_node("t1", 19101, tier="tier1", slots=t1_slots)
    c2, m2 = _make_openai_node("t2", 19102, tier="tier2", slots=t2_slots)
    pool = ModelPool({"t1": c1, "t2": c2}, RoleRouting(lead="t1"), instances={"t1": m1, "t2": m2})
    try:
        # Launch N=10 concurrent deferrable background dispatches on the exact same event-loop tick
        decisions = await asyncio.gather(*(
            pool.dispatch_auxiliary("memory", deferrable=True, background=True, probe_slots=False)
            for _ in range(10)
        ))
        picked_t1 = [d for d in decisions if d is not None and d.node_name == "t1"]
        picked_t2 = [d for d in decisions if d is not None and d.node_name == "t2"]
        yielded = [d for d in decisions if d is None]

        assert len(picked_t1) == expected_t1
        assert len(picked_t2) == expected_t2
        assert len(yielded) == 10 - expected_t1 - expected_t2
        assert all(not d.overflowed for d in picked_t1)
        assert all(d.overflowed for d in picked_t2)
        assert m1.endpoint.reserved == expected_t1
        assert m2.endpoint.reserved == expected_t2
        # Lead reserve is strictly preserved: 0 remaining bg slots on both endpoints
        assert m1.endpoint.free_slots_for_bg(shared_with_lead=True) == 0
        assert m2.endpoint.free_slots_for_bg(shared_with_lead=False) == 0

        # Release all reservations cleanly
        for d in decisions:
            if d is not None and d.reservation is not None:
                d.reservation.release()
                d.reservation.release()  # idempotent second release
        assert m1.endpoint.reserved == 0
        assert m2.endpoint.reserved == 0
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_reservation_transfer_and_rollback_on_cancel_and_exception() -> None:
    ep = Endpoint()
    m = OpenAIModel(base_url="http://127.0.0.1:19110/v1", api_key="local", model="m", max_concurrency=2)
    ep.adopt(m)

    # 1. Pre-acquire release is idempotent and rolls back reserved & reserved_since_snapshot
    r1 = ep.reserve()
    assert ep.reserved == 1
    assert ep.slots_cache.reserved_since_snapshot == 1
    assert ep.free_slots_for_bg(shared_with_lead=True) == 0
    assert ep.free_subagent_slots(shared_with_lead=True, background=True) == 0
    r1.release()
    r1.release()
    assert ep.reserved == 0
    assert ep.slots_cache.reserved_since_snapshot == 0
    assert ep.free_slots_for_bg(shared_with_lead=True) == 1

    # 2. Transfer from reserved -> active inside hold(), and rollback on body exception
    r2 = ep.reserve()
    assert ep.reserved == 1
    with pytest.raises(RuntimeError, match="boom"):
        async with r2.hold(shared_with_lead=True, background=True):
            assert ep.reserved == 0
            assert ep.subagent_semaphore.active == 1
            assert ep.free_slots_for_bg(shared_with_lead=True) == 0
            raise RuntimeError("boom")
    assert ep.reserved == 0
    assert ep.subagent_semaphore.active == 0
    assert ep.slots_cache.reserved_since_snapshot == 0
    assert ep.free_slots_for_bg(shared_with_lead=True) == 1

    # 3. Cancellation while queued waiting to acquire semaphore rolls back reserved cleanly
    gate = asyncio.Event()
    holder_entered = asyncio.Event()

    async def holder() -> None:
        r_hold = ep.reserve()
        async with r_hold.hold(shared_with_lead=True, background=True):
            holder_entered.set()
            await gate.wait()

    t_hold = asyncio.create_task(holder())
    await holder_entered.wait()

    r_wait = ep.reserve()
    assert ep.reserved == 1

    async def waiter() -> None:
        async with r_wait.hold(shared_with_lead=True, background=True):
            pass

    t_wait = asyncio.create_task(waiter())
    await asyncio.sleep(0.02)
    t_wait.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_wait

    assert ep.reserved == 0
    assert ep.slots_cache.reserved_since_snapshot == 1  # only holder remains
    gate.set()
    await t_hold
    assert ep.reserved == 0
    assert ep.slots_cache.reserved_since_snapshot == 0
    await m.aclose()


@pytest.mark.asyncio
async def test_slot_source_badges_manual_probed_default() -> None:
    # Default (generic dialect default_concurrency)
    m_def = OpenAIModel(base_url="http://127.0.0.1:19120/v1", api_key="local", model="m")
    assert m_def.endpoint.slot_source() == (m_def.dialect.default_concurrency, "預設")
    # Probed
    m_def.apply_probe(EngineProbe(dialect="llamacpp", source="detected", slots=4, healthy=True))
    assert m_def.endpoint.slot_source() == (4, "探測")
    # Manual override
    m_man = OpenAIModel(base_url="http://127.0.0.1:19121/v1", api_key="local", model="m", max_concurrency=3)
    pool = ModelPool(
        {"a": ModelNodeConfig("a", m_def.base_url, model="m"),
         "b": ModelNodeConfig("b", m_man.base_url, model="m", max_concurrency=3)},
        RoleRouting(lead="a"),
        instances={"a": m_def, "b": m_man},
    )
    assert pool.node_slot_info("a") == (4, "探測")
    assert pool.node_slot_info("b") == (3, "手動")
    await pool.aclose()


# ---- 2. Mock HTTP /slots server: single-flight, TTL, timeout+cooldown, 404/405/501 negative cache ---


@pytest.mark.asyncio
async def test_llamacpp_slots_single_flight_ttl_and_server_free_cap() -> None:
    clock = _FakeClock(100.0)
    async with _LocalHTTPServer() as srv:
        # Server reports 4 total slots, 2 idle (2 busy by external clients) -> with lead_reserve=1 only 1 bg slot free!
        srv.slots_delay_s = 0.04
        m1 = OpenAIModel(base_url=srv.base_url, api_key="local", model="qwen-32b", engine="llamacpp", max_concurrency=4)
        c2, m2 = _make_openai_node("t2", 19130, tier="tier2", slots=3)
        pool = ModelPool(
            {"t1": ModelNodeConfig("t1", srv.base_url, model="qwen-32b", engine="llamacpp", tier="tier1", max_concurrency=4),
             "t2": c2},
            RoleRouting(lead="t1"),
            instances={"t1": m1, "t2": m2},
            clock=clock,
        )
        try:
            # Burst of 6 concurrent dispatches -> single-flight hits GET /slots ONLY ONCE
            decisions = await asyncio.gather(*(
                pool.dispatch_auxiliary("memory", deferrable=True, background=True, probe_slots=True)
                for _ in range(6)
            ))
            assert srv.slots_hits == 1
            t1_picks = [d for d in decisions if d is not None and d.node_name == "t1"]
            t2_picks = [d for d in decisions if d is not None and d.node_name == "t2"]
            # Even though local_free=3, server_free=2 with lead_reserve=1 caps tier1 to 1 bg slot!
            assert len(t1_picks) == 1
            assert len(t2_picks) == 3
            for d in decisions:
                if d is not None and d.reservation is not None:
                    d.reservation.release()

            # Within 2s TTL: reuses cached snapshot, 0 new HTTP requests
            clock.advance(1.0)
            d_cached = await pool.dispatch_auxiliary("memory", deferrable=True, background=True, probe_slots=True)
            assert d_cached is not None and d_cached.node_name == "t1"
            assert srv.slots_hits == 1
            if d_cached.reservation is not None:
                d_cached.reservation.release()

            # Past 2s TTL: probes /slots again
            clock.advance(1.5)
            d_fresh = await pool.dispatch_auxiliary("memory", deferrable=True, background=True, probe_slots=True)
            assert d_fresh is not None and d_fresh.node_name == "t1"
            assert srv.slots_hits == 2
            if d_fresh.reservation is not None:
                d_fresh.reservation.release()
        finally:
            await pool.aclose()


@pytest.mark.asyncio
async def test_llamacpp_slots_timeout_degrades_with_30s_cooldown() -> None:
    clock = _FakeClock(200.0)
    async with _LocalHTTPServer() as srv:
        srv.slots_delay_s = 0.6  # exceeds 300ms timeout
        m1 = OpenAIModel(base_url=srv.base_url, api_key="local", model="qwen-32b", engine="llamacpp", max_concurrency=2)
        pool = ModelPool(
            {"t1": ModelNodeConfig("t1", srv.base_url, model="qwen-32b", engine="llamacpp", tier="tier1", max_concurrency=2)},
            RoleRouting(lead="t1"),
            instances={"t1": m1},
            clock=clock,
        )
        try:
            # Timeout degrades cleanly to local counts (2-slot tier1 -> 1 bg slot free)
            d1 = await pool.dispatch_auxiliary("memory", deferrable=True, background=True, probe_slots=True)
            assert d1 is not None and d1.node_name == "t1"
            assert srv.slots_hits == 1
            assert m1.endpoint.slots_cache.cooldown_until > clock.now
            if d1.reservation is not None:
                d1.reservation.release()

            # During 30s cooldown: zero additional HTTP probes
            clock.advance(15.0)
            d2 = await pool.dispatch_auxiliary("memory", deferrable=True, background=True, probe_slots=True)
            assert d2 is not None and d2.node_name == "t1"
            assert srv.slots_hits == 1
            if d2.reservation is not None:
                d2.reservation.release()

            # After 30s cooldown expires, server is fast again -> probes resume
            srv.slots_delay_s = 0.0
            clock.advance(16.0)
            d3 = await pool.dispatch_auxiliary("memory", deferrable=True, background=True, probe_slots=True)
            assert d3 is not None and d3.node_name == "t1"
            assert srv.slots_hits == 2
            if d3.reservation is not None:
                d3.reservation.release()
        finally:
            await pool.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [404, 405, 501])
async def test_llamacpp_slots_negative_cache_and_reset_on_explicit_probe(status_code: int) -> None:
    clock = _FakeClock(300.0)
    async with _LocalHTTPServer() as srv:
        srv.slots_status = status_code
        m1 = OpenAIModel(base_url=srv.base_url, api_key="local", model="qwen-32b", engine="llamacpp", max_concurrency=2)
        pool = ModelPool(
            {"t1": ModelNodeConfig("t1", srv.base_url, model="qwen-32b", engine="llamacpp", tier="tier1", max_concurrency=2)},
            RoleRouting(lead="t1"),
            instances={"t1": m1},
            clock=clock,
        )
        try:
            d1 = await pool.dispatch_auxiliary("memory", deferrable=True, background=True, probe_slots=True)
            assert d1 is not None and d1.node_name == "t1"
            assert srv.slots_hits == 1
            assert m1.endpoint.slots_cache.unsupported is True
            if d1.reservation is not None:
                d1.reservation.release()

            # Even long after TTL, negative cache prevents further /slots calls
            clock.advance(120.0)
            d2 = await pool.dispatch_auxiliary("memory", deferrable=True, background=True, probe_slots=True)
            assert d2 is not None and d2.node_name == "t1"
            assert srv.slots_hits == 1
            if d2.reservation is not None:
                d2.reservation.release()

            # Explicit probe_node resets unsupported negative cache and resumes probing
            srv.slots_status = 200
            await pool.probe_node("t1")
            assert m1.endpoint.slots_cache.unsupported is False
            d3 = await pool.dispatch_auxiliary("memory", deferrable=True, background=True, probe_slots=True)
            assert d3 is not None and d3.node_name == "t1"
            assert srv.slots_hits == 2
            if d3.reservation is not None:
                d3.reservation.release()
        finally:
            await pool.aclose()


# ---- 3. Legacy tier mapping, pinned route immunity, Explore default & ADR 0005 gate -----------------


@pytest.mark.asyncio
async def test_legacy_tier_mapping_pinned_route_immunity_and_explore_defaults(tmp_path: Path) -> None:
    assert VALID_ROLES == ("lead", "subagent", "classifier", "compact")
    assert MODEL_TIERS == ("tier1", "tier2")
    assert normalize_tier("primary") == "tier1"
    assert normalize_tier("fast") == "tier2"
    assert normalize_tier("low") == "tier2"
    assert normalize_tier("") == "tier1"
    assert normalize_tier("unknown") == "tier1"

    # Built-in agents all unify on ("tier1", "tier2")
    defs = builtin_agent_defs()
    for name in (GENERAL, EXPLORE, PLAN, WORKER):
        assert defs[name].preferred_tiers == ("tier1", "tier2")

    c1, m1 = _make_openai_node("main", 19140, tier="primary", slots=2)
    c2, m2 = _make_openai_node("edge", 19141, tier="fast", slots=2)
    c3, m3 = _make_openai_node("guard", 19142, tier="low", slots=1)
    assert (c1.tier, c2.tier, c3.tier) == ("tier1", "tier2", "tier2")

    pool = ModelPool(
        {"main": c1, "edge": c2, "guard": c3},
        RoleRouting(lead="main", compact="guard", classifier="guard"),
        instances={"main": m1, "edge": m2, "guard": m3},
    )
    try:
        # Pinned compact stays pinned even when saturated (never overflows silently to edge)
        r_sat = m3.endpoint.reserve()
        d_comp = await pool.dispatch_auxiliary("summary", deferrable=False, background=False, probe_slots=False)
        assert d_comp is not None and d_comp.node_name == "guard" and d_comp.pinned is True and not d_comp.overflowed
        if d_comp.reservation is not None:
            d_comp.reservation.release()
        r_sat.release()

        # When pinned node's circuit breaker opens, dispatch switches to automatic tier1 -> tier2
        br = pool.breaker("guard")
        while br.usable():
            br.failure()
        d_fail = await pool.dispatch_auxiliary("summary", deferrable=False, background=False, probe_slots=False)
        assert d_fail is not None and d_fail.node_name == "main" and not d_fail.pinned
        if d_fail.reservation is not None:
            d_fail.reservation.release()

        # Explore default uses tier1 -> tier2; explicit model: tier2 routes to tier2
        d_auto = await pool.dispatch_auxiliary("subagent", deferrable=False, background=False, probe_slots=False)
        assert d_auto is not None and d_auto.node_name == "main"
        if d_auto.reservation is not None:
            d_auto.reservation.release()

        d_t2 = await pool.dispatch_auxiliary("subagent", explicit="tier2", deferrable=False, background=False, probe_slots=False)
        assert d_t2 is not None and d_t2.node_name == "edge"
        if d_t2.reservation is not None:
            d_t2.reservation.release()

        # definition_model_hint recognizes tier2 and legacy fast/low
        from dataclasses import replace
        hint_t2, note_t2 = definition_model_hint(pool, replace(defs[EXPLORE], model="tier2"))
        assert hint_t2 == "tier2" and note_t2 == ""
        hint_fast, note_fast = definition_model_hint(pool, replace(defs[EXPLORE], model="fast"))
        assert hint_fast == "tier2" and note_fast == ""

        # ADR 0005 fail-closed: even with classifier on automatic dispatch, llm_judges_enabled=False disables prompt hooks
        pool.routing.classifier = ""
        agent = make_agent(tmp_path, m1, model_pool=pool, session=Session.create(tmp_path, persist=False))
        assert agent.config.llm_judges_enabled is False
        install_hook_runners(agent)
        assert agent.services.hooks.prompt_hooks_enabled is False
        assert agent.services.hooks.prompt_runner is None
    finally:
        await pool.aclose()


# ---- 4. Memory automatic extraction & consolidation on 2-slot tier1, tier2 overflow, 1-slot yield ---


@pytest.mark.asyncio
async def test_memory_extraction_auto_tier1_tier2_overflow_and_single_slot_yield(tmp_path: Path) -> None:
    proj = FileMemoryStore(tmp_path / "proj_mem", scope="project")
    mem_reply = [chunk(json.dumps({
        "memories": [{
            "scope": "project",
            "filename": "arch_fact.md",
            "name": "Architecture Fact",
            "description": "Auto extracted",
            "type": "project",
            "body": "Uses unified tier1/tier2 dispatch.",
        }]
    })), chunk(finish="stop")]
    msgs = [{"role": "user", "content": "We switched to unified dispatch"}, {"role": "assistant", "content": "Noted"}]

    # Case A: Single-slot tier1 without tier2 -> yields cleanly without contending with lead
    c_single, m_single = _make_openai_node("main", 19150, tier="tier1", slots=1, replies=[mem_reply])
    pool_single = ModelPool({"main": c_single}, RoleRouting(lead="main"), instances={"main": m_single})
    ext_single = MemoryExtractor(enabled=True, turn_batch_turns=1)
    try:
        assert resolve_extraction_route(pool_single) == (None, None, None)
        res_s = await ext_single.extract(messages=msgs, stores=(proj,), pool=pool_single, boundary="turn_batch")
        assert res_s.skipped_reason == "no_free_slot"
        assert res_s.watermark_after == 0
        assert ext_single.status(pool_single).last_skipped_reason == "no_free_slot"
    finally:
        await pool_single.aclose()

    # Case B: 2-slot tier1 without explicit classifier/compact route -> extracts automatically on tier1
    reqs_t1: list[dict[str, Any]] = []
    c_dual, m_dual = _make_openai_node("main", 19151, tier="tier1", slots=2, replies=[mem_reply], requests=reqs_t1)
    pool_dual = ModelPool({"main": c_dual}, RoleRouting(lead="main"), instances={"main": m_dual})
    ext_dual = MemoryExtractor(enabled=True, turn_batch_turns=1)
    try:
        route_tier, route_node, _ = resolve_extraction_route(pool_dual)
        assert route_tier == "tier1" and route_node == "main"
        res_d = await ext_dual.extract(messages=msgs, stores=(proj,), pool=pool_dual, boundary="turn_batch")
        assert res_d.skipped_reason == ""
        assert res_d.written_project == ("arch_fact.md",)
        assert len(reqs_t1) == 1
        assert m_dual.endpoint.reserved == 0
    finally:
        await pool_dual.aclose()

    # Case C: 1-slot tier1 + smaller-window tier2 (fits bounded 12k prompt) -> overflows to tier2
    proj2 = FileMemoryStore(tmp_path / "proj_mem2", scope="project")
    reqs_t2: list[dict[str, Any]] = []
    c_lead1, m_lead1 = _make_openai_node("main", 19152, tier="tier1", slots=1, context_tokens=65536)
    c_small, m_small = _make_openai_node(
        "small", 19153, tier="tier2", slots=2, context_tokens=8192, replies=[mem_reply], requests=reqs_t2
    )
    pool_ov = ModelPool(
        {"main": c_lead1, "small": c_small},
        RoleRouting(lead="main"),
        instances={"main": m_lead1, "small": m_small},
    )
    ext_ov = MemoryExtractor(enabled=True, turn_batch_turns=1)
    try:
        route_tier, route_node, _ = resolve_extraction_route(pool_ov)
        assert route_tier == "tier2" and route_node == "small"
        res_ov = await ext_ov.extract(messages=msgs, stores=(proj2,), pool=pool_ov, boundary="turn_batch")
        assert res_ov.written_project == ("arch_fact.md",)
        assert len(reqs_t2) == 1
        assert m_small.endpoint.reserved == 0
    finally:
        await pool_ov.aclose()

    # Case D: 1-slot tier1 + impossibly tiny tier2 window -> rejects with context_too_small
    proj3 = FileMemoryStore(tmp_path / "proj_mem3", scope="project")
    c_lead_tiny, m_lead_tiny = _make_openai_node("main", 19154, tier="tier1", slots=1, context_tokens=65536)
    c_tiny, m_tiny = _make_openai_node("tiny", 19155, tier="tier2", slots=2, context_tokens=512)
    pool_tiny = ModelPool(
        {"main": c_lead_tiny, "tiny": c_tiny},
        RoleRouting(lead="main"),
        instances={"main": m_lead_tiny, "tiny": m_tiny},
    )
    ext_tiny = MemoryExtractor(enabled=True, turn_batch_turns=1)
    try:
        res_tiny = await ext_tiny.extract(messages=msgs, stores=(proj3,), pool=pool_tiny, boundary="turn_batch")
        assert res_tiny.skipped_reason == "context_too_small"
    finally:
        await pool_tiny.aclose()

    # Case E: consolidate_project_store auto-dispatches via pool
    proj4 = FileMemoryStore(tmp_path / "proj_mem4", scope="project")
    write_memory_checked(proj4, "a.md", "---\nname: A\ndescription: a\ntype: project\n---\nFact A.\n")
    write_memory_checked(proj4, "b.md", "---\nname: B\ndescription: b\ntype: project\n---\nFact B.\n")
    cons_reply = [chunk(json.dumps({
        "updates": [{"filename": "a.md", "name": "AB", "description": "merged", "type": "project", "body": "A+B"}],
        "deletes": ["b.md"],
    })), chunk(finish="stop")]
    c_con1, m_con1 = _make_openai_node("main", 19156, tier="tier1", slots=1)
    c_con2, m_con2 = _make_openai_node("t2", 19157, tier="tier2", slots=2, replies=[cons_reply])
    pool_con = ModelPool(
        {"main": c_con1, "t2": c_con2}, RoleRouting(lead="main"), instances={"main": m_con1, "t2": m_con2}
    )
    try:
        cres = await consolidate_project_store(proj4, pool=pool_con)
        assert cres.updated == ("a.md",) and cres.deleted == ("b.md",)
        assert m_con2.endpoint.reserved == 0
    finally:
        await pool_con.aclose()


# ---- 5. Smaller tier2 window summary chunking/rejection & /recap -------------------------------------


@pytest.mark.asyncio
async def test_summary_tier2_overflow_disables_shards_adapts_or_rejects(tmp_path: Path) -> None:
    # 5a: run_shards with shares_server=False disables staggered shards and adapts to smaller window
    seen_reqs: list[dict[str, Any]] = []
    _, m_small = _make_openai_node(
        "small", 19160, tier="tier2", slots=2, context_tokens=8192,
        replies=[[chunk("## 1. Primary Request and Intent\n- ok\n## 6. All user messages\n<all-user-messages>\n<user-message>\nhi\n</user-message>\n</all-user-messages>"), chunk(finish="stop")]],
        requests=seen_reqs,
    )
    big_msgs = [
        {"role": "system", "content": "sys"},
        *[{"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i} " + ("x" * 1200)} for i in range(16)],
    ]
    cfg = CompactionConfig(strategy="precompute", clear_at=40_000, summarize_at=40_000, precompute_at=20_000,
                           shard_min_tokens=1, user_messages_budget=1000)
    out = await run_shards(
        m_small, big_msgs, [{"type": "function", "function": {"name": "Read"}}],
        len(big_msgs) - 1, cfg, shares_server=False, window=8192, cold_budget=30_000,
    )
    assert "## 1. Primary Request" in out
    assert len(seen_reqs) == 1  # single cold request, NOT 3 staggered shards
    assert "tools" not in seen_reqs[0]
    await m_small.aclose()

    # 5b: indivisible unit exceeding tiny tier2 window raises WindowTooSmallError
    _, m_tiny = _make_openai_node("tiny", 19161, tier="tier2", slots=2, context_tokens=2048)
    with pytest.raises(WindowTooSmallError):
        await run_shards(
            m_tiny, big_msgs, [], len(big_msgs) - 1, cfg,
            shares_server=False, window=2048, cold_budget=30_000,
        )
    await m_tiny.aclose()

    # 5c: Precomputed Sidecar yields on tiny tier2 when tier1 is 1-slot; synchronous /compact rejects tiny tier2 and queues on tier1
    t1_reqs: list[dict[str, Any]] = []
    t2_reqs: list[dict[str, Any]] = []
    c1, m1 = _make_openai_node(
        "main", 19162, tier="tier1", slots=1, context_tokens=65536,
        replies=[[chunk("TIER1 SUMMARY"), chunk(finish="stop")]], requests=t1_reqs,
    )
    c2, m2 = _make_openai_node(
        "tiny", 19163, tier="tier2", slots=2, context_tokens=2048,
        replies=[[chunk("SHOULD NOT BE CALLED"), chunk(finish="stop")]], requests=t2_reqs,
    )
    pool = ModelPool({"main": c1, "tiny": c2}, RoleRouting(lead="main"), instances={"main": m1, "tiny": m2})
    agent = make_agent(tmp_path, m1, model_pool=pool, session=Session.create(tmp_path, persist=False))
    for i in range(6):
        agent.scope.session.append({"role": "user", "content": f"user turn {i} " + ("a" * 800)})
        agent.scope.session.append({"role": "assistant", "content": f"assistant turn {i} " + ("b" * 800)})
    try:
        now = Tokens().current(agent.system_prompt(), agent.scope.session.messages)
        agent.reconfigure(compaction=CompactionConfig(
            strategy="precompute", clear_at=now + 5000, summarize_at=now + 5000,
            precompute_at=now - 50, shard_min_tokens=1,
        ))
        # Deferrable sidecar rejects tiny tier2 overflow and yields (no sidecar started)
        events_pre = [e async for e in compact_context(agent, Tokens(), "")]
        assert agent.sidecar is None
        assert not any(isinstance(e, ev.SidecarStarted) for e in events_pre)
        assert m2.endpoint.reserved == 0 and m1.endpoint.reserved == 0
        assert len(t2_reqs) == 0

        # Synchronous /compact with tier1 busy -> tries overflow to tiny tier2, rejects tiny window, queues on tier1!
        r_busy = m1.endpoint.reserve()
        try:
            # Release busy reservation shortly so tier1 queue completes cleanly
            async def release_soon() -> None:
                await asyncio.sleep(0.02)
                r_busy.release()

            rel_task = asyncio.create_task(release_soon())
            events_sync = [e async for e in compact_context(agent, Tokens(), "", force_reason="manual")]
            await rel_task
        finally:
            r_busy.release()
        assert any(isinstance(e, ev.CompactionDone) and e.kind == "summary" for e in events_sync)
        assert len(t2_reqs) == 0
        assert len(t1_reqs) == 1
        assert m1.endpoint.reserved == 0 and m2.endpoint.reserved == 0
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_recap_dispatch_honors_pinned_compact_and_overflows_or_falls_back() -> None:
    t1_reqs: list[dict[str, Any]] = []
    t2_reqs: list[dict[str, Any]] = []
    c1, m1 = _make_openai_node(
        "main", 19170, tier="tier1", slots=1, context_tokens=32768,
        replies=[[chunk("## 目標與主題\n- from tier1"), chunk(finish="stop")]], requests=t1_reqs,
    )
    c2, m2 = _make_openai_node(
        "tiny", 19171, tier="tier2", slots=2, context_tokens=512,
        replies=[[chunk("## 目標與主題\n- from tiny"), chunk(finish="stop")]], requests=t2_reqs,
    )
    pool = ModelPool({"main": c1, "tiny": c2}, RoleRouting(lead="main"), instances={"main": m1, "tiny": m2})
    msgs = [{"role": "user", "content": "Build slot dispatch"}, {"role": "assistant", "content": "Done"}]
    try:
        # When tier1 is idle (background=False), pick_models picks tier1 first
        assert pick_models(pool, m1)[0] is m1

        # When tier1 is busy, dispatch_recap overflows to tiny tier2 -> tiny window rejects -> falls back to tier1!
        r_busy = m1.endpoint.reserve()
        async def release_soon() -> None:
            await asyncio.sleep(0.02)
            r_busy.release()

        rel_task = asyncio.create_task(release_soon())
        recap = await dispatch_recap(pool, msgs, [], ev.stream_text, edit_tools=set(), current=m1)
        await rel_task
        assert "from tier1" in recap.text
        assert len(t2_reqs) == 0 and len(t1_reqs) == 1
        assert m1.endpoint.reserved == 0 and m2.endpoint.reserved == 0
    finally:
        await pool.aclose()
