"""Behavioral tests for Phase 3:
1. Unified semantic theme tokens, light/dark legibility, and NO_COLOR=1 support
2. Customizable thinking spinner presets, custom frame wcwidth/FE0F validation, ping-pong, shimmer, reduced motion
3. Frontier §7 keybindings: Esc draft-clear vs idle double-Esc /rewind, Shift+Tab 4-mode cycle (ADR 0005), Ctrl+G $EDITOR, /agents
4. Composer ❯ prompt + echo prefix + double Hairline Rule layout
"""

from __future__ import annotations

import asyncio
import io
import os
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.layout import Window
from prompt_toolkit.output import DummyOutput
from rich.console import Console
from rich.text import Text

from penna.cli.app import CYCLE_MODES, cycle_permission_mode
from penna.cli.banner import print_welcome
from penna.cli.commands import App, apply_config, cmd_agents
from penna.cli.panels.common import rich_lines
from penna.cli.render import Renderer, status_line, task_status_bits, tool_head
from penna.cli.screen import FullScreen
from penna.cli.spinner import (
    SPINNER_PRESETS,
    THINKING_VISUAL_CHOICES,
    SpinnerSpec,
    frame_at,
    resolve_frames,
    shimmer_fragments,
    validate_custom_frames,
)
from penna.cli.theme import THEMES, Theme, no_color_enabled, set_theme
from penna.cli.tui_state import Activity, set_pending_approvals
from penna.context.config import CONFIG_SPECS, SETTING_DEFS, Config
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime.agent.defs import load_agent_defs
from penna.runtime.subagent.registry import DONE, MAIN, RUNNING
from tests.agent_factory import make_agent, scoped_engine
from tests.fake import FakeModel
from tests.helpers.commands import Cfg, out

_SEMANTIC_TOKENS = (
    "accent_soft",
    "fg_secondary",
    "status_running",
    "status_success",
    "status_warn",
    "status_error",
    "diff_add",
    "diff_del",
    "mode_plan",
    "mode_auto",
    "mode_accept_edits",
)
_FORBIDDEN_BOX_CHARS = set("╭╮╰╯┌┐└┘│")
_ANSI_COLOR_RE = re.compile(r"\x1b\[(?:3[0-9]|4[0-9]|9[0-7]|10[0-7]|38;|48;)")


def _dummy_screen(*, cols: int = 100, rows: int = 28, encoding: str = "utf-8", **kwargs: Any) -> FullScreen:
    output = DummyOutput()
    output.get_size = lambda: SimpleNamespace(columns=cols, rows=rows)  # type: ignore[method-assign]
    output.encoding = lambda: encoding  # type: ignore[method-assign]
    return FullScreen(output=output, mouse=False, guard_s=0.0, **kwargs)


def _walk_windows(container: Any) -> list[Window]:
    found: list[Window] = []
    if isinstance(container, Window):
        found.append(container)
        return found
    for child in getattr(container, "children", ()):
        found.extend(_walk_windows(child))
    content = getattr(container, "content", None)
    if content is not None and not isinstance(content, Window):
        found.extend(_walk_windows(content))
    return found


# ===========================================================================
# Test 1: Semantic Theme Tokens & NO_COLOR
# ===========================================================================


def test_phase3_all_themes_expose_semantic_tokens_and_no_color_disables_ansi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert set(THEMES) == {"nebula", "sunset", "forest", "sakura"}
    for name, theme in THEMES.items():
        assert isinstance(theme, Theme)
        for token in _SEMANTIC_TOKENS:
            val = getattr(theme, token)
            assert isinstance(val, str) and val.strip(), f"{name}.{token} missing"

    # Legacy dark-background badge styles and pale #cbd5e1 are gone in screen & renderers.
    screen = _dummy_screen()
    screen.input_area.text = "! echo hi"
    shell_prompt = screen._prompt_fragments()
    assert all("bg:#7c2d12" not in s and "#cbd5e1" not in s for s, _ in shell_prompt)
    screen.ui.store.update(set_pending_approvals(2))
    assert all("bg:#991b1b" not in s for s, _ in screen._rule_fragments())
    assert all("bg:#991b1b" not in s and "bg:#78350f" not in s for s, _ in screen._status_prefix()[0])

    set_theme("sunset")
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=True, color_system="truecolor", width=100)
    print_welcome(
        con,
        version="0.1.0",
        model="m1",
        base_url="http://127.0.0.1:8000",
        context_tokens=32768,
        workdir="/repo",
        mode="auto",
        session_id="sess-light-dark",
        shell="bash",
        model_configured=True,
    )
    th = tool_head(con, "Read", "lead", "README.md")
    assert all("#cbd5e1" not in str(sp.style) for sp in th.spans)

    # NO_COLOR=1 disables color across FullScreen Rich consoles, panel rich_lines, and shimmer_fragments.
    monkeypatch.setenv("NO_COLOR", "1")
    assert no_color_enabled() is True
    nc_screen = _dummy_screen()
    assert nc_screen.console.no_color is True
    assert nc_screen._status_console.no_color is True

    with nc_screen._status_console.capture() as cap:
        nc_screen._status_console.print(Text("colored", style="bold #38bdf8"), end="")
    assert not _ANSI_COLOR_RE.search(cap.get())

    panel_frags = rich_lines([Text("colored", style="bold #38bdf8")], 40)
    assert all(not _ANSI_COLOR_RE.search(style) and "#" not in style for line in panel_frags for style, _ in line)

    shim = shimmer_fragments("思考中…", 1, base_style="fg:#94a3b8", peak_style="bold fg:#38bdf8", enabled=True)
    assert shim == [("", "思考中…")]


