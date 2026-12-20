"""Behavioral tests for startup output ordering and synchronized first-ready frame:
1. All startup notices (try_build settings sync, window_warnings, single_slot_notice, session_start hooks)
   render strictly BELOW print_welcome(...), never above it.
2. When try_build fails (returns None or raises), buffered startup notices/errors flush to console (not swallowed).
3. FullScreen shows muted startup chrome while starting_up=True, switches to ready '❯ ' immediately on early
   typeahead, and transitions to ready '❯ ' + segmented status bar in a coalesced frame on flush_now().
"""

from __future__ import annotations

import asyncio
import io
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from rich.console import Console
from rich.text import Text

from penna.cli import app as cli_app
from penna.cli import launch as cli_launch
from penna.cli.args import parse_args
from penna.cli.bootstrap import BootstrapState
from penna.cli.screen import FullScreen
from penna.context.config import Config
from penna.context.project import ProjectContext
from penna.model.client import WindowFact
from penna.runtime.agent.agent import Agent
from penna.runtime.core.hooks import HookOutcome
from tests.agent_factory import make_agent
from tests.fake import FakeModel

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


class _ProbeWarningModel(FakeModel):
    def __init__(self, warning: str) -> None:
        super().__init__()
        self.window = WindowFact(
            tokens=131_072,
            source="default",
            engine_tokens=None,
            setting_tokens=None,
            warning=warning,
        )

    async def resolve_name(self) -> str:
        return "test-model"

    async def probe_context_window(self) -> WindowFact:
        return self.window


def _dummy_screen(*, cols: int = 100, rows: int = 28, encoding: str = "utf-8") -> FullScreen:
    output = DummyOutput()
    output.get_size = lambda: SimpleNamespace(columns=cols, rows=rows)  # type: ignore[method-assign]
    output.encoding = lambda: encoding  # type: ignore[method-assign]
    return FullScreen(output=output, mouse=False, guard_s=0.0)


def _flat(frags: list[tuple[str, str]]) -> str:
    return "".join(txt for _, txt in frags)


def _make_startup_agent(tmp_path: Path, warning: str) -> tuple[Agent, Config]:
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    model = _ProbeWarningModel(warning)
    agent = make_agent(work, model)
    agent.use_project(ProjectContext.load(work))
    agent.services.hooks.add(
        "session_start",
        lambda _payload: HookOutcome(additional_context="session_start hook ready"),
    )
    cfg = Config(
        base_url="http://127.0.0.1:8080/v1",
        api_key="",
        model="test-model",
        temperature=0.0,
        mode="default",
        workdir=work,
        context_tokens=131_072,
        max_turns=10,
        max_concurrent_model_calls=None,
        auto_memory=False,
    )
    return agent, cfg


@pytest.mark.asyncio
async def test_startup_notices_and_window_warnings_render_strictly_below_welcome_banner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    settings_notice = "已在 settings.json 補上 7 個新設定"
    probe_warning = "無法探測 http://127.0.0.1:8080/v1 模型視窗大小，暫時使用 131,072 tokens"
    agent, cfg = _make_startup_agent(tmp_path, probe_warning)

    out_buf = io.StringIO()
    real_console = Console(file=out_buf, force_terminal=False, color_system=None, width=100, highlight=False)
    args = parse_args(["--trust", "--workdir", str(work)])
    args.restricted = False

    def fake_build(_args: Any, console: Console) -> tuple[Agent, Config]:
        console.print(Text(settings_notice, style="dim"), soft_wrap=True)
        return agent, cfg

    class _ImmediateExitRouter:
        fallback_notice = None
        is_interactive_tty = False

        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def take_status(self) -> None:
            pass

        def has_draft(self) -> bool:
            return False

        def drain_steer(self) -> list[str]:
            return []

        def return_steers(self, _items: list[str]) -> None:
            pass

        async def next_prompt(self) -> str:
            raise EOFError

        def close(self) -> None:
            pass

    monkeypatch.setattr(cli_app, "_prepare_main", lambda *_a, **_kw: (args, BootstrapState.start(), real_console))
    monkeypatch.setattr(cli_app, "build", fake_build)
    monkeypatch.setattr(cli_app, "InputRouter", _ImmediateExitRouter)

    rc = await cli_app.amain([], boot=BootstrapState.start(), args=args)
    assert rc == 0

    rendered = _strip_ansi(out_buf.getvalue())
    welcome_idx = rendered.find("Welcome to penna")
    settings_idx = rendered.find(settings_notice)
    warning_idx = rendered.find(probe_warning)
    hook_idx = rendered.find("session_start hook")

    assert welcome_idx != -1, rendered
    assert settings_idx != -1, rendered
    assert warning_idx != -1, rendered
    assert hook_idx != -1, rendered
    assert welcome_idx < settings_idx < warning_idx < hook_idx, rendered


