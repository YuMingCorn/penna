"""Tests for ADR 0013 Wave 2A TUI Artifact panel, command, inline card, and status badge."""

from __future__ import annotations

import asyncio
import io
import os
import struct
import zlib
from pathlib import Path
from types import SimpleNamespace

from rich.console import Console
from rich.text import Text

from penna.cli import commands
from penna.cli.commands.artifact_cmd import (
    cmd_artifact,
    export_artifact_local,
    export_artifact_remote,
)
from penna.cli.commands.registry import App, Result
from penna.cli.panels.artifact import ArtifactPanel, humanize_artifact_size
from penna.cli.panels.common import cwidth
from penna.cli.panels.widgets import NARROW_STRIP_BADGE
from penna.cli.render.cards import artifact_card_text
from penna.cli.render.renderer import Renderer
from penna.cli.render.status import status_line
from penna.cli.tui_state import ArtifactCard
from penna.cli.views import cached_pending_artifacts
from penna.context.artifacts import (
    ArtifactRecord,
    ArtifactStore,
    format_artifact_feedback_prompt,
)
from penna.utils import events as ev


def _plain(frags: list[tuple[str, str]]) -> str:
    return "".join(text for _, text in frags)


def _png_bytes(width: int = 2, height: int = 3) -> bytes:
    """Build a minimal valid PNG image with specified pixel dimensions."""
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_scanlines = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    idat = zlib.compress(raw_scanlines)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_store(tmp_path: Path) -> ArtifactStore:
    store = ArtifactStore(tmp_path / "artifacts")
    store.write(
        "arch-plan",
        title="架構計畫 Architecture Plan",
        content="# 計畫標題\n第一版內容 包含中文與英文混合測試段落。" * 4,
        kind="plan",
        fmt="markdown",
        summary="第一版架構規劃",
        request_review=True,
    )
    store.write(
        "arch-plan",
        title="架構計畫 Architecture Plan",
        content="# 第二版\n第二版更新內容與細節說明。",
        kind="plan",
        fmt="markdown",
        summary="第二版更新",
        request_review=True,
    )
    store.write(
        "arch-plan",
        title="架構計畫 Architecture Plan",
        content="# 第三版\n第三版最終審查稿。\n" + ("長行中文測試文字" * 18),
        kind="plan",
        fmt="markdown",
        summary="第三版最終稿",
        request_review=True,
    )
    return store


def _make_console(width: int = 80) -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    con = Console(file=buf, width=width, color_system=None, highlight=False, legacy_windows=False)
    return con, buf


def _make_app(tmp_path: Path, store: ArtifactStore, *, opener: object = None, is_tty: bool = False) -> App:
    con, _ = _make_console(100)
    renderer = Renderer(con)
    layout = SimpleNamespace(artifacts_dir=store.root)
    session = SimpleNamespace(
        id="sess-1",
        persist=True,
        ephemeral_root=None,
        layout=layout,
        recorded=[],
        record=lambda e: session.recorded.append(e),
    )
    scope = SimpleNamespace(workdir=tmp_path, session=session)
    services = SimpleNamespace(remote=None, project=None)
    agent = SimpleNamespace(scope=scope, services=services, is_remote=False)
    input_layer = SimpleNamespace(open_panel=opener, is_interactive_tty=is_tty) if opener is not None else None
    return App(console=con, agent=agent, renderer=renderer, input_layer=input_layer)


def _step_to_button(panel: ArtifactPanel, button_id: str, max_steps: int = 10) -> None:
    for _ in range(max_steps):
        if panel.strip.resolve(panel._row_buttons()) == button_id:
            return
        panel.handle("right")
    raise AssertionError(f"Could not focus strip button {button_id!r}")


def test_artifact_command_registered_and_aliased() -> None:
    commands._ensure_commands_loaded()
    assert "/artifact" in commands.HANDLERS
    assert commands.ALIASES.get("/artifacts") == "/artifact"
    menu_names = [name for name, _ in commands.all_slash_commands(None)]
    assert "/artifact" in menu_names