# ===========================================================================
# Test 2: Spinner Presets, Validation, Ping-Pong, Reduced Motion & Config
# ===========================================================================


def test_phase3_spinner_presets_validation_reduced_motion_and_config(monkeypatch: pytest.MonkeyPatch) -> None:
    assert set(SPINNER_PRESETS) == {"nib", "star", "braille", "pulse", "ascii"}
    assert THINKING_VISUAL_CHOICES == ("spinner", "minimal")

    # Ping-pong sequence expands without duplicating endpoints.
    nib_pp = resolve_frames(SpinnerSpec(preset="nib", ping_pong=True))
    assert nib_pp == ("·", "◇", "◈", "◆", "❖", "◆", "◈", "◇")
    assert resolve_frames(SpinnerSpec()) == nib_pp
    assert resolve_frames(SpinnerSpec(preset="nib", ping_pong=False)) == SPINNER_PRESETS["nib"]
    star_pp = resolve_frames(SpinnerSpec(preset="star", ping_pong=True))
    assert star_pp == ("·", "✢", "✳", "✶", "✻", "✽", "✻", "✶", "✳", "✢")
    assert resolve_frames(SpinnerSpec(preset="star", ping_pong=False)) == SPINNER_PRESETS["star"]
    assert resolve_frames(SpinnerSpec(preset="braille", ping_pong=False)) == SPINNER_PRESETS["braille"]
    assert resolve_frames(SpinnerSpec(preset="pulse", ping_pong=True)) == (
        "▁", "▂", "▃", "▄", "▅", "▆", "▇", "█", "▇", "▆", "▅", "▄", "▃", "▂",
    )
    assert resolve_frames(SpinnerSpec(preset="ascii", ping_pong=False)) == SPINNER_PRESETS["ascii"]

    # ASCII encoding fallback.
    assert resolve_frames(SpinnerSpec(preset="braille"), encoding="ascii")[0] in SPINNER_PRESETS["ascii"]

    # Custom user frames: equal-width accepted, mixed width & U+FE0F rejected.
    custom = validate_custom_frames("◐, ◓, ◑, ◒")
    assert custom == ("◐", "◓", "◑", "◒")
    assert validate_custom_frames("") == ()
    assert frame_at(SpinnerSpec(custom_frames=custom, ping_pong=False), 5) == "◓"

    with pytest.raises(ValueError, match="一致"):
        validate_custom_frames("a,中")
    with pytest.raises(ValueError, match="U\\+FE0F"):
        validate_custom_frames("✳\ufe0f,✶\ufe0f")
    with pytest.raises(ValueError):
        validate_custom_frames("a,,b")

    # Minimal / prefers_reduced_motion returns static 1-frame tuple & plain single shimmer fragment.
    assert resolve_frames(SpinnerSpec(preset="star", reduced_motion=True)) == ("·",)
    assert resolve_frames(SpinnerSpec(preset="braille", visual="minimal")) == ("⠋",)
    monkeypatch.delenv("NO_COLOR", raising=False)
    assert shimmer_fragments(
        "思考中…",
        2,
        base_style="dim",
        peak_style="bold fg:#38bdf8",
        enabled=True,
        reduced_motion=True,
    ) == [("dim", "思考中…")]
    active_shim = shimmer_fragments("思考中…", 1, base_style="", peak_style="bold fg:#38bdf8", enabled=True)
    assert "".join(t for _, t in active_shim) == "思考中…"
    assert len(active_shim) >= 2

    # Config & CONFIG_SPECS & SETTING_DEFS registration + validation.
    for key in (
        "thinking_visual",
        "spinner_preset",
        "spinner_custom_frames",
        "spinner_interval_ms",
        "spinner_ping_pong",
        "spinner_shimmer",
        "prefers_reduced_motion",
    ):
        assert key in CONFIG_SPECS
        assert key in SETTING_DEFS

    cfg = Config.from_env()
    assert cfg.thinking_visual == "spinner"
    assert cfg.spinner_preset == "nib"
    assert cfg.spinner_custom_frames == ""
    assert cfg.spinner_interval_ms == 100
    assert cfg.spinner_ping_pong is True
    assert cfg.spinner_shimmer is True
    assert cfg.prefers_reduced_motion is False

    assert CONFIG_SPECS["spinner_custom_frames"].coerce("◐, ◓, ◑, ◒") == "◐,◓,◑,◒"
    with pytest.raises(ValueError):
        CONFIG_SPECS["spinner_interval_ms"].coerce(59)
    with pytest.raises(ValueError):
        CONFIG_SPECS["spinner_interval_ms"].coerce(501)