@pytest.mark.asyncio
async def test_fullscreen_run_session_orders_welcome_before_notices_and_clears_starting_up(
    tmp_path: Path,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    settings_notice = "已在 settings.json 補上 7 個新設定"
    probe_warning = "無法探測 http://127.0.0.1:8080/v1 模型視窗大小，暫時使用 131,072 tokens"
    agent, cfg = _make_startup_agent(tmp_path, probe_warning)

    with create_pipe_input() as pipe:
        output = DummyOutput()
        output.get_size = lambda: SimpleNamespace(columns=100, rows=28)  # type: ignore[method-assign]
        output.encoding = lambda: "utf-8"  # type: ignore[method-assign]
        screen = FullScreen(input=pipe, output=output, mouse=False, guard_s=0.0)
        screen.starting_up = True

        drawn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        screen.app.after_render.add_handler(lambda _app: drawn.done() or drawn.set_result(None))
        screen_task = asyncio.create_task(screen.run())
        try:
            await asyncio.wait_for(drawn, timeout=5.0)
            startup_buf = cli_app._StartupBufferConsole(screen.console)
            startup_buf.print(Text(settings_notice, style="dim"), soft_wrap=True)

            args = parse_args(["--trust", "--workdir", str(work)])
            args.restricted = False
            boot = BootstrapState.start()

            async def _close_once_ready() -> None:
                while screen.starting_up:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.02)
                screen.close()

            closer = asyncio.create_task(_close_once_ready())
            try:
                rc = await cli_app.run_session(
                    args,
                    boot,
                    screen.console,
                    agent,
                    cfg,
                    screen=screen,
                    startup_notices=startup_buf,
                )
            finally:
                await closer
            assert rc == 0
            assert not screen.starting_up
            assert screen.status_fn is not None

            transcript_plain = _strip_ansi(screen.transcript.replay_text())
            welcome_idx = transcript_plain.find("Welcome to penna")
            settings_idx = transcript_plain.find(settings_notice)
            warning_idx = transcript_plain.find(probe_warning)
            hook_idx = transcript_plain.find("session_start hook")

            assert welcome_idx != -1, transcript_plain
            assert settings_idx != -1, transcript_plain
            assert warning_idx != -1, transcript_plain
            assert hook_idx != -1, transcript_plain
            assert welcome_idx < settings_idx < warning_idx < hook_idx, transcript_plain
        finally:
            screen.close()
            await screen_task


