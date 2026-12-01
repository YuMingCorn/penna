"""Unit tests for PR-04: Multi-node ModelPool, role offloading, hot switching, and settings persistence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from rich.console import Console

from agent_harness import AgentContext
from agent_harness.runtime import events as ev
from agent_harness.cli.commands import App, dispatch
from agent_harness.context.config import Config
from agent_harness.model.client import BackendInfo
from agent_harness.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from agent_harness.permission.engine import PermissionEngine
from agent_harness.cli.render import Renderer
from agent_harness.context.session import Session
from agent_harness.context.settings import load_settings, save_local_node, save_local_routing


class _StubModel:
    def __init__(self, name: str, base_url: str, *, fail_connect: bool = False, text: str = "ok"):
        self.name = name
        self.base_url = base_url
        self.api_key = "local"
        self.backend = "auto"
        self.fail_connect = fail_connect
        self.text = text
        self.semaphore = object()

    async def resolve_name(self) -> str:
        return self.name

    async def probe_backend(self, timeout: float = 3.0) -> BackendInfo:
        return BackendInfo(
            backend="ollama" if "11434" in self.base_url else "llama.cpp",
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
        "main": ModelNodeConfig("main", "http://127.0.0.1:8080/v1", model="qwen-32b", backend="strata", tier="primary", max_concurrency=2),
        "edge": ModelNodeConfig("edge", "http://192.168.1.50:11434/v1", model="qwen-7b", backend="ollama", tier="low", max_concurrency=4),
    }
    pool = ModelPool(nodes, RoleRouting(lead="main", subagent="edge", classifier="edge", compact="edge"))
    assert pool.for_role("lead") is pool.for_node("main")
    assert pool.for_role("subagent") is pool.for_node("edge")
    assert pool.for_role("classifier") is pool.for_node("edge")
    assert pool.for_role("compact") is pool.for_node("edge")
    assert pool.for_role("teammate") is pool.for_node("main")
    assert pool.for_tier("low") is pool.for_node("edge")
    assert pool.for_node("main").semaphore is not pool.for_node("edge").semaphore


def test_model_pool_hot_switch_node_and_node_colon_model():
    nodes = {
        "main": ModelNodeConfig("main", "http://127.0.0.1:8080/v1", model="qwen-32b"),
        "vllm": ModelNodeConfig("vllm", "http://10.0.0.2:8000/v1", model="llama-70b", backend="vllm"),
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

    events = [e async for e in pool.stream_with_fallback("lead", [], [])]
    assert any(isinstance(e, ev.Notice) and "fast" in e.text for e in events)
    assert any(isinstance(e, ev.TextDelta) and e.text == "from-backup" for e in events)

    infos = await pool.probe_all()
    assert not infos["main"].healthy
    assert infos["fast"].healthy and infos["fast"].backend == "ollama"


def test_settings_layered_nodes_and_persistence(tmp_path: Path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    (home / ".agent").mkdir(parents=True)
    (work / ".agent").mkdir(parents=True)

    (home / ".agent" / "settings.json").write_text(json.dumps({
        "models": {
            "nodes": {"home-gpu": {"base_url": "http://10.0.0.1:8080/v1", "backend": "strata"}},
            "routing": {"lead": "home-gpu"},
        }
    }), encoding="utf-8")

    local_path = work / ".agent" / "settings.local.json"
    assert save_local_node(local_path, "edge", {"base_url": "http://127.0.0.1:11434/v1", "backend": "ollama", "tier": "low"})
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
    perms = PermissionEngine(tmp_path, local_settings=tmp_path / ".agent" / "settings.local.json")
    ctx = AgentContext(workdir=tmp_path, model=m_main, permissions=perms, model_pool=pool)
    sess = Session.create(tmp_path, persist=False)
    console = Console(record=True, width=120)
    app = App(ctx=ctx, session=sess, cfg=cfg, console=console, renderer=Renderer(console))

    await dispatch("/model add edge http://127.0.0.1:11434 qwen2.5:7b low", app)
    assert "edge" in pool.configs
    assert pool.configs["edge"].tier == "low"

    await dispatch("/model route compact edge", app)
    assert pool.role_node_name("compact") == "edge"

    await dispatch("/model", app)
    out = console.export_text()
    assert "edge" in out and "compact" in out
