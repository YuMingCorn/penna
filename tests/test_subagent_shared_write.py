"""Behavior tests for ADR 0019 shared-workspace writer serialization, isolation='shared', and slot-aligned cap."""

from __future__ import annotations

import asyncio
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from penna.cli.panels.activity import ActivityPanel, coerce_activity_item
from penna.cli.panels.agent import agent_panel_lines
from penna.config.defaults import set_constant_overrides
from penna.model.endpoint import Endpoint
from penna.model.pool import ModelNodeConfig, ModelPool
from penna.runtime import events as ev
from penna.runtime.agent.agent import Agent, RunConfig
from penna.runtime.subagent.registry import QUEUED
from penna.runtime.subagent.runner import effective_max_background_tasks
from penna.task.worktree import WorktreeManager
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


class _CoordinatedModel:
    name = "coord-model"
    base_url = "http://127.0.0.1:8080/v1"

    def __init__(self):
        self.active: set[str] = set()
        self.peak_active: int = 0
        self.entered: dict[str, asyncio.Event] = {}
        self.gates: dict[str, asyncio.Event] = {}
        self.order: list[str] = []

    def expect(self, tag: str) -> tuple[asyncio.Event, asyncio.Event]:
        ent = asyncio.Event()
        gate = asyncio.Event()
        self.entered[tag] = ent
        self.gates[tag] = gate
        return ent, gate

    async def stream(self, messages, tools):
        user_text = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
        tag = next((k for k in self.entered if k in user_text), "unknown")
        self.active.add(tag)
        self.order.append(f"start:{tag}")
        self.peak_active = max(self.peak_active, len(self.active))
        if tag in self.entered:
            self.entered[tag].set()
        try:
            if tag in self.gates:
                await self.gates[tag].wait()
            yield ev.TextDelta(text=f"done:{tag}")
        finally:
            self.active.discard(tag)
            self.order.append(f"end:{tag}")


