"""Regression and idempotency tests for Slice E runtime agent decomposition."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from penna.context.compact import CompactionConfig
from penna.context.precompute import SidecarState
from penna.context.project import Block
from penna.context.session import Session
from penna.runtime.agent import agent as agent_mod
from penna.runtime.agent import prompt_ops
from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
from penna.runtime.agent.config import PROMPT_CONFIG_FIELDS
from penna.runtime.agent.services import RuntimeServices as ServicesRuntimeServices
from penna.tools.base import Tool, ToolOutput, ToolRegistry
from penna.utils import events as ev


class _DummySidecar:
    def __init__(self) -> None:
        self.state = SidecarState.READY
        self.snapshot = 4
        self.error = ""
        self.reason = ""
        self.model = "dummy-model"
        self.activity_id = ""
        self.discard_calls: list[tuple[str, bool]] = []

    def discard(self, reason: str, *, defer_disk: bool = False) -> None:
        self.reason = reason
        self.state = SidecarState.DISCARDED
        self.discard_calls.append((reason, defer_disk))


def _make_agent(tmp_path: Path, *, config: RunConfig | None = None, persist: bool = False) -> Agent:
    sess = Session(tmp_path / "sess.jsonl", persist=persist, workdir=tmp_path)
    return Agent.create(tmp_path, None, sess, config=config)


def test_agent_public_reexports_and_services_identity() -> None:
    expected = {
        "Agent",
        "AskUserFn",
        "BackgroundPermissionDecision",
        "BackgroundPermissionRequest",
        "RunConfig",
        "RuntimeServices",
        "SteerFn",
        "child_session",
        "resolve_subagent_token_budget",
    }
    assert expected.issubset(set(agent_mod.__all__))
    for name in expected:
        assert hasattr(agent_mod, name)
    assert RuntimeServices is ServicesRuntimeServices


@pytest.mark.asyncio
async def test_runtime_services_aclose_is_idempotent(tmp_path: Path) -> None:
    services = RuntimeServices.minimal(tmp_path)
    await services.aclose()
    await services.aclose()


def test_runtime_services_locks_slots_and_background_event_sink(tmp_path: Path) -> None:
    services = RuntimeServices.minimal(tmp_path)
    assert services.next_owner_id() == 1
    assert services.next_owner_id() == 2

    lock_a = services.shared_workspace_lock(tmp_path)
    lock_b = services.shared_workspace_lock(tmp_path / "." / "sub" / "..")
    assert lock_a is lock_b

    sem = services.bg_subagent_slots(2)
    assert services.bg_subagent_slots(5) is sem
    assert sem.limit == 5

    seen: list[ev.Event] = []
    services.emit_background_event(ev.Notice(text="ignored-when-no-sink"))
    services.set_background_event_sink(seen.append)
    services.emit_background_event(ev.Notice(text="delivered"))
    assert len(seen) == 1

    def _boom(_event: ev.Event) -> None:
        raise RuntimeError("sink failed")

    services.set_background_event_sink(_boom)
    services.emit_background_event(ev.Notice(text="isolated"))


def test_reconfigure_static_prompt_snapshot_and_idempotency(tmp_path: Path) -> None:
    assert set(agent_mod._prompt_config_snapshot(RunConfig())) == set(PROMPT_CONFIG_FIELDS)
    assert set(agent_mod._CONFIG_SETTERS) == set(RunConfig.__dataclass_fields__)

    agent = _make_agent(tmp_path)
    blocks_initial = agent.system_prompt_blocks()
    assert agent._frozen_prompt is not None
    sidecar = _DummySidecar()
    setattr(agent, "sidecar", sidecar)

    # Non-prompt change does not bust frozen prompt or discard sidecar.
    agent.reconfigure(max_turns=12)
    assert agent._frozen_prompt is not None
    assert agent.sidecar is sidecar
    assert sidecar.discard_calls == []

    # Mode change stays out of frozen prefix and keeps sidecar intact.
    agent.reconfigure(mode="plan")
    assert agent._frozen_prompt is not None
    assert agent.sidecar is sidecar
    assert sidecar.discard_calls == []

    # Idempotent reconfigure with identical language value is a strict no-op.
    agent.reconfigure(language=agent.config.language)
    assert agent._frozen_prompt is not None
    assert agent.sidecar is sidecar
    assert sidecar.discard_calls == []

    # Bidirectional memory_recall <-> memory_select parity.
    agent.reconfigure(memory_recall="index_only")
    assert agent.config.memory_select is False
    agent.reconfigure(memory_select=True)
    assert agent.config.memory_recall == "auto"

    # Prompt-affecting language change invalidates frozen prompt and discards sidecar.
    new_lang = "en" if agent.config.language != "en" else "zh-TW"
    agent.reconfigure(language=new_lang)
    assert agent._frozen_prompt is None
    assert agent.sidecar is None
    assert sidecar.discard_calls == [("system prompt changed", False)]
    assert agent.system_prompt_blocks() != blocks_initial or new_lang == agent.config.language

    # Compaction strategy change discards sidecar.
    sidecar2 = _DummySidecar()
    setattr(agent, "sidecar", sidecar2)
    other_strategy = "sync" if agent.config.compaction.strategy != "sync" else "precompute"
    agent.reconfigure(compaction=replace(CompactionConfig(), strategy=other_strategy))
    assert agent.sidecar is None
    assert sidecar2.discard_calls == [("compaction strategy changed", False)]

    # Unknown RunConfig key fails fast with TypeError.
    with pytest.raises(TypeError, match="no field"):
        agent.reconfigure(nonexistent_field=123)


def test_take_system_reminder_idempotency(tmp_path: Path) -> None:
    agent = _make_agent(tmp_path)
    first = agent.take_system_reminder(today="2026-12-30")
    assert "<system-reminder>" in first
    assert "2026-12-30" in first

    assert agent.take_system_reminder(today="2026-12-30") == ""

    agent.reconfigure(mode="plan")
    changed_mode = agent.take_system_reminder(today="2026-12-30")
    assert "<system-reminder>" in changed_mode
    assert "plan" in changed_mode
    assert agent.take_system_reminder(today="2026-12-30") == ""

    changed_day = agent.take_system_reminder(today="2026-12-31")
    assert "2026-12-31" in changed_day


def test_prompt_ops_pure_builders_and_hides_tool(tmp_path: Path) -> None:
    blocks = [
        Block("base", "base text"),
        Block("project", "proj text"),
        Block("額外上下文（system_prompt_extra）", "extra"),
        Block("延遲載入工具目錄", "catalog"),
    ]
    prefix = prompt_ops.static_prefix_blocks(blocks)
    assert [b.name for b in prefix] == ["base", "project"]

    async def _noop(_args: dict[str, object], _ctx: object) -> ToolOutput:
        return ToolOutput(content="ok")

    plan_tool = Tool(name="EnterPlanMode", description="plan", parameters={}, run=_noop)
    worktree_tool = Tool(name="EnterWorktree", description="wt", parameters={}, run=_noop)
    ask_tool = Tool(name="AskUser", description="ask", parameters={}, run=_noop, needs_user=True)
    read_tool = Tool(name="Read", description="read", parameters={}, run=_noop, read_only=True)

    registry = ToolRegistry().add(plan_tool, worktree_tool, ask_tool, read_tool)
    lead = _make_agent(tmp_path, persist=True)
    lead.scope.tools = registry

    assert prompt_ops.hides_tool(lead, plan_tool) is True
    assert prompt_ops.hides_tool(lead, ask_tool) is True
    assert prompt_ops.hides_tool(lead, read_tool) is False
    assert prompt_ops.hides_tool(lead, worktree_tool) is False

    child = lead.spawn_child("worker")
    assert prompt_ops.hides_tool(child, worktree_tool) is True
    assert prompt_ops.hides_tool(child, plan_tool) is True

    scope = prompt_ops.build_check_scope(lead)
    assert scope.mode == lead.config.mode
    assert scope.is_lead is True

    messages, schemas = prompt_ops.build_main_request(lead)
    assert messages[0]["role"] == "system"
    assert isinstance(messages[0]["content"], str)
    schema_names = {s["function"]["name"] for s in schemas if isinstance(s.get("function"), dict)}
    assert "Read" in schema_names
    assert "AskUser" not in schema_names


def test_sidecar_deferred_flush_is_idempotent(tmp_path: Path) -> None:
    agent = _make_agent(tmp_path)
    calls: list[str] = []
    agent._pending_sidecar_writes.append(lambda: calls.append("a"))
    agent.flush_pending_sidecar_disk()
    agent.flush_pending_sidecar_disk()
    assert calls == ["a"]

    fake_sidecar = SimpleNamespace(
        state=SidecarState.PENDING,
        snapshot=3,
        error="",
        reason="",
        model="m1",
        activity_id="",
        discard=lambda reason: calls.append(f"discard:{reason}"),
    )
    changed = agent.sidecar_changed
    changed(fake_sidecar)
    assert fake_sidecar.activity_id.startswith("summary-")
    fake_sidecar.state = SidecarState.READY
    changed(fake_sidecar)
