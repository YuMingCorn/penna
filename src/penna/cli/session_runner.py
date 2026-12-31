"""CLI session execution runner extracted from the cli.app composition root."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from rich.console import Console
from rich.text import Text

from penna import __version__
from penna.cli.args import parse_args, validate_cli_args
from penna.cli.bootstrap import BootstrapState
from penna.cli.commands import App, dispatch
from penna.cli.interactive import (
    build_session_renderer,
    create_session_router,
    prepare_startup_memory,
    print_startup_banner,
    restore_recovered_inbox,
    run_interactive_loop,
    setup_interactive_ui,
    start_mcp_and_notices,
    wire_interactive_session,
)
from penna.cli.lifecycle import (
    RequestInterrupter,
    ShutdownMode,
    ShutdownState,
    teardown_session,
)
from penna.cli.print_mode import (
    PRINT_STDIN_MAX_CHARS,
    compose_print_prompt,
    read_piped_stdin,
    run_init,
    run_print_mode,
)
from penna.cli.render import diagnostic_warning
from penna.cli.trust_gate import ensure_remote_workspace_trust, ensure_workspace_trust
from penna.cli.views import project_shell_rows, single_slot_notice, window_warnings
from penna.config.primitives import env_raw, user_config_dir
from penna.utils import events as ev

if TYPE_CHECKING:
    from penna.cli.input_layer import InputRouter
    from penna.cli.render import JsonOutput, Renderer
    from penna.cli.screen.fullscreen import FullScreen
    from penna.context.config import Config
    from penna.context.project import InstructionFile
    from penna.model.client import ModelClient
    from penna.permission.trust import TrustDecision
    from penna.runtime.agent.agent import Agent
    from penna.tools.remote import RemoteWorkspace
    from penna.trace.recorder import Trace

_read_piped_stdin = read_piped_stdin

__all__ = [
    "PRINT_STDIN_MAX_CHARS",
    "SessionHost",
    "SessionRunState",
    "StartupBufferProto",
    "amain_impl",
    "compose_print_prompt",
    "init_session_run_state",
    "prepare_main",
    "read_piped_stdin",
    "run_init",
    "run_print_mode",
    "run_session_body",
    "setup_interactive_ui_impl",
    "teardown_session_run",
]


class StartupBufferProto(Protocol):
    def print(self, *args: object, **kwargs: object) -> None: ...
    def flush(self) -> None: ...


_SetupUiResult = tuple[Callable[[], None], Callable[[], None], Callable[[], None]]


class SessionHost(Protocol):
    """Composition-root callbacks supplied by penna.cli.app (preserves monkeypatching)."""

    def print_errors(self, console: Console, errors: Sequence[str], label: str = "設定檔讀取失敗") -> None: ...
    def setup_console(self) -> None: ...
    def emit_cli_error(
        self,
        args: argparse.Namespace | None,
        console: Console | None,
        message: str,
        *,
        stop_reason: str = "error",
    ) -> None: ...
    def try_plugin_subcommand(self, args: argparse.Namespace, boot: BootstrapState, console: Console) -> int | None: ...
    def try_config_subcommand(self, args: argparse.Namespace, boot: BootstrapState, console: Console) -> int | None: ...
    def connect_remote_target(
        self,
        args: argparse.Namespace,
    ) -> Awaitable[tuple[RemoteWorkspace, list[InstructionFile]]]: ...
    def make_startup_buffer(self, console: Console) -> StartupBufferProto: ...
    def try_build(
        self,
        args: argparse.Namespace,
        console: Console | StartupBufferProto,
        *,
        remote: RemoteWorkspace | None = None,
        remote_instructions: Sequence[InstructionFile] = (),
    ) -> tuple[Agent, Config] | None: ...
    def start_sandbox_proxy(self, agent: Agent) -> Awaitable[object]: ...
    def prepare_main(
        self,
        argv: Sequence[str] | None = None,
        *,
        boot: BootstrapState | None = None,
        args: argparse.Namespace | None = None,
        decision: TrustDecision | None = None,
    ) -> int | tuple[argparse.Namespace, BootstrapState, Console]: ...
    def run_init(self, args: argparse.Namespace, console: Console) -> int: ...
    def run_session(
        self,
        args: argparse.Namespace,
        boot: BootstrapState,
        console: Console,
        agent: Agent,
        cfg: Config,
        *,
        screen: FullScreen | None = None,
        startup_notices: StartupBufferProto | None = None,
    ) -> Awaitable[int]: ...
    def run_print_mode(
        self,
        args: argparse.Namespace,
        console: Console,
        agent: Agent,
        cfg: Config,
        out: Renderer | JsonOutput,
        *,
        json_out: bool,
    ) -> Awaitable[int]: ...
    def settle_other_nodes(self, agent: Agent) -> Awaitable[None]: ...
    def probe_print_mode_lead(self, agent: Agent, lead: ModelClient) -> Awaitable[None]: ...
    def apply_slot_memory_policy(
        self,
        agent: Agent,
        cfg: Config,
        *,
        force_warn: bool = False,
        allow_memory_extraction: bool = True,
    ) -> str | None: ...
    def schedule_startup_memory_consolidation(
        self,
        proj_store: object,
        pool: object,
        *,
        workspace_root: Path,
        session: object = None,
    ) -> asyncio.Task[None]: ...
    def cycle_permission_mode(self, agent: Agent, *, console: Console | None = None) -> str: ...
    def make_permission_prompt(
        self,
        console: Console,
        renderer: Renderer,
        router: object,
        lock: asyncio.Lock | None = None,
        *,
        interrupt_on_cancel: bool = True,
        workdir: Path | None = None,
        defer_when_drafting: bool = False,
    ) -> object: ...
    def make_background_permission_handler(self, can_use_tool: object) -> object: ...
    def make_user_asker(self, renderer: Renderer, router: object, lock: asyncio.Lock) -> object: ...
    def setup_interactive_ui(
        self,
        app: App,
        console: Console,
        cfg: Config,
        renderer: Renderer,
        screen: FullScreen | None,
        interrupter: RequestInterrupter,
        loop: asyncio.AbstractEventLoop,
        unsub_ui_listeners: list[Callable[[], None]],
    ) -> Awaitable[_SetupUiResult]: ...
    def get_input_router_cls(self) -> type[InputRouter]: ...
    def get_renderer_cls(self) -> type[Renderer]: ...


@dataclass
class SessionRunState:
    """Mutable handles tracked across run_session so teardown always cleans up."""

    state: ShutdownState
    console: Console
    agent: Agent
    renderer: Renderer
    out: Renderer | JsonOutput
    interrupter: RequestInterrupter
    loop: asyncio.AbstractEventLoop
    trace: Trace | None
    print_mode: bool
    interactive_tty: bool
    startup_notices: StartupBufferProto | None
    app: App | None = None
    router: InputRouter | None = None
    consolidation_task: asyncio.Task[None] | None = None
    probe_task: asyncio.Task[None] | None = None
    unsub_ui_listeners: list[Callable[[], None]] = field(default_factory=list)


def prepare_main(
    argv: Sequence[str] | None = None,
    *,
    boot: BootstrapState | None = None,
    args: argparse.Namespace | None = None,
    decision: TrustDecision | None = None,
    host: SessionHost,
) -> int | tuple[argparse.Namespace, BootstrapState, Console]:
    """Parse arguments, verify trust boundaries, and short-circuit init or fast subcommands."""
    boot = boot if boot is not None else BootstrapState.start()
    args = args if args is not None else parse_args(list(argv) if argv is not None else None)
    host.setup_console()
    print_mode = args.prompt is not None
    console = Console(highlight=False, stderr=print_mode)
    if (arg_err := validate_cli_args(args)) is not None:
        code, msg, stop_reason = arg_err
        host.emit_cli_error(args, console, msg, stop_reason=stop_reason)
        return code
    if decision is None:
        boot.mark("args_parsed")
    try:
        cfg_dir = user_config_dir()
        if cfg_dir.exists() and not cfg_dir.is_dir():
            raise FileExistsError(f"PENNA_HOME 必須是資料夾，不能是檔案：{cfg_dir}")
        if args.init:
            return host.run_init(args, console)
        if getattr(args, "ssh", None):
            args.restricted = True
            return args, boot, console
        if args.subcommand:
            plugin_rc = host.try_plugin_subcommand(args, boot, console)
            if plugin_rc is not None:
                return plugin_rc
        target_workdir = Path(args.workdir or env_raw("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
        non_interactive = print_mode or not sys.stdin.isatty()
        boot.workdir = target_workdir
        if decision is None:
            decision = ensure_workspace_trust(
                target_workdir,
                Console(highlight=False, stderr=True) if non_interactive else console,
                explicit_trust=bool(args.trust),
                interactive=not non_interactive,
            )
            boot.mark("trust_checked")
        args.restricted = decision.restricted
        if args.subcommand:
            fast_rc = host.try_config_subcommand(args, boot, console)
            if fast_rc is not None:
                return fast_rc
    except (RuntimeError, OSError) as exc:
        host.emit_cli_error(args, console, f"啟動失敗：{exc}", stop_reason="error")
        return 1
    return args, boot, console


async def amain_impl(
    argv: Sequence[str] | None = None,
    *,
    boot: BootstrapState | None = None,
    args: argparse.Namespace | None = None,
    decision: TrustDecision | None = None,
    host: SessionHost,
) -> int:
    """Run CLI preparation, remote SSH connect, Agent build, subcommand dispatch, or session loop."""
    prepared = host.prepare_main(argv, boot=boot, args=args, decision=decision)
    if isinstance(prepared, int):
        return prepared
    args, boot, console = prepared
    remote: RemoteWorkspace | None = None
    remote_instructions: list[InstructionFile] = []
    if getattr(args, "ssh", None):
        try:
            remote, remote_instructions = await host.connect_remote_target(args)
        except (RuntimeError, ValueError, OSError) as exc:
            host.emit_cli_error(args, console, f"SSH 連線失敗：{exc}", stop_reason="error")
            return 1
    interactive = not args.prompt and not args.subcommand
    startup_buf = host.make_startup_buffer(console) if interactive else None
    built: tuple[Agent, Config] | None = None
    try:
        if remote is not None:
            non_interactive = (args.prompt is not None) or not sys.stdin.isatty()
            trust_decision = ensure_remote_workspace_trust(
                remote.canonical_uri,
                Console(highlight=False, stderr=True) if non_interactive else console,
                explicit_trust=bool(args.trust),
                interactive=not non_interactive,
            )
            args.restricted = trust_decision.restricted
            boot.mark("trust_checked")
        build_target: Console | StartupBufferProto = startup_buf if startup_buf is not None else console
        built = host.try_build(
            args,
            build_target,
            remote=remote,
            remote_instructions=remote_instructions,
        )
    except (RuntimeError, OSError) as exc:
        host.emit_cli_error(args, console, f"啟動失敗：{exc}", stop_reason="error")
        return 1
    finally:
        if built is None:
            if remote is not None:
                await remote.aclose()
            if startup_buf is not None:
                startup_buf.flush()
    if built is None:
        return 2
    agent, cfg = built
    boot.mark("agent_built")
    if args.subcommand:
        return await _run_subcommand(args, console, agent, cfg, host=host)
    return await host.run_session(args, boot, console, agent, cfg, startup_notices=startup_buf)


async def _run_subcommand(
    args: argparse.Namespace,
    console: Console,
    agent: Agent,
    cfg: Config,
    *,
    host: SessionHost,
) -> int:
    agent.scope.session.persist = False
    sub_remote = getattr(agent.services, "remote", None)
    app = App(
        console=console,
        agent=agent,
        renderer=host.get_renderer_cls()(
            console,
            workdir=None if sub_remote is not None else cfg.workdir,
            is_remote=sub_remote is not None,
            remote_cwd=sub_remote.cwd if sub_remote is not None else None,
            show_turn_telemetry=cfg.show_turn_telemetry,
            thinking_display=cfg.thinking_display,
        ),
        cfg=cfg,
    )
    try:
        if sub_remote is None:
            await host.start_sandbox_proxy(agent)
        return 1 if (await dispatch(args.subcommand, app)).error else 0
    finally:
        agent.discard_sidecar("shutdown")
        await agent.services.aclose()


async def setup_interactive_ui_impl(
    app: App,
    console: Console,
    cfg: Config,
    renderer: Renderer,
    screen: FullScreen | None,
    interrupter: RequestInterrupter,
    loop: asyncio.AbstractEventLoop,
    unsub_ui_listeners: list[Callable[[], None]],
) -> _SetupUiResult:
    """Wire interactive UI callbacks with the default project_shell_rows projection."""
    return await setup_interactive_ui(
        app,
        console,
        cfg,
        renderer,
        screen,
        interrupter,
        loop,
        unsub_ui_listeners,
        project_shell_rows_fn=project_shell_rows,
    )


def init_session_run_state(
    args: argparse.Namespace,
    boot: BootstrapState,
    console: Console,
    agent: Agent,
    cfg: Config,
    *,
    screen: FullScreen | None,
    startup_notices: StartupBufferProto | None,
    host: SessionHost,
) -> SessionRunState:
    """Create renderer, router, interrupter, and shutdown state for a CLI session."""
    print_mode = args.prompt is not None
    json_out = print_mode and args.output_format != "text"
    renderer, out = build_session_renderer(
        console,
        agent,
        cfg,
        screen,
        renderer_cls=host.get_renderer_cls(),
        print_mode=print_mode,
        json_out=json_out,
        stream_json=args.output_format == "stream-json",
        session_id=agent.scope.session.id,
    )
    interrupter = RequestInterrupter()
    router_cls = host.get_input_router_cls()
    router: InputRouter | None = (
        create_session_router(console, agent, router_cls=router_cls, screen=screen, interrupter=interrupter)
        if screen is not None
        else None
    )
    trace = agent.scope.session.trace
    if trace is not None:
        boot.flush_to(trace)
        trace.sample_resources(
            active_children=agent.services.jobs.live_count(),
            active_tasks=agent.services.background_tasks.live_count(),
            phase="startup",
        )
    state = ShutdownState()
    main_task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    interactive_tty = screen is not None or sys.stdin.isatty()

    def _request_forced_exit(*, from_screen: bool = False) -> None:
        state.mode = ShutdownMode.FORCED_CTRL_C
        state.exit_code = 130
        interrupter.quit_requested = True
        interrupter.forced_exit = True
        if state.in_shutdown:
            if state.normal_end_task is not None and not state.normal_end_task.done():
                state.normal_end_task.cancel()
            return
        if from_screen and router is not None and getattr(router, "has_waiters", False):
            return
        if not state.main_cancel_sent and main_task is not None and not main_task.done():
            state.main_cancel_sent = True
            main_task.cancel()

    if screen is not None:
        screen.starting_up = True
        screen.on_force_exit = lambda: _request_forced_exit(from_screen=True)
    if main_task is not None:
        interrupter.serve(loop, main_task, on_quit=lambda: _request_forced_exit(from_screen=False))
    agent.services.set_background_event_sink(out.handle)
    return SessionRunState(
        state=state,
        console=console,
        agent=agent,
        renderer=renderer,
        out=out,
        interrupter=interrupter,
        loop=loop,
        trace=trace,
        print_mode=print_mode,
        interactive_tty=interactive_tty,
        startup_notices=startup_notices,
        router=router,
    )


def _attach_slot_memory_listener(
    agent: Agent,
    cfg: Config,
    console: Console,
    state: ShutdownState,
    interrupter: RequestInterrupter,
    emitted_flag: list[bool],
    *,
    host: SessionHost,
) -> None:
    pool_obj = getattr(getattr(agent, "services", None), "model_pool", None)
    if pool_obj is None or not hasattr(pool_obj, "add_slot_listener"):
        return

    def _on_slots_changed() -> None:
        if state.in_shutdown or interrupter.quit_requested:
            return
        warn = host.apply_slot_memory_policy(agent, cfg, force_warn=False)
        if warn and not emitted_flag[0]:
            emitted_flag[0] = True
            console.print(diagnostic_warning(warn, console=console), soft_wrap=True)

    pool_obj.add_slot_listener(_on_slots_changed)


async def run_session_body(
    args: argparse.Namespace,
    boot: BootstrapState,
    cfg: Config,
    ctx: SessionRunState,
    *,
    screen: FullScreen | None,
    host: SessionHost,
) -> int:
    """Run remote diagnostics, model probes, print mode, or interactive TUI loop for a session."""
    console = ctx.console
    agent = ctx.agent
    out = ctx.out
    state = ctx.state
    interrupter = ctx.interrupter
    trace = ctx.trace
    print_mode = ctx.print_mode
    json_out = print_mode and args.output_format != "text"

    if screen is not None and screen.forced_exit_requested:
        state.mode = ShutdownMode.FORCED_CTRL_C
        state.exit_code = 130
        return 130
    remote = getattr(agent.services, "remote", None)
    if remote is not None:
        remote.set_diagnostic_callback(
            lambda msg: agent.services.emit_background_event(ev.Notice(text=msg))
        )
    else:
        await host.start_sandbox_proxy(agent)
    lead = agent.lead_model
    if print_mode:
        if lead is not None:
            await host.probe_print_mode_lead(agent, lead)
        return await host.run_print_mode(args, console, agent, cfg, out, json_out=json_out)

    if lead is not None and agent.scope.model is None:
        agent.scope.model = lead
    emitted_window_notes: set[str] = set()
    emitted_slot_memory_warning = [False]
    probe_wait_done = False
    banner_ready = asyncio.Event()

    async def _probe_models_bg() -> None:
        if lead is None:
            return
        resolve_fn = getattr(lead, "resolve_name", None)
        probe_fn = getattr(lead, "probe_context_window", None)
        coros: list[Awaitable[object]] = [host.settle_other_nodes(agent)]
        if callable(resolve_fn):
            res = resolve_fn()
            if isinstance(res, Awaitable):
                coros.insert(0, res)
        if callable(probe_fn):
            res = probe_fn()
            if isinstance(res, Awaitable):
                coros.insert(1, res)
        try:
            results = await asyncio.gather(*coros, return_exceptions=True)
            for res in results:
                if isinstance(res, asyncio.CancelledError):
                    raise res
                if isinstance(res, Exception) and trace is not None:
                    trace.record_error(res, component="cli", operation="probe_models_bg", fatal=False)
            if state.in_shutdown or interrupter.quit_requested or not probe_wait_done:
                return
            await banner_ready.wait()
            if state.in_shutdown or interrupter.quit_requested:
                return
            slot_warn = host.apply_slot_memory_policy(agent, cfg, force_warn=True)
            if slot_warn and not emitted_slot_memory_warning[0]:
                emitted_slot_memory_warning[0] = True
                console.print(diagnostic_warning(slot_warn, console=console), soft_wrap=True)
            if screen is not None:
                screen.invalidate_status()
                if hasattr(screen, "mark_dirty"):
                    screen.mark_dirty("status", "transcript")
                for note in window_warnings(agent):
                    if note not in emitted_window_notes:
                        emitted_window_notes.add(note)
                        console.print(diagnostic_warning(note, console=console), soft_wrap=True)
        except asyncio.CancelledError:
            raise
        except (OSError, TimeoutError, RuntimeError, ValueError) as exc:
            if trace is not None:
                trace.record_error(exc, component="cli", operation="probe_models_bg", fatal=False)

    if lead is not None:
        ctx.probe_task = asyncio.create_task(_probe_models_bg())
        try:
            await asyncio.wait_for(asyncio.shield(ctx.probe_task), timeout=0.5)
        except asyncio.TimeoutError:
            pass
    probe_wait_done = True

    name = (lead.name or cfg.model or "") if lead is not None else ""
    raw_window_notes = list(window_warnings(agent))
    if ctx.probe_task is not None and not ctx.probe_task.done():
        startup_window_notes = [n for n in raw_window_notes if "尚未探測" not in n]
    else:
        startup_window_notes = raw_window_notes
    emitted_window_notes.update(startup_window_notes)
    startup_slot_note = single_slot_notice(agent)
    session = agent.scope.session
    if getattr(session, "persist", False) or getattr(session, "controller_read_only", False):
        acq_ctrl = getattr(session, "acquire_controller", None)
        if getattr(session, "controller_lease", None) is None and callable(acq_ctrl):
            acq_ctrl("cli")
    startup_hook_events = await agent.begin_session("resume" if session.messages else "startup")
    ctx.consolidation_task = prepare_startup_memory(
        agent,
        cfg,
        schedule_consolidation_fn=host.schedule_startup_memory_consolidation,
    )
    startup_slot_memory_warn = host.apply_slot_memory_policy(agent, cfg, force_warn=False)
    emitted_slot_memory_warning[0] = bool(startup_slot_memory_warn)
    if startup_slot_memory_warn:
        startup_window_notes.append(startup_slot_memory_warn)
    _attach_slot_memory_listener(agent, cfg, console, state, interrupter, emitted_slot_memory_warning, host=host)
    if ctx.router is None:
        ctx.router = create_session_router(console, agent, router_cls=host.get_input_router_cls())
    app, can_use_tool = wire_interactive_session(
        console,
        agent,
        cfg,
        ctx.renderer,
        ctx.router,
        interrupter,
        screen=screen,
        make_permission_prompt_fn=host.make_permission_prompt,
        make_bg_handler_fn=host.make_background_permission_handler,
        make_user_asker_fn=host.make_user_asker,
        cycle_mode_fn=host.cycle_permission_mode,
    )
    ctx.app = app
    attach_ui_callbacks: Callable[[], None] | None = None
    invalidate_tasks: Callable[[], None] | None = None
    mark_tasks_turn_boundary: Callable[[], None] | None = None
    if ctx.interactive_tty:
        attach_ui_callbacks, invalidate_tasks, mark_tasks_turn_boundary = await host.setup_interactive_ui(
            app,
            console,
            cfg,
            ctx.renderer,
            screen,
            interrupter,
            ctx.loop,
            ctx.unsub_ui_listeners,
        )
    frame_ctx: AbstractContextManager[None] = screen.suspend_frames() if screen is not None else nullcontext()
    with frame_ctx:
        print_startup_banner(
            console,
            agent,
            cfg,
            version=__version__,
            model_name=name,
            screen=screen,
            startup_notices=ctx.startup_notices,
            startup_window_notes=startup_window_notes,
            startup_slot_note=startup_slot_note,
            startup_hook_events=startup_hook_events,
            out=out,
            attach_ui_callbacks=attach_ui_callbacks,
        )
    if getattr(session, "controller_read_only", False):
        holder = getattr(session, "controller_holder", None)
        label = holder.display_label() if holder is not None else "unknown"
        console.print(
            Text(f"[read-only: controlled by {label}] — 輸入 /takeover 取得寫入控制權", style="yellow"),
            soft_wrap=True,
        )
    restore_recovered_inbox(session, ctx.router, screen, console, emit_notices=False)
    banner_ready.set()
    if screen is not None:
        screen.flush_now()
    await start_mcp_and_notices(console, agent, ctx.router)
    await run_interactive_loop(
        app,
        console,
        agent,
        ctx.renderer,
        ctx.router,
        screen,
        interrupter,
        can_use_tool,
        boot,
        trace,
        interactive_tty=ctx.interactive_tty,
        invalidate_tasks=invalidate_tasks,
        mark_tasks_turn_boundary=mark_tasks_turn_boundary,
        probe_task=ctx.probe_task,
    )
    return state.exit_code


async def teardown_session_run(ctx: SessionRunState, *, screen: FullScreen | None) -> None:
    """Cancel background probe tasks and execute graceful session teardown."""
    if ctx.probe_task is not None and not ctx.probe_task.done():
        ctx.probe_task.cancel()
        await asyncio.gather(ctx.probe_task, return_exceptions=True)
    await teardown_session(
        ctx.state,
        ctx.console,
        ctx.agent,
        ctx.out,
        ctx.app,
        ctx.router,
        screen,
        ctx.interrupter,
        ctx.loop,
        ctx.trace,
        ctx.consolidation_task,
        ctx.unsub_ui_listeners,
        print_mode=ctx.print_mode,
        interactive_tty=ctx.interactive_tty,
        startup_notices=ctx.startup_notices,
    )