def _init_dirty_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "base.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "base.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    # Dirty working tree forces isolation="auto" to skip worktree creation.
    (repo / "base.txt").write_text("dirty edit\n", encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_kind", ["non_git", "dirty_git"])
async def test_mutating_background_subagents_serialize_and_surface_queued_status(
    tmp_path: Path, workspace_kind: str
):
    work = tmp_path / workspace_kind
    work.mkdir(parents=True, exist_ok=True)
    if workspace_kind == "dirty_git":
        _init_dirty_git_repo(work)

    model = _CoordinatedModel()
    w1_entered, w1_gate = model.expect("WRITER1")
    w2_entered, w2_gate = model.expect("WRITER2")

    parent = make_agent(
        work,
        model,
        registry=default_tools(),
        mode="bypassPermissions",
        model_pool=ModelPool.single(model),
    )
    if workspace_kind == "dirty_git":
        parent.use_worktrees(WorktreeManager(work))
    parent.enable_subagents(max_turns=3)

    events_out: list[ev.Event] = []
    tool = parent.scope.tools.get("Agent")

    out1 = await tool.run(
        {"description": "writer 1", "prompt": "WRITER1 edit file", "subagent_type": "Worker", "background": True},
        _tool_ctx(parent, events_out, "c1"),
    )
    assert not out1.is_error
    await asyncio.wait_for(w1_entered.wait(), timeout=2.0)

    out2 = await tool.run(
        {"description": "writer 2", "prompt": "WRITER2 edit file", "subagent_type": "Worker", "background": True},
        _tool_ctx(parent, events_out, "c2"),
    )
    assert not out2.is_error
    assert "queued (shared workspace)" in out2.content

    # Give event loop a few ticks to confirm writer 2 does NOT overlap with writer 1.
    for _ in range(5):
        await asyncio.sleep(0.01)
    assert not w2_entered.is_set()
    assert model.peak_active == 1

    # Observable status in AgentRegistry, Agent(action="status"), footer panel, and Alt+J ActivityPanel.
    rows = parent.services.agent_registry.snapshot()
    by_name = {r.name: r for r in rows}
    assert by_name["sub2"].status == QUEUED
    assert by_name["sub2"].activity == "queued (shared workspace)"

    status_out = await tool.run({"action": "status"}, _tool_ctx(parent, events_out, "c3"))
    assert "queued (shared workspace)" in status_out.content

    footer_lines = "\n".join(ln.plain for ln in agent_panel_lines(rows, width=120))
    assert "queued (shared workspace)" in footer_lines

    panel = ActivityPanel(lambda: [coerce_activity_item(r) for r in rows])
    rendered_modal = "".join(frag[1] for frag in panel.render(120, 12))
    assert "queued (shared workspace)" in rendered_modal

    # Release writer 1 -> writer 2 acquires the lock and runs strictly after writer 1 finishes.
    w1_gate.set()
    await asyncio.wait_for(w2_entered.wait(), timeout=2.0)
    w2_gate.set()

    for _ in range(50):
        if parent.services.background_tasks.live_count() == 0:
            break
        await asyncio.sleep(0.02)
    assert parent.services.background_tasks.live_count() == 0
    assert model.peak_active == 1
    assert model.order == ["start:WRITER1", "end:WRITER1", "start:WRITER2", "end:WRITER2"]


@pytest.mark.asyncio
async def test_readonly_and_isolation_shared_run_concurrently_with_active_writer(tmp_path: Path):
    model = _CoordinatedModel()
    w1_ent, w1_gate = model.expect("WRITER1")
    exp_ent, exp_gate = model.expect("EXPLORE1")
    plan_ent, plan_gate = model.expect("PLAN1")
    sh_ent, sh_gate = model.expect("SHARED2")

    parent = make_agent(
        tmp_path,
        model,
        registry=default_tools(),
        mode="bypassPermissions",
        model_pool=ModelPool.single(model),
    )
    parent.enable_subagents(max_turns=3)

    events_out: list[ev.Event] = []
    tool = parent.scope.tools.get("Agent")

    await tool.run(
        {"description": "writer 1", "prompt": "WRITER1 work", "subagent_type": "Worker", "background": True},
        _tool_ctx(parent, events_out, "c1"),
    )
    await asyncio.wait_for(w1_ent.wait(), timeout=2.0)

    # Read-only Explore, read-only Plan, and explicit isolation="shared" Worker all bypass the writer lock.
    r_exp = await tool.run(
        {"description": "explore", "prompt": "EXPLORE1 scan", "subagent_type": "Explore", "background": True},
        _tool_ctx(parent, events_out, "c2"),
    )
    r_plan = await tool.run(
        {"description": "plan", "prompt": "PLAN1 design", "subagent_type": "Plan", "background": True},
        _tool_ctx(parent, events_out, "c3"),
    )
    r_shared = await tool.run(
        {
            "description": "shared writer",
            "prompt": "SHARED2 disjoint file",
            "subagent_type": "Worker",
            "isolation": "shared",
            "background": True,
        },
        _tool_ctx(parent, events_out, "c4"),
    )
    assert not r_exp.is_error and not r_plan.is_error and not r_shared.is_error

    await asyncio.wait_for(
        asyncio.gather(exp_ent.wait(), plan_ent.wait(), sh_ent.wait()),
        timeout=2.0,
    )
    assert model.peak_active == 4

    w1_gate.set()
    exp_gate.set()
    plan_gate.set()
    sh_gate.set()
    for _ in range(50):
        if parent.services.background_tasks.live_count() == 0:
            break
        await asyncio.sleep(0.02)
    assert parent.services.background_tasks.live_count() == 0


@dataclass
class _StubProbe:
    healthy: bool


class _StubModel:
    def __init__(self, endpoint: Endpoint, *, healthy: bool = True, concurrency_setting: int | None = None):
        self.endpoint = endpoint
        self.concurrency_setting = concurrency_setting
        self.global_concurrency = None
        self.last_probe = _StubProbe(healthy=healthy)
        endpoint.members.append(self)

    def derived_concurrency(self) -> int:
        return self.endpoint.reported_slots or 1


class _StubPool:
    def __init__(self, models: dict[str, Any], configs: dict[str, NodeConfig], lead_name: str):
        self.models = models
        self.configs = configs
        self._lead_name = lead_name

    def lead_endpoint(self) -> Any:
        m = self.models.get(self._lead_name)
        return getattr(m, "endpoint", None) if m is not None else None

    def is_node_usable(self, name: str) -> bool:
        m = self.models.get(name)
        if m is None:
            return False
        lp = getattr(m, "last_probe", None)
        return lp is None or lp.healthy


def test_effective_max_background_tasks_slot_clamping_and_explicit_override():
    # 1. Single local node probed with 1 slot (lead-shared -> 0 bg slots) -> clamped to minimum 2.
    ep1 = Endpoint()
    ep1.reported_slots = 1
    m1 = _StubModel(ep1)
    ep1.refresh()
    pool1 = _StubPool({"lead": m1}, {"lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:8080/v1", tier="tier1")}, "lead")
    assert effective_max_background_tasks(pool1, 8, explicit=False) == 2

    # 2. Single local node probed with 4 slots (lead-shared -> 3 bg slots) -> 3.
    ep2 = Endpoint()
    ep2.reported_slots = 4
    m2 = _StubModel(ep2)
    ep2.refresh()
    pool2 = _StubPool({"lead": m2}, {"lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:8080/v1", tier="tier1")}, "lead")
    assert effective_max_background_tasks(pool2, 8, explicit=False) == 3

    # 3. Healthy tier1 (2 slots, lead-shared -> 1) + healthy tier2 (4 slots -> 4) + unhealthy tier2 (8 slots -> ignored) => 5.
    ep_t1, ep_t2, ep_dead = Endpoint(), Endpoint(), Endpoint()
    ep_t1.reported_slots, ep_t2.reported_slots, ep_dead.reported_slots = 2, 4, 8
    mt1 = _StubModel(ep_t1, healthy=True)
    mt2 = _StubModel(ep_t2, healthy=True)
    mdead = _StubModel(ep_dead, healthy=False)
    ep_t1.refresh()
    ep_t2.refresh()
    ep_dead.refresh()
    pool3 = _StubPool(
        {"lead": mt1, "fast": mt2, "dead": mdead},
        {
            "lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:8080/v1", tier="tier1"),
            "fast": ModelNodeConfig(name="fast", base_url="http://127.0.0.1:8081/v1", tier="tier2"),
            "dead": ModelNodeConfig(name="dead", base_url="http://127.0.0.1:8082/v1", tier="tier2"),
        },
        "lead",
    )
    assert effective_max_background_tasks(pool3, 8, explicit=False) == 5

    # 4. High-concurrency endpoint (16 manual slots, lead-shared -> 15) -> clamped to maximum 8.
    ep_hi = Endpoint()
    m_hi = _StubModel(ep_hi, concurrency_setting=16)
    ep_hi.refresh()
    pool4 = _StubPool({"cloud": m_hi}, {"cloud": ModelNodeConfig(name="cloud", base_url="http://127.0.0.1:8080/v1", tier="tier1")}, "cloud")
    assert effective_max_background_tasks(pool4, 8, explicit=False) == 8

    # 5. Unprobed default endpoint -> fallback min(4, configured_limit).
    ep_def = Endpoint()
    m_def = _StubModel(ep_def)
    ep_def.refresh()
    pool5 = _StubPool({"lead": m_def}, {"lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:8080/v1", tier="tier1")}, "lead")
    assert effective_max_background_tasks(pool5, 8, explicit=False) == 4
    assert effective_max_background_tasks(pool5, 2, explicit=False) == 2

    # 6. Explicit user override always wins verbatim (both above 8 and below 2).
    assert effective_max_background_tasks(pool1, 12, explicit=True) == 12
    assert effective_max_background_tasks(pool4, 1, explicit=True) == 1


