"""Unit and integration tests for Round 4 Slice 2 web/turns split and Forge memory/IO fixes."""

from __future__ import annotations

import asyncio
import base64
import builtins
import os
import struct
import zlib
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from penna.context.config import Config
from penna.context.session import Session
from penna.context.settings import Settings
from penna.model.pool import ModelNodeConfig, ModelPool
from penna.runtime.agent.agent import Agent, RunConfig
from penna.tools import ToolRegistry
from penna.utils import events as ev
from penna.utils.attachments import (
    MAX_ATTACHMENTS_PER_MESSAGE,
    AttachmentError,
    FileAttachment,
    ImageAttachment,
)
from penna.web import route_helpers
from penna.web import turn_commands as web_turn_commands
from penna.web import turn_events as web_turn_events
from penna.web import turns as web_turns
from penna.web.approvals import ApprovalBroker
from penna.web.hub import WsHub
from penna.web.manager import SessionManager
from penna.web.server import create_app


class _RecordingHub(WsHub):
    """WsHub subclass that records every broadcast frame synchronously."""

    def __init__(self) -> None:
        super().__init__()
        self.frames: list[tuple[str, dict[str, object], bool]] = []

    def broadcast(self, frame_type: str, payload: dict[str, object], *, droppable: bool = False) -> None:
        self.frames.append((frame_type, dict(payload), droppable))
        super().broadcast(frame_type, payload, droppable=droppable)


def _make_png(width: int = 2, height: int = 2, rgb: tuple[int, int, int] = (240, 128, 64)) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_row = b"\x00" + bytes(rgb) * width
    idat = zlib.compress(raw_row * height, level=6)
    return sig + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_fake_pool(name: str = "fake-lead") -> ModelPool:
    class _StubModel:
        def __init__(self) -> None:
            self.name = name

        async def stream(
            self,
            messages: list[dict[str, object]],
            tools: list[dict[str, object]],
        ) -> AsyncIterator[ev.Event]:
            del messages, tools
            yield ev.TextDelta(text="ok")
            yield ev.StreamDone(finish_reason="stop")

    cfg = ModelNodeConfig(
        name=name,
        base_url="http://127.0.0.1:19999/v1",
        model="fake-model",
        context_tokens=16_384,
    )
    return ModelPool(nodes={name: cfg}, fallback_order=[name], instances={name: _StubModel()})


