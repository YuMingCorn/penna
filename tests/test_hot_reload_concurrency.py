"""Behavioral tests for Phase 1A hot-reload concurrency, Endpoint cleanup, and blocked_reason observability."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from rich.console import Console

import penna.model.pool as pool_mod
from penna.cli.commands import App, resolve_classifier_model
from penna.cli.commands.settings_cmd import _config_reload
from penna.cli.panels.activity import ActivityPanel, coerce_activity_item
from penna.cli.panels.agent import agent_panel_lines
from penna.cli.render import Renderer
from penna.config.defaults import set_constant_overrides
from penna.config.sources import SourceInputs
from penna.context.config import Config
from penna.context.settings import load_settings
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.runtime import events as ev
from penna.runtime.agent.agent import Agent, RunConfig
from penna.runtime.subagent.registry import DONE, QUEUED, RUNNING, AgentRegistry
from penna.tools import default_tools
from penna.tools.base import ToolContext

from .agent_factory import make_agent


def _tool_ctx(agent: Agent, events_out: list[ev.Event], call_id: str = "call_1") -> ToolContext:
    return ToolContext(
        workdir=agent.scope.workdir,
        agent_name=agent.scope.name,
        jobs=agent.services.jobs,
        emit=events_out.append,
        agent=agent,
        session=agent.scope.session,
        child_env=agent.services.child_env,
        tool_call_id=call_id,
        tool_name="Agent",
    )


class _CoordinatedSSETransport:
    """In-process async httpx transport coordinating concurrent chat completion streams."""

    def __init__(self) -> None:
        self.active: set[str] = set()
        self.peak_active: int = 0
        self.entered: dict[str, asyncio.Event] = {}
        self.gates: dict[str, asyncio.Event] = {}
        self._seq = 0

    def expect(self, tag: str) -> tuple[asyncio.Event, asyncio.Event]:
        ent = asyncio.Event()
        gate = asyncio.Event()
        self.entered[tag] = ent
        self.gates[tag] = gate
        return ent, gate

    def make_transport(self) -> httpx.MockTransport:
        async def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/slots"):
                return httpx.Response(404, json={"error": "unsupported"})
            payload = json.loads(request.content.decode("utf-8"))
            user_text = " ".join(
                str(m.get("content") or "")
                for m in payload.get("messages", [])
                if isinstance(m, dict) and m.get("role") == "user"
            )
            tag = next((k for k in self.entered if k in user_text), f"req_{self._seq}")
            self._seq += 1
            self.active.add(tag)
            self.peak_active = max(self.peak_active, len(self.active))
            if tag in self.entered:
                self.entered[tag].set()
            try:
                if tag in self.gates:
                    await self.gates[tag].wait()
                chunk = {
                    "id": f"chatcmpl-{tag}",
                    "choices": [{"index": 0, "delta": {"content": f"done:{tag}"}, "finish_reason": None}],
                }
                end_chunk = {
                    "id": f"chatcmpl-{tag}",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                }
                body = f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(end_chunk)}\n\ndata: [DONE]\n\n"
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=body.encode("utf-8"),
                )
            finally:
                self.active.discard(tag)

        return httpx.MockTransport(handler)


def _patch_pool_transport(monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport) -> None:
    orig_make_model = pool_mod.make_model

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        kwargs.setdefault("transport", transport)
        return orig_make_model(*args, **kwargs)

    monkeypatch.setattr(pool_mod, "make_model", _wrapped)


def _make_test_config(workdir: Path, base_url: str = "http://127.0.0.1:8080/v1") -> Config:
    return Config(
        base_url=base_url,
        api_key="local",
        model="m1",
        temperature=0.0,
        mode="plan",
        workdir=workdir,
        context_tokens=32768,
        max_turns=20,
        max_concurrent_model_calls=None,
        source_inputs=SourceInputs(),
    )


def test_add_node_replaces_member_updates_endpoint_limit_and_clears_role_views():
    node_url = "http://127.0.0.1:18080/v1"
    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url=node_url, model="m1", max_concurrency=1)},
        RoleRouting(lead="lead"),
        role_sampling={"subagent": pool_mod.Sampling(max_tokens=512)},
    )
    old_m = pool.models["lead"]
    old_ep = old_m.endpoint

    # Attach a peer/classifier model on the same base_url that inherited max_concurrency=1,
    # and populate _role_views cache for ("subagent", "lead").
    cfg = _make_test_config(Path.cwd(), base_url=node_url)
    cfg.classifier_model = "clf-model"
    attached = resolve_classifier_model(pool, cfg)
    assert isinstance(attached, OpenAIModel)
    assert attached.concurrency_setting == 1
    assert old_ep.semaphore.limit == 1

    cached_view = pool.for_role("subagent")
    assert ("subagent", "lead") in pool._role_views
    assert cached_view.base is old_m

    # Hot-update node with max_concurrency=4 -> endpoint limit must become 4 (not stuck at 1).
    new_m = pool.add_node(ModelNodeConfig(name="lead", base_url=node_url, model="m1", max_concurrency=4))
    assert new_m.endpoint is old_ep
    assert old_m not in old_ep.members
    assert new_m in old_ep.members
    assert attached in old_ep.members
    assert attached.concurrency_setting == 4
    assert old_ep.semaphore.limit == 4
    assert old_ep.subagent_semaphore.limit == 4
    assert old_ep.background_subagent_semaphore.limit == 3
    assert ("subagent", "lead") not in pool._role_views

    updated_view = pool.for_role("subagent")
    assert updated_view.base is new_m


@pytest.mark.asyncio
async def test_hot_reload_slots_wakes_queued_background_subagents_and_updates_blocked_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    coord = _CoordinatedSSETransport()
    transport = coord.make_transport()
    _patch_pool_transport(monkeypatch, transport)

    e1, g1 = coord.expect("ISO1")
    e2, g2 = coord.expect("ISO2")
    e3, g3 = coord.expect("ISO3")
    e4, g4 = coord.expect("ISO4")

    node_url = "http://127.0.0.1:18081/v1"
    pool = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url=node_url, model="m1", tier="tier1", max_concurrency=1)},
        RoleRouting(lead="lead"),
    )
    parent = make_agent(
        tmp_path,
        pool.for_role("lead"),
        registry=default_tools(),
        mode="plan",
        model_pool=pool,
    )
    parent.enable_subagents(max_turns=2)

    events_out: list[ev.Event] = []
    tool = parent.scope.tools.get("Agent")

    # Launch 4 isolated read-only background subagents while slots=1.
    # sub1 acquires endpoint slot 1; sub2..sub4 are queued with blocked_reason == "waiting_slot".
    for idx in range(1, 5):
        out = await tool.run(
            {"description": f"iso {idx}", "prompt": f"ISO{idx} check", "subagent_type": "Explore", "background": True},
            _tool_ctx(parent, events_out, f"c{idx}"),
        )
        assert not out.is_error

    await asyncio.wait_for(e1.wait(), timeout=2.0)
    for _ in range(5):
        await asyncio.sleep(0.01)

    assert coord.peak_active == 1
    assert not e2.is_set() and not e3.is_set() and not e4.is_set()

    rows = {r.name: r for r in parent.services.agent_registry.snapshot()}
    assert rows["sub1"].status == RUNNING and rows["sub1"].blocked_reason == ""
    for sub_name in ("sub2", "sub3", "sub4"):
        assert rows[sub_name].status == QUEUED
        assert rows[sub_name].blocked_reason == "waiting_slot"

    # Hot-reload slots 1 -> 4 while sub1 is still blocked inside model stream!
    pool.add_node(ModelNodeConfig(name="lead", base_url=node_url, model="m1", tier="tier1", max_concurrency=4))

    # With lead_reserve=1, max_bg=3, so sub2 and sub3 immediately wake and enter model stream alongside sub1!
    await asyncio.wait_for(asyncio.gather(e2.wait(), e3.wait()), timeout=2.0)
    assert coord.peak_active >= 3

    rows_after = {r.name: r for r in parent.services.agent_registry.snapshot()}
    assert rows_after["sub1"].status == RUNNING and rows_after["sub1"].blocked_reason == ""
    assert rows_after["sub2"].status == RUNNING and rows_after["sub2"].blocked_reason == ""
    assert rows_after["sub3"].status == RUNNING and rows_after["sub3"].blocked_reason == ""
    assert rows_after["sub4"].status == QUEUED and rows_after["sub4"].blocked_reason == "waiting_slot"

    g1.set()
    g2.set()
    g3.set()
    await asyncio.wait_for(e4.wait(), timeout=2.0)
    rows_sub4 = {r.name: r for r in parent.services.agent_registry.snapshot()}
    assert rows_sub4["sub4"].status == RUNNING and rows_sub4["sub4"].blocked_reason == ""
    g4.set()

    for _ in range(50):
        if parent.services.background_tasks.live_count() == 0:
            break
        await asyncio.sleep(0.02)
    assert parent.services.background_tasks.live_count() == 0
    await pool.aclose()


@pytest.mark.asyncio
async def test_config_reload_resizes_pool_bg_and_fg_slots_and_wakes_waiters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    penna_home = tmp_path / "home" / ".penna"
    monkeypatch.setenv("PENNA_HOME", str(penna_home))
    workdir = tmp_path / "work"
    workdir.mkdir()
    penna_home.mkdir(parents=True)
    settings_file = penna_home / "settings.json"

    node_url = "http://127.0.0.1:18082/v1"

    def _write_settings(*, max_concurrency: int, fg_subagents: int, bg_tasks: int | None = None) -> None:
        constants: dict[str, Any] = {"MAX_CONCURRENT_SUBAGENTS": fg_subagents}
        if bg_tasks is not None:
            constants["MAX_BACKGROUND_TASKS"] = bg_tasks
        settings_file.write_text(
            json.dumps(
                {
                    "models": {
                        "nodes": {
                            "default": {
                                "base_url": node_url,
                                "model": "m1",
                                "tier": "tier1",
                                "max_concurrency": max_concurrency,
                            }
                        },
                        "routing": {"lead": "default"},
                    },
                    "constants": constants,
                }
            ),
            encoding="utf-8",
        )

    coord = _CoordinatedSSETransport()
    transport = coord.make_transport()
    _patch_pool_transport(monkeypatch, transport)

    try:
        _write_settings(max_concurrency=1, fg_subagents=2)
        settings = load_settings(workdir)
        set_constant_overrides(settings.constants)
        cfg = _make_test_config(workdir, base_url=node_url)
        pool = ModelPool.from_settings(settings, cfg)
        agent = make_agent(
            workdir,
            pool.for_role("lead"),
            registry=default_tools(),
            mode="plan",
            model_pool=pool,
        )
        agent.enable_subagents(max_turns=2)
        app = App(console=Console(quiet=True), agent=agent, renderer=Renderer(), cfg=cfg)

        assert pool.models["default"].endpoint.semaphore.limit == 1
        assert agent.scope.subagent_slots.limit == 2

        e1, g1 = coord.expect("R1")
        e2, g2 = coord.expect("R2")
        e3, g3 = coord.expect("R3")
        events_out: list[ev.Event] = []
        tool = agent.scope.tools.get("Agent")

        for idx in range(1, 4):
            out = await tool.run(
                {"description": f"r{idx}", "prompt": f"R{idx} scan", "subagent_type": "Explore", "background": True},
                _tool_ctx(agent, events_out, f"rc{idx}"),
            )
            assert not out.is_error

        await asyncio.wait_for(e1.wait(), timeout=2.0)
        for _ in range(5):
            await asyncio.sleep(0.01)
        assert coord.peak_active == 1
        assert agent.services._bg_subagent_slots.limit == 2
        assert not e2.is_set() and not e3.is_set()

        # Edit settings.json: max_concurrency 1 -> 4, fg_subagents 2 -> 5, bg_tasks -> 4, then /config reload.
        _write_settings(max_concurrency=4, fg_subagents=5, bg_tasks=4)
        res = _config_reload(app, "")
        assert not res.error

        assert pool.models["default"].endpoint.semaphore.limit == 4
        assert agent.scope.subagent_slots.limit == 5
        assert agent.services._bg_subagent_slots.limit == 4

        await asyncio.wait_for(asyncio.gather(e2.wait(), e3.wait()), timeout=2.0)
        assert coord.peak_active == 3

        g1.set()
        g2.set()
        g3.set()
        for _ in range(50):
            if agent.services.background_tasks.live_count() == 0:
                break
            await asyncio.sleep(0.02)
        assert agent.services.background_tasks.live_count() == 0
        await pool.aclose()
    finally:
        set_constant_overrides({})


@pytest.mark.asyncio
async def test_registry_blocked_reason_ui_rendering_and_pool_slot_summary():
    reg = AgentRegistry()
    reg.start("sub1", title="Explore", model="m1", background=True)
    reg.set_status("sub1", QUEUED, activity="", blocked_reason="waiting_slot")
    reg.start("sub2", title="Worker", model="m1", background=True)
    reg.set_status("sub2", QUEUED, activity="", blocked_reason="waiting_shared_workspace")

    rows = reg.snapshot()
    by_name = {r.name: r for r in rows}
    assert by_name["sub1"].blocked_reason == "waiting_slot"
    assert by_name["sub2"].blocked_reason == "waiting_shared_workspace"

    # agent_panel renders blocked_reason when activity is empty (never hardcoding shared workspace).
    footer = "\n".join(ln.plain for ln in agent_panel_lines(rows, width=120))
    assert "queued (waiting_slot)" in footer
    assert "queued (waiting_shared_workspace)" in footer

    # Transitioning to RUNNING or DONE clears blocked_reason.
    reg.set_status("sub1", RUNNING, activity="思考中")
    reg.finish("sub2", DONE)
    rows2 = {r.name: r for r in reg.snapshot()}
    assert rows2["sub1"].blocked_reason == ""
    assert rows2["sub2"].blocked_reason == ""

    # Pool slot_summary reports (active_bg_slots, max_bg_slots, total_slots) across healthy tier1/tier2 endpoints.
    pool = ModelPool(
        {
            "lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:18090/v1", model="m1", tier="tier1", max_concurrency=4),
            "fast": ModelNodeConfig(name="fast", base_url="http://127.0.0.1:18091/v1", model="m2", tier="tier2", max_concurrency=2),
        },
        RoleRouting(lead="lead"),
    )
    assert pool.slot_summary() == (0, 5, 6)

    lead_ep = pool.models["lead"].endpoint
    fast_ep = pool.models["fast"].endpoint
    async with lead_ep.subagent_slot(shared_with_lead=True, background=True):
        async with fast_ep.subagent_slot(shared_with_lead=False, background=True):
            assert pool.slot_summary() == (2, 5, 6)

            panel = ActivityPanel(
                fetch_items=lambda: [coerce_activity_item(r) for r in rows],
                slot_summary_fn=pool.slot_summary,
            )
            rendered_list = "".join(frag[1] for frag in panel.render(120, 12))
            assert "slots 2/5" in rendered_list
            assert "queued (waiting_slot)" in rendered_list

            detail_panel = ActivityPanel(
                fetch_items=lambda: [coerce_activity_item(r) for r in rows],
                slot_summary_fn=pool.slot_summary,
                initial_id="sub2",
                initial_subview="detail",
            )
            rendered_detail = "".join(frag[1] for frag in detail_panel.render(120, 12))
            assert "slots 2/5" in rendered_detail
            assert "waiting_shared_workspace" in rendered_detail

    assert pool.slot_summary() == (0, 5, 6)
    await pool.aclose()