@pytest.mark.asyncio
async def test_try_build_failure_flushes_buffered_startup_notices_and_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    buffered_notice = "已在 settings.json 補上 7 個新設定"

    # Case 1: amain() when try_build catches FileNotFoundError -> returns None (exit code 2)
    out_none = io.StringIO()
    console_none = Console(file=out_none, force_terminal=False, color_system=None, width=100, highlight=False)
    args = parse_args(["--trust", "--workdir", str(work)])
    args.restricted = False

    def build_returns_none(_args: Any, console: Console) -> tuple[Agent, Config]:
        console.print(Text(buffered_notice, style="dim"), soft_wrap=True)
        raise FileNotFoundError("找不到對話存檔")

    monkeypatch.setattr(cli_app, "_prepare_main", lambda *_a, **_kw: (args, BootstrapState.start(), console_none))
    monkeypatch.setattr(cli_app, "build", build_returns_none)
    rc_none = await cli_app.amain([], boot=BootstrapState.start(), args=args)
    assert rc_none == 2
    text_none = out_none.getvalue()
    assert buffered_notice in text_none
    assert "找不到對話存檔" in text_none

    # Case 2: amain() when try_build raises RuntimeError -> exit code 1
    out_err = io.StringIO()
    console_err = Console(file=out_err, force_terminal=False, color_system=None, width=100, highlight=False)

    def build_raises(_args: Any, console: Console) -> tuple[Agent, Config]:
        console.print(Text(buffered_notice, style="dim"), soft_wrap=True)
        raise RuntimeError("boom")

    monkeypatch.setattr(cli_app, "_prepare_main", lambda *_a, **_kw: (args, BootstrapState.start(), console_err))
    monkeypatch.setattr(cli_app, "build", build_raises)
    rc_err = await cli_app.amain([], boot=BootstrapState.start(), args=args)
    assert rc_err == 1
    text_err = out_err.getvalue()
    assert buffered_notice in text_err
    assert "啟動失敗：boom" in text_err

    # Case 3: launch.run_fullscreen() when try_build returns None -> transcript receives flushed buffer
    with create_pipe_input() as pipe:
        output = DummyOutput()
        output.get_size = lambda: SimpleNamespace(columns=100, rows=28)  # type: ignore[method-assign]
        output.encoding = lambda: "utf-8"  # type: ignore[method-assign]
        screen = FullScreen(input=pipe, output=output, mouse=False, guard_s=0.0)
        monkeypatch.setattr(cli_launch, "open_screen", lambda _workdir, boot=None: screen)
        monkeypatch.setattr(cli_app, "build", build_returns_none)
        rc_fs = await cli_launch.run_fullscreen(args, BootstrapState.start(), work)
        assert rc_fs == 2
        replayed = screen.transcript.replay_text()
        assert buffered_notice in replayed
        assert "找不到對話存檔" in replayed


@pytest.mark.asyncio
async def test_fullscreen_startup_chrome_typeahead_and_coalesced_ready_transition() -> None:
    with create_pipe_input() as pipe:
        output = DummyOutput()
        output.get_size = lambda: SimpleNamespace(columns=100, rows=28)  # type: ignore[method-assign]
        output.encoding = lambda: "utf-8"  # type: ignore[method-assign]
        screen = FullScreen(input=pipe, output=output, mouse=False, guard_s=0.0)
        screen.starting_up = True

        # 1. While starting_up with empty input and no status_fn: muted startup prompt and hint.
        assert "啟動中" in _flat(screen._prompt_fragments())
        assert "❯" not in _flat(screen._prompt_fragments())
        assert "啟動中" in _flat(screen._hint_fragments())
        assert "送出" not in _flat(screen._hint_fragments())

        # 2. Early typeahead immediately reveals the ready '❯ ' prompt without dropping characters.
        screen.input_area.text = "/h"
        assert _flat(screen._prompt_fragments()) == "❯ "
        screen.input_area.text = ""
        assert "啟動中" in _flat(screen._prompt_fragments())

        # 3. Real Application loop: suspend_frames() suppresses intermediate frames, then
        #    starting_up=False + flush_now() coalesces into a single ready frame.
        first_drawn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        frames = 0

        def _on_after_render(_app: Any) -> None:
            nonlocal frames
            frames += 1
            if not first_drawn.done():
                first_drawn.set_result(None)

        screen.app.after_render.add_handler(_on_after_render)
        screen_task = asyncio.create_task(screen.run())
        try:
            await asyncio.wait_for(first_drawn, timeout=5.0)
            frames_before_batch = frames

            with screen.suspend_frames():
                screen.status_fn = lambda: Text("閒置 · test-model · ready-bar")
                screen.console.print(Text("Welcome to penna"))
                screen.console.print(Text("已在 settings.json 補上 7 個新設定"))
                screen.starting_up = False
                screen.mark_dirty("status", "footer", "tasks", "transcript")
                await asyncio.sleep(0.05)
                assert frames == frames_before_batch

            screen.flush_now()
            await asyncio.sleep(0.05)
            assert frames == frames_before_batch + 1
            assert _flat(screen._prompt_fragments()) == "❯ "
            assert "送出" in _flat(screen._hint_fragments())
            assert "ready-bar" in _flat(screen._status_fragments())
        finally:
            screen.close()
            await screen_task