def _make_minimal_managed(tmp_path: Path, session_id: str = "sess-r4") -> web_turns.ManagedSession:
    session = Session(path=tmp_path / f"{session_id}.jsonl", persist=False)
    agent = Agent.create(
        tmp_path,
        None,
        session,
        config=RunConfig(mode="default"),
        tools=ToolRegistry(),
    )
    return web_turns.ManagedSession(
        project_id="proj-r4",
        session_id=session_id,
        workdir=tmp_path,
        agent=agent,
        settings=Settings(),
        cfg=Config(
            base_url="http://127.0.0.1:19999/v1",
            api_key="",
            model="fake-model",
            temperature=0.0,
            mode="default",
            context_tokens=16_384,
            max_turns=16,
            max_concurrent_model_calls=2,
            workdir=tmp_path,
        ),
        model_node="fake-lead",
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "isolated-home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    return fake_home


def _setup_manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[SessionManager, _RecordingHub, str, Path]:
    _isolate_home(tmp_path, monkeypatch)
    project_dir = tmp_path / "workspace"
    project_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PENNA_HOME", str(cfg_dir))
    app = create_app(initial_workdir=project_dir, config_dir=cfg_dir)
    mgr: SessionManager = app.state.manager
    hub = _RecordingHub()
    mgr.hub = hub
    mgr.approvals = ApprovalBroker(hub)
    mgr._shared_pool = _make_fake_pool()
    pid = mgr.registry.list_projects()[0].id
    return mgr, hub, pid, project_dir


# ---------------------------------------------------------------------------
# 1. tool_started_at Memory Leak Prevention (Normal + Error + Abort)
# ---------------------------------------------------------------------------


def test_tool_started_at_popped_on_tool_result_and_bounded_across_many_calls(tmp_path: Path) -> None:
    """Every ev.ToolResult pops its tool_started_at entry so session state stays bounded."""
    hub = _RecordingHub()
    managed = _make_minimal_managed(tmp_path)

    for i in range(25):
        call_id = f"tc-{i}"
        web_turn_events.broadcast_runtime_event(
            hub,
            managed,
            ev.ToolCallStart(index=i, id=call_id, name="Read"),
        )
        assert call_id in managed.tool_started_at
        started_ts = managed.tool_started_at[call_id]

        web_turn_events.broadcast_runtime_event(
            hub,
            managed,
            ev.ToolCall(id=call_id, name="Read", args={"path": f"f{i}.py"}),
        )
        tool_call_frame = hub.frames[-1]
        assert tool_call_frame[0] == "tool_call"
        assert tool_call_frame[1]["startedAt"] == started_ts

        web_turn_events.broadcast_runtime_event(
            hub,
            managed,
            ev.ToolResult(tool_call_id=call_id, name="Read", content=f"ok-{i}", duration_s=0.05),
        )
        assert call_id not in managed.tool_started_at
        assert len(managed.tool_started_at) == 0

    # ToolCall without prior ToolCallStart still populates and is popped on ToolResult
    web_turn_events.broadcast_runtime_event(
        hub,
        managed,
        ev.ToolCall(id="tc-direct", name="Bash", args={"command": "echo hi"}),
    )
    assert "tc-direct" in managed.tool_started_at
    web_turn_events.broadcast_runtime_event(
        hub,
        managed,
        ev.ToolResult(tool_call_id="tc-direct", name="Bash", content="hi", duration_s=0.01),
    )
    assert managed.tool_started_at == {}

    # Unmatched ToolResult does not fail or leak
    web_turn_events.broadcast_runtime_event(
        hub,
        managed,
        ev.ToolResult(tool_call_id="tc-never-started", name="Read", content="x"),
    )
    assert managed.tool_started_at == {}


def test_run_turn_clears_tool_started_at_on_error_and_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_run_turn always clears dangling tool_started_at timestamps on turn error and user stop."""
    mgr, hub, pid, _project_dir = _setup_manager(tmp_path, monkeypatch)
    created = mgr.create_session(pid)
    sid = created.session_id
    managed = mgr.get_or_load_session(pid, sid)

    async def _run_error_and_cancel() -> None:
        # Case A: Error raised after ToolCallStart with no ToolResult
        async def _error_query(*_args: object, **_kwargs: object) -> AsyncIterator[ev.Event]:
            yield ev.TurnStart(turn=1)
            yield ev.ToolCallStart(index=0, id="tc-err-1", name="Bash")
            yield ev.ToolCallStart(index=1, id="tc-err-2", name="Read")
            raise RuntimeError("synthetic model crash")

        monkeypatch.setattr(web_turns, "query", _error_query)
        web_turns.launch_turn(mgr, managed, prompt="trigger error", optimistic_id="opt-err")
        assert managed.active_task is not None
        await managed.active_task

        assert managed.tool_started_at == {}
        assert managed.running is False
        assert any(ft == "turn_error" and "synthetic model crash" in str(pl.get("message")) for ft, pl, _ in hub.frames)

        # Case B: Cancelled mid-tool via stop_session before ToolResult
        started_evt = asyncio.Event()
        never_done = asyncio.Event()

        async def _hanging_query(*_args: object, **_kwargs: object) -> AsyncIterator[ev.Event]:
            yield ev.TurnStart(turn=1)
            yield ev.ToolCallStart(index=0, id="tc-abort-1", name="Bash")
            started_evt.set()
            await never_done.wait()

        monkeypatch.setattr(web_turns, "query", _hanging_query)
        web_turns.launch_turn(mgr, managed, prompt="trigger cancel", optimistic_id="opt-abort")
        await asyncio.wait_for(started_evt.wait(), timeout=2.0)
        assert "tc-abort-1" in managed.tool_started_at

        was_running, _cancelled = await mgr.stop_session(pid, sid)
        assert was_running is True
        assert managed.tool_started_at == {}
        assert managed.running is False

    asyncio.run(_run_error_and_cancel())


# ---------------------------------------------------------------------------
# 2. Single-Read Workspace Attachment Loading
# ---------------------------------------------------------------------------


def test_resolve_turn_attachments_reads_workspace_image_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Attaching a workspace image opens the file exactly once and never calls Path.read_bytes."""
    mgr, _hub, pid, project_dir = _setup_manager(tmp_path, monkeypatch)
    created = mgr.create_session(pid)
    sid = created.session_id

    png_bytes = _make_png(width=3, height=4, rgb=(10, 200, 90))
    img_path = project_dir / "diagram.png"
    img_path.write_bytes(png_bytes)
    resolved_target = img_path.resolve()

    real_open: Callable[..., object] = builtins.open
    open_hits = 0

    def _counting_open(file: object, *args: object, **kwargs: object) -> object:
        nonlocal open_hits
        if isinstance(file, (str, os.PathLike)):
            try:
                if Path(os.fspath(file)).resolve() == resolved_target:
                    open_hits += 1
            except OSError:
                pass
        return real_open(file, *args, **kwargs)

    real_read_bytes = Path.read_bytes
    read_bytes_hits = 0

    def _counting_read_bytes(self: Path) -> bytes:
        nonlocal read_bytes_hits
        if self.resolve() == resolved_target:
            read_bytes_hits += 1
        return real_read_bytes(self)

    monkeypatch.setattr(builtins, "open", _counting_open)
    monkeypatch.setattr(Path, "read_bytes", _counting_read_bytes)

    resolved, metas = web_turn_commands.resolve_turn_attachments(
        mgr,
        pid,
        sid,
        project_dir.resolve(),
        attachment_ids=(),
        workspace_paths=("diagram.png",),
    )

    assert open_hits == 1
    assert read_bytes_hits == 0
    assert len(resolved) == 1
    assert len(metas) == 1

    att = resolved[0]
    assert isinstance(att, ImageAttachment)
    assert att.media_type == "image/png"
    assert att.width == 3
    assert att.height == 4
    assert att.path == "diagram.png"
    assert att.byte_size == len(png_bytes)
    assert base64.b64decode(att.data_b64) == png_bytes
    assert att.attachment_id

    store = mgr.store_for_layout(mgr.layout_for_session(pid, sid))
    stored_meta, stored_raw = store.load_bytes(sid, att.attachment_id)
    assert stored_raw == png_bytes
    assert stored_meta.media_type == "image/png"
    assert metas[0]["url"] == f"/api/projects/{pid}/sessions/{sid}/attachments/{att.attachment_id}"


def test_resolve_turn_attachments_non_image_single_open_and_error_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-image workspace files open once as workspace_ref, and validation/security errors fail fast."""
    mgr, _hub, pid, project_dir = _setup_manager(tmp_path, monkeypatch)
    created = mgr.create_session(pid)
    sid = created.session_id

    note_path = project_dir / "notes.txt"
    note_path.write_text("hello world", encoding="utf-8")
    resolved_note = note_path.resolve()

    real_open: Callable[..., object] = builtins.open
    open_hits = 0

    def _counting_open(file: object, *args: object, **kwargs: object) -> object:
        nonlocal open_hits
        if isinstance(file, (str, os.PathLike)):
            try:
                if Path(os.fspath(file)).resolve() == resolved_note:
                    open_hits += 1
            except OSError:
                pass
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _counting_open)
    resolved, metas = web_turn_commands.resolve_turn_attachments(
        mgr,
        pid,
        sid,
        project_dir.resolve(),
        attachment_ids=(),
        workspace_paths=("notes.txt",),
    )
    assert open_hits == 1
    assert len(resolved) == 1
    att = resolved[0]
    assert isinstance(att, FileAttachment)
    assert att.kind == "workspace_ref"
    assert att.byte_size == len("hello world")
    assert metas[0]["workspacePath"] == "notes.txt"

    # Missing file -> FileNotFoundError
    with pytest.raises(FileNotFoundError):
        web_turn_commands.resolve_turn_attachments(
            mgr, pid, sid, project_dir.resolve(), (), ("missing.txt",)
        )

    # Path traversal -> PermissionError
    with pytest.raises(PermissionError):
        web_turn_commands.resolve_turn_attachments(
            mgr, pid, sid, project_dir.resolve(), (), ("../outside.txt",)
        )

    # Sensitive file (.env) -> PermissionError
    (project_dir / ".env").write_text("SECRET=1", encoding="utf-8")
    with pytest.raises(PermissionError):
        web_turn_commands.resolve_turn_attachments(
            mgr, pid, sid, project_dir.resolve(), (), (".env",)
        )

    # Oversized image -> AttachmentError("too_large")
    big_png = project_dir / "big.png"
    big_png.write_bytes(_make_png(width=4, height=4))
    monkeypatch.setattr(web_turn_commands, "max_image_bytes", lambda: 16)
    with pytest.raises(AttachmentError) as exc_info:
        web_turn_commands.resolve_turn_attachments(
            mgr, pid, sid, project_dir.resolve(), (), ("big.png",)
        )
    assert exc_info.value.code == "too_large"

    # Too many attachments -> AttachmentError("too_many")
    too_many = tuple(f"id-{i}" for i in range(MAX_ATTACHMENTS_PER_MESSAGE + 1))
    with pytest.raises(AttachmentError) as too_many_exc:
        web_turn_commands.resolve_turn_attachments(
            mgr, pid, sid, project_dir.resolve(), too_many, ()
        )
    assert too_many_exc.value.code == "too_many"


# ---------------------------------------------------------------------------
# 3. Preloaded Skill Refresh Deduplication
# ---------------------------------------------------------------------------


def test_refresh_and_broadcast_skills_loads_workspace_settings_once_across_sessions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """refresh_and_broadcast_skills reads workspace env/settings once per project regardless of session count."""
    mgr, hub, pid, project_dir = _setup_manager(tmp_path, monkeypatch)
    # Trust workspace so project skills are discoverable
    asyncio.run(mgr.apply_workspace_trust(pid, "session"))

    sessions = [mgr.create_session(pid) for _ in range(4)]
    assert len(mgr.loaded_sessions_for_project(pid)) == 4

    load_calls: list[Path] = []
    orig_load = mgr.load_workspace_env_and_settings

    def _spy_load(workdir: Path) -> tuple[Config, Settings, object, frozenset[str]]:
        load_calls.append(workdir)
        return orig_load(workdir)

    monkeypatch.setattr(mgr, "load_workspace_env_and_settings", _spy_load)

    # First forced refresh across 4 sessions -> exactly 1 settings read
    changed = mgr.refresh_and_broadcast_skills(pid, force=True)
    assert changed == [pid]
    assert len(load_calls) == 1

    # Add a new project skill on disk -> second refresh still reads settings once and updates all 4 sessions
    skill_dir = project_dir / ".penna" / "skills" / "deploy-check"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: deploy-check\ndescription: Verify deploy readiness\n---\nRun checks.\n",
        encoding="utf-8",
    )

    load_calls.clear()
    hub.frames.clear()
    changed_after = mgr.refresh_and_broadcast_skills(pid)
    assert changed_after == [pid]
    assert len(load_calls) == 1

    for managed in sessions:
        proj = managed.agent.services.project
        assert proj is not None
        assert "deploy-check" in proj.skills

    skills_frames = [pl for ft, pl, _ in hub.frames if ft == "skills_updated"]
    assert len(skills_frames) == 1
    raw_skills = skills_frames[0]["skills"]
    assert isinstance(raw_skills, list)
    skill_names = {str(s["name"]) for s in raw_skills if isinstance(s, dict)}
    assert "/deploy-check" in skill_names


def test_refresh_session_project_uses_preloaded_without_reloading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passing preloaded=(cfg, settings) to refresh_session_project skips load_workspace_env_and_settings."""
    mgr, _hub, pid, project_dir = _setup_manager(tmp_path, monkeypatch)
    managed = mgr.create_session(pid)
    cfg, settings, _, _ = mgr.load_workspace_env_and_settings(project_dir.resolve())

    calls = 0

    def _fail_if_called(workdir: Path) -> tuple[Config, Settings, object, frozenset[str]]:
        nonlocal calls
        calls += 1
        raise AssertionError(f"Unexpected settings reload for {workdir}")

    monkeypatch.setattr(mgr, "load_workspace_env_and_settings", _fail_if_called)
    proj = web_turn_commands.refresh_session_project(mgr, managed, preloaded=(cfg, settings))
    assert proj is not None
    assert calls == 0


# ---------------------------------------------------------------------------
# 4. Slash Command & Event Dispatch Parity + Backward Compatibility
# ---------------------------------------------------------------------------


def test_parse_slash_command_input_normalization() -> None:
    """parse_slash_command_input lowercases commands, adds leading slash, and strips args."""
    assert web_turn_commands.parse_slash_command_input("skills", "  deploy ") == ("/skills", "deploy")
    assert web_turn_commands.parse_slash_command_input(" /RECAP ", " focus on bugs ") == ("/recap", "focus on bugs")
    assert web_turn_commands.parse_slash_command_input("  ", "x") == ("", "x")


def test_execute_slash_command_parity_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """execute_slash_command handles /skills, /recap, /compact, running guards, and unknown commands."""
    mgr, _hub, pid, project_dir = _setup_manager(tmp_path, monkeypatch)
    asyncio.run(mgr.apply_workspace_trust(pid, "session"))
    skill_dir = project_dir / ".penna" / "skills" / "audit-sql"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: audit-sql\ndescription: Inspect SQL queries\n---\nInspect queries.\n",
        encoding="utf-8",
    )
    managed = mgr.create_session(pid)
    sid = managed.session_id

    async def _exercise() -> None:
        try:
            skills_res = await mgr.execute_slash_command(pid, sid, command="skills", args="audit-sql")
            assert skills_res["ok"] is True
            assert skills_res["command"] == "/skills"
            assert "audit-sql" in str(skills_res["markdown"])

            # Empty /recap & /compact
            recap_empty = await mgr.execute_slash_command(pid, sid, command="/recap")
            assert recap_empty["ok"] is True
            assert recap_empty["command"] == "/recap"

            compact_empty = await mgr.execute_slash_command(pid, sid, command="/compact")
            assert compact_empty["ok"] is True
            assert compact_empty["command"] == "/compact"

            # Non-empty /recap returns deterministic summary
            managed.agent.scope.session.append({"role": "user", "content": "Fix parser edge case"})
            managed.agent.scope.session.append({"role": "assistant", "content": "Updated parser tests."})
            recap_filled = await mgr.execute_slash_command(pid, sid, command="/recap")
            assert recap_filled["ok"] is True
            assert str(recap_filled["markdown"]).strip()

            # /compact rejects while running
            managed.running = True
            try:
                with pytest.raises(RuntimeError, match="already generating"):
                    await mgr.execute_slash_command(pid, sid, command="/compact")
            finally:
                managed.running = False

            # Unsupported command raises ValueError
            with pytest.raises(ValueError, match="Unsupported server slash command"):
                await mgr.execute_slash_command(pid, sid, command="/nonexistent")
        finally:
            await mgr.aclose()

    asyncio.run(_exercise())


