from __future__ import annotations

import asyncio
import os
import sys
from typing import TYPE_CHECKING

from ..context.config import env_bool
from .trust_gate import ensure_workspace_trust

if TYPE_CHECKING:
    import argparse
    from pathlib import Path

    from ..context.config import LoadedEnv
    from .bootstrap import BootstrapState
    from .screen import FullScreen


def setup_windows_console() -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        ctypes.windll.kernel32.SetConsoleCP(65001)
    except (OSError, AttributeError):
        pass
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (OSError, AttributeError):
            pass


def wants_fullscreen(args: argparse.Namespace) -> bool:
    if args.prompt or getattr(args, "web", False):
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


def open_screen(workdir: Path, boot: BootstrapState | None = None) -> FullScreen:
    from .screen import FullScreen
    return FullScreen(workdir=workdir, defer_completion=True, boot=boot)


def main(argv: list[str], *, boot: BootstrapState) -> None:
    from . import parse_args

    try:
        args = parse_args(argv)
        decision = None
        if not (args.subcommand or args.init or args.shortcut) and wants_fullscreen(args):
            from pathlib import Path

            setup_windows_console()
            boot.mark("args_parsed")
            target_workdir = Path(args.workdir or os.environ.get("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
            boot.workdir = target_workdir
            decision = ensure_workspace_trust(target_workdir, _LazyConsole(highlight=False),
                                              explicit_trust=bool(args.trust), interactive=True)
            args.restricted = decision.restricted
            boot.mark("trust_checked")
            loaded = load_startup_env(args.restricted)
            args.dotenv_names, args.dotenv_project_names = loaded.names, loaded.project_dotenv_names
            boot.mark("env_loaded")
            if wants_fullscreen(args):
                workdir = Path(args.workdir or os.environ.get("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
                sys.exit(asyncio.run(run_fullscreen(args, boot, workdir)))
    except KeyboardInterrupt:
        sys.exit(130)
    from .app import main as run_app

    boot.mark("app_imported")
    run_app(argv, boot=boot, args=args, decision=decision)


def _import_app():
    from . import app
    return app


async def run_fullscreen(args: argparse.Namespace, boot: BootstrapState, workdir: Path) -> int:
    screen = open_screen(workdir, boot=boot)
    boot.mark("screen_opened")
    boot.mark_first_frame(screen.app.after_render)
    drawn: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    screen.app.after_render.add_handler(lambda _app: drawn.done() or drawn.set_result(None))
    screen_task = asyncio.create_task(screen.run())
    try:
        await asyncio.wait({drawn, screen_task}, return_when=asyncio.FIRST_COMPLETED)
        if not drawn.done():
            return 1
        app = await asyncio.to_thread(_import_app)
        boot.mark("app_imported")
        from .commands import COMMANDS

        screen.set_commands([(c.name, c.desc) for c in COMMANDS])
        console = screen.console
        built = await asyncio.to_thread(app.try_build, args, console)
        if built is None:
            return 2
        boot.mark("agent_built")
        agent, cfg = built
        from .history import make_history

        screen.set_history(make_history(cfg.history_size))
        return await app.run_session(args, boot, console, agent, cfg, screen=screen)
    finally:
        screen.close()
        await screen_task