def test_artifact_panel_live_false_and_ignores_single_letter_hotkeys(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    panel = ArtifactPanel(store)
    assert panel.live is False
    panel.render(100, 24)
    for key in ("j", "k", "e", "d", "q", "v", "a", "f"):
        panel.handle(key)
    assert panel.view_mode == "list"
    assert panel.closed is False
    assert panel.cursor == 0


def test_artifact_panel_list_renders_metadata_and_badges(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.write("notes-txt", title="筆記 Notes", content="plain text", kind="note", fmt="text")
    store.set_review_state("notes-txt", "approved")
    store.write("spec-doc", title="規格書", content="# Spec", kind="spec", fmt="markdown")
    store.set_review_state("spec-doc", "changes_requested", note="需要補圖")

    panel = ArtifactPanel(store)
    text = _plain(panel.render(120, 24))
    assert "arch-plan" in text
    assert "v3" in text
    assert "plan/markdown" in text
    assert "待審閱" in text
    assert "已核准" in text
    assert "需修改" in text
    assert humanize_artifact_size(512) == "512 B"
    assert humanize_artifact_size(2048) == "2.0 KB"


def test_artifact_panel_reader_cjk_wrap_cache_and_version_switching(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    panel = ArtifactPanel(store, initial_artifact_id="arch-plan")
    assert panel.view_mode == "reader"

    first_frags = panel.render(60, 18)
    first_plain = _plain(first_frags)
    assert "第三版" in first_plain
    assert "v3" in first_plain
    assert len(panel._wrap_cache) == 1
    key_v3 = next(iter(panel._wrap_cache))
    cached_rows = panel._wrap_cache[key_v3]

    # Repeated render at same width/version/theme reuses cached pre-built Fragments.
    panel.render(60, 18)
    assert panel._wrap_cache[key_v3] is cached_rows

    # Version switching left -> v2 -> v1.
    panel.handle("left")
    v2_plain = _plain(panel.render(60, 18))
    assert "第二版" in v2_plain
    assert "第三版" not in v2_plain

    panel.handle("left")
    v1_plain = _plain(panel.render(60, 18))
    assert "第一版內容" in v1_plain

    # Switch right -> v2.
    panel.handle("right")
    assert "第二版" in _plain(panel.render(60, 18))

    # Direct reader closes on Enter or Escape.
    panel.handle("escape")
    assert panel.closed is True


def test_artifact_panel_wrap_cache_is_bounded_to_16(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    panel = ArtifactPanel(store, initial_artifact_id="arch-plan")
    for w in range(30, 56):
        panel.render(w, 16)
    assert len(panel._wrap_cache) == 16


def test_artifact_panel_binary_image_reader_shows_dimensions_and_hint(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    store.write("preview-img", title="截圖 Screenshot", content=_png_bytes(4, 7), kind="visual", fmt="png", summary="UI mockup")
    panel = ArtifactPanel(store, initial_artifact_id="preview-img")
    out = _plain(panel.render(90, 20))
    assert "4 × 7 px" in out
    assert "瀏覽器開啟" in out
    assert "匯出" in out


def test_artifact_panel_approve_browser_and_non_previewable_disabled(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.write("raw-log", title="純文字", content="hello", kind="data", fmt="text")
    emitted: list[ev.Event] = []
    opened: list[tuple[str, Path]] = []

    def _fake_browser(rec: ArtifactRecord, path: Path) -> tuple[bool, str]:
        opened.append((rec.id, path))
        return True, f"opened {rec.id}"

    panel = ArtifactPanel(store, open_in_browser=_fake_browser, emit_event=emitted.append)
    panel.render(140, 24)

    # Focus arch-plan (newest) and approve.
    while panel.selected_record() is not None and panel.selected_record().id != "arch-plan":
        panel.handle("down")
    _step_to_button(panel, "browser")
    panel.handle("enter")
    assert len(opened) == 1 and opened[0][0] == "arch-plan"

    _step_to_button(panel, "approve")
    panel.handle("enter")
    rec = store.get_record("arch-plan")
    assert rec is not None and rec.review_state == "approved"
    assert any(isinstance(e, ev.ArtifactUpdated) and e.action == "review_changed" and e.review_state == "approved" for e in emitted)

    # Switch to plain text artifact: browser button should be disabled.
    panel.handle("down")
    if panel.selected_record() is not None and panel.selected_record().id == "raw-log":
        btns = {b.id: b for b in panel._row_buttons()}
        assert btns["browser"].enabled is False


def test_artifact_panel_feedback_flow_and_cancel(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    emitted: list[ev.Event] = []
    panel = ArtifactPanel(store, emit_event=emitted.append)
    panel.render(140, 24)

    _step_to_button(panel, "feedback")
    panel.handle("enter")
    assert panel.view_mode == "feedback"
    assert panel.editing is True

    # Empty feedback is rejected cleanly.
    panel.handle("enter")
    assert panel.closed is False
    assert panel.view_mode == "feedback"

    # Escape cancels back to list.
    panel.handle("escape")
    assert panel.view_mode == "list"
    assert panel.editing is False

    # Re-enter and submit CJK feedback.
    _step_to_button(panel, "feedback")
    panel.handle("enter")
    panel.insert("請補充錯誤處理流程與範例")
    panel.handle("enter")

    assert panel.closed is True
    assert panel.editing is False
    rec = store.get_record("arch-plan")
    assert rec is not None and rec.review_state == "changes_requested"
    assert rec.review_note == "請補充錯誤處理流程與範例"
    assert panel.pending_feedback_prompt == format_artifact_feedback_prompt(rec, "請補充錯誤處理流程與範例")
    assert any(
        isinstance(e, ev.ArtifactUpdated)
        and e.action == "review_changed"
        and e.review_state == "changes_requested"
        for e in emitted
    )


def test_artifact_panel_export_and_local_traversal_guard(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    store = _make_store(tmp_path)
    emitted: list[ev.Event] = []

    panel = ArtifactPanel(
        store,
        export_artifact=lambda rec, target: export_artifact_local(store, rec, workdir, target),
        emit_event=emitted.append,
    )
    panel.render(140, 24)
    _step_to_button(panel, "export")
    panel.handle("enter")
    assert panel.view_mode == "export"
    assert panel.editing is True
    assert panel.field.text == "arch-plan.md"

    # Confirm default pre-filled path.
    panel.handle("enter")
    assert panel.view_mode == "list"
    assert panel.editing is False
    assert (workdir / "arch-plan.md").is_file()
    assert any(isinstance(e, ev.ArtifactUpdated) and e.action == "exported" and e.export_path == "arch-plan.md" for e in emitted)

    # Traversal and sensitive path rejections.
    rec = store.get_record("arch-plan")
    assert rec is not None
    ok, msg = export_artifact_local(store, rec, workdir, "../escape.md")
    assert ok is False and "工作區" in msg
    ok_abs, _ = export_artifact_local(store, rec, workdir, str((tmp_path / "outside.md").resolve()))
    assert ok_abs is False
    ok_git, _ = export_artifact_local(store, rec, workdir, ".git/config")
    assert ok_git is False
    ok_env, _ = export_artifact_local(store, rec, workdir, ".env")
    assert ok_env is False


def test_export_artifact_remote_uses_remote_writer(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    rec = store.get_record("arch-plan")
    assert rec is not None
    writes: list[tuple[str, bytes]] = []

    class _FakeRemote:
        canonical_uri = "ssh://dev@host/srv/app"
        cwd = "/srv/app"
        active_cwd = "/srv/app"

        async def write_file(
            self,
            path: str,
            data: bytes | str,
            *,
            create_parents: bool = True,
            expected_mtime: float | None = None,
            expected_sha256: str | None = None,
        ) -> object:
            _ = (create_parents, expected_mtime, expected_sha256)
            writes.append((path, data if isinstance(data, bytes) else data.encode("utf-8")))
            return SimpleNamespace(resolved=path, size=len(data))

    remote = _FakeRemote()
    ok, msg = asyncio.run(export_artifact_remote(store, rec, remote, "docs/arch.md"))
    assert ok is True and "ssh://dev@host/srv/app:docs/arch.md" in msg
    assert len(writes) == 1 and writes[0][0] == "docs/arch.md"

    bad_ok, _ = asyncio.run(export_artifact_remote(store, rec, remote, "../etc/passwd"))
    assert bad_ok is False
    abs_ok, _ = asyncio.run(export_artifact_remote(store, rec, remote, "/tmp/x.md"))
    assert abs_ok is False
    env_ok, _ = asyncio.run(export_artifact_remote(store, rec, remote, ".env.local"))
    assert env_ok is False


def test_artifact_panel_delete_is_cancel_default(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    emitted: list[ev.Event] = []
    panel = ArtifactPanel(store, emit_event=emitted.append)
    panel.render(140, 24)

    _step_to_button(panel, "delete")
    panel.handle("enter")
    assert panel.strip.confirm is not None
    assert panel.strip.confirm_focus == "cancel"

    # Pressing Enter immediately cancels without deleting.
    panel.handle("enter")
    assert store.get_record("arch-plan") is not None

    # Re-enter confirm, move to confirm button, and delete.
    _step_to_button(panel, "delete")
    panel.handle("enter")
    panel.handle("left")
    assert panel.strip.confirm_focus == "confirm"
    panel.handle("enter")
    assert store.get_record("arch-plan") is None
    assert any(isinstance(e, ev.ArtifactUpdated) and e.action == "deleted" for e in emitted)


def test_artifact_panel_narrow_width_collapses_and_expands(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    panel = ArtifactPanel(store)
    narrow_text = _plain(panel.render(48, 20))
    assert NARROW_STRIP_BADGE in narrow_text

    # Enter expands strip actions into sub-row.
    panel.handle("enter")
    expanded_text = _plain(panel.render(48, 20))
    assert panel.strip.expanded is True
    assert "[檢視]" in expanded_text
    assert "[核准]" in expanded_text

    # Escape collapses strip back before closing panel.
    panel.handle("escape")
    assert panel.strip.expanded is False
    assert panel.closed is False


def test_renderer_artifact_written_and_updated_card_and_status(tmp_path: Path) -> None:
    _ = tmp_path
    con, buf = _make_console(100)
    emitted_cards: dict[str, Text] = {}
    stale_calls = 0

    def _stale() -> None:
        nonlocal stale_calls
        stale_calls += 1

    renderer = Renderer(con)
    renderer.card_sink = lambda cid, txt: emitted_cards.__setitem__(cid, txt)
    renderer.on_status_stale = _stale

    written = ev.ArtifactWritten(
        artifact_id="plan-x",
        title="遷移方案",
        kind="plan",
        format="markdown",
        version=1,
        summary="分三階段執行",
        size_bytes=1536,
        review_state="pending_review",
    )
    renderer.handle(written)
    assert stale_calls == 1
    assert "artifact:plan-x" in emitted_cards
    card_plain = emitted_cards["artifact:plan-x"].plain
    assert "Artifact plan-x v1" in card_plain
    assert "遷移方案" in card_plain
    assert "plan/markdown" in card_plain
    assert "待審閱" in card_plain
    assert "/artifact plan-x" in card_plain
    assert renderer.ui_store.get().pending_approvals == 0

    # ArtifactUpdated refreshes review pill in place without stealing focus.
    renderer.handle(
        ev.ArtifactUpdated(
            artifact_id="plan-x",
            action="review_changed",
            review_state="approved",
        )
    )
    assert stale_calls == 2
    assert "已核准" in emitted_cards["artifact:plan-x"].plain

    # Non-card mode prints inline text cleanly.
    renderer_plain = Renderer(con)
    renderer_plain.on_status_stale = _stale
    renderer_plain.handle(written)
    assert "Artifact plan-x v1" in buf.getvalue()
    assert stale_calls == 3

    direct = artifact_card_text(
        ArtifactCard(
            id="artifact:z",
            artifact_id="z",
            title="Demo",
            kind="report",
            format="html",
            version=2,
            summary="ok",
            size_bytes=200,
            review_state="changes_requested",
        ),
        width=80,
    )
    assert "需修改" in direct.plain


def test_status_line_pending_artifacts_badge_and_narrow_degradation() -> None:
    con_wide, _ = _make_console(120)
    bar_none = status_line(
        con_wide,
        task_bits=None,
        usage={"prompt_tokens": 100, "completion_tokens": 50, "turns": 1},
        ctx_tokens=1000,
        window=10000,
        mode="default",
        pending_artifacts=0,
    )
    assert "審閱" not in bar_none.plain

    bar_pending = status_line(
        con_wide,
        task_bits=None,
        usage={"prompt_tokens": 100, "completion_tokens": 50, "turns": 1},
        ctx_tokens=1000,
        window=10000,
        mode="default",
        pending_artifacts=2,
    )
    assert "審閱 2" in bar_pending.plain
    assert bar_pending.no_wrap is True
    assert bar_pending.cell_len <= 120

    con_narrow, _ = _make_console(20)
    bar_narrow = status_line(
        con_narrow,
        task_bits=None,
        usage={"prompt_tokens": 100, "completion_tokens": 50, "turns": 1},
        ctx_tokens=1000,
        window=10000,
        mode="plan",
        pending_artifacts=2,
    )
    assert bar_narrow.no_wrap is True
    assert bar_narrow.cell_len <= 20


def test_cached_pending_artifacts_tracks_manifest_mtime(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    session = SimpleNamespace(persist=True, layout=SimpleNamespace(artifacts_dir=store.root), ephemeral_root=None)
    assert cached_pending_artifacts(session) == 0

    store.write("a1", title="A1", content="# hi", kind="plan", fmt="markdown", request_review=True)
    assert cached_pending_artifacts(session) == 1
    assert cached_pending_artifacts(session) == 1

    store.set_review_state("a1", "approved")
    assert cached_pending_artifacts(session) == 0


def test_cached_pending_artifacts_invalidates_within_same_mtime_tick(tmp_path: Path) -> None:
    """Atomic manifest replacement within the same NTFS 15.6ms clock tick must invalidate the cache."""
    store = ArtifactStore(tmp_path / "artifacts")
    session = SimpleNamespace(persist=True, layout=SimpleNamespace(artifacts_dir=store.root), ephemeral_root=None)
    store.write("a1", title="A1", content="# hi", kind="plan", fmt="markdown", request_review=True)
    before = store.manifest_path.stat()
    assert cached_pending_artifacts(session) == 1

    # Case 1: review state changes byte size ("pending_review" -> "approved") inside the same mtime tick.
    store.set_review_state("a1", "approved")
    os.utime(store.manifest_path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert cached_pending_artifacts(session) == 0

    # Case 2: atomic replacement preserves both mtime_ns and exact byte size; st_ino still changes.
    store.set_review_state("a1", "pending_review", note="")
    pending_stat = store.manifest_path.stat()
    assert cached_pending_artifacts(session) == 1

    store.set_review_state("a1", "approved", note="123456")
    os.utime(store.manifest_path, ns=(pending_stat.st_atime_ns, pending_stat.st_mtime_ns))
    approved_stat = store.manifest_path.stat()
    assert approved_stat.st_mtime_ns == pending_stat.st_mtime_ns
    assert approved_stat.st_size == pending_stat.st_size
    assert cached_pending_artifacts(session) == 0


def test_cached_pending_artifacts_reads_layout_when_controller_read_only(tmp_path: Path) -> None:
    store = ArtifactStore(tmp_path / "artifacts")
    store.write("ro-1", title="RO1", content="# ro", kind="plan", fmt="markdown", request_review=True)
    session = SimpleNamespace(
        persist=False,
        controller_read_only=True,
        layout=SimpleNamespace(artifacts_dir=store.root),
        ephemeral_root=tmp_path / "ephemeral",
    )
    assert cached_pending_artifacts(session) == 1


def test_artifact_panel_read_only_blocks_mutations_and_shows_badge(tmp_path: Path) -> None:
    workdir = tmp_path / "repo"
    workdir.mkdir()
    store = _make_store(tmp_path)
    emitted: list[ev.Event] = []
    opened: list[str] = []
    expected_msg = "唯讀模式無法變更產出物，請先輸入 /takeover 取得寫入控制權"

    panel = ArtifactPanel(
        store,
        open_in_browser=lambda rec, _p: (opened.append(rec.id) or (True, f"opened {rec.id}")),
        export_artifact=lambda rec, target: export_artifact_local(store, rec, workdir, target),
        emit_event=emitted.append,
        read_only=True,
    )
    list_text = _plain(panel.render(140, 24))
    assert "[唯讀]" in list_text

    # Mutating strip actions are blocked with a clear message.
    for action_id in ("approve", "feedback", "export", "delete"):
        _step_to_button(panel, action_id)
        panel.handle("enter")
        assert panel.message is not None and panel.message[1] == expected_msg
        assert panel.view_mode == "list"
        assert panel.editing is False
        assert panel.strip.confirm is None

    # Direct internal call guards also refuse mutation.
    rec = panel.selected_record()
    assert rec is not None
    panel._execute_approve(rec)
    assert panel.message is not None and panel.message[1] == expected_msg
    panel._execute_delete(rec)
    assert panel.message is not None and panel.message[1] == expected_msg
    panel.view_mode = "feedback"
    panel._set_field("should not save")
    panel._handle_feedback_key("enter")
    assert panel.view_mode == "list"
    assert panel.pending_feedback_prompt is None
    panel.view_mode = "export"
    panel._set_field("should-not-write.md")
    panel._handle_export_key("enter")
    assert panel.view_mode == "list"

    assert emitted == []
    assert not (workdir / "should-not-write.md").exists()
    assert not (workdir / "arch-plan.md").exists()
    current = store.get_record("arch-plan")
    assert current is not None and current.review_state == "pending_review" and current.version == 3

    # Read-only browser preview, reader view, and version switching remain usable.
    _step_to_button(panel, "browser")
    panel.handle("enter")
    assert opened == ["arch-plan"]

    _step_to_button(panel, "view")
    panel.handle("enter")
    assert panel.view_mode == "reader"
    assert "[唯讀]" in _plain(panel.render(90, 20))
    panel.handle("left")
    assert "第二版" in _plain(panel.render(90, 20))


def test_cmd_artifact_passes_controller_read_only(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    seen_read_only: list[bool] = []
    seen_messages: list[str] = []

    async def _fake_open_panel(panel: ArtifactPanel) -> bool:
        seen_read_only.append(panel.read_only)
        _step_to_button(panel, "approve")
        panel.handle("enter")
        if panel.message is not None:
            seen_messages.append(panel.message[1])
        return True

    app = _make_app(tmp_path, store, opener=_fake_open_panel, is_tty=True)
    app.agent.scope.session.controller_read_only = True
    res = asyncio.run(cmd_artifact(app, ""))
    assert isinstance(res, Result)
    assert res.run_prompt == ""
    assert seen_read_only == [True]
    assert seen_messages == ["唯讀模式無法變更產出物，請先輸入 /takeover 取得寫入控制權"]
    assert app.agent.scope.session.recorded == []
    rec = store.get_record("arch-plan")
    assert rec is not None and rec.review_state == "pending_review"


def test_artifact_panel_narrow_unfocused_row_uses_ellipsis(tmp_path: Path) -> None:
    store = _make_store(tmp_path)
    store.write(
        "long-unfocused-doc",
        title="這是一份非常非常長的產出物標題用以驗證窄螢幕省略號",
        content="body",
        kind="report",
        fmt="markdown",
    )
    panel = ArtifactPanel(store)
    assert panel.cursor == 0
    # Render at 45x18; row 1 (unfocused) should end with ellipsis and not exceed 45 cells.
    frags = panel.render(45, 18)
    lines = _plain(frags).splitlines()
    unfocused_lines = [ln for ln in lines if "long-unfocused-doc" in ln or "arch-plan" in ln]
    assert len(unfocused_lines) >= 2
    non_focused = [ln for ln in unfocused_lines if "❯" not in ln and "[操作" not in ln]
    assert non_focused
    assert "…" in non_focused[0]
    assert cwidth(non_focused[0]) <= 45
    assert all(cwidth(ln) <= 45 for ln in lines)


def test_cmd_artifact_interactive_feedback_and_noninteractive_fallback(tmp_path: Path) -> None:
    store = _make_store(tmp_path)

    async def _fake_open_panel(panel: ArtifactPanel) -> bool:
        _step_to_button(panel, "feedback")
        panel.handle("enter")
        panel.insert("補上回滾步驟")
        panel.handle("enter")
        return True

    app_tui = _make_app(tmp_path, store, opener=_fake_open_panel, is_tty=True)
    res = asyncio.run(cmd_artifact(app_tui, ""))
    assert isinstance(res, Result)
    assert "arch-plan" in res.run_prompt
    assert "補上回滾步驟" in res.run_prompt

    # Non-interactive fallback: list and detail.
    con, buf = _make_console(100)
    app_cli = _make_app(tmp_path, store)
    app_cli.console = con
    asyncio.run(cmd_artifact(app_cli, ""))
    assert "arch-plan" in buf.getvalue()

    buf.truncate(0)
    buf.seek(0)
    asyncio.run(cmd_artifact(app_cli, "arch-plan"))
    assert "第三版" in buf.getvalue()
