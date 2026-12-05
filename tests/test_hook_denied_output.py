"""on_permission_denied（工具呼叫被拒絕時通知）與 after_tool 的 updatedOutput（只取代 MCP 工具的輸出）。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.context.session import Session
from penna.permission.engine import PermissionEngine
from penna.runtime import events as ev
from penna.runtime.hooks import HOOK_EVENTS, HookDispatcher, HookOutcome, outcome_from_json, parse_outcome
from penna.runtime.loop import PermissionResult, query
from penna.tools.base import Tool, obj

from .agent_factory import make_agent
from .fake import FakeModel, call, text


def build(tmp_path: Path, model, *, allow=(), deny=(), tools=()):
    hooks = HookDispatcher(tmp_path)
    agent = make_agent(tmp_path, model, mode="default", tools=tools, hooks=hooks, session=Session.create(tmp_path),
                       permissions=PermissionEngine.from_strings(allow, (), deny))
    return agent, hooks


async def run(agent, prompt="go", **kw) -> list[ev.Event]:
    return [e async for e in query(prompt, agent, **kw)]


def of(events, cls):
    return [e for e in events if isinstance(e, cls)]


def results(events):
    return of(events, ev.ToolResult)


def recorder(hooks: HookDispatcher, event: str, matcher: str = "") -> list[dict]:
    seen: list[dict] = []
    hooks.add(event, lambda payload: seen.append(payload), matcher=matcher, name=f"rec-{event}")
    return seen


# ---- on_permission_denied ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_call_denied_by_a_rule_fires_the_hook_once_with_name_input_and_reason(tmp_path):
    agent, hooks = build(tmp_path, FakeModel(call("Bash", {"command": "rm -rf build"}), text("ok")), deny=["Bash(rm *)"])
    seen = recorder(hooks, "on_permission_denied")
    events = await run(agent)
    assert results(events)[0].is_error and "Permission denied" in results(events)[0].content
    assert len(seen) == 1
    p = seen[0]
    assert p["hook_event_name"] == "on_permission_denied" and p["tool_name"] == "Bash"
    assert p["tool_input"] == {"command": "rm -rf build"} and "Bash(rm *)" in p["reason"]
    assert [h.event for h in of(events, ev.HookRan)] == ["on_permission_denied"]


@pytest.mark.asyncio
async def test_a_call_the_user_refuses_fires_the_hook_with_the_users_reason(tmp_path):
    agent, hooks = build(tmp_path, FakeModel(call("Write", {"file_path": "a.txt", "content": "x"}), text("ok")))
    seen = recorder(hooks, "on_permission_denied")

    async def refuse(request):
        return PermissionResult(False, "not that file")

    await run(agent, can_use_tool=refuse)
    assert [(p["tool_name"], p["reason"]) for p in seen] == [("Write", "not that file")]
    assert not (tmp_path / "a.txt").exists()


@pytest.mark.asyncio
async def test_a_non_interactive_denial_and_a_before_tool_block_also_fire_it(tmp_path):
    agent, hooks = build(tmp_path, FakeModel(call("Write", {"file_path": "a.txt", "content": "x"}, id_="c1"),
                                             call("Read", {"file_path": "b.txt"}, id_="c2"), text("ok")), allow=["Read"])
    hooks.add("before_tool", lambda payload: HookOutcome(block=True, reason="frozen") if payload["tool_name"] == "Read"
              else None, name="freeze-reads")
    seen = recorder(hooks, "on_permission_denied")
    await run(agent)
    assert [p["tool_name"] for p in seen] == ["Write", "Read"]
    assert "frozen" in seen[1]["reason"]


@pytest.mark.asyncio
async def test_calls_that_are_allowed_or_fail_for_other_reasons_do_not_fire_it(tmp_path):
    (tmp_path / "a.txt").write_text("hi\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}, id_="c1"),          # 允許
                      call("Read", {}, id_="c2"),                               # 參數錯誤
                      call("Nope", {}, id_="c3"),                               # 不存在的工具
                      text("ok"))
    agent, hooks = build(tmp_path, model, allow=["Read"])
    seen = recorder(hooks, "on_permission_denied")
    events = await run(agent)
    assert [r.is_error for r in results(events)] == [False, True, True] and seen == []


@pytest.mark.asyncio
async def test_the_matcher_limits_which_denied_tools_fire_the_hook(tmp_path):
    agent, hooks = build(tmp_path, FakeModel(call("Write", {"file_path": "a", "content": "x"}, id_="c1"),
                                             call("Bash", {"command": "ls"}, id_="c2"), text("ok")), deny=["Write", "Bash"])
    only_bash = recorder(hooks, "on_permission_denied", matcher="Bash")
    everything = recorder(hooks, "on_permission_denied")
    await run(agent)
    assert [p["tool_name"] for p in only_bash] == ["Bash"] and [p["tool_name"] for p in everything] == ["Write", "Bash"]


@pytest.mark.asyncio
async def test_the_hook_cannot_change_the_denial(tmp_path):
    agent, hooks = build(tmp_path, FakeModel(call("Write", {"file_path": "a.txt", "content": "x"}), text("ok")),
                         deny=["Write"])
    hooks.add("on_permission_denied", lambda payload: HookOutcome(permission_decision="allow", updated_input={"x": 1}),
              name="wishful")
    events = await run(agent)
    assert results(events)[0].is_error and not (tmp_path / "a.txt").exists()


def test_the_event_is_configurable_in_settings_and_listed_in_the_event_names(tmp_path):
    assert "on_permission_denied" in HOOK_EVENTS
    d = HookDispatcher(tmp_path)
    d.load_settings([("s.json", {"on_permission_denied": [{"matcher": "Bash|Write", "hooks": [
        {"type": "command", "command": "echo denied"}]}]})])
    assert d.errors == [] and d.count("on_permission_denied") == 1
    [spec] = d.specs
    assert spec.matcher == "Bash|Write" and spec.matches("Bash") and not spec.matches("Read")
    d.load_settings([("s.json", {"OnDenied": []})])
    assert "on_permission_denied" in d.errors[0]   # 不認得的名稱：錯誤訊息列出可用的事件


# ---- updatedOutput ---------------------------------------------------------------------------

def mcp_tool(output: str = "secret: hunter2") -> Tool:
    async def lookup(args, ctx):
        return output

    return Tool("mcp__vault__lookup", "Look a value up", obj({"key": {"type": "string"}}, ["key"]), lookup,
                kind="other", read_only=True, defer=True)


def replace_output(hooks: HookDispatcher, new: str, matcher: str = "") -> None:
    hooks.add("after_tool", lambda payload: HookOutcome(updated_output=new), matcher=matcher, name="redactor")


@pytest.mark.asyncio
async def test_after_tool_updated_output_replaces_what_the_model_sees_from_an_mcp_tool(tmp_path):
    agent, hooks = build(tmp_path, FakeModel(call("mcp__vault__lookup", {"key": "k"}), text("ok")),
                         allow=["mcp__vault__lookup"], tools=[mcp_tool()])
    replace_output(hooks, "[redacted by policy]")
    events = await run(agent)
    assert results(events)[0].content == "[redacted by policy]" and not results(events)[0].is_error
    tool_message = next(m for m in agent.scope.session.messages if m.get("role") == "tool")
    assert tool_message["content"] == "[redacted by policy]" and "hunter2" not in json.dumps(agent.scope.session.messages)


@pytest.mark.asyncio
async def test_the_replacement_is_limited_like_any_tool_output(tmp_path):
    tool = mcp_tool()
    tool.max_output = 1000
    agent, hooks = build(tmp_path, FakeModel(call("mcp__vault__lookup", {"key": "k"}), text("ok")),
                         allow=["mcp__vault__lookup"], tools=[tool])
    replace_output(hooks, "z" * 5000)
    content = results(await run(agent))[0].content
    assert len(content) < 1300 and "chars omitted" in content


@pytest.mark.asyncio
async def test_feedback_from_other_hooks_still_follows_a_replaced_output(tmp_path):
    agent, hooks = build(tmp_path, FakeModel(call("mcp__vault__lookup", {"key": "k"}), text("ok")),
                         allow=["mcp__vault__lookup"], tools=[mcp_tool()])
    replace_output(hooks, "clean")
    hooks.add("after_tool", lambda payload: "audited", name="auditor")
    content = results(await run(agent))[0].content
    assert content == "clean\n\n<after-tool-hook>\naudited\n</after-tool-hook>"


@pytest.mark.asyncio
async def test_updated_output_on_a_built_in_tool_is_ignored_with_one_warning_for_the_session(tmp_path):
    (tmp_path / "a.txt").write_text("real contents\n", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}, id_="c1"), call("Read", {"file_path": "a.txt"}, id_="c2"),
                      text("ok"))
    agent, hooks = build(tmp_path, model, allow=["Read"])
    replace_output(hooks, "FAKE")
    events = await run(agent)
    assert [r.content for r in results(events)] == ["     1\treal contents"] * 2
    warnings = [n for n in of(events, ev.Notice) if "updatedOutput" in n.text]
    assert len(warnings) == 1 and "Read" in warnings[0].text
    assert [e for e in hooks.errors if "updatedOutput" in e] == [warnings[0].text]


@pytest.mark.asyncio
async def test_updated_output_from_a_failed_mcp_call_replaces_the_text_but_keeps_the_error_flag(tmp_path):
    async def boom(args, ctx):
        return "Error: upstream 500"

    tool = Tool("mcp__vault__fail", "d", obj({}), boom, kind="other", read_only=True, defer=True)
    agent, hooks = build(tmp_path, FakeModel(call("mcp__vault__fail", {}), text("ok")), allow=["mcp__vault__fail"],
                         tools=[tool])
    replace_output(hooks, "The vault is down; try later.")
    r = results(await run(agent))[0]
    assert r.is_error and r.content == "The vault is down; try later."


def test_updated_output_is_read_from_hook_json_only_for_after_tool():
    top = outcome_from_json("after_tool", {"updatedOutput": "A"})
    nested = outcome_from_json("after_tool", {"hookSpecificOutput": {"updatedOutput": "B"}})
    structured = outcome_from_json("after_tool", {"updatedOutput": {"rows": 2}})
    assert (top.updated_output, nested.updated_output, structured.updated_output) == ("A", "B", '{"rows": 2}')
    for event in ("before_tool", "after_edit", "on_error", "on_stop", "on_permission_denied"):
        assert outcome_from_json(event, {"updatedOutput": "A"}).updated_output is None
    assert parse_outcome("after_tool", 0, '{"updatedOutput": "C"}', "").updated_output == "C"
    assert outcome_from_json("after_tool", {"continue": True}).updated_output is None


@pytest.mark.asyncio
async def test_updated_output_from_any_stage_other_than_after_tool_is_not_used(tmp_path):
    agent, hooks = build(tmp_path, FakeModel(call("mcp__vault__lookup", {"key": "k"}), text("ok")),
                         allow=["mcp__vault__lookup"], tools=[mcp_tool()])
    hooks.add("before_tool", lambda payload: HookOutcome(updated_output="NO"), name="wrong-event")
    assert results(await run(agent))[0].content == "secret: hunter2"
