"""Agent 拆成 RunConfig / RuntimeServices / AgentScope 之後的契約。

1. 每個欄位都有 Inherit 標記（INHERIT / RESET / DERIVE）；新增欄位沒有標記，派生時就失敗。
2. 標記的意思由行為驗證：派生的 agent 的 INHERIT 欄位是同一個物件、RESET 欄位等於預設值、
   DERIVE 欄位等於它的派生規則算出來的值。
3. RunConfig 深層不可變；改設定是換掉整個值，而且同一批工具呼叫裡的下一次權限判定就看得到。
"""

from __future__ import annotations

import asyncio

import dataclasses
from dataclasses import FrozenInstanceError, dataclass, fields
from types import MappingProxyType
from typing import Any

import pytest

from penna.context.compact import CompactionConfig
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.agent import (CONFIG_DERIVATIONS, POLICY_KEY, SCOPE_DERIVATIONS, Agent, AgentScope, ChildSpec,
                                 Inherit, RunConfig, RuntimeServices, derive, policy_of)
from penna.runtime.loop import query
from penna.tools.base import Tool, ToolRegistry, obj

from .fake import FakeModel, call, text

SPLIT = (RunConfig, RuntimeServices, AgentScope)
DERIVATIONS = {RunConfig: CONFIG_DERIVATIONS, AgentScope: SCOPE_DERIVATIONS}


@pytest.mark.parametrize("cls", SPLIT, ids=lambda c: c.__name__)
def test_every_field_declares_an_inherit_policy(cls):
    missing = [f.name for f in fields(cls) if not isinstance(f.metadata.get(POLICY_KEY), Inherit)]
    assert missing == [], f"{cls.__name__} fields without an Inherit marker: {missing}"


@pytest.mark.parametrize("cls", (RunConfig, AgentScope), ids=lambda c: c.__name__)
def test_derive_fields_have_exactly_one_rule_and_reset_fields_have_a_default(cls):
    derive_fields = {f.name for f in fields(cls) if policy_of(f) is Inherit.DERIVE}
    assert set(DERIVATIONS[cls]) == derive_fields
    for f in fields(cls):
        if policy_of(f) is Inherit.RESET:
            assert f.default is not dataclasses.MISSING or f.default_factory is not dataclasses.MISSING, f.name


def test_services_are_shared_by_the_whole_tree():
    assert {policy_of(f) for f in fields(RuntimeServices)} == {Inherit.INHERIT}


def test_a_field_without_a_marker_breaks_spawning(tmp_path):
    @dataclass
    class Grown:
        old: int = dataclasses.field(default=1, metadata={POLICY_KEY: Inherit.INHERIT})
        new: int = 2

    parent = Agent.create(tmp_path, FakeModel(), Session.create(tmp_path, persist=False))
    spec = ChildSpec(name="c", model=FakeModel(), tools=ToolRegistry(), session=Session.create(tmp_path, persist=False),
                     mode="default", max_turns=5)
    with pytest.raises(TypeError, match="'new' has no Inherit marker"):
        derive(Grown, Grown(), {}, parent, spec)


def _non_default_parent(tmp_path) -> Agent:
    """上層 agent：RESET 欄位都不是預設值，DERIVE 欄位都和派生結果不同，才分得出三種標記。"""
    parent = Agent.create(tmp_path, FakeModel(), Session.create(tmp_path, persist=False),
                          config=RunConfig(mode="acceptEdits", pre_plan_mode="default", max_turns=40,
                                           guards={"g": 1}, compaction=CompactionConfig(clear_at=7, summarize_at=9)),
                          ask_user=_answer, steer=lambda: ["keep going"], system_prompt_extra="lead only")
    parent.scope.steer_signal = asyncio.Event()
    parent.scope.steer_return = lambda lines: None
    return parent


async def _answer(q: ev.UserQuestion) -> list[ev.QuestionAnswer] | None:
    return None


