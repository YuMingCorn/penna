"""Behavioral tests for ADR 0014 Phase 02: Session Bundle layout, dual-format discovery, and safe deletion."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from penna.cli.commands.rewind_cmd import _build_rewind_points
from penna.cli.commands.session_cmd import _list_sessions, cmd_sessions
from penna.cli.views import collect_stats
from penna.context.config import _owned_by
from penna.context.session import (
    BUNDLE_LOCK_NAME,
    BUNDLE_WAL_NAME,
    DELETING_PREFIX,
    RESERVED_PROJECT_DIRS,
    Session,
    SessionLayout,
    delete_session_data,
    is_subagent_session,
    is_valid_session_id,
    list_session_layouts,
    resolve_session_layout,
    sessions_dir,
)
from penna.runtime.agent.config import child_session
from penna.runtime.subagent.policy import next_subagent_id
from penna.tools.archive import read_session_archive_tool
from penna.tools.base import ToolContext
from penna.utils import events as ev
from penna.utils.file_lock import file_lock
from penna.web.approvals import ApprovalBroker
from penna.web.hub import WsHub
from penna.web.manager import SessionManager
from penna.web.projects import scan_session_summaries


def _setup_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "penna_home"
    workdir = tmp_path / "workspace"
    workdir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PENNA_HOME", str(home))
    return home, workdir


def test_new_bundle_create_child_and_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    s = Session.create(workdir)
    root = sessions_dir(workdir)

    assert s.id != "session"
    assert s.layout.is_bundle is True
    assert s.layout.is_subagent is False
    assert s.layout.bundle_dir == root / s.id
    assert s.path == root / s.id / BUNDLE_WAL_NAME
    assert s.layout.lock_path == root / s.id / BUNDLE_LOCK_NAME
    assert s.traces_root == root / "traces"
    assert s.layout.traces_root == root / "traces"
    assert s.layout.spills_dir == root / s.id / "spills"
    assert s.layout.attachments_dir == root / s.id / "attachments"

    s.append({"role": "user", "content": "hello bundle"})
    s.record(ev.Done(final_text="ok", stop_reason="end_turn", turns=1, duration_s=0.1))
    s.close()

    assert s.path.is_file()
    assert s.layout.lock_path.is_file()

    # Subagent created before or after parent flush sits inside bundle/subagents/.
    child = child_session(s, "sub1")
    assert child.layout.is_bundle is True
    assert child.layout.is_subagent is True
    assert child.layout.bundle_dir == s.layout.bundle_dir
    assert child.path == root / s.id / "subagents" / "sub1.jsonl"
    assert child.layout.lock_path == root / s.id / "subagents" / "sub1.lock"
    assert child.id == f"{s.id}.sub1"
    assert child.traces_root == root / "traces"
    assert is_subagent_session(child.path) is True
    child.append({"role": "user", "content": "child task"})
    child.close()
    assert child.path.is_file()

    # next_subagent_id scans bundle/subagents/ instead of sibling flat files.
    parent_stub = SimpleNamespace(
        scope=SimpleNamespace(session=s, name="lead"),
        services=SimpleNamespace(
            agent_registry=SimpleNamespace(snapshot=lambda **_k: []),
            background_tasks=SimpleNamespace(list_records=lambda: []),
        ),
    )
    assert next_subagent_id(parent_stub) == "sub2"

    # Session.load recovers bundle subagent metadata cleanly and preserves traces_root.
    reloaded = Session.load(workdir, s.id)
    assert reloaded.id == s.id
    assert reloaded.traces_root == root / "traces"
    assert reloaded.messages == [{"role": "user", "content": "hello bundle"}]
    reloaded.close()


def test_bundle_child_created_before_parent_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    parent = Session.create(workdir)
    assert not parent.path.exists()

    child = child_session(parent, "sub1")
    assert child.layout.is_bundle is True
    assert child.layout.is_subagent is True
    assert child.id == f"{parent.id}.sub1"
    assert child.path == parent.layout.subagents_dir / "sub1.jsonl"
    assert child.traces_root == parent.traces_root
    child.close()
    parent.close()


def test_bundle_h1_sync_first_append_in_event_loop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)

    async def _run() -> None:
        s = Session.create(workdir)
        try:
            s.append({"role": "user", "content": "turn 1"})
            assert s.path.is_file()
            assert s.path.name == BUNDLE_WAL_NAME
            lines = [ln for ln in s.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            assert len(lines) == 1
            assert json.loads(lines[0])["message"]["content"] == "turn 1"
        finally:
            s.close()

    asyncio.run(_run())


def test_from_wal_path_all_four_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, workdir = _setup_home(tmp_path, monkeypatch)
    root = sessions_dir(workdir)

    # Case 1: Bundle lead.
    bundle_wal = root / "20261226-100000-aaaaaa" / "session.jsonl"
    bundle_wal.parent.mkdir(parents=True)
    bundle_wal.write_text("", encoding="utf-8")
    l1 = SessionLayout.from_wal_path(bundle_wal)
    assert l1.is_bundle is True
    assert l1.is_subagent is False
    assert l1.session_id == "20261226-100000-aaaaaa"
    assert l1.lock_path == bundle_wal.parent / "session.lock"
    assert l1.traces_root == root / "traces"

    # Case 2: Bundle subagent (even if named "session").
    sub_wal = bundle_wal.parent / "subagents" / "session.jsonl"
    sub_wal.parent.mkdir(parents=True)
    sub_wal.write_text("", encoding="utf-8")
    l2 = SessionLayout.from_wal_path(sub_wal)
    assert l2.is_bundle is True
    assert l2.is_subagent is True
    assert l2.session_id == "20261226-100000-aaaaaa.session"
    assert l2.lock_path == sub_wal.with_name("session.lock")
    assert l2.spills_dir == bundle_wal.parent / "spills"
    assert l2.attachments_dir == bundle_wal.parent / "attachments"
    assert l2.traces_root == root / "traces"

    # Case 3: Legacy flat subagent.
    legacy_sub = root / "20261225-100000-bbbbbb.sub1.jsonl"
    l3 = SessionLayout.from_wal_path(legacy_sub)
    assert l3.is_bundle is False
    assert l3.is_subagent is True
    assert l3.bundle_dir is None
    assert l3.session_id == "20261225-100000-bbbbbb.sub1"
    assert l3.lock_path == root / "20261225-100000-bbbbbb.sub1.lock"
    assert l3.spills_dir == root / "20261225-100000-bbbbbb.spills"
    assert l3.attachments_dir == home / "attachments" / "20261225-100000-bbbbbb"
    assert l3.traces_root == root / "traces"

    # Case 4: Legacy flat lead.
    legacy_lead = root / "20261225-100000-bbbbbb.jsonl"
    l4 = SessionLayout.from_wal_path(legacy_lead)
    assert l4.is_bundle is False
    assert l4.is_subagent is False
    assert l4.bundle_dir is None
    assert l4.session_id == "20261225-100000-bbbbbb"
    assert l4.lock_path == root / "20261225-100000-bbbbbb.lock"
    assert l4.spills_dir == root / "20261225-100000-bbbbbb.spills"
    assert l4.attachments_dir == home / "attachments" / "20261225-100000-bbbbbb"
    assert l4.traces_root == root / "traces"


def test_is_valid_session_id_and_path_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    root = sessions_dir(workdir)
    root.mkdir(parents=True, exist_ok=True)

    assert is_valid_session_id("20261226-120000-abcdef") is True
    for bad in ("", ".", "..", "../evil", "a/b", "a\\b", "a:b", "a\x00b", ".deleting-abc", "session", *RESERVED_PROJECT_DIRS):
        assert is_valid_session_id(bad) is False, bad
        assert resolve_session_layout(root, bad) is None
        with pytest.raises(ValueError):
            delete_session_data(root, bad)


def test_dual_format_discovery_latest_cli_and_stats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    root = sessions_dir(workdir)
    root.mkdir(parents=True, exist_ok=True)

    # Create a legacy flat session (older).
    legacy_id = "20261224-090000-leg001"
    legacy = Session(root / f"{legacy_id}.jsonl", workdir=workdir)
    legacy.append({"role": "user", "content": "legacy prompt"})
    legacy.record(ev.Done(final_text="ok", stop_reason="end_turn", turns=1, duration_s=0.5, usage={"prompt_tokens": 10, "completion_tokens": 5}))
    legacy.close()
    os.utime(legacy.path, (1_700_000_000, 1_700_000_000))

    # Legacy subagent must be excluded.
    legacy_sub = root / f"{legacy_id}.sub1.jsonl"
    legacy_sub.write_text('{"kind": "message", "message": {"role": "user", "content": "sub"}}\n', encoding="utf-8")

    # Create a bundle session (newer).
    bundle = Session.create(workdir)
    bundle.append({"role": "user", "content": "bundle prompt"})
    bundle.record(ev.Done(final_text="ok", stop_reason="end_turn", turns=2, duration_s=1.0, usage={"prompt_tokens": 20, "completion_tokens": 8}))
    bundle.close()
    os.utime(bundle.path, (1_800_000_000, 1_800_000_000))

    # Create noise dirs that must be ignored.
    for reserved in RESERVED_PROJECT_DIRS:
        (root / reserved).mkdir(parents=True, exist_ok=True)
        (root / reserved / BUNDLE_WAL_NAME).write_text("", encoding="utf-8")
    tomb = root / f"{DELETING_PREFIX}old-12345678"
    tomb.mkdir(parents=True, exist_ok=True)
    (tomb / BUNDLE_WAL_NAME).write_text("", encoding="utf-8")
    dot_dir = root / ".hidden-session"
    dot_dir.mkdir(parents=True, exist_ok=True)
    (dot_dir / BUNDLE_WAL_NAME).write_text("", encoding="utf-8")

    layouts = list_session_layouts(root)
    assert [layout.session_id for layout in layouts] == [bundle.id, legacy_id]
    assert layouts[0].is_bundle is True
    assert layouts[1].is_bundle is False

    latest = Session.latest(workdir)
    assert latest.id == bundle.id
    latest.close()

    loaded_legacy = Session.load(workdir, legacy_id)
    assert loaded_legacy.id == legacy_id
    assert loaded_legacy.layout.is_bundle is False
    loaded_legacy.close()

    # CLI _list_sessions and /sessions print actual session IDs, never "session".
    assert [layout.session_id for layout in _list_sessions(workdir)] == [bundle.id, legacy_id]
    console = Console(record=True, width=120)
    app_stub = SimpleNamespace(console=console, agent=SimpleNamespace(scope=SimpleNamespace(workdir=workdir, session=bundle)))
    cmd_sessions(app_stub, "")
    output = console.export_text()
    assert bundle.id in output
    assert legacy_id in output
    assert "  session " not in output

    # collect_stats aggregates both bundle and legacy flat sessions.
    stats = collect_stats(workdir)
    assert stats.sessions == 2
    assert stats.requests == 2
    assert stats.turns == 3
    assert stats.prompt_tokens == 30
    assert stats.longest.session == bundle.id or stats.longest.requests == 1


def test_bundle_deletion_rename_before_delete_and_trace_preservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    root = sessions_dir(workdir)

    s = Session.create(workdir)
    s.append({"role": "user", "content": "delete me"})
    child = child_session(s, "sub1")
    child.append({"role": "user", "content": "child"})
    s.layout.spills_dir.mkdir(parents=True, exist_ok=True)
    (s.layout.spills_dir / "out.txt").write_text("spill", encoding="utf-8")
    s.layout.attachments_dir.mkdir(parents=True, exist_ok=True)
    (s.layout.attachments_dir / "a.bin").write_bytes(b"img")

    trace_dir = root / "traces" / s.id
    trace_dir.mkdir(parents=True, exist_ok=True)
    (trace_dir / "events.jsonl").write_text("{}\n", encoding="utf-8")

    # Delete without traces -> removes bundle dir completely (and live handles), preserves traces.
    assert delete_session_data(root, s.id, with_traces=False) is True
    assert not s.layout.bundle_dir.exists()
    assert not any(p.name.startswith(DELETING_PREFIX) for p in root.iterdir())
    assert trace_dir.is_dir()

    # Delete again with traces=True -> removes trace dir too.
    assert delete_session_data(root, s.id, with_traces=True) is True
    assert not trace_dir.exists()

    # Deleting non-existent session returns False.
    assert delete_session_data(root, s.id) is False


def test_bundle_deletion_refuses_actively_locked_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    root = sessions_dir(workdir)

    s = Session.create(workdir)
    s.append({"role": "user", "content": "locked"})
    s.close()

    with file_lock(s.layout.lock_path, 1.0):
        with pytest.raises((TimeoutError, OSError)):
            delete_session_data(root, s.id)

    assert s.layout.bundle_dir is not None
    assert s.layout.bundle_dir.is_dir()


def test_legacy_flat_cascading_sweeper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, workdir = _setup_home(tmp_path, monkeypatch)
    root = sessions_dir(workdir)
    root.mkdir(parents=True, exist_ok=True)

    sid = "20261220-080000-leg999"
    wal = root / f"{sid}.jsonl"
    lock = root / f"{sid}.lock"
    sub_wal = root / f"{sid}.sub1.jsonl"
    sub_lock = root / f"{sid}.sub1.lock"
    spills = root / f"{sid}.spills"
    att_dir = home / "attachments" / sid
    trace_dir = root / "traces" / sid

    wal.write_text('{"kind": "message", "message": {"role": "user", "content": "hi"}}\n', encoding="utf-8")
    lock.write_text("", encoding="utf-8")
    sub_wal.write_text('{"kind": "message", "message": {"role": "user", "content": "sub"}}\n', encoding="utf-8")
    sub_lock.write_text("", encoding="utf-8")
    spills.mkdir(parents=True)
    (spills / "s.txt").write_text("x", encoding="utf-8")
    att_dir.mkdir(parents=True)
    (att_dir / "x.bin").write_bytes(b"123")
    trace_dir.mkdir(parents=True)
    (trace_dir / "events.jsonl").write_text("{}\n", encoding="utf-8")

    # Unrelated session must survive.
    other = root / "20261220-080000-other1.jsonl"
    other.write_text("", encoding="utf-8")

    assert delete_session_data(root, sid, with_traces=False) is True
    assert not wal.exists()
    assert not lock.exists()
    assert not sub_wal.exists()
    assert not sub_lock.exists()
    assert not spills.exists()
    assert not att_dir.exists()
    assert trace_dir.is_dir()
    assert other.is_file()

    assert delete_session_data(root, sid, with_traces=True) is True
    assert not trace_dir.exists()


def test_owned_by_recognizes_bundle_and_legacy_sessions(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    old_dir = tmp_path / "old_key"
    sid = "20261226-100000-own001"
    bundle_wal = old_dir / sid / BUNDLE_WAL_NAME
    bundle_wal.parent.mkdir(parents=True)
    bundle_wal.write_text("", encoding="utf-8")

    # Missing manifest -> False.
    assert _owned_by(old_dir, workdir) is False

    # Matching manifest -> True.
    manifest = old_dir / "traces" / sid / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"workdir": str(workdir.resolve())}), encoding="utf-8")
    assert _owned_by(old_dir, workdir) is True


def test_archive_and_rewind_work_on_bundle_and_legacy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    root = sessions_dir(workdir)
    tool = read_session_archive_tool()

    sessions = [
        Session.create(workdir),
        Session(root / "20261221-100000-legarc.jsonl", workdir=workdir),
    ]
    for s in sessions:
        s.append({"role": "user", "content": "alpha secret keyword"})
        s.append({"role": "assistant", "content": "alpha reply"})
        s.append({"role": "user", "content": "beta question"})
        s.append({"role": "assistant", "content": "beta reply"})
        s.flush()

        ctx = ToolContext(workdir=workdir, agent_name="lead", jobs=None, session=s)
        out = asyncio.run(tool.run({"query": "alpha"}, ctx))
        assert out.is_error is False
        assert "alpha secret keyword" in out.content

        points = _build_rewind_points(s, [])
        assert len(points) == 2
        restored = s.rewind(points[1].msg_index)
        assert restored == "beta question"
        assert len(s.messages) == 2
        s.close()


def test_web_scan_and_delete_support_bundle_and_legacy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home, workdir = _setup_home(tmp_path, monkeypatch)
    root = sessions_dir(workdir)
    root.mkdir(parents=True, exist_ok=True)

    bundle = Session.create(workdir)
    bundle.append({"role": "user", "content": "Web bundle hello"})
    bundle.close()
    os.utime(bundle.path, (1_800_000_000, 1_800_000_000))

    legacy_id = "20261222-100000-webleg"
    legacy = Session(root / f"{legacy_id}.jsonl", workdir=workdir)
    legacy.append({"role": "user", "content": "Web legacy hello"})
    legacy.close()
    os.utime(legacy.path, (1_700_000_000, 1_700_000_000))

    summaries = scan_session_summaries("proj1", workdir)
    assert [sm.id for sm in summaries] == [bundle.id, legacy_id]
    assert summaries[0].title == "Web bundle hello"
    assert summaries[1].title == "Web legacy hello"

    hub = WsHub()
    mgr = SessionManager(workdir, hub=hub, approvals=ApprovalBroker(hub))
    project_id = mgr.registry.ensure_project(workdir).id
    assert asyncio.run(mgr.delete_session(project_id, bundle.id)) is True
    assert not (root / bundle.id).exists()
    assert asyncio.run(mgr.delete_session(project_id, legacy_id)) is True
    assert not (root / f"{legacy_id}.jsonl").exists()
