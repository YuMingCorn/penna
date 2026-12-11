"""子 agent 回報：即時進度、SubagentFinished 的用量／費用／耗時，以及父帳本＝lead＋子 agent。"""
from __future__ import annotations

import asyncio

import pytest

from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.utils.pricing import estimate_cost_usd, format_cost_usd

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from .runner_helpers import wait_task

MODEL = "claude-sonnet-test"


def usage(p: int, c: int, cached: int = 0) -> ev.Usage:
    return ev.Usage(prompt_tokens=p, completion_tokens=c, total_tokens=p + c, cached_tokens=cached)


class RoutedModel:
    name = MODEL

    def __init__(self, lead: FakeModel, sub: FakeModel):
        self.lead, self.sub = lead, sub

    async def stream(self, messages, tools):
        is_sub = "subagent launched by another agent" in str(messages[0]["content"])
        async for e in (self.sub if is_sub else self.lead).stream(messages, tools):
            yield e


def _agent(tmp_path, lead: FakeModel, sub: FakeModel):
    ctx = make_agent(tmp_path, RoutedModel(lead, sub), mode="bypassPermissions", session=Session.create(tmp_path))
    ctx.enable_subagents()
    (tmp_path / "a.txt").write_text("hi", encoding="utf-8")
    return ctx


def _sub_script() -> FakeModel:
    return FakeModel([*call("Read", {"file_path": "a.txt"}, "r1"), usage(300, 40, 100)],
                     [*text("found hi"), usage(400, 60, 200)])


async def _run(ctx, prompt="go") -> list[ev.Event]:
    return await asyncio.wait_for(_collect(ctx, prompt), 20)


async def _collect(ctx, prompt):
    return [e async for e in query(prompt, ctx)]


@pytest.mark.asyncio
async def test_foreground_subagent_reports_progress_metrics_and_conserves_the_ledger(tmp_path):
    lead = FakeModel([*call("Agent", {"description": "look", "prompt": "read a.txt", "background": False}, "a1"), usage(1000, 50)],
                     [*text("done"), usage(1200, 30)])
    ctx = _agent(tmp_path, lead, _sub_script())
    events = await _run(ctx)

    progress = [e for e in events if isinstance(e, ev.ToolProgress) and e.tool_call_id == "a1"]
    assert progress and any("執行 Read" in e.message for e in progress)
    assert any("tokens" in e.message and "輪次" in e.message for e in progress)

    fin = next(e for e in events if isinstance(e, ev.SubagentFinished))
    assert (fin.description, fin.stop_reason, fin.turns, fin.background) == ("look", "end_turn", 2, False)
    assert (fin.prompt_tokens, fin.completion_tokens, fin.cached_tokens, fin.tool_calls) == (700, 100, 300, 1)
    assert fin.model == MODEL and fin.duration_s >= 0
    assert fin.cost_usd == pytest.approx(estimate_cost_usd(MODEL, 700, 100, 300))

    result = next(e for e in events if isinstance(e, ev.ToolResult) and e.tool_call_id == "a1")
    assert "1 tools, 700 in / 100 out tokens" in result.content and format_cost_usd(fin.cost_usd) in result.content

    usage_ = ctx.scope.usage
    child = usage_.children[next(iter(usage_.children))]
    total, own = usage_.totals(), usage_.own.as_dict()
    for key in ("prompt_tokens", "completion_tokens", "cached_tokens", "tool_calls"):
        assert total[key] == own[key] + child.totals()[key], key
    assert total["prompt_tokens"] == 2200 + 700
    lead_cost = estimate_cost_usd(MODEL, own["prompt_tokens"], own["completion_tokens"], own["cached_tokens"])
    total_cost = estimate_cost_usd(MODEL, total["prompt_tokens"], total["completion_tokens"], total["cached_tokens"])
    assert total_cost == pytest.approx(lead_cost + fin.cost_usd)


@pytest.mark.asyncio
async def test_background_subagent_emits_finished_event_and_reaches_the_ledger(tmp_path):
    lead = FakeModel([*call("Agent", {"description": "bg", "prompt": "read a.txt", "background": True}, "a1"),
                      usage(500, 10)], [*text("later"), usage(600, 10)])
    ctx = _agent(tmp_path, lead, _sub_script())
    events = await _run(ctx)
    rec = await wait_task(ctx.services.background_tasks, "task_1", timeout=10)
    assert rec.state == "completed"
    assert "700 in / 100 out tokens" in rec.result
    child = ctx.scope.usage.children[next(iter(ctx.scope.usage.children))]
    assert child.totals()["prompt_tokens"] == 700
    assert ctx.scope.usage.totals()["prompt_tokens"] == ctx.scope.usage.own.prompt_tokens + 700
    sent = [e for e in events if isinstance(e, ev.SubagentSpawned)]
    assert sent
    await ctx.services.background_tasks.shutdown()


def test_pricing_is_pure_and_formats_cleanly():
    assert estimate_cost_usd("unknown-model-x", 10, 10) is None
    assert estimate_cost_usd("ollama/qwen3", 10_000, 10_000) == 0.0
    assert estimate_cost_usd("claude-sonnet-4-5", 1_000_000, 0) == pytest.approx(3.0)
    assert estimate_cost_usd("gpt-4o-mini", 1_000_000, 0) == pytest.approx(0.15)
    assert format_cost_usd(None) == "cost n/a"
    assert format_cost_usd(0.0) == "$0.0000 (local)"
    assert format_cost_usd(0.01234) == "$0.0123"
