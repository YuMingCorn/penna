"""Behavioral coverage tests for settings.py, render.py, and tools/bash.py."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from rich.console import Console

from agent_harness.runtime import events as ev
from agent_harness.cli.render import Renderer
from agent_harness.context.settings import (
    add_local_allow,
    load_settings,
    save_local_model_settings,
    save_local_node,
    save_local_routing,
)
from agent_harness.tools.bash import JobManager


def test_settings_edge_cases(tmp_path: Path):
    home = tmp_path / "h"
    work = tmp_path / "w"
    (work / ".agent").mkdir(parents=True)

    # Corrupt settings.json and mcp.json produce errors without crashing
    (work / ".agent" / "settings.json").write_text("{bad json", encoding="utf-8")
    (work / ".agent" / "mcp.json").write_text("{bad mcp", encoding="utf-8")
    s = load_settings(work, home=home)
    assert len(s.errors) == 2

    # Valid mcp.json without outer mcpServers key + settings.json with fallback_order & mcpServers
    (work / ".agent" / "settings.json").write_text(json.dumps({
        "models": {"fallback_order": ["a", "b"]},
        "mcpServers": {"s1": {"command": "echo"}},
    }), encoding="utf-8")
    (work / ".agent" / "mcp.json").write_text(json.dumps({"s2": {"command": "echo"}}), encoding="utf-8")
    s2 = load_settings(work, home=home)
    assert s2.fallback_order == ["a", "b"]
    assert "s1" in s2.mcp_servers and "s2" in s2.mcp_servers

    # Corrupt / non-dict local settings refuses writes cleanly
    local = work / ".agent" / "settings.local.json"
    local.write_text("[1, 2]", encoding="utf-8")
    assert not add_local_allow(local, ["Read"])
    local.write_text("{bad", encoding="utf-8")
    assert not add_local_allow(local, ["Read"])

    # Non-dict model / models entries normalized on write
    local.write_text(json.dumps({"model": "old-str", "models": "not-a-dict"}), encoding="utf-8")
    assert save_local_model_settings(local, base_url="http://127.0.0.1:8080", api_key="k", model="m", context_tokens=32768)
    assert save_local_node(local, "n1", {"base_url": "http://127.0.0.1:11434/v1"})
    assert save_local_routing(local, "compact", "n1")
    data = json.loads(local.read_text(encoding="utf-8"))
    assert data["model"]["context_tokens"] == 32768
    assert data["models"]["nodes"]["n1"]["base_url"] == "http://127.0.0.1:11434/v1"
    assert data["models"]["routing"]["compact"] == "n1"
    # Duplicate allow returns True (no-op)
    assert add_local_allow(local, ["Read"])
    assert add_local_allow(local, ["Read"])


def test_render_all_process_and_collab_events():
    c = Console(record=True, width=100)
    r = Renderer(c, show_thinking=True)
    events = [
        ev.TurnStart(turn=1),
        ev.ThinkingDelta(text="plan..."),
        ev.TextDelta(text="hello"),
        ev.ToolCall(id="1", name="Read", args={"file_path": "a.py"}),
        ev.ToolResult(tool_call_id="1", name="Read", content="ok", is_error=False),
        ev.ToolResult(tool_call_id="2", name="Edit", content="err", is_error=True),
        ev.PermissionDecision(tool_call_id="1", tool="Read", verdict="allow", reason="ok", source="mode"),
        ev.PermissionDecision(tool_call_id="2", tool="Bash", verdict="deny", reason="blocked", source="rule"),
        ev.BackgroundJobDone(job_id="bg_1", command="pytest", exit_code=0),
        ev.BackgroundJobDone(job_id="bg_2", command="pytest", exit_code=1),
        ev.CompactionStarted(kind="clear", reason="threshold", tokens_before=1000),
        ev.CompactionDone(kind="clear", tokens_before=1000, tokens_after=400, detail="cleared"),
        ev.HookRan(event="PreToolUse", name="h1", exit_code=2, blocked=True, reason="no", duration_ms=12),
        ev.HookRan(event="PostToolUse", name="h2", exit_code=1, error="boom", duration_ms=5),
        ev.TaskChanged(task_id="1", subject="do x", status="in_progress", owner="lead"),
        ev.SubagentSpawned(name="sub1", description="research"),
        ev.SubagentFinished(name="sub1", stop_reason="end_turn", turns=2, result_preview="done"),
        ev.TeammateSpawned(name="alice", role="coder"),
        ev.MailDelivered(sender="lead", recipient="alice", kind="message", preview="hi", agent="lead"),
        ev.MailReceived(sender="lead", kind="message", preview="hi", agent="alice"),
        ev.TeammateStopped(name="alice", reason="done"),
        ev.WorktreeCreated(task_id="1", path="/tmp/wt", branch="agent/task-1"),
        ev.WorktreeRemoved(task_id="1", path="/tmp/wt", branch="agent/task-1", merged=True),
        ev.SteeringInjected(text="change plan", turn=2),
        ev.Notice(text="heads up"),
        ev.Error(message="something failed"),
        ev.Done(final_text="bye", stop_reason="max_turns", turns=3, usage={"prompt_tokens": 100, "completion_tokens": 50}),
    ]
    for e in events:
        r.handle(e)
    out = c.export_text()
    assert "hello" in out
    assert "change plan" in out


@pytest.mark.asyncio
async def test_bash_job_manager_edge_cases(tmp_path: Path):
    jm = JobManager()
    assert "no background job" in jm.read("bg_999").lower()
    assert "no background job" in jm.kill("bg_999").lower()
    await jm.shutdown()
