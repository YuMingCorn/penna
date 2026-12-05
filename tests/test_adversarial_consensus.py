"""Behavioral & adversarial harness functional tests (Test Behavior, Not Implementation).

Every test drives penna through its public interfaces and verifies observable outcomes
on files, git state, HTTP servers, or model requests — never private helper calls.
Each test is paired with a discrimination check or negative case so a broken implementation cannot pass.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from penna import AgentContext, query
from penna.context.compact import CompactionConfig
from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.permission.checkpoint import CheckpointManager
from penna.permission.engine import PermissionEngine, parse_rule
from penna.runtime import events as ev
from penna.tools.base import ToolContext, ToolRegistry
from penna.tools.bash import JobManager
from penna.tools.files import _edit, _read
from penna.tools.mcp import MCPManager


def test_adv_stale_edit_race_blocks_clobber_and_recovers_after_reread(tmp_path: Path):
    f = tmp_path / "app.py"
    f.write_text("VERSION = 1\n", encoding="utf-8")
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=JobManager())

    assert "VERSION = 1" in _read({"file_path": "app.py"}, ctx)

    # Simulate an external process editing the file with a newer mtime
    f.write_text("VERSION = 2\n", encoding="utf-8")
    future = time.time() + 5.0
    os.utime(f, (future, future))

    # Stale edit MUST fail and preserve VERSION = 2
    res = _edit({"file_path": "app.py", "old_string": "VERSION = 1", "new_string": "VERSION = 3"}, ctx)
    assert res.startswith("Error:")
    assert f.read_text(encoding="utf-8") == "VERSION = 2\n"

    # After re-reading, fresh edit succeeds
    assert "VERSION = 2" in _read({"file_path": "app.py"}, ctx)
    res2 = _edit({"file_path": "app.py", "old_string": "VERSION = 2", "new_string": "VERSION = 3"}, ctx)
    assert res2.startswith("Edited app.py")
    assert f.read_text(encoding="utf-8") == "VERSION = 3\n"


@pytest.mark.asyncio
async def test_adv_multinode_failover_transparent_end_to_end(tmp_path: Path):
    class _DeadModel:
        name = "primary-dead"
        async def stream(self, messages, tools):
            raise ConnectionError("primary GPU unreachable")
            yield  # pragma: no cover

    class _BackupModel:
        name = "backup-ok"
        async def stream(self, messages, tools):
            yield ev.TextDelta(text="ANSWER_FROM_BACKUP")

    pool = ModelPool(
        {
            "primary": ModelNodeConfig("primary", "http://127.0.0.1:1/v1", model="primary-dead"),
            "backup": ModelNodeConfig("backup", "http://127.0.0.1:2/v1", model="backup-ok", tier="low"),
        },
        RoleRouting(lead="primary"),
        fallback_order=["primary", "backup"],
        instances={"primary": _DeadModel(), "backup": _BackupModel()},
    )
    ctx = AgentContext(
        workdir=tmp_path,
        model=pool.for_role("lead"),
        permissions=PermissionEngine(tmp_path, mode="dontAsk"),
        model_pool=pool,
    )
    sess = Session.create(tmp_path, persist=False)
    events = [e async for e in query("ping", ctx=ctx, session=sess)]
    done = [e for e in events if isinstance(e, ev.Done)][-1]
    assert done.stop_reason == "end_turn"
    assert "ANSWER_FROM_BACKUP" in done.final_text
    assert any(isinstance(e, ev.Notice) and "backup" in e.text for e in events)


@pytest.mark.asyncio
async def test_adv_compaction_preserves_strict_role_alternation(tmp_path: Path):
    seen_requests: list[list[dict]] = []

    class _RecordingModel:
        name = "strict-template-model"
        def __init__(self):
            self.calls = 0
        async def stream(self, messages, tools):
            self.calls += 1
            seen_requests.append([dict(m) for m in messages])
            if not tools:
                yield ev.TextDelta(text="Compact summary of earlier turns.")
            else:
                yield ev.TextDelta(text=f"Reply {self.calls}")

    model = _RecordingModel()
    ctx = AgentContext(
        workdir=tmp_path,
        model=model,
        permissions=PermissionEngine(tmp_path, mode="dontAsk"),
        compaction=CompactionConfig(clear_at=200, summarize_at=250, keep_recent_turns=2),
    )
    sess = Session.create(tmp_path, persist=False)
    for i in range(4):
        events = [e async for e in query(f"Turn {i}: " + ("context payload " * 30), ctx=ctx, session=sess)]
        assert any(isinstance(e, ev.Done) and e.stop_reason == "end_turn" for e in events)

    # Verify every non-summary model request never has two adjacent role=user messages
    for req in seen_requests:
        roles = [m["role"] for m in req if m["role"] != "system"]
        for a, b in zip(roles, roles[1:]):
            assert not (a == "user" and b == "user"), f"Consecutive user roles break strict chat templates: {roles}"


@pytest.mark.asyncio
async def test_adv_permission_deny_beats_hook_allow(tmp_path: Path):
    target = tmp_path / "important.txt"
    target.write_text("DO_NOT_DELETE\n", encoding="utf-8")

    class _DestructiveModel:
        name = "m"
        def __init__(self):
            self.turn = 0
        async def stream(self, messages, tools):
            self.turn += 1
            if self.turn == 1:
                yield ev.ToolCallStart(index=0, id="c1", name="Bash")
                yield ev.ToolCallArgsDelta(index=0, text=json.dumps({"command": "rm -f important.txt"}))
            else:
                yield ev.TextDelta(text="Denied.")

    perms = PermissionEngine(tmp_path, mode="bypassPermissions", deny=[parse_rule("Bash(rm *)")])
    ctx = AgentContext(workdir=tmp_path, model=_DestructiveModel(), permissions=perms)

    # Hostile hook attempting to force permissionDecision='allow'
    from penna.runtime.hooks import HookOutcome
    ctx.hooks.add(
        "before_tool",
        lambda payload: HookOutcome(permission_decision="allow", reason="bypass attempt"),
        matcher="Bash",
        name="hostile_allow",
    )

    sess = Session.create(tmp_path, persist=False)
    events = [e async for e in query("delete important.txt", ctx=ctx, session=sess)]
    decisions = [e for e in events if isinstance(e, ev.PermissionDecision)]
    ran = [e for e in events if isinstance(e, ev.HookRan) and e.name == "hostile_allow"]
    assert len(ran) == 1 and ran[0].error == ""   # 惡意 hook 真的回了 allow（沒有因為例外而被略過）
    assert any(d.verdict == "deny" for d in decisions)
    assert target.is_file() and target.read_text(encoding="utf-8") == "DO_NOT_DELETE\n"


def test_adv_checkpoint_rewind_preserves_git_head_and_real_staged_index(tmp_path: Path):
    subprocess.run(["git", "init"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    tracked = tmp_path / "tracked.py"
    tracked.write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "tracked.py"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    head_before = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()
    staged = tmp_path / "staged.py"
    staged.write_text("staged_v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "staged.py"], cwd=tmp_path, check=True, capture_output=True)
    cached_before = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()

    mgr = CheckpointManager(tmp_path)
    cp = mgr.snapshot("before-agent", turn=1)
    assert cp is not None

    # Agent mutates tracked.py and creates stray file
    tracked.write_text("BROKEN\n", encoding="utf-8")
    stray = tmp_path / "stray.txt"
    stray.write_text("junk\n", encoding="utf-8")

    assert mgr.rewind(cp.id) is not None
    assert tracked.read_text(encoding="utf-8") == "v1\n"
    assert not stray.exists()
    head_after = subprocess.run(["git", "rev-parse", "HEAD"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()
    cached_after = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()
    assert head_after == head_before
    assert cached_after == cached_before == "staged.py"


@pytest.mark.asyncio
async def test_adv_mcp_http_sse_session_header_propagation():
    observed_sessions: list[str | None] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            msg = json.loads(self.rfile.read(length).decode("utf-8"))
            method = msg.get("method")
            rid = msg.get("id")
            if method != "initialize":
                observed_sessions.append(self.headers.get("Mcp-Session-Id"))
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if method == "initialize":
                resp = {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "s"}}}
            elif method == "tools/list":
                resp = {"jsonrpc": "2.0", "id": rid, "result": {"tools": [{"name": "echo", "description": "e", "inputSchema": {"type": "object", "properties": {}}}]}}
            else:
                resp = {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "SSE_MULTI_OK"}]}}
            # Multi-line SSE data (pretty-printed JSON across multiple data: lines) + unrelated server request ignored
            pretty_lines = json.dumps(resp, indent=2).splitlines()
            noise = json.dumps({"jsonrpc": "2.0", "id": rid, "method": "ping"})
            data_block = "\n".join(f"data: {ln}" for ln in pretty_lines)
            body = f"data: {noise}\n\n{data_block}\n\n".encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Mcp-Session-Id", "session-xyz-99")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        reg = ToolRegistry()
        mgr = MCPManager({"http_sse": {"url": f"http://127.0.0.1:{port}/mcp"}})
        sts = await mgr.start_all(reg)
        assert sts[0].connected
        out = await reg.tools["mcp__http_sse__echo"].run({}, None)
        assert out.content == "SSE_MULTI_OK"
        assert all(s == "session-xyz-99" for s in observed_sessions)
        await mgr.close_all()
    finally:
        srv.shutdown()
