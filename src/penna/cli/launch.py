from __future__ import annotations

import os
import sys
import threading
from typing import TYPE_CHECKING

from ..config.primitives import env_raw
from ..context.config import env_bool
from .term import flush_stdio, restore_windows_console, setup_windows_console
from .trust_gate import ensure_workspace_trust

if TYPE_CHECKING:
    import argparse
    from pathlib import Path

    from ..context.config import LoadedEnv
    from .bootstrap import BootstrapState
    from .screen import FullScreen


def wants_fullscreen(args: argparse.Namespace) -> bool:
    if args.prompt is not None:
        return False
    tui = env_bool("AGENT_TUI", True) if args.tui is None else args.tui
    return tui and sys.stdin.isatty() and sys.stdout.isatty()


class _LazyConsole:
    def __init__(self, **options) -> None:
        self._options = options
        self._console = None

    def __getattr__(self, name: str):
        if self._console is None:
            from rich.console import Console
            self._console = Console(**self._options)
        return getattr(self._console, name)


def load_startup_env(restricted: bool) -> LoadedEnv:
    from ..context.config import load_env
    from ..permission.trust import without_project_dotenv

    if restricted:
        with without_project_dotenv():
            return load_env()
    return load_env()


def apply_startup_theme() -> None:
    """/theme 存在 ~/.penna/settings.json 的 config.theme；PENNA_THEME 優先。全螢幕的第一幀之前就要套用，
    所以這裡只用 json 直接讀使用者層的設定檔（load_settings 太重）。"""
    import json

    from ..context.config import penna_home
    from .theme import startup_theme

    saved: object = ""
    try:
        data = json.loads((penna_home() / "settings.json").read_text(encoding="utf-8-sig"))
        block = data.get("config") if isinstance(data, dict) else None
        saved = block.get("theme", "") if isinstance(block, dict) else ""
    except (OSError, RuntimeError, ValueError, RecursionError):
        pass
    startup_theme(saved if isinstance(saved, str) else "")


def open_screen(workdir: Path, boot: BootstrapState | None = None) -> FullScreen:
    from .screen import FullScreen
    return FullScreen(workdir=workdir, defer_completion=True, boot=boot)


def _has_blocking_non_daemon_threads() -> bool:
    main_t = threading.main_thread()
    return any(t is not main_t and t.is_alive() and not t.daemon for t in threading.enumerate())


async def _drain_default_executor(loop, timeout_s: float = 0.1) -> None:
    import asyncio
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        try:
            await loop.shutdown_default_executor(timeout=timeout_s)
        except TypeError:
            try:
                await asyncio.wait_for(loop.shutdown_default_executor(), timeout=timeout_s)
            except TimeoutError:
                pass
        except RuntimeError:
            pass


def _hard_exit(code: int) -> None:
    """繞過 Python atexit 對阻塞中非 daemon 執行緒的等待，確保強制退出在 1.5s 內完成。"""
    flush_stdio()
    os._exit(code)


def _emit_launch_error(args: argparse.Namespace | None, message: str, *, stop_reason: str = "error") -> None:
    if args is not None and getattr(args, "prompt", None) is not None and getattr(args, "output_format", "text") != "text":
        from .render import JsonOutput

        JsonOutput(args.output_format == "stream-json", "").emit_error(message, stop_reason=stop_reason)
        return
    from rich.console import Console
    from rich.text import Text

    Console(highlight=False, stderr=True).print(Text(message, style="red"), soft_wrap=True)


