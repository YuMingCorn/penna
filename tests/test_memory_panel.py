from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace

from rich.console import Console

from penna.cli.commands.memory_cmd import cmd_memory
from penna.cli.panels.memory import (
    MemoryEntry,
    MemoryPanel,
    MemorySnapshot,
    MemoryStatusSummary,
)
from penna.cli.panels.widgets import NARROW_STRIP_BADGE
from penna.context.memory.extract import ExtractionStatus
from penna.context.memory.store import rehash_store
from tests.memory_helpers import store_at, write_md


def _plain(fragments: list[tuple[str, str]]) -> str:
    return "".join(text for _, text in fragments)


def _sample_snapshot(
    *,
    read_only: bool = False,
    entries: tuple[MemoryEntry, ...] | None = None,
    missing: tuple[tuple[str, str], ...] = (),
) -> MemorySnapshot:
    default_entries = (
        MemoryEntry(scope="project", rel="arch.md", name="Architecture", type="project", integrity="ok"),
        MemoryEntry(scope="user", rel="prefs.md", name="Preferences", type="user", integrity="modified"),
        MemoryEntry(scope="project", rel="notes.md", name="Notes", type="reference", integrity="untracked"),
    )
    return MemorySnapshot(
        status=MemoryStatusSummary(
            recall="auto",
            read_only=read_only,
            extraction_label="停用（唯讀）" if read_only else "啟用（路由 tier1 → local）",
        ),
        entries=default_entries if entries is None else entries,
        missing=missing,
    )


def _trigger_toolbar_action(panel: MemoryPanel, action_id: str) -> None:
    if panel.zone != "toolbar":
        while panel.zone != "toolbar":
            panel.handle("up")
    seen: set[str] = set()
    while panel.toolbar_focus != action_id:
        assert panel.toolbar_focus is not None
        assert panel.toolbar_focus not in seen, f"toolbar action {action_id!r} unavailable"
        seen.add(panel.toolbar_focus)
        panel.handle("right")
    panel.handle("enter")


def _trigger_row_action(panel: MemoryPanel, action_id: str) -> None:
    assert panel.zone == "body"
    buttons = panel._entry_buttons()
    if panel._strip_is_narrow(buttons) and not panel.strip.expanded and panel.strip.confirm is None:
        panel.handle("enter")
    seen: set[str] = set()
    while panel.strip.resolve(buttons) != action_id:
        cur = panel.strip.resolve(buttons)
        assert cur is not None
        assert cur not in seen, f"row action {action_id!r} unavailable"
        seen.add(cur)
        panel.handle("right")
    panel.handle("enter")


def test_navigation_toolbar_and_summary_header():
    snap = _sample_snapshot()
    panel = MemoryPanel(
        lambda: snap,
        on_delete=lambda _e: True,
        on_rehash=lambda: True,
        on_consolidate=lambda: True,
    )
    rendered = _plain(panel.render(100, 20))

    assert "召回 auto" in rendered
    assert "可寫" in rendered
    assert "啟用（路由 tier1 → local）" in rendered
    assert "arch.md" in rendered and "相符" in rendered
    assert "prefs.md" in rendered and "外部修改" in rendered
    assert "notes.md" in rendered and "未追蹤" in rendered
    assert "[project]" not in rendered and "[user]" not in rendered
    # Top toolbar has verify / rehash / consolidate and NO close button; focused row has inline strip
    assert "[驗證]" in rendered and "[重建雜湊]" in rendered and "[整併]" in rendered
    assert "[關閉]" not in rendered
    assert any(line.startswith("❯ [預覽] [刪除] Architecture (arch.md)") for line in rendered.splitlines())
    assert any(line.startswith("  Preferences (prefs.md)") and "[預覽]" not in line for line in rendered.splitlines())

    assert panel.zone == "body"
    assert panel.selected_entry() == snap.entries[0]

    # Retired keys do nothing
    for key in ("tab", "s-tab", "pageup", "pagedown", "home", "end", "c-d"):
        panel.handle(key)
    assert panel.zone == "body"
    assert panel.selected_entry() == snap.entries[0]
    assert not panel.closed

    # Horizontal strip focus resets when moving vertically
    panel.handle("right")
    assert panel.strip.resolve(panel._entry_buttons()) == "delete"
    panel.handle("down")
    assert panel.selected_entry() == snap.entries[1]
    assert panel.strip.resolve(panel._entry_buttons()) == "preview"
    panel.handle("up")
    assert panel.selected_entry() == snap.entries[0]
    # Up at row 0 enters top toolbar; down returns to body
    panel.handle("up")
    assert panel.zone == "toolbar"
    assert panel.toolbar_focus == "verify"
    panel.handle("down")
    assert panel.zone == "body"