@pytest.mark.asyncio
async def test_phase3_reduced_motion_and_minimal_produce_zero_animation_ticks_and_hot_reload(
    tmp_path: Path,
) -> None:
    now = [0.0]
    with create_pipe_input() as pipe_in:
        screen = _dummy_screen(input=pipe_in, clock=lambda: now[0])
        screen.spinner_spec = SpinnerSpec(preset="braille", interval_ms=60, reduced_motion=True)
        screen.ui.store.update(lambda st: replace(st, activity=Activity(label="思考中")))

        # With reduced_motion=True, _tick never increments _spin or advances animation.
        run_task = asyncio.create_task(screen.run())
        try:
            for _ in range(50):
                if screen.app.is_running:
                    break
                await asyncio.sleep(0.01)
            assert screen.app.is_running

            frames_before = screen._writes
            assert screen._spin == 0
            now[0] = 1.0
            await asyncio.sleep(0.15)
            assert screen._spin == 0
            assert screen._writes == frames_before

            # Hot-reload via apply_config updates live SpinnerSpec on screen.
            workdir = tmp_path / "repo"
            workdir.mkdir()
            agent = make_agent(workdir, FakeModel(), session=Session.create(workdir, persist=False))
            cfg = Config.from_env()
            app = App(
                console=Console(quiet=True),
                agent=agent,
                renderer=Renderer(Console(quiet=True)),
                cfg=cfg,
                input_layer=SimpleNamespace(screen=screen),
            )
            apply_config(app, "prefers_reduced_motion", False)
            apply_config(app, "spinner_preset", "pulse")
            apply_config(app, "spinner_custom_frames", "◐,◓,◑,◒")
            assert screen.spinner_spec.reduced_motion is False
            assert screen.spinner_spec.preset == "pulse"
            assert screen.spinner_spec.custom_frames == ("◐", "◓", "◑", "◒")

            # Minimal visual mode also suppresses animation ticks.
            apply_config(app, "thinking_visual", "minimal")
            assert screen.spinner_spec.visual == "minimal"
            spin_before = screen._spin
            await asyncio.sleep(0.12)
            assert screen._spin == spin_before
        finally:
            screen.close()
            await run_task


# ===========================================================================
# Test 3: Esc, Shift+Tab, Ctrl+G, /agents
# ===========================================================================