def test_broadcast_runtime_event_parity_across_all_categories(tmp_path: Path) -> None:
    """broadcast_runtime_event translates stream, tool, lifecycle, compaction, sidecar, and task events accurately."""
    hub = _RecordingHub()
    managed = _make_minimal_managed(tmp_path)

    # Re-export compatibility checks
    assert web_turns.broadcast_runtime_event is web_turn_events.broadcast_runtime_event
    assert web_turns.serialize_task_item is route_helpers.serialize_task_item

    # Non-lead lead-only event is suppressed; non-lead Notice is emitted
    web_turn_events.broadcast_runtime_event(hub, managed, ev.TextDelta(text="hidden", agent="sub-1"))
    assert hub.frames == []
    web_turn_events.broadcast_runtime_event(hub, managed, ev.Notice(text="visible", agent="sub-1"))
    assert hub.frames[-1][0] == "session_notice"
    assert hub.frames[-1][1]["agent"] == "sub-1"

    # Stream events
    web_turn_events.broadcast_runtime_event(hub, managed, ev.TextDelta(text="hi"))
    assert hub.frames[-1][0] == "text_delta" and hub.frames[-1][2] is True
    web_turn_events.broadcast_runtime_event(hub, managed, ev.ThinkingDelta(text="hmm", omitted=False))
    assert hub.frames[-1][0] == "thinking_delta" and hub.frames[-1][2] is True
    web_turn_events.broadcast_runtime_event(hub, managed, ev.ToolCallArgsDelta(index=0, text="{"))
    assert hub.frames[-1][0] == "tool_args_delta" and hub.frames[-1][2] is True
    web_turn_events.broadcast_runtime_event(hub, managed, ev.StreamRestart(attempt=2, node="n1", reason="eof"))
    assert hub.frames[-1][0] == "stream_restart" and hub.frames[-1][1]["attempt"] == 2
    web_turn_events.broadcast_runtime_event(
        hub, managed, ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15, cached_tokens=4)
    )
    assert hub.frames[-1][0] == "usage_update" and hub.frames[-1][1]["cachedTokens"] == 4

    # Lifecycle & memory events (empty memory events suppressed, non-empty emitted)
    count_before = len(hub.frames)
    web_turn_events.broadcast_runtime_event(hub, managed, ev.MemorySelected(memories=[], candidates=0, method="keyword"))
    web_turn_events.broadcast_runtime_event(hub, managed, ev.MemoryExtracted())
    web_turn_events.broadcast_runtime_event(hub, managed, ev.MemoryConsolidated())
    assert len(hub.frames) == count_before

    web_turn_events.broadcast_runtime_event(
        hub,
        managed,
        ev.MemorySelected(memories=[{"slug": "a.md", "scope": "project"}], candidates=1, method="keyword"),
    )
    assert hub.frames[-1][0] == "memory_selected"
    web_turn_events.broadcast_runtime_event(
        hub,
        managed,
        ev.MemoryExtracted(created=("topic.md",), boundary="turn", model="m1"),
    )
    assert hub.frames[-1][0] == "memory_extracted"
    web_turn_events.broadcast_runtime_event(
        hub,
        managed,
        ev.MemoryConsolidated(updated=("topic.md",), trigger="manual", model="m1"),
    )
    assert hub.frames[-1][0] == "memory_consolidated"
    web_turn_events.broadcast_runtime_event(hub, managed, ev.Error(message="bad"))
    assert hub.frames[-1][0] == "turn_error"

    # Compaction & Sidecar events
    web_turn_events.broadcast_runtime_event(
        hub, managed, ev.CompactionStarted(kind="summary", reason="threshold", tokens_before=5000)
    )
    assert hub.frames[-1][0] == "compaction_started"
    web_turn_events.broadcast_runtime_event(
        hub, managed, ev.CompactionDone(kind="summary", tokens_before=5000, tokens_after=1200, detail="ok")
    )
    assert hub.frames[-1][0] == "compaction_done" and hub.frames[-1][1]["applied"] is True
    web_turn_events.broadcast_runtime_event(hub, managed, ev.SidecarStarted(snapshot=10, tokens_before=4000))
    assert hub.frames[-1][0] == "sidecar_status" and hub.frames[-1][1]["status"] == "started"
    web_turn_events.broadcast_runtime_event(hub, managed, ev.SidecarReady(snapshot=10, seconds=1.234))
    assert hub.frames[-1][0] == "sidecar_status" and hub.frames[-1][1]["seconds"] == 1.23
    web_turn_events.broadcast_runtime_event(hub, managed, ev.SidecarFailed(error="timeout"))
    assert hub.frames[-1][0] == "sidecar_status" and hub.frames[-1][1]["status"] == "failed"
    web_turn_events.broadcast_runtime_event(hub, managed, ev.SidecarWaiting(tokens_before=4200))
    assert hub.frames[-1][0] == "sidecar_status" and hub.frames[-1][1]["status"] == "waiting"

    # TaskChanged emits tasks_updated
    web_turn_events.broadcast_runtime_event(
        hub, managed, ev.TaskChanged(task_id="t1", subject="Ship", status="in_progress")
    )
    assert hub.frames[-1][0] == "tasks_updated"
    assert hub.frames[-1][1]["tasks"] == []


def test_turn_commands_and_events_exports_are_complete() -> None:
    """Ensure split modules expose expected public exports and preserve backward compatibility."""
    for sym in (
        "LEAD_ONLY_EVENTS",
        "COMPACT_EVENTS",
        "serialize_session_tasks",
        "broadcast_session_idle",
        "try_broadcast_inbox_event",
        "broadcast_runtime_event",
    ):
        assert sym in web_turn_events.__all__
    for sym in (
        "load_project_context",
        "project_skill_fingerprint",
        "build_slash_catalog_from_project",
        "refresh_session_project",
        "refresh_and_broadcast_skills",
        "resolve_turn_attachments",
        "parse_slash_command_input",
        "execute_slash_command",
    ):
        assert sym in web_turn_commands.__all__
