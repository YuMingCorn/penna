"""Integration tests for PR-01: deferred SymbolOutline/RepoMap, ToolSearch, and auto-checkpointing."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from agent_harness import AgentContext, query
from agent_harness.runtime import events as ev
from agent_harness.context.session import Session
from agent_harness.permission.checkpoint import CheckpointManager
from agent_harness.permission.engine import PermissionEngine
from agent_harness.tools import default_tools


class _RecordingModel:
    name = "fake-pr01"

    def __init__(self, turns: list[list[ev.Event]]) -> None:
        self._turns = list(turns)
        self.seen_tool_names: list[list[str]] = []

    async def stream(self, messages: list[dict], tools: list[dict]):
        self.seen_tool_names.append([t["function"]["name"] for t in tools])
        for e in self._turns.pop(0):
            yield e


def test_default_tools_defers_symbols_and_registers_tool_search():
    reg = default_tools()
    deferred_names = {n for n, _ in reg.deferred_catalog()}
    assert "SymbolOutline" in deferred_names
    assert "RepoMap" in deferred_names
    assert "ToolSearch" in reg.names()

    initial_names = {s["function"]["name"] for s in reg.schemas(include_deferred=False)}
    assert "ToolSearch" in initial_names
    assert "SymbolOutline" not in initial_names
    assert "RepoMap" not in initial_names


@pytest.mark.asyncio
async def test_loop_deferred_tool_activation_end_to_end(tmp_path: Path):
    (tmp_path / "sample.py").write_text("def hello():\n    return 42\n", encoding="utf-8")

    model = _RecordingModel([
        [
            ev.ToolCallStart(index=0, id="c1", name="ToolSearch"),
            ev.ToolCallArgsDelta(index=0, text=json.dumps({"query": "SymbolOutline"})),
        ],
        [
            ev.ToolCallStart(index=0, id="c2", name="SymbolOutline"),
            ev.ToolCallArgsDelta(index=0, text=json.dumps({"file_path": "sample.py"})),
        ],
        [ev.TextDelta(text="Found hello.")],
    ])
    ctx = AgentContext(
        workdir=tmp_path,
        model=model,
        permissions=PermissionEngine(tmp_path, mode="bypassPermissions"),
    )
    assert "<deferred-tools>" in ctx.system_prompt()
    assert "SymbolOutline" in ctx.system_prompt()

    sess = Session.create(tmp_path, persist=False)
    events = [e async for e in query("Inspect sample.py", ctx=ctx, session=sess)]
    done = [e for e in events if isinstance(e, ev.Done)][-1]
    assert done.stop_reason == "end_turn"
    assert "SymbolOutline" not in model.seen_tool_names[0]
    assert "SymbolOutline" in model.seen_tool_names[1]
    tool_results = [e for e in events if isinstance(e, ev.ToolResult)]
    assert any("hello" in r.content for r in tool_results)


@pytest.mark.asyncio
async def test_loop_auto_checkpoint_before_mutating_tool_and_rewind(tmp_path: Path):
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    f = tmp_path / "app.py"
    f.write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    model = _RecordingModel([
        [
            ev.ToolCallStart(index=0, id="w1", name="Write"),
            ev.ToolCallArgsDelta(index=0, text=json.dumps({"file_path": "app.py", "content": "VALUE = 99\n"})),
        ],
        [ev.TextDelta(text="Updated app.py.")],
    ])
    cp_mgr = CheckpointManager(tmp_path)
    ctx = AgentContext(
        workdir=tmp_path,
        model=model,
        permissions=PermissionEngine(tmp_path, mode="bypassPermissions"),
        checkpoints=cp_mgr,
    )
    sess = Session.create(tmp_path, persist=False)
    events = [e async for e in query("Change VALUE to 99", ctx=ctx, session=sess)]
    assert any(isinstance(e, ev.Done) and e.stop_reason == "end_turn" for e in events)
    assert f.read_text(encoding="utf-8") == "VALUE = 99\n"

    cps = cp_mgr.list()
    assert len(cps) == 1
    assert "Change VALUE to 99" in cps[0].label

    restored = cp_mgr.rewind(cps[0].id)
    assert restored is not None
    assert f.read_text(encoding="utf-8") == "VALUE = 1\n"
