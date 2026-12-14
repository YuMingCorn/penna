"""Unit tests for PR-04: Multi-node ModelPool, role offloading, hot switching, and settings persistence."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from rich.console import Console

from penna.runtime import events as ev
from penna.cli.commands import App, dispatch
from penna.context.config import Config
from penna.model.client import OpenAIModel
from penna.model.dialect import EngineProbe
from penna.model.endpoint import Endpoint
from penna.model.pool import ModelNodeConfig, ModelPool, NoModelConfiguredError, RoleRouting
from penna.model.sampling import Sampling
from penna.cli.render import Renderer
from penna.context.session import Session
from penna.context.settings import load_settings, save_local_node, save_local_routing
from .agent_factory import make_agent, scoped_engine


class _StubModel:
    def __init__(self, name: str, base_url: str, *, fail_connect: bool = False, text: str = "ok"):
        self.name = name
        self.base_url = base_url
        self.api_key = "local"
        self.engine = "auto"
        self.fail_connect = fail_connect
        self.text = text

    async def resolve_name(self) -> str:
        return self.name

    async def probe_engine(self, timeout: float = 3.0) -> EngineProbe:
        return EngineProbe(
            dialect="ollama" if "11434" in self.base_url else "llamacpp",
            context_tokens=32768 if "11434" in self.base_url else 131072,
            models=(self.name,),
            latency_ms=4.2,
            healthy=not self.fail_connect,
            error="connection refused" if self.fail_connect else "",
        )

    async def stream(self, messages, tools):
        if self.fail_connect:
            raise ConnectionError("connection refused")
        yield ev.TextDelta(text=self.text)


def test_model_pool_role_routing_and_independent_semaphores():
    nodes = {
        "main": ModelNodeConfig("main", "http://127.0.0.1:8080/v1", model="qwen-32b", engine="llamacpp", tier="primary", max_concurrency=2),
        "edge": ModelNodeConfig("edge", "http://192.168.1.50:11434/v1", model="qwen-7b", engine="ollama", tier="low", max_concurrency=4),
    }
    pool = ModelPool(nodes, RoleRouting(lead="main", subagent="edge", classifier="edge", compact="edge"))
    assert pool.for_role("lead") is pool.for_node("main")
    assert pool.for_role("subagent") is pool.for_node("edge")
    assert pool.for_role("classifier") is pool.for_node("edge")
    assert pool.for_role("compact") is pool.for_node("edge")
    assert pool.for_tier("low") is pool.for_node("edge")
    assert pool.for_node("main").semaphore is not pool.for_node("edge").semaphore


def test_model_pool_hot_switch_node_and_node_colon_model():
    nodes = {
        "main": ModelNodeConfig("main", "http://127.0.0.1:8080/v1", model="qwen-32b"),
        "vllm": ModelNodeConfig("vllm", "http://10.0.0.2:8000/v1", model="llama-70b", engine="vllm"),
    }
    pool = ModelPool(nodes, RoleRouting(lead="main"))

    n, m = pool.switch_role("lead", "vllm")
    assert n == "vllm" and m.name == "llama-70b"

    n, m = pool.switch_role("lead", "main:qwen-next")
    assert n == "main" and m.name == "qwen-next"

    # Model name with colon (Ollama tag) when prefix is NOT a node name
    n, m = pool.switch_role("lead", "qwen2.5-coder:7b")
    assert n == "main" and m.name == "qwen2.5-coder:7b"


@pytest.mark.asyncio
async def test_model_pool_failover_and_probe_all():
    m_main = _StubModel("big", "http://127.0.0.1:8080/v1", fail_connect=True)
    m_fast = _StubModel("small", "http://127.0.0.1:11434/v1", text="from-backup")
    nodes = {
        "main": ModelNodeConfig("main", m_main.base_url, model="big"),
        "fast": ModelNodeConfig("fast", m_fast.base_url, model="small", tier="fast"),
    }
    pool = ModelPool(nodes, RoleRouting(lead="main"), fallback_order=["main", "fast"],
                     instances={"main": m_main, "fast": m_fast})

    events = [e async for e in pool.stream_with_fallback(pool.for_role("lead"), [], [], role="lead")]
    assert any(isinstance(e, ev.Notice) and "fast" in e.text for e in events)
    assert any(isinstance(e, ev.TextDelta) and e.text == "from-backup" for e in events)

    infos = await pool.probe_all()
    assert not infos["main"].healthy
    assert infos["fast"].healthy and infos["fast"].dialect == "ollama"


def test_settings_layered_nodes_and_persistence(tmp_path: Path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    (home / ".penna").mkdir(parents=True)
    (work / ".penna").mkdir(parents=True)

    (home / ".penna" / "settings.json").write_text(json.dumps({
        "models": {
            "nodes": {"home-gpu": {"base_url": "http://10.0.0.1:8080/v1", "engine": "llamacpp"}},
            "routing": {"lead": "home-gpu"},
        }
    }), encoding="utf-8")

    local_path = work / ".penna" / "settings.local.json"
    assert save_local_node(local_path, "edge", {"base_url": "http://127.0.0.1:11434/v1", "engine": "ollama", "tier": "low"})
    assert save_local_routing(local_path, "classifier", "edge")

    s = load_settings(work, home=home)
    assert "home-gpu" in s.nodes
    assert "edge" in s.nodes
    assert s.routing["lead"] == "home-gpu"
    assert s.routing["classifier"] == "edge"


@pytest.mark.asyncio
async def test_cmd_model_add_route_and_probe(tmp_path: Path):
    m_main = _StubModel("qwen-main", "http://127.0.0.1:8080/v1")
    pool = ModelPool(
        {"default": ModelNodeConfig("default", m_main.base_url, model="qwen-main")},
        RoleRouting(lead="default"),
        instances={"default": m_main},
    )
    cfg = Config.from_env()
    cfg.workdir = tmp_path
    perms = scoped_engine(tmp_path, local_settings=tmp_path / ".penna" / "settings.local.json")
    ctx = make_agent(tmp_path, m_main, permissions=perms, model_pool=pool, session=Session.create(tmp_path, persist=False))
    sess = ctx.scope.session
    console = Console(record=True, width=120)
    app = App(agent=ctx, cfg=cfg, console=console, renderer=Renderer(console))

    await dispatch("/model add edge http://127.0.0.1:11434 qwen2.5:7b low", app)
    assert "edge" in pool.configs
    assert pool.configs["edge"].tier == "tier2"

    await dispatch("/model route compact edge", app)
    assert pool.role_node_name("compact") == "edge"

    await dispatch("/model", app)
    out = console.export_text()
    assert "edge" in out and "compact" in out


# ---- ADR 0011: multi-engine slot probing, Endpoint subagent slots, and three-tier dispatch ------------


@pytest.mark.asyncio
async def test_sglang_probe_prefers_effective_slots_and_falls_back_to_get_server_info():
    seen_primary: list[str] = []

    def handler_primary(request: httpx.Request) -> httpx.Response:
        seen_primary.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3-32b", "owned_by": "sglang", "max_model_len": 32768}]})
        if request.url.path == "/get_model_info":
            return httpx.Response(200, json={"model_path": "qwen3-32b"})
        if request.url.path == "/server_info":
            return httpx.Response(200, json={"effective_max_running_requests_per_dp": 12, "max_running_requests": 32})
        return httpx.Response(404, json={})

    model = OpenAIModel(base_url="http://sglang.test:30000/v1", api_key="local", model="qwen3-32b",
                        transport=httpx.MockTransport(handler_primary))
    info = await model.refresh_probe()
    assert info.dialect == "sglang"
    assert info.slots == 12
    assert model.max_concurrency == 12
    assert model.endpoint.subagent_semaphore.limit == 12
    assert model.endpoint.background_subagent_semaphore.limit == 11
    assert "/server_info" in seen_primary
    assert "/get_server_info" not in seen_primary

    seen_fallback: list[str] = []

    def handler_fallback(request: httpx.Request) -> httpx.Response:
        seen_fallback.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen3-32b", "owned_by": "sglang"}]})
        if request.url.path == "/get_model_info":
            return httpx.Response(200, json={"model_path": "qwen3-32b"})
        if request.url.path == "/server_info":
            return httpx.Response(404, json={})
        if request.url.path == "/get_server_info":
            return httpx.Response(200, json={"server_args": {"max_running_requests": 6}})
        return httpx.Response(404, json={})

    model_fb = OpenAIModel(base_url="http://sglang-old.test:30000/v1", api_key="local", model="qwen3-32b",
                           transport=httpx.MockTransport(handler_fallback))
    info_fb = await model_fb.refresh_probe()
    assert info_fb.dialect == "sglang"
    assert info_fb.slots == 6
    assert model_fb.max_concurrency == 6
    assert "/server_info" in seen_fallback
    assert "/get_server_info" in seen_fallback


@pytest.mark.asyncio
async def test_lmstudio_probe_extracts_parallel_and_context_length_for_matching_model():
    payload = {
        "models": [
            {
                "key": "other/model-1",
                "max_context_length": 131072,
                "loaded_instances": [
                    {"id": "other/model-1", "config": {"parallel": 8, "context_length": 65536}}
                ],
            },
            {
                "key": "qwen/qwen3-14b",
                "max_context_length": 40960,
                "loaded_instances": [
                    {"id": "qwen/qwen3-14b", "config": {"parallel": 3, "context_length": 16384}}
                ],
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen/qwen3-14b", "owned_by": "lmstudio"}]})
        if request.url.path == "/api/v1/models":
            return httpx.Response(200, json=payload)
        return httpx.Response(404, json={})

    model = OpenAIModel(base_url="http://lms.test:1234/v1", api_key="local", model="qwen/qwen3-14b",
                        transport=httpx.MockTransport(handler))
    info = await model.refresh_probe()
    assert info.dialect == "lmstudio"
    assert info.source == "detected"
    assert info.slots == 3
    assert info.context_tokens == 16384
    assert info.context_exact is True
    assert "other/model-1" in info.models
    assert "qwen/qwen3-14b" in info.models
    assert model.max_concurrency == 3
    assert model.endpoint.background_subagent_semaphore.limit == 2


@pytest.mark.asyncio
async def test_ollama_conservative_default_and_max_concurrency_override():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen2.5:7b"}]})
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}]})
        if request.url.path == "/api/ps":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b", "context_length": 32768}]})
        return httpx.Response(404, json={})

    default_ollama = OpenAIModel(base_url="http://ollama.test:11434/v1", api_key="local", model="qwen2.5:7b",
                                 transport=httpx.MockTransport(handler))
    info = await default_ollama.refresh_probe()
    assert info.dialect == "ollama"
    assert info.slots is None
    assert default_ollama.max_concurrency == 2

    override_ollama = OpenAIModel(base_url="http://ollama2.test:11434/v1", api_key="local", model="qwen2.5:7b",
                                  max_concurrency=5, transport=httpx.MockTransport(handler))
    info_ov = await override_ollama.refresh_probe()
    assert info_ov.dialect == "ollama"
    assert info_ov.slots is None
    assert override_ollama.max_concurrency == 5


@pytest.mark.asyncio
async def test_vllm_uses_high_default_concurrency_without_prometheus_scraping():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "llama-70b", "owned_by": "vllm", "max_model_len": 65536}]})
        return httpx.Response(404, json={})

    model = OpenAIModel(base_url="http://vllm.test:8000/v1", api_key="local", model="llama-70b",
                        transport=httpx.MockTransport(handler))
    info = await model.refresh_probe()
    assert info.dialect == "vllm"
    assert info.slots is None
    assert model.max_concurrency == 8
    assert "/metrics" not in seen


@pytest.mark.asyncio
async def test_for_subagent_three_tier_dispatch():
    # Zero-node pool raises NoModelConfiguredError(role="subagent")
    empty_pool = ModelPool()
    with pytest.raises(NoModelConfiguredError) as exc_info:
        empty_pool.for_subagent()
    assert exc_info.value.role == "subagent"

    # Build multi-node pool (legacy primary->tier1, fast/low->tier2)
    nodes = {
        "lead": ModelNodeConfig("lead", "http://127.0.0.1:8080/v1", model="big-32b", tier="primary", max_concurrency=1),
        "fast": ModelNodeConfig("fast", "http://127.0.0.1:8081/v1", model="small-8b", tier="fast", max_concurrency=4),
        "dedicated": ModelNodeConfig("dedicated", "http://127.0.0.1:8082/v1", model="sub-14b", tier="low", max_concurrency=2),
    }
    assert (nodes["lead"].tier, nodes["fast"].tier, nodes["dedicated"].tier) == ("tier1", "tier2", "tier2")
    sub_sampling = Sampling(temperature=0.3)
    pool = ModelPool(
        nodes,
        RoleRouting(lead="lead", subagent="dedicated"),
        role_sampling={"subagent": sub_sampling},
    )

    # Tier 1: explicit node name (exact and case-insensitive) beats pinned routing.subagent
    assert pool.for_subagent(explicit="fast") is pool.for_node("fast")
    assert pool.for_subagent(explicit="FAST") is pool.for_node("fast")
    # Tier 1: explicit tier name (both canonical and legacy aliases) beats pinned routing.subagent
    assert pool.for_subagent(explicit="primary") is pool.for_node("lead")
    assert pool.for_subagent(explicit="tier1") is pool.for_node("lead")
    assert pool.for_subagent(explicit="tier2") is pool.for_node("fast")
    # Tier 1: unknown explicit falls back to lead
    assert pool.for_subagent(explicit="unknown-node") is pool.for_role("lead")

    # Tier 2: explicit routing.subagent beats auto selection and applies role_sampling
    pinned = pool.for_subagent(preferred_tiers=("tier2", "tier1"))
    assert getattr(pinned, "base", pinned) is pool.for_node("dedicated")
    assert pinned.sampling.temperature == 0.3

    # Clear routing.subagent to test automatic tier1 -> tier2 selection
    pool.routing.subagent = ""

    # Tier 3a: explicit tier2 preference picks highest-free tier2 node
    prefer_t2 = pool.for_subagent(preferred_tiers=("tier2", "tier1"))
    assert getattr(prefer_t2, "base", prefer_t2) is pool.for_node("fast")

    # Tier 3b: Saturated single-slot lead offloads foreground subagent even when tier1 is preferred
    async with pool.for_node("lead").semaphore:
        offloaded = pool.for_subagent(preferred_tiers=("tier1", "tier2"))
        assert getattr(offloaded, "base", offloaded) is pool.for_node("fast")

    # Tier 3c: Background subagent on 1-slot lead sees 0 free slots and offloads even when lead is idle
    bg_offloaded = pool.for_subagent(preferred_tiers=("tier1", "tier2"), background=True)
    assert getattr(bg_offloaded, "base", bg_offloaded) is pool.for_node("fast")

    # Tier 3d: Circuit breaker open avoids broken fast node
    br = pool.breaker("fast")
    while br.usable():
        br.failure()
    avoid_broken = pool.for_subagent(preferred_tiers=("tier2", "tier1"))
    assert getattr(avoid_broken, "base", avoid_broken) is pool.for_node("dedicated")

    # Tier 3e: Unhealthy last_probe avoids unhealthy node
    pool.for_node("dedicated").last_probe = EngineProbe(healthy=False, error="down")
    avoid_unhealthy = pool.for_subagent(preferred_tiers=("tier2", "tier1"))
    assert getattr(avoid_unhealthy, "base", avoid_unhealthy) is pool.for_node("lead")


@pytest.mark.asyncio
async def test_endpoint_subagent_slot_serialization_and_background_cap():
    async def measure_peak(ep: Endpoint, count: int, *, shared_with_lead: bool, background: bool) -> int:
        active = 0
        peak = 0
        entered = asyncio.Event()

        async def worker() -> None:
            nonlocal active, peak
            async with ep.subagent_slot(shared_with_lead=shared_with_lead, background=background):
                active += 1
                peak = max(peak, active)
                if active >= 2:
                    entered.set()
                await asyncio.sleep(0.03)
                active -= 1

        await asyncio.gather(*(worker() for _ in range(count)))
        return peak

    # slots=1 serializes two subagents
    m1 = OpenAIModel(base_url="http://single.test:8080/v1", api_key="local", model="m", max_concurrency=1)
    assert m1.endpoint.subagent_semaphore.limit == 1
    assert m1.endpoint.background_subagent_semaphore.limit == 1
    assert await measure_peak(m1.endpoint, 2, shared_with_lead=False, background=False) == 1

    # slots=2 allows 2 foreground subagents concurrently, but limits background on lead's endpoint to 1
    m2 = OpenAIModel(base_url="http://dual.test:8080/v1", api_key="local", model="m", max_concurrency=2)
    assert m2.endpoint.subagent_semaphore.limit == 2
    assert m2.endpoint.background_subagent_semaphore.limit == 1
    assert await measure_peak(m2.endpoint, 2, shared_with_lead=True, background=False) == 2
    assert await measure_peak(m2.endpoint, 2, shared_with_lead=True, background=True) == 1
    assert await measure_peak(m2.endpoint, 2, shared_with_lead=False, background=True) == 2