def test_preview_scroll_toolbar_delete_and_escape_unwind():
    entries = list(_sample_snapshot().entries)
    deleted: list[tuple[str, str]] = []

    def _delete(entry: MemoryEntry) -> tuple[bool, str]:
        deleted.append((entry.scope, entry.rel))
        entries.remove(entry)
        return True, f"已刪除 {entry.rel}"

    lines = "\n".join(f"line {i}" for i in range(40))
    panel = MemoryPanel(
        lambda: _sample_snapshot(entries=tuple(entries)),
        on_read=lambda entry: (f"content of {entry.rel}\n{lines}", "a" * 64),
        on_delete=_delete,
    )

    assert not panel.preview_open
    panel.handle("enter")
    assert panel.preview_open
    assert panel.zone == "body"
    text = _plain(panel.render(90, 14))
    assert "預覽：arch.md" in text
    assert "content of arch.md" in text
    assert "[刪除]" in text

    # Scroll preview down and back up to top; up at top enters preview toolbar
    panel.handle("down")
    assert panel._preview_top == 1
    panel.handle("down")
    assert panel._preview_top == 2
    panel.handle("up")
    assert panel._preview_top == 1
    panel.handle("up")
    assert panel._preview_top == 0
    panel.handle("up")
    assert panel.zone == "toolbar"
    assert panel.toolbar_focus == "delete"

    # Activating [刪除] in preview toolbar transforms in place to [確認刪除] [取消] defaulting to [取消]
    panel.handle("enter")
    assert panel.toolbar_confirm is not None
    assert panel.toolbar_confirm_focus == "cancel"
    confirm_text = _plain(panel.render(90, 14))
    assert "[確認刪除]" in confirm_text and "[取消]" in confirm_text

    # Esc cancels confirm without closing preview
    panel.handle("escape")
    assert panel.toolbar_confirm is None
    assert panel.preview_open
    assert not deleted

    # Esc again closes preview back to list; Esc again closes panel
    panel.handle("escape")
    assert not panel.preview_open
    assert not panel.closed

    # Re-open preview and confirm deletion from toolbar
    panel.handle("enter")
    panel.handle("up")
    panel.handle("enter")
    panel.handle("left")
    assert panel.toolbar_confirm_focus == "confirm"
    panel.handle("enter")
    assert deleted == [("project", "arch.md")]
    assert not panel.preview_open
    assert [e.rel for e in panel.entries] == ["prefs.md", "notes.md"]

    panel.handle("escape")
    assert panel.closed


