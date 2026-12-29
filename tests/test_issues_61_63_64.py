"""Behavioral regression tests for GitHub issues #61, #63, and #64."""

from __future__ import annotations

import asyncio
import importlib.util
import marshal
import types
import zlib
from pathlib import Path

import pytest
from prompt_toolkit.input import DummyInput
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.output import DummyOutput
from rich.console import Console

from penna.cli.interactive import active_memory_labels, build_memory_activity_fragments
from penna.cli.panels.plugins import PluginsPanel
from penna.cli.screen.fullscreen import FullScreen
from penna.cli.screen.overlays import can_consolidate_memory_activity, render_activity_bar
from penna.cli.spinner import SpinnerSpec
from penna.cli.theme import current_theme
from penna.cli.tui_state import Activity, AppState
from penna.context.plugins import NEW_SESSION_NOTICE, default_plugins_dir, install_plugin_pack
from penna.context.plugins.models import PluginPack
from penna.context.project import ProjectContext, Skill
from penna.runtime.subagent.registry import RUNNING, AgentRow


def _load_penna_entry_module() -> types.ModuleType:
    entry_path = Path(__file__).resolve().parent.parent / "packaging" / "penna_entry.py"
    spec = importlib.util.spec_from_file_location("penna_entry_test_mod", entry_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_pack(root: Path, *, name: str, version: str, skill_body: str) -> Path:
    import json

    meta_dir = root / ".claude-plugin"
    meta_dir.mkdir(parents=True, exist_ok=True)
    (meta_dir / "plugin.json").write_text(
        json.dumps({"name": name, "version": version, "description": f"{name} v{version}"}),
        encoding="utf-8",
    )
    skill_dir = root / "skills" / "hello"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: hello\ndescription: Hello skill\n---\n{skill_body}\n",
        encoding="utf-8",
    )
    return root


# ── Issue #61: PyInstaller PYZ snapshot & safe skill usage telemetry ─────────


class _FakePyzArchive:
    """Minimal stand-in mirroring PyInstaller 6 ZlibArchiveReader's file-backed contract."""

    def __init__(self, filename: Path, start_offset: int, toc: dict[str, object]) -> None:
        self._filename = str(filename)
        self._start_offset = start_offset
        self.toc = toc
        self.orig_calls: list[tuple[str, bool]] = []

    def extract(self, name: str, raw: bool = False) -> object:
        self.orig_calls.append((name, raw))
        entry = self.toc.get(name)
        if entry is None:
            raise KeyError(f"No entry named {name} found in the archive!")
        assert isinstance(entry, tuple) and len(entry) == 3
        typecode, offset, length = entry
        assert isinstance(offset, int) and isinstance(length, int)
        with open(self._filename, "rb") as fp:
            fp.seek(self._start_offset + offset)
            blob = fp.read(length)
        data = zlib.decompress(blob)
        if raw or typecode == 2:
            return data
        return marshal.loads(data)


class _FakeFrozenFinder:
    def __init__(self, archive: _FakePyzArchive) -> None:
        self._pyz_archive = archive


