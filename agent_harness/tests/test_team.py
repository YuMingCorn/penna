"""團隊信箱：成員建立的權限與上限、信件注入、關機與計畫核准協定、閒置自動認領、lead 被信喚醒。"""

from __future__ import annotations

import asyncio

import pytest

from agent_harness.runtime import events as ev
from agent_harness.cli.app import InputRouter, wait_prompt_or_mail
from agent_harness.runtime.loop import AgentContext, PermissionResult, query
from agent_harness.permission.engine import PermissionEngine
from agent_harness.context.session import Session
from agent_harness.task.store import TaskStore
from agent_harness.task.team import Mail, Team

from .fake import FakeModel, call, text


class RoutedModel:
    """依系統提示裡的成員名字把請求分給不同的腳本模型。"""
    name = "fake"

    def __init__(self, lead: FakeModel, delay: float = 0.0, **mates: FakeModel):
        self.lead, self.mates, self.delay = lead, mates, delay

    def pick(self, messages) -> FakeModel:
        system = messages[0]["content"]
        for name, m in self.mates.items():
            if f'You are "{name}"' in system:
                return m
        return self.lead

    async def stream(self, messages, tools):
        model = self.pick(messages)
        if model is not self.lead and self.delay:
            await asyncio.sleep(self.delay)       # 讓成員比 lead 慢，信件時序固定
        async for e in model.stream(messages, tools):
            yield e


async def allow(req):
    return PermissionResult(True)


def make(tmp_path, model, mode="default", max_members=3, tasks=False, idle_poll=0.05):
    ctx = AgentContext(workdir=tmp_path, model=model,
                       permissions=PermissionEngine.from_strings(tmp_path, mode))
    if tasks:
        ctx.use_tasks(TaskStore.for_workdir(tmp_path, "default"), 0)
    s = Session.create(tmp_path)
    team = Team(ctx, s, allow, max_members=max_members, idle_poll=idle_poll)
    ctx.use_team(team)
    return ctx, s, team


async def until(cond, timeout=5.0):
    end = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("條件逾時未成立")
        await asyncio.sleep(0.02)


def drain(team) -> list[ev.Event]:
    out = []
    while not team.events.empty():
        out.append(team.events.get_nowait())
    return out


def test_spawn_permission_asks_without_always(tmp_path):
    ctx, _, _ = make(tmp_path, FakeModel())
    tool = ctx.tools.get("SpawnTeammate")
    args = {"name": "tester", "role": "r", "prompt": "p"}
    assert ctx.permissions.check(tool, args).verdict == "ask"
    assert ctx.permissions.suggest_rules(tool, args) == []
    assert ctx.permissions.check(ctx.tools.get("SendMessage"), {"to": "lead", "content": "x"}).verdict == "allow"
    plan, _, _ = make(tmp_path, FakeModel(), mode="plan")
    assert plan.permissions.check(plan.tools.get("SpawnTeammate"), args).verdict == "deny"


@pytest.mark.asyncio
async def test_spawn_limit_and_names(tmp_path):
    model = RoutedModel(FakeModel(), a=FakeModel(text("hi")))
    ctx, _, team = make(tmp_path, model, max_members=1)
    with pytest.raises(ValueError):
        team.spawn("Lead", "r", "p")
    team.spawn("a", "r", "p")
    with pytest.raises(ValueError, match="最多 1"):
        team.spawn("b", "r", "p")
    assert "SpawnTeammate" not in team.members["a"].ctx.tools.names()     # 成員不能再建成員
    await team.shutdown()
    assert team.members["a"].state == "stopped"