def test_delete_confirmation_in_place_and_retired_insert_shortcuts():
    entries = list(_sample_snapshot().entries)
    deleted: list[tuple[str, str]] = []

    def _delete(entry: MemoryEntry) -> tuple[bool, str]:
        deleted.append((entry.scope, entry.rel))
        entries.remove(entry)
        return True, f"已刪除 {entry.rel}"

    panel = MemoryPanel(
        lambda: _sample_snapshot(entries=tuple(entries)),
        on_delete=_delete,
    )
    panel.render(100, 18)

    # Bare `d`, `y`, and `Space` are retired no-ops
    panel.insert("d")
    panel.insert(" ")
    assert panel.strip.confirm is None
    assert not panel.preview_open

    # Enter [刪除] -> in-place confirm defaulting to [取消]
    _trigger_row_action(panel, "delete")
    assert panel.strip.confirm is not None
    assert panel.strip.confirm_focus == "cancel"
    rendered_confirm = _plain(panel.render(100, 18))
    assert "確定刪除 arch.md？" in rendered_confirm
    assert any(line.startswith("❯ [確認刪除] [取消] Architecture (arch.md)") for line in rendered_confirm.splitlines())

    # `y` does NOT confirm deletion anymore
    panel.insert("y")
    assert panel.strip.confirm is not None
    assert deleted == []

    # Enter cancels (default focus is [取消])
    panel.handle("enter")
    assert panel.strip.confirm is None
    assert deleted == []
    assert not panel.closed

    # Esc cancels confirmation without closing panel
    _trigger_row_action(panel, "delete")
    panel.handle("escape")
    assert panel.strip.confirm is None
    assert deleted == []
    assert not panel.closed

    # Moving left to [確認刪除] + Enter deletes
    _trigger_row_action(panel, "delete")
    panel.handle("left")
    assert panel.strip.confirm_focus == "confirm"
    panel.handle("enter")
    assert panel.strip.confirm is None
    assert deleted == [("project", "arch.md")]
    assert [e.rel for e in panel.entries] == ["prefs.md", "notes.md"]
    assert "已刪除 arch.md" in _plain(panel.render(100, 18))


def test_narrow_viewport_folds_strip_and_unwinds_escape_layers():
    entries = list(_sample_snapshot().entries)
    panel = MemoryPanel(
        lambda: _sample_snapshot(entries=tuple(entries)),
        on_delete=lambda _e: True,
    )
    collapsed = _plain(panel.render(36, 14))
    assert any(line.startswith(f"❯ {NARROW_STRIP_BADGE} ") for line in collapsed.splitlines())
    assert not panel.strip.expanded

    # Enter expands sub-row in place
    panel.handle("enter")
    assert panel.strip.expanded
    expanded = _plain(panel.render(36, 14))
    assert "↳" in expanded and "[預覽]" in expanded and "[刪除]" in expanded

    # Select [刪除] and enter confirm inside narrow sub-row
    panel.handle("right")
    panel.handle("enter")
    assert panel.strip.confirm is not None
    confirm = _plain(panel.render(36, 14))
    assert "[確認刪除]" in confirm and "[取消]" in confirm

    # Esc unwinds strictly: confirm -> expanded -> collapsed -> close panel
    panel.handle("escape")
    assert panel.strip.confirm is None
    assert panel.strip.expanded
    assert not panel.closed

    panel.handle("escape")
    assert not panel.strip.expanded
    assert not panel.closed

    panel.handle("escape")
    assert panel.closed


def test_read_only_hides_delete_and_disables_write_toolbar_actions():
    called: list[str] = []
    panel = MemoryPanel(
        lambda: _sample_snapshot(read_only=True),
        on_read=lambda e: (f"body of {e.rel}", "b" * 64),
        on_delete=lambda _e: (called.append("delete") or True),
        on_rehash=lambda: (called.append("rehash") or True),
        on_consolidate=lambda: (called.append("consolidate") or True),
    )

    rendered = _plain(panel.render(100, 18))
    assert "唯讀" in rendered
    assert "[刪除]" not in rendered
    assert [b.id for b in panel._entry_buttons()] == ["preview"]
    buttons = {b.id: b.enabled for b in panel._toolbar_buttons()}
    assert buttons["rehash"] is False
    assert buttons["consolidate"] is False
    assert buttons["verify"] is True
    assert called == []

    # Preview in read-only mode has no toolbar
    panel.handle("enter")
    assert panel.preview_open
    assert panel._toolbar_buttons() == ()
    panel.handle("up")
    assert panel.zone == "body"