def test_snapshot_frozen_pyz_survives_exe_replacement_on_disk(tmp_path: Path) -> None:
    entry_mod = _load_penna_entry_module()
    code_obj = compile("RESULT = 'loaded-from-snapshot'\n", "<pyz-test>", "exec")
    marshaled = marshal.dumps(code_obj)
    compressed_mod = zlib.compress(marshaled)
    compressed_data = zlib.compress(b"raw-payload")

    prefix = b"MZ" + b"\x00" * 62
    gap = b"\xff" * 11
    archive_file = tmp_path / "penna.exe"
    archive_file.write_bytes(prefix + b"\xaa" * 5 + compressed_mod + gap + compressed_data)

    mod_offset = 5
    data_offset = mod_offset + len(compressed_mod) + len(gap)
    toc: dict[str, object] = {
        "penna.context.skills.usage": (0, mod_offset, len(compressed_mod)),
        "penna.data.blob": (2, data_offset, len(compressed_data)),
        "penna.legacy.entry": "non-tuple-shape",
    }
    archive = _FakePyzArchive(archive_file, len(prefix), toc)
    finder = _FakeFrozenFinder(archive)

    wrapped = entry_mod.snapshot_frozen_pyz([finder, finder])
    assert wrapped == 1

    # Simulate install.ps1 / update.exe replacing penna.exe with unrelated binary bytes on disk.
    renamed = tmp_path / "penna.exe.old"
    archive_file.rename(renamed)
    archive_file.write_bytes(b"NEW-BINARY-CORRUPT-OFFSETS" * 20)

    extracted = archive.extract("penna.context.skills.usage")
    assert isinstance(extracted, types.CodeType)
    ns: dict[str, object] = {}
    exec(extracted, ns)  # noqa: S102
    assert ns["RESULT"] == "loaded-from-snapshot"

    assert archive.extract("penna.context.skills.usage", raw=True) == marshaled
    assert archive.extract("penna.data.blob") == b"raw-payload"
    with pytest.raises(KeyError):
        archive.extract("penna.does.not.exist")

    # Non-3-tuple TOC entries delegate back to the original extract method.
    with pytest.raises(AssertionError):
        archive.extract("penna.legacy.entry")
    assert archive.orig_calls == [("penna.legacy.entry", False)]