@pytest.mark.asyncio
async def test_phase3_keybindings_esc_shift_tab_ctrl_g_and_agents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    now = [10.0]
    rewound: list[bool] = []
    editor_calls: list[tuple[list[str], str]] = []
    captured_tmp_paths: list[Path] = []
    opened_viewer: list[bool] = []

    def _fake_editor_runner(argv: list[str]) -> None:
        tmp_file = Path(argv[-1])
        captured_tmp_paths.append(tmp_file)
        assert tmp_file.suffix == ".md"
        original = tmp_file.read_text(encoding="utf-8")
        editor_calls.append((list(argv), original))
        tmp_file.write_text(original + " [edited]", encoding="utf-8")

    with create_pipe_input() as pipe_in:
        screen = _dummy_screen(
            input=pipe_in,
            clock=lambda: now[0],
            editor_command="custom-ed --wait",
            editor_runner=_fake_editor_runner,
        )
        screen.on_rewind = lambda: rewound.append(True)
        screen.on_open_activity_viewer = lambda: (opened_viewer.append(True), object())[1]

        # Wire real 4-mode cycle_permission_mode with diagnostic_warning capture.
        workdir = tmp_path / "repo"
        workdir.mkdir()
        agent = make_agent(
            workdir,
            FakeModel(),
            mode="default",
            permissions=scoped_engine(workdir, "default"),
            session=Session.create(workdir, persist=False),
        )
        mode_buf = io.StringIO()
        mode_con = Console(file=mode_buf, force_terminal=False, width=120)
        screen.on_cycle_mode = lambda: cycle_permission_mode(agent, console=mode_con)

        run_task = asyncio.create_task(screen.run())
        try:
            async def _wait(cond: Any, timeout: float = 2.0) -> None:
                deadline = asyncio.get_running_loop().time() + timeout
                while not cond():
                    if asyncio.get_running_loop().time() > deadline:
                        raise AssertionError("Timed out waiting for condition")
                    await asyncio.sleep(0.01)

            await _wait(lambda: screen.app.is_running)

            # 1) Esc clears non-empty draft and resets _last_esc, without triggering /rewind.
            screen._last_esc = 9.9
            pipe_in.send_text("unsent draft")
            await _wait(lambda: screen.input_area.text == "unsent draft")
            pipe_in.send_text("\x1b")
            await _wait(lambda: screen.input_area.text == "")
            assert screen._last_esc == 0.0
            assert rewound == []

            # 2) Double-Esc on empty draft triggers /rewind.
            pipe_in.send_text("\x1b")
            await _wait(lambda: "回溯" in screen.notice)
            now[0] = 10.2
            pipe_in.send_text("\x1b")
            await _wait(lambda: len(rewound) == 1)

            # 3) Shift+Tab cycles all 4 modes: default -> acceptEdits -> auto -> plan -> default.
            seen_modes: list[str] = []
            for expected_mode in ("acceptEdits", "auto", "plan", "default"):
                assert expected_mode in CYCLE_MODES
                pipe_in.send_text("\x1b[Z")
                await _wait(lambda m=expected_mode: agent.config.mode == m)
                seen_modes.append(agent.config.mode)
            assert seen_modes == ["acceptEdits", "auto", "plan", "default"]
            assert agent.config.llm_judges_enabled is False
            warn_lines = mode_buf.getvalue().splitlines()
            assert any(ln.startswith("  ⚠ ") and "llm_judges_enabled" in ln for ln in warn_lines), warn_lines

            # 4) Ctrl+G opens external editor on temp .md file, writes result back (cursor at end), deletes temp file.
            pipe_in.send_text("hello")
            await _wait(lambda: screen.input_area.text == "hello")
            pipe_in.send_text("\x07")
            await _wait(lambda: screen.input_area.text == "hello [edited]")
            assert screen.input_area.buffer.cursor_position == len("hello [edited]")
            assert len(editor_calls) == 1
            assert editor_calls[0][0][:2] == ["custom-ed", "--wait"]
            assert editor_calls[0][1] == "hello"
            assert not captured_tmp_paths[0].exists()

            # 5) Ctrl+R search + Ctrl+G cancels search rather than launching external editor.
            screen.input_area.buffer.reset()
            calls_before_search = len(editor_calls)
            pipe_in.send_text("\x12")  # Ctrl+R
            await _wait(lambda: screen.app.layout.is_searching)
            pipe_in.send_text("\x07")  # Ctrl+G cancels search
            await _wait(lambda: not screen.app.layout.is_searching)
            assert len(editor_calls) == calls_before_search
        finally:
            screen.close()
            await run_task

    # 6) /agents in fullscreen opens ActivityPanel; non-fullscreen prints borderless summary; /agents list prints defs.
    home = tmp_path / "home"
    agent_dir = workdir / ".penna" / "agents"
    agent_dir.mkdir(parents=True)
    (agent_dir / "reviewer.md").write_text(
        "---\nname: reviewer\ndescription: Code reviewer\n---\nReview carefully.\n",
        encoding="utf-8",
    )
    project = ProjectContext.load(workdir, home=home, memory_stores=[], include_bundled=False, include_plugins=False)
    agent.use_project(project)
    agent.enable_subagents(5, load_agent_defs(workdir, home=home))

    viewer_calls: list[bool] = []
    fs_screen = SimpleNamespace(open_activity_viewer=lambda: (viewer_calls.append(True), True)[1])
    fs_con = Console(file=io.StringIO(), force_terminal=False, width=100)
    fs_app = App(console=fs_con, agent=agent, renderer=Renderer(fs_con), cfg=Cfg(), input_layer=SimpleNamespace(screen=fs_screen))
    res_open = cmd_agents(fs_app, "")
    assert not res_open.error
    assert viewer_calls == [True]

    # Non-fullscreen /agents prints borderless recent Background Activity summary.
    agent.services.agent_registry.start("a1", title="Explore", description="inspect files", model="m1", background=True)
    agent.services.agent_registry.finish("a1", DONE)
    agent.services.agent_registry.start("a2", title="Worker", description="running task", model="m1", background=True)
    nf_con = Console(file=io.StringIO(), force_terminal=False, width=100)
    nf_app = App(console=nf_con, agent=agent, renderer=Renderer(nf_con), cfg=Cfg())
    res_nf = cmd_agents(nf_app, "")
    assert not res_nf.error
    nf_out = out(nf_con)
    assert "背景活動摘要" in nf_out
    assert "Explore" in nf_out
    assert not any(ch in _FORBIDDEN_BOX_CHARS for ch in nf_out)

    # /agents list prints borderless Named Agent definitions table.
    list_con = Console(file=io.StringIO(), force_terminal=False, width=100)
    list_app = App(console=list_con, agent=agent, renderer=Renderer(list_con), cfg=Cfg())
    res_list = cmd_agents(list_app, "list")
    assert not res_list.error
    list_out = out(list_con)
    assert "具名 agent" in list_out
    assert "reviewer" in list_out
    assert "Code reviewer" in list_out
    assert not any(ch in _FORBIDDEN_BOX_CHARS for ch in list_out)