def test_run_config_tracks_explicit_max_background_tasks_override():
    try:
        set_constant_overrides({})
        assert RunConfig().max_background_tasks_explicit is False
        assert RunConfig(max_background_tasks=3).max_background_tasks_explicit is True

        set_constant_overrides({"MAX_BACKGROUND_TASKS": 6})
        cfg = RunConfig()
        assert cfg.max_background_tasks == 6
        assert cfg.max_background_tasks_explicit is True
    finally:
        set_constant_overrides({})


@pytest.mark.asyncio
async def test_excess_background_subagents_queue_in_background_instead_of_overflowing_to_foreground(tmp_path: Path):
    """When probed slot concurrency (bg_limit=2) is full, excess default-background subagents queue in background."""
    ep = Endpoint()
    ep.reported_slots = 2

    class _SlottedCoordinatedModel(_CoordinatedModel):
        def __init__(self):
            super().__init__()
            self.endpoint = ep
            self.concurrency_setting = None
            self.global_concurrency = None
            self.last_probe = _StubProbe(healthy=True)
            ep.members.append(self)

        def derived_concurrency(self) -> int:
            return ep.reported_slots or 1

    model = _SlottedCoordinatedModel()
    ep.refresh()
    # Configure endpoint background_subagent_semaphore to allow 2 here so we isolate bg_exec_slots=2 concurrency cap
    ep.background_subagent_semaphore.set_limit(2)
    ep.subagent_semaphore.set_limit(2)

    e1, g1 = model.expect("EXP1")
    e2, g2 = model.expect("EXP2")
    e3, g3 = model.expect("EXP3")
    e4, g4 = model.expect("EXP4")

    pool = ModelPool.single(model)
    parent = make_agent(
        tmp_path,
        model,
        registry=default_tools(),
        mode="plan",
        model_pool=pool,
    )
    parent.enable_subagents(max_turns=3)
    assert effective_max_background_tasks(pool, parent.config.max_background_tasks, explicit=False) == 2

    events_out: list[ev.Event] = []
    tool = parent.scope.tools.get("Agent")

    out1 = await tool.run({"description": "exp 1", "prompt": "EXP1 scan", "subagent_type": "Explore", "background": True}, _tool_ctx(parent, events_out, "c1"))
    out2 = await tool.run({"description": "exp 2", "prompt": "EXP2 scan", "subagent_type": "Explore", "background": True}, _tool_ctx(parent, events_out, "c2"))
    await asyncio.wait_for(asyncio.gather(e1.wait(), e2.wait()), timeout=2.0)

    # 3rd and 4th background spawns must NOT fail or suggest background=false; they queue cleanly in background
    out3 = await tool.run({"description": "exp 3", "prompt": "EXP3 scan", "subagent_type": "Explore", "background": True}, _tool_ctx(parent, events_out, "c3"))
    out4 = await tool.run({"description": "exp 4", "prompt": "EXP4 scan", "subagent_type": "Explore", "background": True}, _tool_ctx(parent, events_out, "c4"))

    assert not out1.is_error and not out2.is_error
    assert not out3.is_error, out3.content
    assert not out4.is_error, out4.content
    assert "background=false" not in out3.content and "background=false" not in out4.content
    assert "queued (slot limit)" in out3.content and "queued (slot limit)" in out4.content

    for _ in range(5):
        await asyncio.sleep(0.01)
    assert model.peak_active == 2
    assert not e3.is_set() and not e4.is_set()

    rows = {r.name: r for r in parent.services.agent_registry.snapshot()}
    assert rows["sub3"].status == QUEUED and "queued (slot limit)" in rows["sub3"].activity
    assert rows["sub4"].status == QUEUED and "queued (slot limit)" in rows["sub4"].activity

    g1.set()
    g2.set()
    await asyncio.wait_for(asyncio.gather(e3.wait(), e4.wait()), timeout=2.0)
    assert model.peak_active == 2
    g3.set()
    g4.set()
    for _ in range(50):
        if parent.services.background_tasks.live_count() == 0:
            break
        await asyncio.sleep(0.02)
    assert parent.services.background_tasks.live_count() == 0