@pytest.mark.asyncio
async def test_run_fullscreen_enters_screen_before_build_and_transitions_to_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_fullscreen() starts screen.run() immediately with startup chrome before try_build(), then flips to ready."""
    work = tmp_path / "work"
    work.mkdir()
    agent, cfg = _make_startup_agent(tmp_path, "")

    with create_pipe_input() as pipe:
        output = DummyOutput()
        output.get_size = lambda: SimpleNamespace(columns=100, rows=28)  # type: ignore[method-assign]
        output.encoding = lambda: "utf-8"  # type: ignore[method-assign]
        screen = FullScreen(input=pipe, output=output, mouse=False, guard_s=0.0)

        first_frame_snapshot: dict[str, Any] = {}
        ready_frame_snapshot: dict[str, Any] = {}
        build_saw_first_frame = False

        def _capture_frames(_app: Any) -> None:
            if not first_frame_snapshot:
                first_frame_snapshot["starting_up"] = screen.starting_up
                first_frame_snapshot["prompt"] = _flat(screen._prompt_fragments())
                first_frame_snapshot["hint"] = _flat(screen._hint_fragments())
                return
            if not screen.starting_up and not ready_frame_snapshot:
                ready_frame_snapshot["starting_up"] = screen.starting_up
                ready_frame_snapshot["prompt"] = _flat(screen._prompt_fragments())
                ready_frame_snapshot["hint"] = _flat(screen._hint_fragments())
                ready_frame_snapshot["status"] = _flat(screen._status_fragments())
                ready_frame_snapshot["transcript"] = _strip_ansi(screen.transcript.replay_text())
                screen.close()

        def _fake_try_build(_args: Any, _console: Any) -> tuple[Agent, Config]:
            nonlocal build_saw_first_frame
            build_saw_first_frame = bool(first_frame_snapshot)
            return agent, cfg

        screen.app.after_render.add_handler(_capture_frames)
        monkeypatch.setattr(cli_launch, "open_screen", lambda _workdir, boot=None: screen)
        monkeypatch.setattr(cli_app, "try_build", _fake_try_build)

        args = parse_args(["--trust", "--workdir", str(work)])
        args.restricted = False
        rc = await cli_launch.run_fullscreen(args, BootstrapState.start(), work)

        assert rc == 0
        assert build_saw_first_frame is True
        assert first_frame_snapshot["starting_up"] is True
        assert "啟動中" in first_frame_snapshot["prompt"]
        assert "啟動中" in first_frame_snapshot["hint"]
        assert ready_frame_snapshot, "Expected ready frame after startup completes"
        assert ready_frame_snapshot["starting_up"] is False
        assert "啟動中" not in ready_frame_snapshot["prompt"]
        assert "啟動中" not in ready_frame_snapshot["hint"]
        assert "❯" in ready_frame_snapshot["prompt"]
        assert "送出" in ready_frame_snapshot["hint"]
        assert "Welcome to penna" in ready_frame_snapshot["transcript"]

