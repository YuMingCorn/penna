"""Fast CLI startup launcher managing early terminal paint, bootstrap, and fullscreen entry."""

from __future__ import annotations

import os
import sys
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from penna.cli.term import flush_stdio, restore_windows_console, setup_windows_console
from penna.config.primitives import (
    env_bool,
    env_raw,
    user_config_dir,
    user_env_path,
)

if TYPE_CHECKING:
    import argparse
    import asyncio
    import threading
    from pathlib import Path
    from types import ModuleType

    from rich.console import Console

    from penna.cli.bootstrap import BootstrapState, EarlyFrameHandoff
    from penna.cli.screen import FullScreen
    from penna.context.config import LoadedEnv


def wants_fullscreen(args: argparse.Namespace) -> bool:
    if args.prompt is not None:
        return False
    tui = env_bool("AGENT_TUI", True) if args.tui is None else args.tui
    return tui and sys.stdin.isatty() and sys.stdout.isatty()


class _LazyConsole:
    def __init__(self, *, highlight: bool = True) -> None:
        self._highlight = highlight
        self._console: Console | None = None

    def _get(self) -> Console:
        if self._console is None:
            from rich.console import Console

            self._console = Console(highlight=self._highlight)
        return self._console

    @property
    def encoding(self) -> str:
        return self._get().encoding

    def print(self, *objects: object, end: str = "\n") -> None:
        self._get().print(*objects, end=end)

    def __getattr__(self, name: str) -> object:
        return getattr(self._get(), name)


def load_startup_env(restricted: bool) -> LoadedEnv:
    from penna.context.config import load_env
    from penna.permission.trust import without_project_dotenv

    if restricted:
        with without_project_dotenv():
            return load_env()
    return load_env()


def _load_bootstrap() -> tuple[type[BootstrapState], type[EarlyFrameHandoff]]:
    from penna.cli.bootstrap import BootstrapState, EarlyFrameHandoff

    return BootstrapState, EarlyFrameHandoff


def run_with_bootstrap(argv: list[str], *, imported_at: float) -> None:
    """Start bootstrap timing, invoke CLI launch, and optionally report startup profile on exit."""
    if argv[:1] == ["update"]:
        from penna.cli.update_cli import run_update_cli

        raise SystemExit(run_update_cli(argv[1:]))
    bootstrap_cls, _ = _load_bootstrap()
    boot = bootstrap_cls.start(imported_at)
    try:
        main(argv, boot=boot)
    finally:
        boot.maybe_report_exit()


def _fast_is_trusted(workdir: Path) -> bool:
    """Fast-path check against trust.json matching TrustStore.is_trusted semantics without importing trust/settings."""
    import json

    from penna.utils.gitroot import project_trust_root

    try:
        data = json.loads((user_config_dir() / "trust.json").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return False
    trusted = data.get("trusted") if isinstance(data, dict) else None
    if not isinstance(trusted, list) or not trusted:
        return False
    trusted_set = {x for x in trusted if isinstance(x, str) and x.strip()}
    if not trusted_set:
        return False
    try:
        norm_work = os.path.normcase(str(workdir.expanduser().resolve())).replace("\\", "/")
        if norm_work in trusted_set:
            return True
        norm_root = os.path.normcase(str(project_trust_root(workdir))).replace("\\", "/")
        return norm_root in trusted_set
    except (OSError, RuntimeError, ValueError):
        return False


def _dotenv_may_set_agent_tui(workdir: Path, restricted: bool) -> bool:
    """Conservatively check if any candidate .env file mentions AGENT_TUI so env loading can safely defer past Frame 1."""
    from pathlib import Path

    candidates: list[Path] = []
    if not restricted:
        try:
            start = workdir.resolve()
            for folder in (start, *start.parents):
                env_file = folder / ".env"
                if env_file.is_file():
                    candidates.append(env_file)
                    break
        except (OSError, RuntimeError, ValueError):
            return True
    try:
        candidates.append(user_env_path())
    except (OSError, RuntimeError, ValueError):
        return True
    try:
        candidates.append(Path(__file__).resolve().parents[1] / ".env")
    except (OSError, RuntimeError, ValueError):
        return True
    for path in candidates:
        try:
            if path.is_file() and b"AGENT_TUI" in path.read_bytes().upper():
                return True
        except OSError:
            return True
    return False


_EARLY_RULE_RGB = "74;44;34"
_EARLY_MUTED_RGB = "168;162;158"


def _stdout_supports_vt() -> bool:
    if sys.platform != "win32":
        return env_raw("TERM").strip().lower() != "dumb"
    try:
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(sys.stdout.fileno())
        mode = ctypes.c_uint32()
        ok = ctypes.windll.kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode))
        return bool(ok and (mode.value & 0x0004))
    except (OSError, ValueError, AttributeError):
        return False


