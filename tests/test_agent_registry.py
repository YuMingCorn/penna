"""子 agent 登記表：派出 → 活動 → 結束（前景與背景）、失敗留著、完成 30 秒後隱藏、tokens 來自子 agent 的帳本。"""
from __future__ import annotations

import time

import pytest

from penna.runtime import events as ev
from penna.runtime.agent_registry import DONE, FAILED, MAIN, RUNNING, STOPPED, AgentRegistry
from penna.runtime.usage import UsageTracker

from .runner_helpers import wait_task
from .test_subagent_reporting import _agent, _run, _sub_script, call, text, usage, FakeModel


def _now() -> float:
    return time.monotonic()


@pytest.mark.asyncio
async def test_foreground_subagent_goes_from_running_with_activity_to_done_with_child_tokens(tmp_path):
    lead = FakeModel([*call("Agent", {"description": "look", "prompt": "read a.txt", "background": False}, "a1"), usage(1000, 50)],
                     [*text("done"), usage(1200, 30)])
    ctx = _agent(tmp_path, lead, _sub_script())
    reg = ctx.services.agent_registry
    seen: list[tuple[str, str, int]] = []
    from penna.runtime.loop import query
    async for e in query("go", ctx):
        if isinstance(e, ev.ToolProgress):
            rows = {r.name: r for r in reg.snapshot(_now())}
            sub = next(r for r in rows.values() if r.name != MAIN)
            seen.append((sub.status, sub.activity, sub.prompt_tokens))
    assert any(s == RUNNING and a == "執行 Read" for s, a, _ in seen)

    rows = reg.snapshot(_now())
    assert [r.name for r in rows][0] == MAIN
    sub = rows[1]
    assert (sub.status, sub.description, sub.background, sub.activity) == (DONE, "look", False, "")
    assert (sub.prompt_tokens, sub.completion_tokens) == (700, 100)
    assert rows[0].prompt_tokens == ctx.scope.usage.total.prompt_tokens  # main 含子孫


@pytest.mark.asyncio
async def test_background_subagent_is_registered_and_finishes(tmp_path):
    lead = FakeModel([*call("Agent", {"description": "bg", "prompt": "read a.txt", "background": True}, "a1"),
                      usage(500, 10)], [*text("later"), usage(600, 10)])
    ctx = _agent(tmp_path, lead, _sub_script())
    await _run(ctx)
    await wait_task(ctx.services.background_tasks, "task_1", timeout=10)
    sub = ctx.services.agent_registry.snapshot(_now())[1]
    assert (sub.status, sub.background, sub.prompt_tokens, sub.completion_tokens) == (DONE, True, 700, 100)
    await ctx.services.background_tasks.shutdown()


def test_observe_sets_activity_and_new_turn_clears_it():
    reg = AgentRegistry()
    reg.start("a")
    reg.observe("a", ev.ToolCall(id="1", name="Grep", args={}))
    assert reg.snapshot(_now())[0].activity == "執行 Grep"
    reg.observe("a", ev.TurnStart(turn=2))
    assert reg.snapshot(_now())[0].activity == ""


def test_failed_stays_until_cleared_and_done_hides_after_30s():
    reg = AgentRegistry()
    reg.start("ok")
    reg.start("bad")
    reg.start("live")
    reg.finish("ok", DONE)
    reg.finish("bad", FAILED)
    t = _now()
    assert {r.name for r in reg.snapshot(t + 29)} == {"ok", "bad", "live"}
    assert {r.name for r in reg.snapshot(t + 31)} == {"bad", "live"}
    assert {r.name for r in reg.snapshot(t + 9999)} == {"bad", "live"}
    reg.clear("live")                      # 執行中不能清
    reg.clear("bad")
    assert {r.name for r in reg.snapshot(t + 9999)} == {"live"}


def test_elapsed_stops_at_finish_and_main_is_first():
    reg = AgentRegistry()
    reg.start("a")
    reg.attach_main(UsageTracker("lead"))
    reg.finish("a", STOPPED)
    row = [r for r in reg.snapshot(_now() + 10) if r.name == "a"][0]
    assert row.elapsed_s < 1 and row.status == STOPPED
    assert reg.snapshot(_now())[0].name == MAIN


def test_stop_calls_handle_only_while_running():
    reg = AgentRegistry()
    calls: list[int] = []
    reg.start("a", background=True, stop=lambda: calls.append(1) or True)
    assert reg.snapshot(_now())[0].stoppable
    assert reg.stop("a") and calls == [1]
    reg.finish("a", STOPPED)
    assert not reg.stop("a") and calls == [1]


@pytest.mark.asyncio
async def test_a_subagent_is_shown_by_its_type_not_its_internal_id(tmp_path):
    lead = FakeModel([*call("Agent", {"description": "look", "prompt": "read a.txt", "background": False}, "a1"), usage(1000, 50)],
                     [*text("done"), usage(1200, 30)])
    ctx = _agent(tmp_path, lead, _sub_script())
    from penna.runtime.loop import query
    spawned = [e async for e in query("go", ctx) if isinstance(e, ev.SubagentSpawned)]
    assert [e.title for e in spawned] == ["general-purpose"]
    sub = ctx.services.agent_registry.snapshot(_now())[1]
    assert sub.title == "general-purpose" and sub.title != sub.name


@pytest.mark.asyncio
async def test_plain_mode_names_the_agent_type_at_spawn_and_at_finish(tmp_path):
    import io
    from rich.console import Console
    from penna.cli.render import Renderer
    lead = FakeModel([*call("Agent", {"description": "look", "prompt": "read a.txt", "background": False}, "a1"), usage(1000, 50)],
                     [*text("done"), usage(1200, 30)])
    ctx = _agent(tmp_path, lead, _sub_script())
    out = io.StringIO()
    r = Renderer(Console(file=out, width=120, color_system=None))
    from penna.runtime.loop import query
    async for e in query("go", ctx):
        if isinstance(e, (ev.SubagentSpawned, ev.SubagentFinished)):
            r.handle(e)
    lines = [ln for ln in out.getvalue().splitlines() if "子 agent" in ln]
    assert len(lines) == 2 and all("general-purpose" in ln and "sub1" not in ln for ln in lines), lines