def main(argv: list[str], *, boot: BootstrapState) -> None:
    from .args import parse_args, validate_cli_args

    args: argparse.Namespace | None = None
    try:
        args = parse_args(argv)
        if (arg_err := validate_cli_args(args)) is not None:
            code, msg, stop_reason = arg_err
            _emit_launch_error(args, msg, stop_reason=stop_reason)
            sys.exit(code)
        apply_startup_theme()
        decision = None
        if not (args.subcommand or args.init) and wants_fullscreen(args):
            from pathlib import Path

            setup_windows_console()
            boot.mark("args_parsed")
            target_workdir = Path(args.workdir or env_raw("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
            boot.workdir = target_workdir
            decision = ensure_workspace_trust(target_workdir, _LazyConsole(highlight=False),
                                              explicit_trust=bool(args.trust), interactive=True)
            args.restricted = decision.restricted
            boot.mark("trust_checked")
            loaded = load_startup_env(args.restricted)
            args.dotenv_names, args.dotenv_project_names = loaded.names, loaded.project_dotenv_names
            boot.mark("env_loaded")
            if wants_fullscreen(args):
                import asyncio

                workdir = Path(args.workdir or env_raw("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
                try:
                    rc = asyncio.run(run_fullscreen(args, boot, workdir))
                finally:
                    restore_windows_console()
                if rc == 130:
                    _hard_exit(130)
                sys.exit(rc)
    except KeyboardInterrupt:
        restore_windows_console()
        if _has_blocking_non_daemon_threads():
            _hard_exit(130)
        sys.exit(130)
    except (RuntimeError, OSError) as exc:
        restore_windows_console()
        _emit_launch_error(args, f"啟動失敗：{exc}", stop_reason="error")
        sys.exit(1)
    from .app import main as run_app

    boot.mark("app_imported")
    run_app(argv, boot=boot, args=args, decision=decision)


def _import_app():
    from . import app
    return app


async def run_fullscreen(args: argparse.Namespace, boot: BootstrapState, workdir: Path) -> int:
    import asyncio

    screen = open_screen(workdir, boot=boot)
    loop = asyncio.get_running_loop()
    screen.ui.store.bind(loop)
    boot.mark("screen_opened")
    boot.mark_first_frame(screen.app.after_render)
    drawn: asyncio.Future[None] = loop.create_future()
    screen.app.after_render.add_handler(lambda _app: drawn.done() or drawn.set_result(None))
    main_task = asyncio.current_task()
    startup_aborted = False
    screen_task: asyncio.Task[None] | None = None

    def _abort_startup() -> None:
        nonlocal startup_aborted
        if startup_aborted:
            return
        startup_aborted = True
        if main_task is not None and not main_task.done():
            main_task.cancel()

    async def _start_screen() -> None:
        nonlocal screen_task
        if screen_task is not None:
            return
        screen_task = asyncio.create_task(screen.run())
        await asyncio.wait({drawn, screen_task}, return_when=asyncio.FIRST_COMPLETED)

    screen.on_force_exit = _abort_startup
    rc = 1
    try:
        app = await asyncio.to_thread(_import_app)
        boot.mark("app_imported")
        from .commands import COMMANDS

        screen.set_commands([(c.name, c.desc) for c in COMMANDS])
        console = screen.console
        startup_buf = app._StartupBufferConsole(console)
        try:
            built = await asyncio.to_thread(app.try_build, args, startup_buf)
        except (RuntimeError, OSError) as exc:
            from rich.text import Text

            startup_buf.flush()
            console.print(Text(f"啟動失敗：{exc}", style="red"), soft_wrap=True)
            rc = 1
            return rc
        except BaseException:
            startup_buf.flush()
            raise
        if built is None:
            startup_buf.flush()
            rc = 2
            return rc
        boot.mark("agent_built")
        agent, cfg = built
        from .commands import all_slash_commands
        from .history import make_history

        screen.set_commands(all_slash_commands(agent.services.project))
        screen.set_history(make_history())
        rc = await app.run_session(
            args, boot, console, agent, cfg,
            screen=screen, startup_notices=startup_buf, on_ready_to_render=_start_screen,
        )
        return rc
    except asyncio.CancelledError:
        if not (startup_aborted or screen.forced_exit_requested):
            raise
        if main_task is not None:
            main_task.uncancel()
        rc = 130
        return rc
    finally:
        if screen_task is None:
            if rc != 0 and rc != 130:
                screen.replay()
            screen.close()
        elif startup_aborted or screen.forced_exit_requested or rc == 130:
            screen.restore_terminal_now(replay=True)
            screen.close()
            try:
                async with asyncio.timeout(0.15):
                    await screen_task
            except (TimeoutError, asyncio.CancelledError):
                screen_task.cancel()
            restore_windows_console()
            flush_stdio()
            await _drain_default_executor(asyncio.get_running_loop(), timeout_s=0.1)
            if _has_blocking_non_daemon_threads():
                _hard_exit(130)
        else:
            screen.close()
            await screen_task
