"""稽核紀錄：每個工具呼叫一行 JSON，記目標與權限判定，不記檔案內容；只能由管理員設定檔開啟。"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from agent_harness.cli.app import build, parse_args
from agent_harness.context.session import Session
from agent_harness.context.settings import load_settings
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime import events as ev
from agent_harness.runtime.audit import AuditLog, audit_target
from agent_harness.runtime.loop import AgentContext, query

from .fake import FakeModel, call, text

def records(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def run(ctx, session, prompt="x"):
    return [e async for e in query(prompt, ctx=ctx, session=session)]


@pytest.mark.asyncio
async def test_each_tool_call_is_logged_with_decision_and_no_content(tmp_path):
    (tmp_path / "a.txt").write_text("機密內容", encoding="utf-8")
    model = FakeModel(call("Read", {"file_path": "a.txt"}, "c1"),
                      call("Write", {"file_path": "secret/b.txt", "content": "薪資 123"}, "c2"),
                      call("Write", {"file_path": "b.txt", "content": "薪資 456"}, "c3"),
                      call("Read", "{not json", "c4"),
                      text("done"))
    perms = PermissionEngine.from_strings(tmp_path, "default", deny=["Write(secret/*)"])
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=perms)
    log = tmp_path / "audit" / "giga.jsonl"
    ctx.audit = AuditLog(log, workdir=str(tmp_path))
    session = Session.create(tmp_path, persist=False)
    await run(ctx, session)

    rows = records(log)
    assert [(r["tool"], r["decision"], r["by"], r["error"]) for r in rows] == [
        ("Read", "allow", "default", False),
        ("Write", "deny", "rule", True),
        ("Write", "deny", "non_interactive", True),
        ("Read", "invalid", "", True),
    ]
    assert rows[0]["target"] == {"file_path": "a.txt"}
    assert rows[1]["reason"].startswith("命中 deny 規則")
    assert all(r["session"] == session.id and r["agent"] == "lead" and r["model"] == "fake" for r in rows)
    raw = log.read_text(encoding="utf-8")
    assert "機密內容" not in raw and "薪資" not in raw


@pytest.mark.asyncio
async def test_subagent_calls_are_logged_under_their_own_agent_name(tmp_path):
    lead = AgentContext(workdir=tmp_path, model=FakeModel(), permissions=PermissionEngine(tmp_path))
    lead.audit = AuditLog(tmp_path / "audit.jsonl")
    child = lead.spawn_child("helper", model=FakeModel(call("Glob", {"pattern": "*.txt"}), text("ok")))
    assert child.audit is lead.audit
    await run(child, Session.create(tmp_path, persist=False))
    assert [(r["agent"], r["tool"]) for r in records(tmp_path / "audit.jsonl")] == [("helper", "Glob")]


@pytest.mark.asyncio
async def test_write_failure_is_reported_once_and_does_not_stop_the_agent(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("file, not a folder", encoding="utf-8")
    model = FakeModel(call("Glob", {"pattern": "*"}, "c1"), call("Glob", {"pattern": "*"}, "c2"), text("ok"))
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path))
    ctx.audit = AuditLog(blocker / "audit.jsonl")
    events = await run(ctx, Session.create(tmp_path, persist=False))
    notices = [e.text for e in events if isinstance(e, ev.Notice) and "稽核紀錄寫入失敗" in e.text]
    assert len(notices) == 1
    assert [e for e in events if isinstance(e, ev.TextDelta)][-1].text == "ok"


def test_target_keeps_only_whitelisted_fields_and_truncates():
    out = audit_target({"command": "x" * 600, "content": "secret", "new_string": "secret"})
    assert list(out) == ["command"] and len(out["command"]) == 501


def test_path_template_and_os_user():
    log = AuditLog.from_template("/var/log/giga-{user}-{host}.jsonl")
    assert log.user and log.user in str(log.path) and log.host in str(log.path)


def test_audit_log_comes_only_from_the_managed_file(tmp_path, monkeypatch):
    work = tmp_path / "repo"
    (work / ".agent").mkdir(parents=True)
    (work / ".agent" / "settings.local.json").write_text(json.dumps({"auditLog": "user.jsonl"}), encoding="utf-8")
    assert load_settings(work, home=tmp_path / "home").audit_log == ""
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps({"auditLog": {"path": str(tmp_path / "corp-{user}.jsonl")}}), encoding="utf-8")
    monkeypatch.setattr("agent_harness.context.settings.managed_settings_path", lambda: managed)
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])
    ctx, _s, _cfg = build(parse_args(["--workdir", str(work)]), Console(file=io.StringIO()))
    assert isinstance(ctx.audit, AuditLog) and ctx.audit.path.name.startswith("corp-")