def _emit_early_startup_frame() -> bool:
    """Paint the initial muted alt-screen startup chrome before importing prompt_toolkit/FullScreen."""
    if not _stdout_supports_vt():
        return False
    try:
        size = os.get_terminal_size(sys.stdout.fileno())
        cols, rows = max(20, size.columns), max(6, size.lines)
    except (OSError, ValueError, AttributeError):
        return False
    if env_raw("NO_COLOR"):
        rule_open = muted_open = reset = ""
    else:
        rule_open = f"\x1b[38;2;{_EARLY_RULE_RGB}m"
        muted_open = f"\x1b[38;2;{_EARLY_MUTED_RGB}m"
        reset = "\x1b[0m"
    rule = "─" * cols
    frame = (
        "\x1b[?1049h\x1b[?25l\x1b[2J\x1b[H"
        f"\x1b[{rows - 4};1H{rule_open}{rule}{reset}"
        f"\x1b[{rows - 3};1H{muted_open}· 啟動中… {reset}"
        f"\x1b[{rows - 2};1H{rule_open}{rule}{reset}"
        f"\x1b[{rows - 1};1H{muted_open}  啟動中…{reset}"
    )
    wrote = False
    try:
        sys.stdout.write(frame)
        wrote = True
        sys.stdout.flush()
    except (OSError, ValueError):
        return False
    except BaseException:
        if wrote:
            _leave_early_startup_frame()
        raise
    return True


def _leave_early_startup_frame() -> None:
    import signal

    prev_handler = None
    installed = False
    try:
        prev_handler = signal.getsignal(signal.SIGINT)
        if prev_handler is not None and prev_handler != signal.SIG_IGN:
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            installed = True
    except (ValueError, OSError):
        pass
    try:
        sys.stdout.write("\x1b[?25h\x1b[?1049l")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass
    finally:
        if installed and prev_handler is not None:
            try:
                signal.signal(signal.SIGINT, prev_handler)
            except (ValueError, OSError):
                pass


def open_screen(workdir: Path, boot: BootstrapState | None = None) -> FullScreen:
    from penna.cli.screen import FullScreen

    return FullScreen(workdir=workdir, defer_completion=True, boot=boot)


def _emit_launch_error(args: argparse.Namespace | None, message: str, *, stop_reason: str = "error") -> None:
    if args is not None and getattr(args, "prompt", None) is not None and getattr(args, "output_format", "text") != "text":
        from penna.cli.render import JsonOutput

        JsonOutput(args.output_format == "stream-json", "").emit_error(message, stop_reason=stop_reason)
        return
    from rich.console import Console
    from rich.text import Text

    Console(highlight=False, stderr=True).print(Text(message, style="red"), soft_wrap=True)


def _lifecycle_ops() -> tuple[
    Callable[[asyncio.AbstractEventLoop, float], Awaitable[None]],
    Callable[[int], None],
    Callable[[], bool],
]:
    from penna.cli.lifecycle import (
        drain_default_executor,
        hard_exit,
        has_blocking_non_daemon_threads,
    )

    return drain_default_executor, hard_exit, has_blocking_non_daemon_threads


def _exit_interrupted(*, force: bool = False) -> None:
    import signal

    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    except (ValueError, OSError):
        pass
    _, hard_exit, has_blocking = _lifecycle_ops()

    if force or has_blocking():
        hard_exit(130)
    sys.exit(130)


