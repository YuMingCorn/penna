"""dontAsk 的子 agent 不能把使用者叫出來：父 agent 是 dontAsk、子 agent 要求 plan 時，plan 本來會問的呼叫也直接拒絕。

plan 與 dontAsk 限制的東西不同（呼叫的種類、要不要詢問），一條順序排不出高低，所以「從不詢問」另外帶在
RunConfig.deny_asks 和 CheckScope.deny_asks 上，不跟著模式走（2026-12-10 審查發現 2）。
"""

from __future__ import annotations

import asyncio

import pytest

from penna.context.session import Session
from penna.permission.engine import CheckScope, PermissionEngine
from penna.runtime import events as ev
from penna.runtime.loop import PermissionResult, query
from penna.runtime.subagent import child_permission_mode
from penna.tools import default_tools

from .agent_factory import make_agent
from .fake import FakeModel, call, text


class RoutedModel:
    name = "routed-test"

    def __init__(self, lead: FakeModel, sub: FakeModel):
        self.lead, self.sub = lead, sub

    async def stream(self, messages, tools):
        is_sub = "subagent launched by another agent" in str(messages[0]["content"])
        async for e in (self.sub if is_sub else self.lead).stream(messages, tools):
            yield e


def test_the_scope_never_asks_in_dont_ask_or_when_it_was_told_not_to_ask(tmp_path):
    assert CheckScope("dontAsk", tmp_path).never_asks
    assert CheckScope("plan", tmp_path, deny_asks=True).never_asks
    assert not CheckScope("plan", tmp_path).never_asks
    assert not CheckScope("default", tmp_path).never_asks


def test_a_plan_scope_that_never_asks_denies_what_plan_would_ask(tmp_path):
    engine = PermissionEngine.from_strings()
    outside = tmp_path.parent / "elsewhere.txt"
    read, fetch = default_tools().get("Read"), default_tools().get("WebFetch")
    for tool, args in ((read, {"file_path": str(outside)}), (fetch, {"url": "https://example.com"})):
        asks = engine.check(CheckScope("plan", tmp_path), tool, args)
        denied = engine.check(CheckScope("plan", tmp_path, deny_asks=True), tool, args)
        assert asks.verdict == "ask" and denied.verdict == "deny" and "dontAsk mode" in denied.reason, tool.name
    inside = engine.check(CheckScope("plan", tmp_path, deny_asks=True), read, {"file_path": "a.txt"})
    assert inside.verdict == "allow"      # 不詢問只拒絕本來要問的，不碰本來就放行的


def test_a_child_inherits_never_asking_from_a_dont_ask_parent_and_passes_it_down(tmp_path):
    lead = make_agent(tmp_path, FakeModel(), mode="dontAsk")
    child = lead.spawn_child("sub1", mode=child_permission_mode("dontAsk", "plan")[0])
    grandchild = child.spawn_child("sub2", mode="plan")
    assert (child.config.mode, child.config.deny_asks) == ("plan", True)
    assert grandchild.config.deny_asks is True
    assert child.check_scope().never_asks and grandchild.check_scope().never_asks
    assert not lead.config.deny_asks

    default_lead = make_agent(tmp_path, FakeModel(), mode="default")
    assert default_lead.spawn_child("sub1", mode="plan").config.deny_asks is False


async def _run(tmp_path, mode: str):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    lead = FakeModel(call("Agent", {"description": "r", "prompt": "讀 outside.txt", "permission_mode": "plan", "background": False}, "a1"),
                     text("done"))
    sub = FakeModel(call("Read", {"file_path": str(outside)}, "r1"), text("無法讀取"))
    ctx = make_agent(work, RoutedModel(lead, sub), mode=mode, session=Session.create(work))
    ctx.enable_subagents()
    asked: list[str] = []

    async def answer(req: ev.PermissionRequest) -> PermissionResult:
        asked.append(req.tool)
        return PermissionResult(True)

    async def collect():
        return [e async for e in query("go", ctx, can_use_tool=answer)]

    return await asyncio.wait_for(collect(), 20), asked


@pytest.mark.asyncio
async def test_a_dont_ask_session_never_prompts_through_a_plan_subagent(tmp_path):
    events, asked = await _run(tmp_path, "dontAsk")
    assert asked == [] and not any(isinstance(e, ev.PermissionRequest) for e in events)
    denials = [e for e in events if isinstance(e, ev.PermissionDecision) and e.tool == "Read"]
    assert [(d.verdict, d.source) for d in denials] == [("deny", "mode")]


@pytest.mark.asyncio
async def test_a_default_session_still_asks_through_a_plan_subagent(tmp_path):
    """對照組：沒有這個差別，上面的測試就證明不了什麼。"""
    events, asked = await _run(tmp_path, "default")
    assert asked == ["Read"]
