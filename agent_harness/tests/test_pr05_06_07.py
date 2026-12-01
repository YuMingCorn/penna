"""Unit tests for PR-05 (MCPManager & /mcp), PR-06 (KV-cache prompt order & sliding compaction),
and PR-07 (Plan artifacts, pre-build checkpoint, & /diff)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from rich.console import Console

from agent_harness import AgentContext
from agent_harness.runtime import events as ev
from agent_harness.permission.checkpoint import CheckpointManager
from agent_harness.cli.commands import App, dispatch
from agent_harness.context.compact import select_recent_tail
from agent_harness.context.config import Config
from agent_harness.tools.mcp import MCPManager
from agent_harness.permission.engine import PermissionEngine
from agent_harness.context.prompt import build_system_prompt
from agent_harness.cli.render import Renderer
from agent_harness.context.session import Session
from agent_harness.context.settings import load_settings
from agent_harness.tools import default_tools


_ECHO_MCP_SCRIPT = """
import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    rid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}, "serverInfo": {"name": "echo", "version": "1.0"}}}
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": "ping", "description": "Return pong", "inputSchema": {"type": "object", "properties": {"msg": {"type": "string"}}}}]}}
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        resp = {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "pong:" + str(args.get("msg", ""))}]}}
    else:
        continue
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
"""


class _DummyModel:
    name = "dummy"

    async def stream(self, messages, tools):
        yield ev.TextDelta(text="ok")


@pytest.mark.asyncio
async def test_pr05_mcp_manager_settings_and_cmd_mcp(tmp_path: Path):
    srv_py = tmp_path / "echo_mcp.py"
    srv_py.write_text(_ECHO_MCP_SCRIPT, encoding="utf-8")
    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent" / "mcp.json").write_text(json.dumps({
        "mcpServers": {
            "echo": {"command": sys.executable, "args": [str(srv_py)]},
            "broken": {"command": "nonexistent_binary_xyz_12345"},
        }
    }), encoding="utf-8")

    s = load_settings(tmp_path, home=tmp_path / "empty_home")
    assert "echo" in s.mcp_servers and "broken" in s.mcp_servers

    reg = default_tools()
    mgr = MCPManager(s.mcp_servers)
    try:
        statuses = await mgr.start_all(reg)
        by_name = {st.name: st for st in statuses}
        assert by_name["echo"].connected and by_name["echo"].tool_count == 1
        assert not by_name["broken"].connected

        # Tool is registered as deferred
        assert "mcp__echo__ping" in reg.names()
        assert any(n == "mcp__echo__ping" for n, _ in reg.deferred_catalog())

        # /mcp command renders status table
        cfg = Config.from_env()
        cfg.workdir = tmp_path
        ctx = AgentContext(workdir=tmp_path, model=_DummyModel(), tools=reg, mcp=mgr)
        sess = Session.create(tmp_path, persist=False)
        console = Console(record=True, width=120)
        app = App(console=console, ctx=ctx, session=sess, renderer=Renderer(console), cfg=cfg)
        await dispatch("/mcp", app)
        out = console.export_text()
        assert "echo" in out and "connected" in out
    finally:
        await mgr.close_all()


def test_pr06_kv_cache_static_prefix_stability(tmp_path: Path):
    p_default = build_system_prompt(tmp_path, "default", extra="PROJECT RULES", language="繁體中文")
    p_plan = build_system_prompt(tmp_path, "plan", extra="PROJECT RULES", language="繁體中文")
    p_auto = build_system_prompt(tmp_path, "auto", extra="PROJECT RULES", language="繁體中文")

    # Everything up through PROJECT RULES must be an identical prefix across permission modes
    idx = p_default.index("PROJECT RULES") + len("PROJECT RULES")
    assert p_default[:idx] == p_plan[:idx] == p_auto[:idx]


def test_pr06_sliding_window_compaction_keeps_recent_turns():
    msgs = [
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "ans 1"},
        {"role": "user", "content": "turn 2"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "file body"},
        {"role": "assistant", "content": "ans 2"},
        {"role": "user", "content": "turn 3"},
        {"role": "assistant", "content": "ans 3"},
    ]
    tail = select_recent_tail(msgs, keep_turns=2)
    assert tail[0] == {"role": "user", "content": "turn 2"}
    assert tail[-1] == {"role": "assistant", "content": "ans 3"}
    # Single-turn history returns empty tail (never keeps whole conversation verbatim)
    assert select_recent_tail(msgs[:2], keep_turns=2) == []


@pytest.mark.asyncio
async def test_pr07_plan_artifact_prebuild_checkpoint_and_diff(tmp_path: Path):
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    f = tmp_path / "demo.py"
    f.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    cfg = Config.from_env()
    cfg.workdir = tmp_path
    cp_mgr = CheckpointManager(tmp_path)
    ctx = AgentContext(workdir=tmp_path, model=_DummyModel(), permissions=PermissionEngine(tmp_path), checkpoints=cp_mgr)
    sess = Session.create(tmp_path, persist=False)
    console = Console(record=True, width=120)
    app = App(console=console, ctx=ctx, session=sess, renderer=Renderer(console), cfg=cfg)

    res_plan = await dispatch("/plan add helper", app)
    assert ctx.permissions.mode == "plan"
    assert res_plan.run_prompt
    plan_file = tmp_path / ".agent" / "plans" / f"{sess.id}.md"
    assert plan_file.is_file()

    # Simulate assistant plan reply
    sess.append({"role": "assistant", "content": "1. Add helper()\n2. Run pytest"})
    res_build = await dispatch("/build", app)
    assert ctx.permissions.mode == "default"
    assert "<approved-plan" in res_build.run_prompt
    assert "Add helper()" in res_build.run_prompt
    assert any(cp.label == "pre-build" for cp in cp_mgr.list())

    # Modify tracked file and check /diff and /diff stat
    f.write_text("x = 2\n", encoding="utf-8")
    await dispatch("/diff stat", app)
    await dispatch("/diff", app)
    out = console.export_text()
    assert "demo.py" in out
    assert "x = 2" in out