def test_verify_and_rehash_update_badges_and_banner():
    state = {"integrity": "modified", "missing": (("project", "gone.md"),)}

    def _snap() -> MemorySnapshot:
        return _sample_snapshot(
            entries=(MemoryEntry(scope="project", rel="arch.md", name="Arch", integrity=state["integrity"]),),
            missing=state["missing"],
        )

    def _rehash() -> tuple[bool, str]:
        state["integrity"] = "ok"
        state["missing"] = ()
        return True, "已重建雜湊（共 1 個檔案）"

    panel = MemoryPanel(_snap, on_verify=_snap, on_rehash=_rehash)
    panel.render(100, 18)
    _trigger_toolbar_action(panel, "verify")
    banner = _plain(panel.render(100, 18))
    assert "外部修改 1" in banner
    assert "遺失 1" in banner

    _trigger_toolbar_action(panel, "rehash")
    banner_after = _plain(panel.render(100, 18))
    assert "已重建雜湊（共 1 個檔案）" in banner_after
    assert "相符" in banner_after

    _trigger_toolbar_action(panel, "verify")
    assert "驗證完成：全部相符" in _plain(panel.render(100, 18))


def test_async_consolidate_callback_updates_banner_and_redraws():
    async def _run() -> None:
        redraws = 0
        entries = list(_sample_snapshot().entries)

        async def _consolidate() -> tuple[bool, str]:
            await asyncio.sleep(0)
            entries.pop()
            return True, "整併完成：更新 1、刪除 1"

        panel = MemoryPanel(
            lambda: _sample_snapshot(entries=tuple(entries)),
            on_consolidate=_consolidate,
            loop=asyncio.get_running_loop(),
        )

        def _on_redraw() -> None:
            nonlocal redraws
            redraws += 1

        panel.redraw = _on_redraw
        panel.render(100, 18)
        _trigger_toolbar_action(panel, "consolidate")
        assert panel.consolidating
        await asyncio.sleep(0.05)
        assert not panel.consolidating
        assert len(panel.entries) == 2
        assert redraws >= 1
        assert "整併完成：更新 1、刪除 1" in _plain(panel.render(100, 18))

    asyncio.run(_run())


def _fake_app(
    tmp_path: Path,
    *,
    read_only: bool = False,
    interactive: bool = False,
    open_panel=None,
) -> tuple[SimpleNamespace, io.StringIO, list[str]]:
    proj_dir = tmp_path / "project_mem"
    user_dir = tmp_path / "user_mem"
    write_md(proj_dir / "arch.md", "Project architecture details", name="arch", type="project", description="Arch")
    write_md(user_dir / "pref.md", "User preference details", name="pref", type="user", description="Pref")
    proj_store = store_at(proj_dir, scope="project")
    user_store = store_at(user_dir, scope="user")
    rehash_store(proj_store)
    rehash_store(user_store)

    rescans: list[str] = []
    project = SimpleNamespace(
        memory_stores=[proj_store, user_store],
        rescan_memories=lambda: rescans.append("rescan"),
    )

    class _Extractor:
        def status(self, _pool, *, enabled: bool, read_only: bool) -> ExtractionStatus:
            return ExtractionStatus(
                enabled=enabled,
                read_only=read_only,
                route="tier1" if (enabled and not read_only) else None,
                node_name="local" if (enabled and not read_only) else None,
                watermark=0,
                turn_batch_turns=4,
                skip_external_taint=True,
                last_boundary=None,
                last_skipped_reason=None,
            )

    config = SimpleNamespace(
        memory_extraction=True,
        memory_read_only=read_only,
        effective_memory_recall=lambda: "auto",
    )
    services = SimpleNamespace(
        project=project,
        model_pool=None,
        memory_extractor=_Extractor(),
    )
    scope = SimpleNamespace(workdir=tmp_path)
    agent = SimpleNamespace(config=config, services=services, scope=scope)
    buf = io.StringIO()
    console = Console(file=buf, width=100, no_color=True, highlight=False)
    input_layer = None
    if interactive or open_panel is not None:
        input_layer = SimpleNamespace(is_interactive_tty=interactive, open_panel=open_panel)
    app = SimpleNamespace(console=console, agent=agent, input_layer=input_layer)
    return app, buf, rescans


def test_cmd_memory_non_interactive_falls_back_to_list(tmp_path: Path):
    opened: list[MemoryPanel] = []

    async def _fake_open(panel: MemoryPanel) -> bool:
        opened.append(panel)
        return True

    app, buf, _ = _fake_app(tmp_path, interactive=False, open_panel=_fake_open)
    res = asyncio.run(cmd_memory(app, ""))
    assert res is not None and not res.error
    assert opened == []
    out = buf.getvalue()
    assert "記憶運作狀態" in out
    assert "arch.md" in out
    assert "pref.md" in out

    res_panel = asyncio.run(cmd_memory(app, "panel"))
    assert res_panel is not None and not res_panel.error
    assert opened == []