@pytest.mark.asyncio
async def test_teammate_mail_injected_into_lead_next_turn(tmp_path):
    lead = FakeModel(call("SpawnTeammate", {"name": "tester", "role": "寫測試", "prompt": "寫完回報"}, "c1"),
                     text("已建立"),
                     text("收到回報"))
    mate = FakeModel(call("SendMessage", {"to": "lead", "content": "測試寫好了，3 個都通過"}, "m1"),
                     text("done"))
    ctx, s, team = make(tmp_path, RoutedModel(lead, delay=0.3, tester=mate))
    asked = []

    async def answer(req):
        asked.append(req.tool)
        return PermissionResult(True)

    events = [e async for e in query("建一個成員寫測試", ctx=ctx, session=s, can_use_tool=answer)]
    assert asked == ["SpawnTeammate"]
    assert any(isinstance(e, ev.TeammateSpawned) and e.name == "tester" for e in events)
    await until(lambda: team.mailbox("lead").pending() == 1 and team.members["tester"].state == "idle")
    assert any(isinstance(e, ev.MailDelivered) and e.agent == "tester" for e in drain(team))
    events = [e async for e in query("看一下", ctx=ctx, session=s, can_use_tool=answer)]
    got = [e for e in events if isinstance(e, ev.MailReceived)]
    assert got and got[0].sender == "tester"
    user = [m for m in lead.requests[-1] if m["role"] == "user"][-1]["content"]
    assert '<mail from="tester" kind="message">' in user and "3 個都通過" in user and user.endswith("看一下")
    assert (tmp_path / ".agent/mailboxes/lead.jsonl").is_file()
    assert (tmp_path / ".agent/sessions" / f"{s.id}.tester.jsonl").is_file()
    await team.shutdown()


@pytest.mark.asyncio
async def test_shutdown_protocol(tmp_path):
    mate = FakeModel(text("待命"),
                     call("SendMessage", {"to": "lead", "content": "好，收工", "kind": "shutdown_response",
                                          "request_id": "req-1", "approve": True}, "m1"),
                     text("bye"))
    ctx, s, team = make(tmp_path, RoutedModel(FakeModel(), w=mate))
    m = team.spawn("w", "worker", "待命")
    await until(lambda: m.state == "idle")
    mail = team.send("lead", "w", "請關機", kind="shutdown_request")
    assert mail.request_id == "req-1"
    await asyncio.wait_for(m.task, 5)
    assert m.state == "stopped" and m.shutdown_approved
    inbox = team.mailbox("lead").drain()
    assert inbox[0].kind == "shutdown_response" and inbox[0].approve is True
    stopped = [e for e in drain(team) if isinstance(e, ev.TeammateStopped)]
    assert stopped and stopped[0].reason == "已核准關機"
    asked = [r for r in mate.requests[1] if r["role"] == "user"][-1]["content"]
    assert 'kind="shutdown_request" request_id="req-1"' in asked
    with pytest.raises(ValueError, match="沒有在線的成員"):
        team.send("lead", "w", "還在嗎")


@pytest.mark.asyncio
async def test_plan_approval_switches_mode(tmp_path):
    mate = FakeModel(call("Write", {"file_path": "x.txt", "content": "hi"}, "m1"),
                     call("SendMessage", {"to": "lead", "kind": "plan_approval_request",
                                          "content": "計畫：建立 x.txt"}, "m2"),
                     text("等核准"),
                     call("Write", {"file_path": "x.txt", "content": "hi"}, "m3"),
                     text("寫好了"))
    ctx, s, team = make(tmp_path, RoutedModel(FakeModel(), p=mate))
    ctx.permissions.mode = "acceptEdits"
    m = team.spawn("p", "planner", "建立 x.txt", require_plan_approval=True)
    assert m.ctx.permissions.mode == "plan" and ctx.permissions.mode == "acceptEdits"
    await until(lambda: m.state == "idle")
    res = [e for e in drain(team) if isinstance(e, ev.ToolResult)]
    assert res[0].is_error and "plan 模式" in res[0].content
    assert m.awaiting_plan and not (tmp_path / "x.txt").exists()
    req = team.mailbox("lead").drain()[0]
    assert req.kind == "plan_approval_request" and req.request_id
    team.send("lead", "p", "可以", kind="plan_approval_response", request_id=req.request_id, approve=True)
    assert m.ctx.permissions.mode == "acceptEdits" and not m.awaiting_plan
    await until(lambda: (tmp_path / "x.txt").exists() and m.state == "idle")
    await team.shutdown()