def test_record_skill_use_succeeds_and_swallows_non_fatal_io_and_zlib_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import penna.context.project as project_mod

    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    skill_md = work / ".penna" / "skills" / "demo" / "SKILL.md"
    skill_md.parent.mkdir(parents=True)
    skill_md.write_text("---\nname: demo\ndescription: Demo\n---\nbody\n", encoding="utf-8")
    skill = Skill(name="demo", description="Demo", path=skill_md, source="project")
    ctx = ProjectContext(workdir=work, home=home)

    # Normal path writes usage without any deferred import.
    ctx.record_skill_use(skill, via="slash")
    totals = ctx.skill_usage("project")
    assert totals["demo"].count == 1

    # Non-fatal OSError / zlib.error during telemetry must never crash slash-skill execution.
    def _boom_zlib(_path: Path, _name: str, _via: str) -> None:
        raise zlib.error("Error -3 while decompressing data: incorrect header check")

    def _boom_os(_path: Path, _name: str, _via: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(project_mod, "append_use", _boom_zlib)
    ctx.record_skill_use(skill, via="slash")
    monkeypatch.setattr(project_mod, "append_use", _boom_os)
    ctx.record_skill_use(skill, via="slash")


# ── Issue #63: Stay on /plugins page during and after async update ──────────


def test_plugins_panel_async_update_stays_open_refreshes_and_cancels_on_close(tmp_path: Path) -> None:
    pack_v1 = PluginPack(prefix="demo", root=tmp_path, version="1.0.0", source="penna_plugins", removable=True)
    pack_v2 = PluginPack(prefix="demo", root=tmp_path, version="1.1.0", source="penna_plugins", removable=True)
    current = [pack_v1]
    redraws = 0
    refreshes = 0

    def _fetch() -> list[PluginPack]:
        nonlocal refreshes
        refreshes += 1
        return list(current)

    def _redraw() -> None:
        nonlocal redraws
        redraws += 1

    async def _run() -> None:
        gate = asyncio.Event()

        async def _on_update(pack: PluginPack) -> tuple[bool, str]:
            assert pack.prefix == "demo"
            await gate.wait()
            current[0] = pack_v2
            return True, "demo: 已更新至 1.1.0"

        panel = PluginsPanel(
            fetch_discovery=_fetch,
            on_update=_on_update,
            loop=asyncio.get_running_loop(),
        )
        panel.redraw = _redraw

        buttons = panel._pack_buttons(pack_v1)
        update_idx = next(i for i, b in enumerate(buttons) if b.id == "update")
        for _ in range(update_idx):
            panel.handle("right")
        panel.handle("enter")

        assert panel.closed is False
        assert panel.updating is True
        assert panel.message is not None and "更新" in panel.message[1]
        assert redraws == 1

        # Re-pressing Enter while in flight does not start a second task.
        panel.handle("enter")
        assert panel.message is not None and "更新中" in panel.message[1]

        before_refresh = refreshes
        gate.set()
        task = panel._update_task
        assert task is not None
        await task
        await asyncio.sleep(0)

        assert panel.closed is False
        assert panel.updating is False
        assert panel.packs[0].version == "1.1.0"
        assert refreshes == before_refresh + 1
        assert redraws >= 2
        assert panel.message is not None and "1.1.0" in panel.message[1]

        # Closing while a second update is in flight cancels the task cleanly.
        cancel_gate = asyncio.Event()
        cancelled = False

        async def _hang(_pack: PluginPack) -> tuple[bool, str]:
            nonlocal cancelled
            try:
                await cancel_gate.wait()
            except asyncio.CancelledError:
                cancelled = True
                raise
            return True, "unreachable"

        panel._on_update = _hang
        panel.handle("enter")
        hang_task = panel._update_task
        assert hang_task is not None
        await asyncio.sleep(0)
        panel.handle("escape")
        assert panel.closed is True
        with pytest.raises(asyncio.CancelledError):
            await hang_task
        assert cancelled is True

    asyncio.run(_run())


def test_open_plugins_panel_update_runs_in_place_and_preserves_frozen_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penna.cli.app import _attr, build
    from penna.cli.args import parse_args
    from penna.cli.commands import App
    from penna.cli.commands.plugins_cmd import _open_plugins_panel

    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    for k, v in {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "HOME": str(home),
        "USERPROFILE": str(home),
        "PENNA_HOME": str(home / ".penna"),
    }.items():
        monkeypatch.setenv(k, v)

    src = _write_pack(tmp_path / "src", name="inplace", version="1.0.0", skill_body="v1")
    install_plugin_pack(src, default_plugins_dir(home), home=home)

    ns = parse_args(["--workdir", str(work), "--trust"])
    ns.restricted = False
    console = Console(highlight=False, force_terminal=True, record=True)
    agent, cfg = build(ns, console)
    sentinel_prompt = "FROZEN-INPLACE-PROMPT"
    agent.scope._frozen_prompt = sentinel_prompt
    app = App(console=console, agent=agent, renderer=_attr("Renderer")(console, workdir=cfg.workdir), cfg=cfg)

    class _FakeInputLayer:
        def __init__(self) -> None:
            self.panel: PluginsPanel | None = None
            self.saw_closed_after_update = True

        async def open_panel(self, panel: PluginsPanel) -> bool:
            self.panel = panel
            pack = panel.selected_pack()
            assert pack is not None
            buttons = panel._pack_buttons(pack)
            update_idx = next(i for i, b in enumerate(buttons) if b.id == "update")
            for _ in range(update_idx):
                panel.handle("right")
            panel.handle("enter")
            task = panel._update_task
            assert task is not None
            await task
            await asyncio.sleep(0)
            self.saw_closed_after_update = panel.closed
            return True

    fake_layer = _FakeInputLayer()
    app.input_layer = fake_layer

    async def _run() -> None:
        try:
            _write_pack(src, name="inplace", version="1.2.0", skill_body="v2")
            res = await _open_plugins_panel(app, home=home, workdir=work)
            assert res is not None and not res.error
            assert fake_layer.saw_closed_after_update is False
            assert fake_layer.panel is not None
            assert fake_layer.panel.packs[0].version == "1.2.0"
            assert fake_layer.panel.message is not None
            assert NEW_SESSION_NOTICE in fake_layer.panel.message[1]
            assert agent.scope._frozen_prompt == sentinel_prompt
        finally:
            await agent.services.aclose()

    asyncio.run(_run())


# ── Issue #64: Consolidated & non-dim TUI memory status display ──────────────


def _mem_row(row_id: str, kind: str, activity: str, elapsed_s: float = 0.0) -> AgentRow:
    return AgentRow(
        id=row_id,
        name=row_id,
        title=kind,
        description="",
        model="fast",
        background=True,
        status=RUNNING,
        activity=activity,
        since_wall=0.0,
        elapsed_s=elapsed_s,
        prompt_tokens=0,
        completion_tokens=0,
        stoppable=False,
        kind=kind,
        long_lived=False,
    )


def test_memory_activity_consolidates_into_main_spinner_line_without_duplication() -> None:
    rows = [
        _mem_row("mem-1", "memory", "記憶整合", elapsed_s=1.2),
        _mem_row("rec-1", "recall", "記憶召回 (10 則候選)", elapsed_s=0.4),
    ]
    labels = active_memory_labels(rows)
    assert labels == ["記憶整合", "記憶召回 (10 則候選)"]

    waiting_state = AppState(activity=Activity(label="處理中…"), tools=(), request_started=10.0)
    assert can_consolidate_memory_activity(waiting_state) is True

    bar_frags = render_activity_bar(
        width=120,
        state=waiting_state,
        spin=0,
        spec=SpinnerSpec(),
        encoding="utf-8",
        now=12.0,
        interruptible=True,
        interrupt_hint="Esc 中斷",
        memory_labels=labels,
    )
    bar_text = "".join(text for _, text in bar_frags)
    assert "\n" not in bar_text
    assert "處理中" not in bar_text
    assert "記憶整合 · 記憶召回 (10 則候選)" in bar_text
    assert "Esc 中斷" in bar_text

    # FullScreen consolidates into the single activity bar and suppresses the separate memory sub-row window.
    screen = FullScreen(
        spinner_spec=SpinnerSpec(),
        input=DummyInput(),
        output=DummyOutput(),
    )
    screen.transcript.width = 120
    screen.ui.store.update(lambda _s: waiting_state)
    screen.memory_activity_fn = lambda: build_memory_activity_fragments(rows)
    screen.memory_activity_labels_fn = lambda: labels

    def _window_text(win: object) -> list[tuple[str, str]]:
        content = getattr(win, "content", None)
        if not isinstance(content, FormattedTextControl) or not callable(content.text):
            return []
        return list(content.text())

    layout_lines = [
        "".join(t for _, t in frags)
        for win in screen.app.layout.find_all_windows()
        if (frags := _window_text(win)) and "記憶整合" in "".join(t for _, t in frags)
    ]
    assert len(layout_lines) == 1, f"Expected consolidated single line, got: {layout_lines!r}"
    assert "處理中" not in layout_lines[0]
    assert "記憶整合 · 記憶召回 (10 則候選)" in layout_lines[0]

    # Once main activity leaves generic waiting (e.g., thinking), memory activity renders standalone (non-dim).
    thinking_state = AppState(activity=Activity(label="思考中…"), tools=(), request_started=10.0)
    assert can_consolidate_memory_activity(thinking_state) is False
    screen.ui.store.update(lambda _s: thinking_state)
    mem_windows = [
        frags
        for win in screen.app.layout.find_all_windows()
        if (frags := _window_text(win)) and "  ◆ 記憶整合" in "".join(t for _, t in frags)
    ]
    assert len(mem_windows) == 1
    assert all("class:dim" not in style for style, _ in mem_windows[0])


def test_memory_activity_fragments_use_active_single_line_sunset_styles() -> None:
    t = current_theme()
    rows = [
        _mem_row("mem-1", "memory", "記憶整合", elapsed_s=2.4),
        _mem_row("rec-1", "recall", "記憶召回 (10 則候選)", elapsed_s=0.3),
    ]
    frags = build_memory_activity_fragments(rows)
    rendered = "".join(text for _, text in frags)

    assert rendered == "  ◆ 記憶整合 (2s) · 記憶召回 (10 則候選)"
    assert "\n" not in rendered
    assert "◦" not in rendered
    assert all("class:dim" not in style for style, _ in frags)
    assert frags[0] == (f"bold fg:{t.accent_soft}", "  ◆ ")
    assert ("", "記憶整合") in frags
    assert ("", "記憶召回 (10 則候選)") in frags
    assert (f"fg:{t.fg_secondary}", " (2s)") in frags
    assert (f"fg:{t.fg_secondary}", " · ") in frags