# ===========================================================================
# Test 4: Composer ❯ + Double Hairline Rule + P3 Ctrl+G hint
# ===========================================================================


def test_phase3_composer_chevron_double_hairline_and_status_p3_ctrl_g() -> None:
    screen = _dummy_screen()

    # Prompt uses ❯ in accent + bold; ASCII encoding falls back cleanly to "> ".
    frags = screen._prompt_fragments()
    assert frags == [(f"bold fg:{THEMES['nebula'].accent}", "❯ ")]

    ascii_screen = _dummy_screen(encoding="ascii")
    assert ascii_screen._prompt_fragments() == [(f"bold fg:{THEMES['nebula'].accent}", "> ")]

    # Echo prefix uses "❯ " (not "▎> ").
    screen.echo_prompt("hello echo")
    replayed_plain = re.sub(r"\x1b\[[0-9;]*m", "", screen.transcript.replay_text())
    assert "❯ hello echo" in replayed_plain
    assert "▎>" not in replayed_plain

    # Composer layout contains both top and bottom "─" Hairline Rule Windows bracketing input_area.
    from prompt_toolkit.layout.containers import to_container

    target_input = to_container(screen.input_area)
    root = screen.app.layout.container
    body = getattr(root, "content", root)
    children = list(getattr(body, "children", ()))
    if target_input not in children:
        # Walk nested containers so layout refactors (e.g. FloatContainer/HSplit wrapping) do not break the check.
        stack = [root]
        while stack:
            node = stack.pop()
            node_children = list(getattr(node, "children", ()))
            if target_input in node_children:
                children = node_children
                break
            inner = getattr(node, "content", None)
            if inner is not None and inner is not node:
                stack.append(inner)
            stack.extend(node_children)
    input_idx = children.index(target_input)
    top_rules = [i for i, w in enumerate(children[:input_idx]) if isinstance(w, Window) and w.char == "─"]
    bottom_rules = [i for i, w in enumerate(children[input_idx + 1:], start=input_idx + 1)
                    if isinstance(w, Window) and w.char == "─"]
    assert top_rules, "Missing top Hairline Rule above composer input_area"
    assert bottom_rules, "Missing bottom Hairline Rule below composer input_area"
    assert bottom_rules[0] < len(children) - 2  # above status bar

    # Status bar P3 includes Ctrl+G when wide and sheds it when narrow.
    wide_con = Console(file=io.StringIO(), force_terminal=False, width=120)
    wide = status_line(
        wide_con,
        task_bits=task_status_bits(wide_con, []),
        usage={"prompt_tokens": 1000, "completion_tokens": 200, "turns": 3, "last_request_s": 1.2},
        ctx_tokens=10_000,
        window=100_000,
        mode="default",
        keybind_hint="Ctrl+G 編輯",
    ).plain
    assert "Ctrl+G" in wide

    narrow_con = Console(file=io.StringIO(), force_terminal=False, width=60)
    narrow = status_line(
        narrow_con,
        task_bits=task_status_bits(narrow_con, []),
        usage={"prompt_tokens": 1000, "completion_tokens": 200, "turns": 3, "last_request_s": 1.2},
        ctx_tokens=10_000,
        window=100_000,
        mode="default",
        keybind_hint="Ctrl+G 編輯",
    ).plain
    assert "Ctrl+G" not in narrow
