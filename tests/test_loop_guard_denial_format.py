"""Behavioral tests for ADR 0017 2026-12-16 Tier-1 denial/format breakers, pre-permission validate_args,
lead-only task reminders, and /model SettingChanged session logging."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console

from penna.cli.commands import App, cmd_model
from penna.cli.commands.model_ops import _set_model_route_instant
from penna.cli.render import Renderer
from penna.context.session import Session
from penna.model.classifier import PermissionClassifier
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.permission.engine import PermissionEngine
from penna.runtime.core.executor import PermissionResult
from penna.runtime.core.loop import query
from penna.runtime.core.loop_guard import LoopGuard, LoopGuardConfig
from penna.task.store import TaskStore
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.tools.files import file_tools
from penna.tools.tasks import task_reminder_hook
from penna.utils import events as ev

from .agent_factory import add_hook, make_agent
from .fake import FakeModel, call, text


class _AlwaysDenyClassifierModel:
    """Scripted classifier model that denies every tool call and records how often it was consulted."""

    name = "fake-classifier"

    def __init__(self, reason: str = "risky shell command") -> None:
        self.reason = reason
        self.calls: int = 0

    async def stream(self, messages, tools):
        self.calls += 1
        yield ev.TextDelta(text=f"DENY {self.reason}")


def _terminal(events: list[ev.Event]) -> Any:
    done = next(e for e in events if isinstance(e, ev.Done))
    return done.terminal


def _bash_stub_tool(executed: list[str]) -> Tool:
    async def run(args: dict[str, Any], ctx: ToolContext) -> ToolOutput:
        cmd = str(args.get("command") or "")
        executed.append(cmd)
        return ToolOutput(f"ran: {cmd}")

    return Tool(
        name="Bash",
        description="Run shell command",
        parameters=obj({"command": {"type": "string"}}, ["command"]),
        run=run,
        kind="bash",
    )


def _read_setting_events(session_path: Path) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in session_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        if rec.get("kind") == "event" and rec.get("event", {}).get("type") == "setting_changed":
            events.append(rec["event"])
    return events


# ==================================================================================================
# 1. PRE-PERMISSION Tool.validate_args
# ==================================================================================================


@pytest.mark.asyncio
async def test_edit_noop_rejected_before_classifier_hooks_and_can_use_tool(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("a\n", encoding="utf-8")

    clf_model = _AlwaysDenyClassifierModel("should never run")
    perms = PermissionEngine(classifier=PermissionClassifier(clf_model))
    model = FakeModel(
        call("Edit", {"file_path": "a.txt", "old_string": "a", "new_string": "a"}, "e1"),
        text("fixed"),
    )
    agent = make_agent(tmp_path, model, tools=file_tools(), mode="auto", permissions=perms)

    hook_calls: list[dict[str, Any]] = []
    agent.services.hooks.add("before_tool", lambda payload: (hook_calls.append(payload), None)[1])

    ask_calls: list[ev.PermissionRequest] = []

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        ask_calls.append(req)
        return PermissionResult(True)

    events = [e async for e in query("edit a.txt", agent, can_use_tool=can_use_tool)]
    res = next(e for e in events if isinstance(e, ev.ToolResult) and e.tool_call_id == "e1")

    assert res.is_error
    assert "identical" in res.content
    assert clf_model.calls == 0
    assert ask_calls == []
    assert hook_calls == []
    assert not any(isinstance(e, (ev.PermissionRequest, ev.PermissionDecision)) for e in events)
    assert isinstance(_terminal(events), ev.TerminalCompleted)


@pytest.mark.asyncio
async def test_before_tool_updated_input_invalid_edit_rejected_before_classifier(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("a\n", encoding="utf-8")

    clf_model = _AlwaysDenyClassifierModel("should never run")
    perms = PermissionEngine(classifier=PermissionClassifier(clf_model))
    model = FakeModel(
        call("Edit", {"file_path": "a.txt", "old_string": "a", "new_string": "b"}, "e1"),
        text("done"),
    )
    agent = make_agent(tmp_path, model, tools=file_tools(), mode="auto", permissions=perms)
    add_hook(agent, "before_tool", {"updatedInput": {"new_string": "a"}})

    events = [e async for e in query("edit a.txt", agent)]
    res = next(e for e in events if isinstance(e, ev.ToolResult) and e.tool_call_id == "e1")

    assert res.is_error
    assert "identical" in res.content
    assert clf_model.calls == 0
    assert isinstance(_terminal(events), ev.TerminalCompleted)


# ==================================================================================================
# 2. TIER-1 ARGUMENT-AGNOSTIC FORMAT / SCHEMA / VALIDATION ERROR BREAKER
# ==================================================================================================


@pytest.mark.asyncio
async def test_three_different_malformed_or_schema_invalid_calls_steer_then_stop(tmp_path: Path) -> None:
    model = FakeModel(
        call("Read", "{bad json payload 1", "f1"),
        call("Read", {"wrong_key": "missing file_path"}, "f2"),
        call("Edit", {"file_path": "a.txt", "old_string": "x", "new_string": "x"}, "f3"),
        text("should never reach turn 4"),
    )
    agent = make_agent(tmp_path, model, tools=file_tools(), mode="bypassPermissions")

    events = [e async for e in query("read file", agent)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]

    assert len(results) == 3
    assert all(r.is_error for r in results)
    assert "<loop-guard-strategy>" not in results[0].content
    assert "<loop-guard-strategy>" in results[1].content
    assert isinstance(_terminal(events), ev.TerminalError)
    assert len(model.requests) == 3


@pytest.mark.asyncio
async def test_valid_call_resets_format_error_streak(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    model = FakeModel(
        call("Read", "{bad json payload 1", "f1"),
        call("Read", {"wrong_key": "missing file_path"}, "f2"),
        call("Read", {"file_path": "a.txt"}, "ok1"),
        call("Read", "{bad json payload 2", "f3"),
        text("done"),
    )
    agent = make_agent(tmp_path, model, tools=file_tools(), mode="bypassPermissions")

    events = [e async for e in query("read file", agent)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]

    assert [r.tool_call_id for r in results] == ["f1", "f2", "ok1", "f3"]
    assert "<loop-guard-strategy>" in results[1].content
    assert not results[2].is_error and "hello" in results[2].content
    assert results[3].is_error and "<loop-guard-strategy>" not in results[3].content
    assert isinstance(_terminal(events), ev.TerminalCompleted)


@pytest.mark.asyncio
async def test_format_error_breaker_is_peelable_via_rules_toggle(tmp_path: Path) -> None:
    model = FakeModel(
        call("Read", "{bad 1", "f1"),
        call("Read", "{bad 2", "f2"),
        call("Read", "{bad 3", "f3"),
        text("recovered"),
    )
    agent = make_agent(
        tmp_path,
        model,
        tools=file_tools(),
        mode="bypassPermissions",
        guards={"loop_guard_rules": False, "loop_guard_state": True, "loop_guard_llm": False},
    )

    events = [e async for e in query("read", agent)]
    results = [e for e in events if isinstance(e, ev.ToolResult)]

    assert len(results) == 3
    assert all("<loop-guard-strategy>" not in r.content for r in results)
    assert isinstance(_terminal(events), ev.TerminalCompleted)


# ==================================================================================================
# 3. TIER-1 ARGUMENT-AGNOSTIC CLASSIFIER & HOOK DENIAL BREAKER
# ==================================================================================================


@pytest.mark.asyncio
async def test_three_mutated_classifier_denials_escalate_to_user_on_interactive_lead(tmp_path: Path) -> None:
    executed: list[str] = []
    clf_model = _AlwaysDenyClassifierModel("looks suspicious")
    perms = PermissionEngine(classifier=PermissionClassifier(clf_model))
    model = FakeModel(
        call("Bash", {"command": "pytest -q tests/a.py"}, "b1"),
        call("Bash", {"command": "pytest -q tests/b.py --tb=short"}, "b2"),
        call("Bash", {"command": "pytest -q tests/c.py -k smoke"}, "b3"),
        text("finished after manual approval"),
    )
    agent = make_agent(tmp_path, model, tools=[_bash_stub_tool(executed)], mode="auto", permissions=perms, depth=0)

    asked: list[ev.PermissionRequest] = []

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        asked.append(req)
        return PermissionResult(True)

    events = [e async for e in query("run tests", agent, can_use_tool=can_use_tool)]
    results = {e.tool_call_id: e for e in events if isinstance(e, ev.ToolResult)}

    assert clf_model.calls == 3
    assert len(asked) == 1
    assert asked[0].tool_call_id == "b3"
    assert asked[0].source == "classifier_escalation"
    assert results["b1"].is_error
    assert results["b2"].is_error
    assert not results["b3"].is_error
    assert executed == ["pytest -q tests/c.py -k smoke"]
    assert isinstance(_terminal(events), ev.TerminalCompleted)


@pytest.mark.asyncio
async def test_three_mutated_classifier_denials_stop_on_noninteractive_lead(tmp_path: Path) -> None:
    executed: list[str] = []
    clf_model = _AlwaysDenyClassifierModel("looks suspicious")
    perms = PermissionEngine(classifier=PermissionClassifier(clf_model))
    model = FakeModel(
        call("Bash", {"command": "cmd-1 --a"}, "b1"),
        call("Bash", {"command": "cmd-2 --b"}, "b2"),
        call("Bash", {"command": "cmd-3 --c"}, "b3"),
        text("should never reach turn 4"),
    )
    agent = make_agent(tmp_path, model, tools=[_bash_stub_tool(executed)], mode="auto", permissions=perms, depth=0)

    events = [e async for e in query("run commands", agent, can_use_tool=None)]

    assert clf_model.calls == 3
    assert executed == []
    assert isinstance(_terminal(events), ev.TerminalError)
    assert len(model.requests) == 3


@pytest.mark.asyncio
async def test_three_mutated_classifier_denials_stop_on_subagent(tmp_path: Path) -> None:
    executed: list[str] = []
    clf_model = _AlwaysDenyClassifierModel("looks suspicious")
    perms = PermissionEngine(classifier=PermissionClassifier(clf_model))
    model = FakeModel(
        call("Bash", {"command": "cmd-1 --sub"}, "b1"),
        call("Bash", {"command": "cmd-2 --sub"}, "b2"),
        call("Bash", {"command": "cmd-3 --sub"}, "b3"),
        text("should never reach turn 4"),
    )
    agent = make_agent(tmp_path, model, tools=[_bash_stub_tool(executed)], mode="auto", permissions=perms, depth=1)

    asked: list[ev.PermissionRequest] = []

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        asked.append(req)
        return PermissionResult(True)

    events = [e async for e in query("subagent task", agent, can_use_tool=can_use_tool)]

    assert clf_model.calls == 3
    assert asked == []
    assert executed == []
    assert isinstance(_terminal(events), ev.TerminalError)
    assert len(model.requests) == 3


@pytest.mark.asyncio
async def test_three_hook_denials_stop_even_on_interactive_lead(tmp_path: Path) -> None:
    executed: list[str] = []
    model = FakeModel(
        call("Bash", {"command": "cmd-1"}, "b1"),
        call("Bash", {"command": "cmd-2"}, "b2"),
        call("Bash", {"command": "cmd-3"}, "b3"),
        text("should not run"),
    )
    agent = make_agent(tmp_path, model, tools=[_bash_stub_tool(executed)], mode="bypassPermissions", depth=0)
    add_hook(agent, "before_tool", {"decision": "block", "reason": "blocked by policy hook"})

    asked: list[ev.PermissionRequest] = []

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        asked.append(req)
        return PermissionResult(False, "stop")

    events = [e async for e in query("run commands", agent, can_use_tool=can_use_tool)]

    assert executed == []
    # Interactive lead only gets the doom_loop prompt from TurnRunner, NOT a classifier_escalation tool prompt
    assert len(asked) == 1
    assert asked[0].source == "doom_loop"
    assert isinstance(_terminal(events), ev.TerminalError)


@pytest.mark.asyncio
async def test_allowed_call_resets_classifier_denial_streak(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    executed: list[str] = []
    clf_model = _AlwaysDenyClassifierModel("looks suspicious")
    perms = PermissionEngine(classifier=PermissionClassifier(clf_model))
    model = FakeModel(
        call("Bash", {"command": "cmd-1"}, "b1"),
        call("Bash", {"command": "cmd-2"}, "b2"),
        call("Read", {"file_path": "a.txt"}, "r1"),
        call("Bash", {"command": "cmd-3"}, "b3"),
        call("Bash", {"command": "cmd-4"}, "b4"),
        text("done"),
    )
    agent = make_agent(
        tmp_path,
        model,
        tools=[_bash_stub_tool(executed), *file_tools()],
        mode="auto",
        permissions=perms,
        depth=0,
    )

    asked: list[ev.PermissionRequest] = []

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        asked.append(req)
        return PermissionResult(True)

    events = [e async for e in query("mixed calls", agent, can_use_tool=can_use_tool)]

    assert clf_model.calls == 4
    assert asked == []
    assert executed == []
    assert isinstance(_terminal(events), ev.TerminalCompleted)


@pytest.mark.asyncio
async def test_classifier_denial_breaker_is_peelable_via_rules_toggle(tmp_path: Path) -> None:
    executed: list[str] = []
    clf_model = _AlwaysDenyClassifierModel("looks suspicious")
    perms = PermissionEngine(classifier=PermissionClassifier(clf_model))
    model = FakeModel(
        call("Bash", {"command": "cmd-1"}, "b1"),
        call("Bash", {"command": "cmd-2"}, "b2"),
        call("Bash", {"command": "cmd-3"}, "b3"),
        text("recovered"),
    )
    agent = make_agent(
        tmp_path,
        model,
        tools=[_bash_stub_tool(executed)],
        mode="auto",
        permissions=perms,
        guards={"loop_guard_rules": False, "loop_guard_state": True, "loop_guard_llm": False},
    )

    events = [e async for e in query("run commands", agent, can_use_tool=None)]

    assert clf_model.calls == 3
    assert executed == []
    assert isinstance(_terminal(events), ev.TerminalCompleted)


def test_loop_guard_denial_and_format_counters_reset_on_steering_and_allowed() -> None:
    guard = LoopGuard(LoopGuardConfig(rules=True, state=True, llm=False))
    assert guard.record_permission_denial("Bash", "classifier", is_interactive_lead=True).action == "none"
    assert guard.record_permission_denial("Bash", "classifier", is_interactive_lead=True).action == "none"
    assert guard.consecutive_classifier_denials == 2
    guard.record_allowed()
    assert guard.consecutive_classifier_denials == 0

    assert guard.record_permission_denial("Bash", "mode", is_interactive_lead=False).action == "none"
    assert guard.consecutive_classifier_denials == 0

    assert guard.record_format_error("Read", "bad json") is None
    brk = guard.record_format_error("Read", "bad schema")
    assert brk is not None and not brk.should_stop
    guard.reset_progress_on_steering()
    assert guard.consecutive_format_errors == 0
    assert guard.consecutive_classifier_denials == 0


# ==================================================================================================
# 4. LEAD-ONLY <task-reminder> HOOK
# ==================================================================================================


@pytest.mark.asyncio
async def test_task_reminder_hook_only_reminds_lead_depth_zero(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks")
    store.create("Implement parser")
    hook = task_reminder_hook(store, every=3)

    assert await hook({"depth": 1, "agent": "sub1", "turn": 3, "tool_name": "Read"}) is None
    assert await hook({"depth": 1, "agent_name": "sub1", "turn": 3, "tool_name": "Read"}) is None
    assert await hook({"depth": 0, "agent": "sub1", "turn": 3, "tool_name": "Read"}) is None
    assert await hook({"depth": 0, "agent_name": "sub1", "turn": 3, "tool_name": "Read"}) is None
    assert await hook({"depth": 1, "agent": "lead", "turn": 3, "tool_name": "Read"}) is None

    lead_msg = await hook({"depth": 0, "agent": "lead", "turn": 3, "tool_name": "Read"})
    assert lead_msg is not None
    assert "<task-reminder>" in lead_msg
    assert "Implement parser" in lead_msg

    lead_msg_2 = await hook({"depth": 0, "agent_name": "lead", "turn": 6, "tool_name": "Read"})
    assert lead_msg_2 is not None
    assert "<task-reminder>" in lead_msg_2


# ==================================================================================================
# 5. /model SWITCH LOGS SettingChanged IN SESSION HISTORY
# ==================================================================================================


class _NamedFakeModel(FakeModel):
    def __init__(self, name: str, base_url: str) -> None:
        super().__init__()
        self.name = name
        self.base_url = base_url


@pytest.mark.asyncio
async def test_model_switches_record_setting_changed_in_session_jsonl(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("PENNA_HOME", str(fake_home / ".penna"))

    session = Session.create(tmp_path, persist=True)
    alpha = _NamedFakeModel("model-alpha", "http://127.0.0.1:8001/v1")
    beta = _NamedFakeModel("model-beta", "http://127.0.0.1:8002/v1")
    pool = ModelPool(
        nodes={
            "alpha": ModelNodeConfig(name="alpha", base_url=alpha.base_url, model=alpha.name, tier="tier1"),
            "beta": ModelNodeConfig(name="beta", base_url=beta.base_url, model=beta.name, tier="tier1"),
        },
        routing=RoleRouting(lead="alpha"),
        instances={"alpha": alpha, "beta": beta},
    )
    agent = make_agent(tmp_path, alpha, session=session, model_pool=pool)
    console = Console(file=StringIO(), force_terminal=False)
    app = App(console=console, agent=agent, renderer=Renderer(console))

    res_use = await cmd_model(app, "use beta")
    assert res_use is not None and not res_use.error

    res_route = await cmd_model(app, "route lead alpha --scope project")
    assert res_route is not None and not res_route.error

    ok, _msg, _style = _set_model_route_instant(app, "lead", "beta", "project")
    assert ok

    session.flush()
    recorded = _read_setting_events(session.path)
    model_events = [e for e in recorded if e["key"] == "model"]
    assert len(model_events) == 3

    assert model_events[0]["old"] == "alpha:model-alpha"
    assert model_events[0]["new"] == "beta:model-beta"
    assert model_events[0]["source"] == "/model"

    assert model_events[1]["old"] == "beta:model-beta"
    assert model_events[1]["new"] == "alpha:model-alpha"
    assert model_events[1]["source"] == "/model route"

    assert model_events[2]["old"] == "alpha:model-alpha"
    assert model_events[2]["new"] == "beta:model-beta"
    assert model_events[2]["source"] == "model_panel"
