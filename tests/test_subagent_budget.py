"""Behavior tests for ADR 0019 two-tier hybrid token budget isolation."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from penna.model.dialect import WindowFact
from penna.model.pool import ModelPool
from penna.runtime import events as ev
from penna.runtime.agent.agent import Agent, RunConfig, resolve_subagent_token_budget
from penna.runtime.core.loop import query
from penna.tools import default_tools
from penna.tools.base import ToolContext

from .agent_factory import make_agent
from .fake import call


class _WindowedScriptedModel:
    name = "windowed-model"
    base_url = "http://127.0.0.1:8080/v1"

    def __init__(self, window_tokens: int, handler: Any):
        self.window = WindowFact(window_tokens, "engine", window_tokens, 0)
        self._handler = handler
        self.calls: list[dict[str, Any]] = []

    async def stream(self, messages, tools):
        self.calls.append({"messages": messages, "tools": tools})
        async for e in self._handler(messages, tools):
            yield e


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


def test_resolve_subagent_token_budget_auto_fallback_and_hard_cap():
    auto_cfg = RunConfig(token_budget="auto")
    assert resolve_subagent_token_budget(auto_cfg, 10_000) == 250_000
    assert resolve_subagent_token_budget(auto_cfg, 0) == 2_000_000

    capped_cfg = RunConfig(token_budget=50_000)
    assert resolve_subagent_token_budget(capped_cfg, 10_000) == 50_000

    large_cap_cfg = RunConfig(token_budget=1_000_000)
    assert resolve_subagent_token_budget(large_cap_cfg, 10_000) == 250_000


@pytest.mark.asyncio
async def test_runaway_subagent_hits_own_budget_without_killing_healthy_sibling(tmp_path: Path):
    """Runaway child exceeding window * 25 stops itself with Partial Handoff while healthy sibling finishes."""
    (tmp_path / "f.txt").write_text("data\n", encoding="utf-8")
    sibling_b_turn1_done = asyncio.Event()
    release_sibling_b = asyncio.Event()
    turn_counts = {"runaway": 0, "healthy": 0}

    async def handle(messages, tools):
        user_text = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
        if "RUNAWAY" in user_text:
            turn_counts["runaway"] += 1
            for e in call("Write", {"file_path": "partial.txt", "content": "progress\n"}, id_="rw1"):
                yield e
            # Window is 1_000 -> subagent budget is 25_000 -> 30_000 exhausts ONLY this child.
            yield ev.Usage(prompt_tokens=20_000, completion_tokens=10_000, total_tokens=30_000)
            return
        if "HEALTHY" in user_text:
            turn_counts["healthy"] += 1
            if turn_counts["healthy"] == 1:
                sibling_b_turn1_done.set()
                await release_sibling_b.wait()
                for e in call("Read", {"file_path": "f.txt"}, id_="hr1"):
                    yield e
                yield ev.Usage(prompt_tokens=300, completion_tokens=200, total_tokens=500)
            else:
                yield ev.TextDelta(text="HEALTHY-SIBLING-COMPLETE")
                yield ev.Usage(prompt_tokens=200, completion_tokens=100, total_tokens=300)
            return
        yield ev.TextDelta(text="lead ok")

    model = _WindowedScriptedModel(1_000, handle)
    parent = make_agent(
        tmp_path,
        model,
        registry=default_tools(),
        mode="bypassPermissions",
        model_pool=ModelPool.single(model),
    )
    parent.start_request()  # outer auto budget = 1_000 * 100 = 100_000
    assert parent.scope.run.ledger.budget == 100_000
    assert parent.scope.run.hard_outer_budget is False
    parent.enable_subagents(max_turns=5)

    bg_events: list[ev.Event] = []
    parent.services.set_background_event_sink(bg_events.append)
    fg_events: list[ev.Event] = []
    tool = parent.scope.tools.get("Agent")

    r1 = await tool.run(
        {"description": "runaway", "prompt": "RUNAWAY task", "background": True, "isolation": "shared"},
        _tool_ctx(parent, fg_events, "c1"),
    )
    r2 = await tool.run(
        {"description": "healthy", "prompt": "HEALTHY task", "background": True, "isolation": "shared"},
        _tool_ctx(parent, fg_events, "c2"),
    )
    assert not r1.is_error and not r2.is_error

    await asyncio.wait_for(sibling_b_turn1_done.wait(), timeout=2.0)
    # Wait for runaway subagent to halt on its own token_budget before releasing healthy sibling.
    for _ in range(50):
        if any(isinstance(e, ev.SubagentFinished) and e.stop_reason == "token_budget" for e in bg_events):
            break
        await asyncio.sleep(0.02)
    assert any(isinstance(e, ev.SubagentFinished) and e.stop_reason == "token_budget" for e in bg_events)

    release_sibling_b.set()
    for _ in range(50):
        if parent.services.background_tasks.live_count() == 0:
            break
        await asyncio.sleep(0.02)
    assert parent.services.background_tasks.live_count() == 0

    records = {r.agent_name: r for r in parent.services.background_tasks.drain(parent.scope.task_owner)}
    assert "Partial Handoff" in str(records["sub1"].result)
    assert "partial.txt" in str(records["sub1"].result)
    assert getattr(records["sub1"].result, "failed", False) is True

    assert "HEALTHY-SIBLING-COMPLETE" in str(records["sub2"].result)
    assert getattr(records["sub2"].result, "failed", False) is False
    # Runaway child made only 1 model call (zero wrap-up LLM call on token_budget).
    assert turn_counts["runaway"] == 1
    assert turn_counts["healthy"] == 2
    # Both children's usage rolled up into the parent's outer ledger.
    assert parent.scope.run.ledger.used == 30_800


@pytest.mark.asyncio
async def test_outer_auto_budget_exhausted_blocks_new_spawns_without_killing_inflight_sibling(tmp_path: Path):
    """Exhausting auto outer budget stops lead & rejects new spawns, but never kills an in-flight healthy child."""
    (tmp_path / "f.txt").write_text("ok\n", encoding="utf-8")
    child_paused = asyncio.Event()
    release_child = asyncio.Event()
    child_turns = 0

    async def handle(messages, tools):
        nonlocal child_turns
        user_text = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
        if "INFLIGHT" in user_text:
            child_turns += 1
            if child_turns == 1:
                for e in call("Read", {"file_path": "f.txt"}, id_="r1"):
                    yield e
                yield ev.Usage(prompt_tokens=200, completion_tokens=100, total_tokens=300)
                child_paused.set()
                await release_child.wait()
            else:
                yield ev.TextDelta(text="SURVIVED-AUTO-OUTER-EXHAUSTION")
                yield ev.Usage(prompt_tokens=200, completion_tokens=100, total_tokens=300)
            return
        yield ev.TextDelta(text="lead should stop before answering")

    model = _WindowedScriptedModel(1_000, handle)
    parent = make_agent(
        tmp_path,
        model,
        registry=default_tools(),
        mode="bypassPermissions",
        model_pool=ModelPool.single(model),
    )
    parent.start_request()
    parent.enable_subagents(max_turns=5)

    fg_events: list[ev.Event] = []
    tool = parent.scope.tools.get("Agent")
    spawn1 = await tool.run(
        {"description": "inflight", "prompt": "INFLIGHT work", "background": True, "isolation": "shared"},
        _tool_ctx(parent, fg_events, "c1"),
    )
    assert not spawn1.is_error
    await asyncio.wait_for(child_paused.wait(), timeout=2.0)

    # Exhaust parent's AUTO outer ledger (100_000 tokens).
    parent.scope.run.charge(100_000)
    assert parent.scope.run.ledger.exhausted

    # New spawn MUST be rejected cleanly to prevent N*N delegation burn.
    spawn2 = await tool.run(
        {"description": "blocked", "prompt": "new work", "background": True, "isolation": "shared"},
        _tool_ctx(parent, fg_events, "c2"),
    )
    assert spawn2.is_error
    assert "budget" in spawn2.content.lower()

    # Release the already-running healthy sibling: it MUST complete turn 2 cleanly!
    release_child.set()
    for _ in range(50):
        if parent.services.background_tasks.live_count() == 0:
            break
        await asyncio.sleep(0.02)
    assert parent.services.background_tasks.live_count() == 0

    recs = parent.services.background_tasks.drain(parent.scope.task_owner)
    assert len(recs) == 1
    assert "SURVIVED-AUTO-OUTER-EXHAUSTION" in str(recs[0].result)
    assert getattr(recs[0].result, "failed", False) is False


@pytest.mark.asyncio
async def test_explicit_hard_max_query_tokens_kills_lead_and_active_siblings(tmp_path: Path):
    """Explicit max_query_tokens > 0 is a hard global kill switch across lead and active subagents."""
    (tmp_path / "f.txt").write_text("ok\n", encoding="utf-8")
    child_paused = asyncio.Event()
    release_child = asyncio.Event()
    child_turns = 0

    async def handle(messages, tools):
        nonlocal child_turns
        user_text = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
        if "HARDCAP" in user_text:
            child_turns += 1
            for e in call("Read", {"file_path": "f.txt"}, id_=f"r{child_turns}"):
                yield e
            yield ev.Usage(prompt_tokens=200, completion_tokens=100, total_tokens=300)
            if child_turns == 1:
                child_paused.set()
                await release_child.wait()
            return
        yield ev.TextDelta(text="lead")

    model = _WindowedScriptedModel(10_000, handle)
    parent = make_agent(
        tmp_path,
        model,
        registry=default_tools(),
        mode="bypassPermissions",
        token_budget=10_000,  # explicit hard cap!
        model_pool=ModelPool.single(model),
    )
    parent.start_request()
    assert parent.scope.run.hard_outer_budget is True
    parent.enable_subagents(max_turns=5)

    fg_events: list[ev.Event] = []
    tool = parent.scope.tools.get("Agent")
    spawn1 = await tool.run(
        {"description": "hardcap child", "prompt": "HARDCAP work", "background": True, "isolation": "shared"},
        _tool_ctx(parent, fg_events, "c1"),
    )
    assert not spawn1.is_error
    await asyncio.wait_for(child_paused.wait(), timeout=2.0)

    # Exhaust the explicit hard outer budget while sibling is in flight.
    parent.scope.run.charge(10_000)
    release_child.set()

    for _ in range(50):
        if parent.services.background_tasks.live_count() == 0:
            break
        await asyncio.sleep(0.02)
    assert parent.services.background_tasks.live_count() == 0

    recs = parent.services.background_tasks.drain(parent.scope.task_owner)
    assert len(recs) == 1
    assert getattr(recs[0].result, "failed", False) is True
    assert "token_budget" in str(recs[0].result)
    assert "Partial Handoff" in str(recs[0].result)
    assert child_turns == 1  # halted before turn 2!

    # Lead query with exhausted hard cap also stops cleanly.
    lead_model = _WindowedScriptedModel(
        10_000,
        lambda m, t: _yield_once(
            *call("Read", {"file_path": "f.txt"}, id_="lr1"),
            ev.Usage(prompt_tokens=6_000, completion_tokens=5_000, total_tokens=11_000),
        ),
    )
    lead = make_agent(
        tmp_path,
        lead_model,
        registry=default_tools(),
        mode="bypassPermissions",
        token_budget=10_000,
    )
    lead_events = [e async for e in query("read f.txt", lead)]
    done = next(e for e in lead_events if isinstance(e, ev.Done))
    assert done.stop_reason == "token_budget"


async def _yield_once(*events: ev.Event):
    for e in events:
        yield e