@pytest.mark.asyncio
async def test_explicit_background_cap_error_never_suggests_foreground_overflow(tmp_path: Path):
    model = _CoordinatedModel()
    e1, g1 = model.expect("T1")
    e2, g2 = model.expect("T2")

    parent = make_agent(
        tmp_path,
        model,
        registry=default_tools(),
        mode="plan",
        model_pool=ModelPool.single(model),
    )
    parent.reconfigure(max_background_tasks=2, max_background_tasks_explicit=True)
    parent.enable_subagents(max_turns=3)
    events_out: list[ev.Event] = []
    tool = parent.scope.tools.get("Agent")

    r1 = await tool.run({"description": "t1", "prompt": "T1", "subagent_type": "Explore", "background": True}, _tool_ctx(parent, events_out, "c1"))
    r2 = await tool.run({"description": "t2", "prompt": "T2", "subagent_type": "Explore", "background": True}, _tool_ctx(parent, events_out, "c2"))
    await asyncio.wait_for(asyncio.gather(e1.wait(), e2.wait()), timeout=2.0)
    assert not r1.is_error and not r2.is_error

    r3 = await tool.run({"description": "t3", "prompt": "T3", "subagent_type": "Explore", "background": True}, _tool_ctx(parent, events_out, "c3"))
    assert r3.is_error
    assert "or run this subagent in the foreground" not in r3.content
    assert "Do not retry with background=false" in r3.content

    g1.set()
    g2.set()
    for _ in range(50):
        if parent.services.background_tasks.live_count() == 0:
            break
        await asyncio.sleep(0.02)
