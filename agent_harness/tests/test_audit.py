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
from agent_harness.runtime.audit import MAX_FIELD_CHARS, AuditLog, audit_target, redact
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
    ctx.audit = AuditLog(log)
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
    assert all(r["workdir"] == str(tmp_path.resolve()) for r in rows)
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


@pytest.mark.parametrize("command, leaked", [
    ("curl -H 'Authorization: Bearer sk-SECRET1234567' https://x/?token=abc123", ["SECRET1234567", "abc123"]),
    ("mysql -u root --password=Hunter22 db", ["Hunter22"]),
    ("git clone https://bob:pa55word@git.corp/x.git", ["pa55word"]),
    ("export API_KEY=ghp_abcdefgh12345678", ["abcdefgh12345678"]),
])
def test_secrets_in_commands_are_redacted(command, leaked):
    out = audit_target({"command": command})["command"]
    assert all(s not in out for s in leaked) and "***" in out


def test_description_is_not_logged():
    assert audit_target({"description": "員工薪資摘要", "name": "notes"}) == {"name": "notes"}


@pytest.mark.asyncio
async def test_interrupted_call_is_still_logged(tmp_path):
    import asyncio
    from agent_harness.tools.base import Tool, obj

    started = asyncio.Event()

    async def slow(args, ctx):
        started.set()
        await asyncio.sleep(30)
        return "never"

    model = FakeModel(call("Slow", {"command": "long job"}), text("x"))
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine.from_strings(tmp_path, "default",
                                                                                              allow=["Slow"]))
    ctx.tools.add(Tool("Slow", "", obj({"command": {"type": "string"}}), slow, kind="bash"))
    ctx.audit = AuditLog(tmp_path / "audit.jsonl")
    task = asyncio.create_task(run(ctx, Session.create(tmp_path, persist=False)))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    rows = records(tmp_path / "audit.jsonl")
    assert [(r["tool"], r["interrupted"], r["error"]) for r in rows] == [("Slow", True, True)]


def test_required_audit_log_that_cannot_be_written_stops_startup(tmp_path, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps({"auditLog": {"path": str(blocker / "a.jsonl"), "required": True}}),
                       encoding="utf-8")
    monkeypatch.setattr("agent_harness.context.settings.managed_settings_path", lambda: managed)
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])
    with pytest.raises(SystemExit, match="稽核紀錄"):
        build(parse_args(["--workdir", str(tmp_path)]), Console(file=io.StringIO()))


def test_startup_record_and_optional_log_failure_only_warns(tmp_path, monkeypatch):
    managed = tmp_path / "managed-settings.json"
    managed.write_text(json.dumps({"auditLog": str(tmp_path / "a.jsonl"), "config": {"profile": "office"}}),
                       encoding="utf-8")
    monkeypatch.setattr("agent_harness.context.settings.managed_settings_path", lambda: managed)
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])
    build(parse_args(["--workdir", str(tmp_path)]), Console(file=io.StringIO()))
    [row] = records(tmp_path / "a.jsonl")
    assert row["event"] == "start" and row["profile"] == "office"


def test_invalid_agent_profile_warns(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])
    monkeypatch.setenv("AGENT_PROFILE", "Sales")
    console = Console(file=io.StringIO())
    _ctx, _s, cfg = build(parse_args(["--workdir", str(tmp_path)]), console)
    assert cfg.profile == "coding" and "AGENT_PROFILE=Sales" in console.file.getvalue()
    monkeypatch.setenv("AGENT_PROFILE", "Office")
    _ctx, _s, cfg = build(parse_args(["--workdir", str(tmp_path)]), Console(file=io.StringIO()))
    assert cfg.profile == "office"


@pytest.mark.parametrize("text, expected", [
    ("cat skeleton_template.txt", "cat skeleton_template.txt"),
    ("ssh-keygen -f sk_maintenance_2024", "ssh-keygen -f sk_maintenance_2024"),
    ("ssh -p 22 host", "ssh -p 22 host"),
    ("docker run -p 8080:80 img", "docker run -p 8080:80 img"),
    ("git log --author=bob", "git log --author=bob"),
    ("curl -u admin:hunter2 http://x", "curl -u admin:*** http://x"),
    ("mysql -u root -pS3cretPass db", "mysql -u root -p*** db"),
    ("sshpass -p hunter22 ssh h", "sshpass -p *** ssh h"),
    ("DB_PASS=hunter22 ./run", "DB_PASS=*** ./run"),
    (r"net use Z: \srv\s /user:bob Pa55w0rd", r"net use Z: \srv\s /user:bob ***"),
    ('PASSWORD="my secret pass here" x', "PASSWORD=*** x"),
    ("git clone https://u:p@ss@host/r", "git clone https://u:***@host/r"),
    ("AKIAABCDEFGHIJKLMNOP", "AKIA***"),
    ("grep basic configuration docs", "grep basic configuration docs"),
    ("grep -r token handling src", "grep -r token handling src"),
    ('curl -H "Authorization: Basic dXNlcjpwYXNz"', 'curl -H "Authorization: Basic ***"'),
    ("curl -H 'Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.x.y'", "curl -H 'Authorization: Bearer ***'"),
    ("docker login -u u -p secretpw", "docker login -u u -p ***"),
    ("az login -p secretvalue", "az login -p ***"),
    ("7z a -pSecret123 x.7z", "7z a -p*** x.7z"),
    ("sqlcmd -U sa -P Pass123", "sqlcmd -U sa -P ***"),
    ("redis-cli -a mypassword", "redis-cli -a ***"),
    ("unzip -P pw x.zip", "unzip -P *** x.zip"),
    ("zip -rP pw a.zip b", "zip -rP *** a.zip b"),
    ("zip -9rP secret o.zip d", "zip -9rP *** o.zip d"),
    ("smbclient -U bob%pass123 //h/s", "smbclient -U bob%*** //h/s"),
    ("aws configure set aws_secret_access_key abcdEFGH1234", "aws configure set aws_secret_access_key ***"),
    ("mysql -p'my pass' db", "mysql -p*** db"),
    ("mysql -P 3306 db", "mysql -P 3306 db"),
    ("sort -u file:2", "sort -u file:2"),
    ("zip -r out.zip dir", "zip -r out.zip dir"),
])
def test_redaction_hides_passwords_but_keeps_file_names(text, expected):
    assert redact(text) == expected


def test_a_very_long_target_is_redacted_quickly():
    import time
    started = time.perf_counter()
    target = audit_target({"command": "a-" * 50_000 + " DB_PASS=hunter22"})
    assert time.perf_counter() - started < 1 and len(target["command"]) <= MAX_FIELD_CHARS + 1


@pytest.mark.asyncio
async def test_required_log_that_fails_mid_session_blocks_later_calls(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("file, not a folder", encoding="utf-8")
    model = FakeModel(call("Glob", {"pattern": "*"}, "c1"), call("Glob", {"pattern": "*"}, "c2"), text("ok"))
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path))
    ctx.audit = AuditLog(blocker / "audit.jsonl", required=True)
    events = await run(ctx, Session.create(tmp_path, persist=False))
    results = {e.tool_call_id: e for e in events if isinstance(e, ev.ToolResult)}
    assert not results["c1"].is_error
    assert results["c2"].is_error and "管理員要求必須有紀錄" in results["c2"].content