def test_spawn_child_follows_each_marker(tmp_path):
    parent = _non_default_parent(tmp_path)
    child_model, child_tools = FakeModel(), ToolRegistry()
    child = parent.spawn_child("sub1", model=child_model, tools=child_tools, mode="plan", max_turns=50,
                               system_prompt_extra="sub only")

    assert child.services is parent.services
    for part in ("config", "scope"):
        cls = type(getattr(parent, part))
        for f in fields(cls):
            mine, theirs = getattr(getattr(child, part), f.name), getattr(getattr(parent, part), f.name)
            if policy_of(f) is Inherit.INHERIT:
                assert mine is theirs, f"{part}.{f.name} should be the same object"
            elif policy_of(f) is Inherit.RESET:
                default = f.default if f.default is not dataclasses.MISSING else f.default_factory()
                assert mine == default and theirs != default, f"{part}.{f.name} should be reset"
    # DERIVE：照派生規則算
    assert child.config.mode == "plan"
    assert child.config.max_turns == 40                       # min(上層 40, 要求 50)
    assert (child.scope.name, child.scope.depth) == ("sub1", 1)
    assert child.scope.model is child_model and child.scope.tools is child_tools
    assert child.scope.usage.parent is parent.scope.usage and child.scope.usage.name == "sub1"
    assert child.scope.task_owner.startswith("sub1#") and child.scope.task_owner != parent.scope.task_owner
    assert child.scope.system_prompt_extra == "sub only"
    assert child.scope.ask_user is parent.scope.ask_user
    assert child.scope.session.path.name == f"{parent.scope.session.id}.sub1.jsonl"
    assert parent.spawn_child("bg", can_ask=False).scope.ask_user is None


def test_two_children_with_the_same_name_get_distinct_task_owners(tmp_path):
    parent = Agent.create(tmp_path, FakeModel(), Session.create(tmp_path, persist=False))
    a, b = parent.spawn_child("sub1"), parent.spawn_child("sub1")
    assert a.scope.task_owner != b.scope.task_owner


def test_child_usage_rolls_up_to_the_root(tmp_path):
    parent = Agent.create(tmp_path, FakeModel(), Session.create(tmp_path, persist=False))
    grandchild = parent.spawn_child("sub1").spawn_child("sub1.sub1")
    grandchild.scope.usage.call(100, 20)
    root = parent.scope.usage
    assert (root.own.prompt_tokens, root.total.prompt_tokens, root.total.completion_tokens) == (0, 100, 20)
    assert [name for name, _ in root.breakdown()] == ["lead", "sub1", "sub1.sub1"]


def test_run_config_is_deeply_frozen():
    cfg = RunConfig(guards={"a": 1})
    with pytest.raises(FrozenInstanceError):
        cfg.max_turns = 1   # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        cfg.compaction.clear_at = 1   # type: ignore[misc]
    assert isinstance(cfg.guards, MappingProxyType)
    with pytest.raises(TypeError):
        cfg.guards["a"] = 2   # type: ignore[index]


def test_reconfigure_replaces_the_value_and_keeps_the_agent(tmp_path):
    agent = Agent.create(tmp_path, FakeModel(), Session.create(tmp_path, persist=False))
    before = agent.config
    agent.reconfigure(mode="plan", max_turns=3)
    assert agent.config is not before and (agent.config.mode, agent.config.max_turns) == ("plan", 3)
    assert before.mode == "default"
    assert agent.check_scope().mode == "plan"


@pytest.mark.asyncio
async def test_a_mode_change_during_a_tool_batch_is_seen_by_the_next_call(tmp_path):
    """同一則回覆裡先呼叫 Flip（把 agent 切到 plan 模式），再呼叫 Write：Write 的權限判定要看到新的模式。"""
    async def flip(args: dict, tctx: Any) -> str:
        tctx.agent.reconfigure(mode="plan")
        return "now in plan mode"

    tools = ToolRegistry()
    from penna.tools.files import file_tools
    tools.add(Tool("Flip", "switch to plan mode", obj({}), flip, read_only=True, auto_allow=True), *file_tools())
    model = FakeModel(call("Flip", {}, "f1", index=0) + call("Write", {"file_path": "a.txt", "content": "x"}, "w1", index=1),
                      text("done"))
    session = Session.create(tmp_path)
    agent = Agent.create(tmp_path, model, session, config=RunConfig(mode="acceptEdits"), tools=tools)

    events = [e async for e in query("go", agent)]

    decisions = {d.tool_call_id: (d.verdict, d.source) for d in events if isinstance(d, ev.PermissionDecision)}
    assert decisions["w1"] == ("deny", "mode")
    assert not (tmp_path / "a.txt").exists()
    assert agent.config.mode == "plan"
