from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from penna.cli.commands.memory_cmd import cmd_memory
from penna.cli.panels.memory import (
    MemoryEntry,
    MemoryPanel,
    MemorySnapshot,
    MemoryStatusSummary,
)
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


def test_navigation_and_summary_header():
    snap = _sample_snapshot()
    panel = MemoryPanel(lambda: snap)
    rendered = _plain(panel.render(100, 20))

    assert "召回 auto" in rendered
    assert "可寫" in rendered
    assert "啟用（路由 tier1 → local）" in rendered
    assert "[project]" in rendered and "arch.md" in rendered and "相符" in rendered
    assert "[user]" in rendered and "prefs.md" in rendered and "外部修改" in rendered
    assert "notes.md" in rendered and "未追蹤" in rendered

    assert panel.selected_entry() == snap.entries[0]
    panel.insert("j")
    assert panel.selected_entry() == snap.entries[1]
    panel.insert("k")
    assert panel.selected_entry() == snap.entries[0]
    panel.insert("G")
    assert panel.selected_entry() == snap.entries[2]
    panel.insert("g")
    assert panel.selected_entry() == snap.entries[0]
    panel.handle("down")
    assert panel.selected_entry() == snap.entries[1]
    panel.handle("up")
    assert panel.selected_entry() == snap.entries[0]


def test_preview_scroll_and_single_level_step_back():
    lines = "\n".join(f"line {i}" for i in range(40))
    panel = MemoryPanel(
        lambda: _sample_snapshot(),
        on_read=lambda entry: (f"content of {entry.rel}\n{lines}", "a" * 64),
    )

    assert not panel.preview_open
    panel.handle("enter")
    assert panel.preview_open
    text = _plain(panel.render(90, 18))
    assert "預覽：arch.md" in text
    assert "content of arch.md" in text

    top_before = panel._preview_top
    panel.insert("j")
    assert panel._preview_top == top_before + 1
    panel.handle("pagedown")
    assert panel._preview_top > top_before + 1
    mid = panel._preview_top
    panel.handle("pageup")
    assert panel._preview_top < mid
    panel.insert("k")
    assert panel._preview_top == max(0, panel._preview_top)

    panel.handle("escape")
    assert not panel.preview_open
    assert not panel.closed

    panel.handle("enter")
    assert panel.preview_open
    panel.insert("q")
    assert not panel.preview_open
    assert not panel.closed

    panel.insert("q")
    assert panel.closed


def test_delete_confirmation_enter_n_escape_cancel_and_y_confirm():
    entries = list(_sample_snapshot().entries)
    deleted: list[tuple[str, str]] = []

    def _delete(entry: MemoryEntry) -> tuple[bool, str]:
        deleted.append((entry.scope, entry.rel))
        entries.remove(entry)
        return True, f"已刪除 [{entry.scope}] {entry.rel}"

    panel = MemoryPanel(
        lambda: _sample_snapshot(entries=tuple(entries)),
        on_delete=_delete,
    )

    # n cancels
    panel.insert("d")
    assert panel.confirm_delete is not None
    assert "確定刪除 [project] arch.md？ (y/n)" in _plain(panel.render(100, 18))
    panel.insert("n")
    assert panel.confirm_delete is None
    assert deleted == []
    assert not panel.closed

    # Enter cancels (ADR 0009: Enter never confirms destruction)
    panel.insert("d")
    assert panel.confirm_delete is not None
    panel.handle("enter")
    assert panel.confirm_delete is None
    assert deleted == []
    assert not panel.closed

    # Esc cancels confirmation without closing panel
    panel.insert("d")
    panel.handle("escape")
    assert panel.confirm_delete is None
    assert deleted == []
    assert not panel.closed

    # y deletes
    panel.insert("d")
    panel.insert("y")
    assert panel.confirm_delete is None
    assert deleted == [("project", "arch.md")]
    assert [e.rel for e in panel.entries] == ["prefs.md", "notes.md"]
    assert "已刪除 [project] arch.md" in _plain(panel.render(100, 18))


def test_read_only_guards_delete_rehash_and_consolidate():
    called: list[str] = []
    panel = MemoryPanel(
        lambda: _sample_snapshot(read_only=True),
        on_delete=lambda _e: (called.append("delete") or True),
        on_rehash=lambda: (called.append("rehash") or True),
        on_consolidate=lambda: (called.append("consolidate") or True),
    )

    rendered = _plain(panel.render(100, 18))
    assert "唯讀" in rendered

    panel.insert("d")
    assert panel.confirm_delete is None
    assert "唯讀" in _plain(panel.render(100, 18))

    panel.insert("r")
    assert "唯讀" in _plain(panel.render(100, 18))

    panel.insert("c")
    assert "唯讀" in _plain(panel.render(100, 18))

    assert called == []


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
    panel.insert("v")
    banner = _plain(panel.render(100, 18))
    assert "外部修改 1" in banner
    assert "遺失 1" in banner

    panel.insert("r")
    banner_after = _plain(panel.render(100, 18))
    assert "已重建雜湊（共 1 個檔案）" in banner_after
    assert "相符" in banner_after

    panel.insert("v")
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
        panel.insert("c")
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
        panel.handle("enter")
        assert panel.preview_open
        assert "Project architecture details" in _plain(panel.render(100, 20))
        panel.handle("escape")
        panel.insert("v")
        assert "驗證完成：全部相符" in _plain(panel.render(100, 20))
        panel.insert("d")
        panel.insert("y")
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