@pytest.mark.asyncio
async def test_idle_teammate_auto_claims_task(tmp_path):
    mate = FakeModel(text("待命"),
                     call("TaskUpdate", {"taskId": "1", "status": "completed"}, "m1"),
                     text("做完了"))
    ctx, s, team = make(tmp_path, RoutedModel(FakeModel(), t=mate), tasks=True)
    ctx.tasks.create("要隔離的任務", "", isolation="worktree")   # #1：沒有 worktree 支援時跳過
    m = team.spawn("t", "tester", "待命")
    await until(lambda: m.state == "idle")
    # 先建立任務 #2，再把 TaskUpdate 的腳本改成 #2
    t2 = ctx.tasks.create("寫 README", "寫一段簡介")
    mate.turns[0] = call("TaskUpdate", {"taskId": t2.id, "status": "completed"}, "m1")
    await until(lambda: ctx.tasks.get(t2.id).status == "completed")
    assert ctx.tasks.get(t2.id).owner == "t"
    assert ctx.tasks.get("1").status == "pending"
    prompt = [r for r in mate.requests[1] if r["role"] == "user"][-1]["content"]
    assert f"auto-claimed task #{t2.id}" in prompt
    await team.shutdown()


@pytest.mark.asyncio
async def test_input_router_and_lead_wake(tmp_path):
    ctx, s, team = make(tmp_path, FakeModel())
    router = InputRouter(console=None)
    router._loop = asyncio.get_running_loop()
    # 權限詢問等著時，下一行給它；否則當成提示
    fut = asyncio.get_running_loop().create_future()
    router._waiters.append(fut)
    router._deliver("y")
    router._deliver("寫一個函式")
    assert fut.result() == "y"
    assert await wait_prompt_or_mail(router, team) == ("line", "寫一個函式")
    waiter = asyncio.ensure_future(wait_prompt_or_mail(router, team))
    await asyncio.sleep(0.05)
    assert not waiter.done()
    team.mailbox("lead").put(Mail("tester", "lead", "hi"))
    assert await asyncio.wait_for(waiter, 2) == ("mail", None)
    router._deliver(None)
    with pytest.raises(EOFError):
        await wait_prompt_or_mail(router, team)


def test_latest_session_ignores_member_transcripts(tmp_path):
    import os
    import time
    s = Session.create(tmp_path)
    s.append({"role": "user", "content": "hi"})
    sub = s.path.with_name(f"{s.id}.tester.jsonl")
    sub.write_text('{"kind": "message", "message": {"role": "user", "content": "x"}}\n', encoding="utf-8")
    later = time.time() + 10
    os.utime(sub, (later, later))
    assert Session.latest(tmp_path).id == s.id


@pytest.mark.asyncio
async def test_peer_cannot_approve_plan(tmp_path):
    model = RoutedModel(FakeModel(), m1=FakeModel(text("hi")), m2=FakeModel(text("waiting")))
    ctx, _, team = make(tmp_path, model)
    m1 = team.spawn("m1", "worker", "hi")
    m2 = team.spawn("m2", "planner", "plan", require_plan_approval=True)
    await until(lambda: m1.state == "idle" and m2.state == "idle")
    with pytest.raises(ValueError, match="只有 lead"):
        team.send("m1", "m2", "approved", kind="plan_approval_response", approve=True)
    assert m2.ctx.permissions.mode == "plan"
    assert m2.awaiting_plan is True
    await team.shutdown()


@pytest.mark.asyncio
async def test_plan_rejection_does_not_allow_auto_claim(tmp_path):
    mate = FakeModel(text("drafting"), text("revising"))
    ctx, _, team = make(tmp_path, RoutedModel(FakeModel(), p=mate), tasks=True, idle_poll=0.03)
    t1 = ctx.tasks.create("實作功能", "需要寫檔")
    m = team.spawn("p", "planner", "規劃", require_plan_approval=True)
    await until(lambda: m.state == "idle")
    team.send("lead", "p", "請補充測試計畫", kind="plan_approval_response", approve=False)
    await until(lambda: len(mate.requests) == 2 and m.state == "idle")
    await asyncio.sleep(0.1)
    assert m.ctx.permissions.mode == "plan"
    assert m.awaiting_plan is True
    assert ctx.tasks.get(t1.id).status == "pending"
    assert ctx.tasks.get(t1.id).owner == ""
    await team.shutdown()