def _start_asyncio_runner_deferring_sigint() -> asyncio.Runner:
    """Import asyncio and initialize its event loop while deferring SIGINT.

    Prevents the Windows Python 3.11 ssl import TypeError and half-constructed
    ProactorEventLoop._ssock AttributeError during GC if Ctrl+C hits early startup.
    """
    import signal

    interrupted = False
    prev_handler = None
    installed = False
    try:
        prev_handler = signal.getsignal(signal.SIGINT)
        if prev_handler is not None and prev_handler != signal.SIG_IGN:

            def _defer_sigint(_signum: int, _frame: object) -> None:
                nonlocal interrupted
                interrupted = True

            signal.signal(signal.SIGINT, _defer_sigint)
            installed = True
    except (ValueError, OSError):
        pass
    runner: asyncio.Runner | None = None
    ready = False
    try:
        import asyncio

        created = asyncio.Runner()
        runner = created
        created.get_loop()
        ready = True
    finally:
        try:
            if (not ready or interrupted) and runner is not None:
                runner.close()
        finally:
            if installed and prev_handler is not None:
                signal.signal(signal.SIGINT, prev_handler)
    if interrupted:
        raise KeyboardInterrupt
    return created


def main(argv: list[str], *, boot: BootstrapState) -> None:
    from penna.cli.args import default_args, parse_args, validate_cli_args

    _, early_handoff_cls = _load_bootstrap()

    args: argparse.Namespace | None = None
    try:
        if argv == [] or argv == ["--trust"]:
            args = default_args(trust=(argv == ["--trust"]))
        else:
            args = parse_args(argv)
        if (arg_err := validate_cli_args(args)) is not None:
            code, msg, stop_reason = arg_err
            _emit_launch_error(args, msg, stop_reason=stop_reason)
            sys.exit(code)
        decision = None
        if not (args.subcommand or args.init) and wants_fullscreen(args):
            from pathlib import Path

            setup_windows_console()
            boot.mark("args_parsed")
            is_remote = bool(getattr(args, "ssh", None))
            if is_remote:
                target_workdir = Path.cwd()
                args.restricted = True
                boot.mark("trust_checked")
                defer_env = (
                    args.tui is None
                    and not env_raw("AGENT_TUI").strip()
                    and not _dotenv_may_set_agent_tui(target_workdir, True)
                )
            else:
                target_workdir = Path(args.workdir or env_raw("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
                boot.workdir = target_workdir
                env_trust = env_raw("AGENT_TRUST").strip().lower() in ("1", "true", "yes", "on")
                if bool(args.trust) or env_trust or _fast_is_trusted(target_workdir):
                    args.restricted = False
                else:
                    from penna.cli.trust_gate import ensure_workspace_trust

                    decision = ensure_workspace_trust(target_workdir, _LazyConsole(highlight=False),
                                                      explicit_trust=False, interactive=True)
                    args.restricted = decision.restricted
                boot.mark("trust_checked")
                defer_env = (
                    args.tui is None
                    and not env_raw("AGENT_TUI").strip()
                    and not _dotenv_may_set_agent_tui(target_workdir, args.restricted)
                )
            loaded_env: LoadedEnv | None = None
            if not defer_env:
                loaded_env = load_startup_env(args.restricted)
                args.dotenv_names, args.dotenv_project_names = loaded_env.names, loaded_env.project_dotenv_names
                boot.mark("env_loaded")
            if wants_fullscreen(args):
                handoff = early_handoff_cls()
                early_alt = False
                try:
                    early_alt = _emit_early_startup_frame()
                    if early_alt:
                        boot.mark("early_frame")
                    workdir = target_workdir
                    with _start_asyncio_runner_deferring_sigint() as runner:
                        coro = run_fullscreen(
                            args,
                            boot,
                            workdir,
                            defer_env=defer_env,
                            loaded_env=loaded_env,
                            early_handoff=handoff,
                        )
                        try:
                            rc = runner.run(coro)
                        finally:
                            coro.close()
                finally:
                    if early_alt and not handoff.handed_off:
                        _leave_early_startup_frame()
                    restore_windows_console()
                if rc == 130:
                    _exit_interrupted(force=True)
                sys.exit(rc)
    except KeyboardInterrupt:
        restore_windows_console()
        _exit_interrupted()
    except (RuntimeError, OSError) as exc:
        restore_windows_console()
        _emit_launch_error(args, f"啟動失敗：{exc}", stop_reason="error")
        sys.exit(1)
    from penna.cli.app import main as run_app

    boot.mark("app_imported")
    run_app(argv, boot=boot, args=args, decision=decision)


_IMPORT_LOCK: threading.Lock | None = None


def _ensure_import_lock() -> threading.Lock:
    """Return the shared lock serializing background startup imports to prevent _ModuleLock deadlocks."""
    global _IMPORT_LOCK
    if _IMPORT_LOCK is None:
        import threading

        _IMPORT_LOCK = threading.Lock()
    return _IMPORT_LOCK


def _import_app() -> ModuleType:
    with _ensure_import_lock():
        import penna.cli.app as app_mod
    return app_mod


def _preload_module(name: str) -> None:
    import importlib

    with _ensure_import_lock():
        mod = importlib.import_module(name)
        if name == "penna.cli.commands":
            loader = getattr(mod, "_ensure_commands_loaded", None)
            if callable(loader):
                loader()


def _load_commands_list() -> list[tuple[str, str]]:
    with _ensure_import_lock():
        from penna.cli.commands import COMMANDS

    return [(c.name, c.desc) for c in COMMANDS]


def _run_background_temp_sweep(app_mod: ModuleType) -> None:
    import logging

    try:
        sweep_fn = app_mod._attr("sweep_stale_temp_artifacts")
        if callable(sweep_fn):
            sweep_fn()
    except OSError as exc:
        logging.getLogger(__name__).debug("background stale temp sweep failed: %s", exc)


# Avoid preloading penna.runtime.agent.agent concurrently with penna.cli.commands:
# registry.py imports penna.runtime.agent.defs, which collides on _ModuleLock('penna.runtime.agent').
_BACKGROUND_PRELOAD_MODULES = (
    "penna.cli.commands",
    "penna.cli.interactive",
    "penna.context.memory.store",
)


class _StartupSigintGuard:
    """Routes startup SIGINT signals into a one-shot asyncio task cancellation."""

    def __init__(self, loop: asyncio.AbstractEventLoop, main_task: asyncio.Task[object] | None) -> None:
        import signal
        import threading

        self._loop = loop
        self._main_task = main_task
        self.aborted = False
        self._cancel_sent = False
        self._active = True
        self._installed = False
        self._prev = None
        if threading.current_thread() is threading.main_thread():
            try:
                prev = signal.getsignal(signal.SIGINT)
                if prev is not None and prev != signal.SIG_IGN:
                    self._prev = prev
                    signal.signal(signal.SIGINT, self._on_sigint)
                    self._installed = True
            except (ValueError, OSError):
                pass

    def abort(self) -> None:
        self.aborted = True
        if self._cancel_sent:
            return
        self._cancel_sent = True
        if self._main_task is not None and not self._main_task.done():
            self._main_task.cancel()

    def _abort_from_sigint(self) -> None:
        if not self._active:
            return
        self.abort()

    def _on_sigint(self, _signum: int, _frame: object) -> None:
        self.aborted = True
        try:
            self._loop.call_soon_threadsafe(self._abort_from_sigint)
        except RuntimeError:
            pass

    def restore(self) -> None:
        import signal

        self._active = False
        if not self._installed:
            return
        self._installed = False
        if self._prev is not None:
            try:
                signal.signal(signal.SIGINT, self._prev)
            except (ValueError, OSError):
                pass


def _release_early_handoff(early_handoff: EarlyFrameHandoff | None) -> None:
    if early_handoff is not None and not early_handoff.handed_off:
        _leave_early_startup_frame()
        early_handoff.mark_handed_off()


async def run_fullscreen(
    args: argparse.Namespace,
    boot: BootstrapState,
    workdir: Path,
    *,
    defer_env: bool = False,
    loaded_env: LoadedEnv | None = None,
    early_handoff: EarlyFrameHandoff | None = None,
) -> int:
    import asyncio
    import threading

    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    sigint_guard = _StartupSigintGuard(loop, main_task)
    try:
        screen = open_screen(workdir, boot=boot)
        screen.starting_up = True
        screen.ui.store.bind(loop)
        boot.mark("screen_opened")
        boot.mark_first_frame(screen.app.after_render)
        drawn: asyncio.Future[None] = loop.create_future()

        def _on_first_render(_app: object) -> None:
            if early_handoff is not None:
                early_handoff.mark_handed_off()
            if not drawn.done():
                drawn.set_result(None)

        screen.app.after_render.add_handler(_on_first_render)
        screen_task: asyncio.Task[None] | None = None
        preload_tasks: list[asyncio.Task[None]] = []
        screen.on_force_exit = sigint_guard.abort
        rc = 1
        try:
            if sigint_guard.aborted:
                rc = 130
                return rc
            screen_task = asyncio.create_task(screen.run())
            await asyncio.wait({drawn, screen_task}, return_when=asyncio.FIRST_COMPLETED)
            if defer_env and loaded_env is None:
                loaded_env = load_startup_env(args.restricted)
                args.dotenv_names, args.dotenv_project_names = loaded_env.names, loaded_env.project_dotenv_names
                boot.mark("env_loaded")
            _ensure_import_lock()
            app_task = asyncio.create_task(asyncio.to_thread(_import_app))
            preload_tasks = [
                asyncio.create_task(asyncio.to_thread(_preload_module, mod_name))
                for mod_name in _BACKGROUND_PRELOAD_MODULES
            ]
            app = await app_task
            boot.mark("app_imported")
            if preload_tasks:
                await asyncio.gather(*preload_tasks, return_exceptions=True)
                preload_tasks = []
            threading.Thread(
                target=_run_background_temp_sweep,
                args=(app,),
                name="penna-temp-sweep",
                daemon=True,
            ).start()
            remote = None
            remote_instructions: list[object] = []
            if getattr(args, "ssh", None):
                screen.is_remote = True
            screen.set_commands(await asyncio.to_thread(_load_commands_list))
            console = screen.console
            startup_buf = app._StartupBufferConsole(console)
            if getattr(args, "ssh", None):
                try:
                    remote, remote_instructions = await app.connect_remote_target(args)
                except (RuntimeError, ValueError, OSError) as exc:
                    from rich.text import Text

                    startup_buf.flush()
                    console.print(Text(f"SSH 連線失敗：{exc}", style="red"), soft_wrap=True)
                    rc = 1
                    return rc
                trust_decision = app._attr("ensure_remote_workspace_trust")(
                    remote.canonical_uri,
                    console,
                    explicit_trust=bool(args.trust),
                    interactive=False,
                )
                args.restricted = trust_decision.restricted
            try:
                build_kwargs: dict[str, object] = {}
                if loaded_env is not None:
                    build_kwargs["loaded_env"] = loaded_env
                if remote is not None:
                    build_kwargs["remote"] = remote
                    build_kwargs["remote_instructions"] = remote_instructions
                built = await asyncio.to_thread(app.try_build, args, startup_buf, **build_kwargs)
            except (RuntimeError, OSError) as exc:
                from rich.text import Text

                if remote is not None:
                    await remote.aclose()
                startup_buf.flush()
                console.print(Text(f"啟動失敗：{exc}", style="red"), soft_wrap=True)
                rc = 1
                return rc
            except BaseException:
                if remote is not None:
                    await remote.aclose()
                startup_buf.flush()
                raise
            if built is None:
                if remote is not None:
                    await remote.aclose()
                startup_buf.flush()
                rc = 2
                return rc
            boot.mark("agent_built")
            agent, cfg = built
            from penna.cli.commands import all_slash_commands
            from penna.cli.history import make_history

            screen.set_commands(all_slash_commands(agent.services.project))
            screen.set_history(make_history())
            sigint_guard.restore()
            if sigint_guard.aborted:
                rc = 130
                return rc
            rc = int(await app.run_session(
                args, boot, console, agent, cfg,
                screen=screen, startup_notices=startup_buf,
            ))
            return rc
        except asyncio.CancelledError:
            if not (sigint_guard.aborted or screen.forced_exit_requested):
                raise
            if main_task is not None:
                main_task.uncancel()
            rc = 130
            return rc
        finally:
            sigint_guard.restore()
            interrupted = sigint_guard.aborted or screen.forced_exit_requested or rc == 130
            if preload_tasks and not interrupted:
                await asyncio.gather(*preload_tasks, return_exceptions=True)
            if screen_task is None:
                if interrupted:
                    _release_early_handoff(early_handoff)
                if rc not in (0, 130):
                    screen.replay()
                screen.close()
            elif interrupted:
                _release_early_handoff(early_handoff)
                screen.restore_terminal_now(replay=True)
                screen.close()
                try:
                    async with asyncio.timeout(0.15):
                        await screen_task
                except (TimeoutError, asyncio.CancelledError):
                    screen_task.cancel()
                restore_windows_console()
                flush_stdio()
                drain_default_executor, hard_exit, has_blocking = _lifecycle_ops()

                await drain_default_executor(loop, 0.1)
                if has_blocking():
                    hard_exit(130)
            else:
                screen.close()
                await screen_task
    finally:
        sigint_guard.restore()