def test_cmd_memory_interactive_opens_panel_and_wires_real_stores(tmp_path: Path):
    captured: list[MemoryPanel] = []

    async def _fake_open(panel: MemoryPanel) -> bool:
        captured.append(panel)
        assert len(panel.entries) == 2
        panel.render(100, 20)
        panel.handle("enter")
        assert panel.preview_open
        assert "Project architecture details" in _plain(panel.render(100, 20))
        panel.handle("escape")
        _trigger_toolbar_action(panel, "verify")
        assert "驗證完成：全部相符" in _plain(panel.render(100, 20))
        panel.handle("down")
        _trigger_row_action(panel, "delete")
        panel.handle("left")
        panel.handle("enter")
        return True

    app, _buf, rescans = _fake_app(tmp_path, interactive=True, open_panel=_fake_open)
    res = asyncio.run(cmd_memory(app, ""))
    assert res is not None and not res.error
    assert len(captured) == 1
    assert rescans == ["rescan"]
    assert not (tmp_path / "project_mem" / "arch.md").exists()
    assert (tmp_path / "user_mem" / "pref.md").exists()

    # /memory list still bypasses panel in interactive mode
    res_list = asyncio.run(cmd_memory(app, "list"))
    assert res_list is not None and not res_list.error
    assert len(captured) == 1

    # /memory panel opens panel explicitly
    async def _open_noop(panel: MemoryPanel) -> bool:
        captured.append(panel)
        return True

    app.input_layer.open_panel = _open_noop
    res_panel = asyncio.run(cmd_memory(app, "panel"))
    assert res_panel is not None and not res_panel.error
    assert len(captured) == 2


def test_memory_panel_surfaces_missing_indexed_files_explicitly() -> None:
    missing_files: list[tuple[str, str]] = [("project", "topic_03.md")]

    def _snap() -> MemorySnapshot:
        return _sample_snapshot(
            entries=(
                MemoryEntry(scope="project", rel="arch.md", name="Architecture", type="project", integrity="ok"),
            ),
            missing=tuple(missing_files),
        )

    def _rehash() -> tuple[bool, str]:
        missing_files.clear()
        return True, "已重建雜湊（共 1 個檔案）"

    panel = MemoryPanel(_snap, on_verify=_snap, on_rehash=_rehash, on_delete=lambda _e: True)
    rendered = _plain(panel.render(100, 18))

    # Missing indexed file is surfaced explicitly in the list with red 遺失 status matching footer count.
    assert "topic_03.md" in rendered
    assert "遺失" in rendered
    assert any(e.rel == "topic_03.md" and e.integrity == "missing" for e in panel.entries)

    # Focus the missing row: [刪除] is omitted, only [預覽] is available.
    panel.handle("down")
    selected = panel.selected_entry()
    assert selected is not None and selected.rel == "topic_03.md"
    assert [b.id for b in panel._entry_buttons()] == ["preview"]

    # Preview explains the missing indexed file and guides user to [重建雜湊].
    panel.handle("enter")
    assert panel.preview_open
    preview_txt = _plain(panel.render(100, 18))
    assert "已從磁碟遺失" in preview_txt
    assert "[重建雜湊]" in preview_txt
    assert panel._toolbar_buttons() == ()

    # Esc back to list, run verify -> banner matches visible missing row count (遺失 1).
    panel.handle("escape")
    _trigger_toolbar_action(panel, "verify")
    verify_txt = _plain(panel.render(100, 18))
    assert "遺失 1" in verify_txt
    assert "topic_03.md" in verify_txt

    # After rehash clears missing manifest entries, synthetic missing row disappears cleanly.
    _trigger_toolbar_action(panel, "rehash")
    after_rehash = _plain(panel.render(100, 18))
    assert "topic_03.md" not in after_rehash
    assert all(e.integrity != "missing" for e in panel.entries)
