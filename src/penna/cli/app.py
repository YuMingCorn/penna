"""CLI application assembly, permission wiring, and session execution entrypoint."""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from types import ModuleType
from typing import IO, TYPE_CHECKING, Literal, TypedDict, overload

from penna.cli.args import parse_args, truncate_flag_value
from penna.cli.bootstrap import BootstrapState
from penna.cli.term import restore_windows_console, setup_windows_console

if TYPE_CHECKING:
    import argparse
    import asyncio

    from rich.console import Console
    from rich.text import Text

    from penna.cli.app_config import LoadedConfigResult, SandboxConfigDict
    from penna.cli.commands import App
    from penna.cli.commands.registry import Result
    from penna.cli.input_layer import InputRouter
    from penna.cli.lifecycle import RequestInterrupter, ShutdownMode
    from penna.cli.render import JsonOutput, Renderer
    from penna.cli.screen.fullscreen import FullScreen
    from penna.cli.session_runner import (
        SessionHost,
        SessionRunState,
        StartupBufferProto,
    )
    from penna.cli.tui_state import Choice
    from penna.config.primitives import ChildEnv
    from penna.context.config import Config, LoadedEnv
    from penna.context.project import InstructionFile
    from penna.context.settings import Settings
    from penna.model.client import ModelClient
    from penna.model.pool import SlotMemoryPolicy
    from penna.model.repetition import RepetitionConfig
    from penna.permission.engine import PermissionEngine
    from penna.permission.trust import TrustDecision
    from penna.runtime.agent.agent import Agent
    from penna.sandbox.proxy import SandboxAllowlistProxy
    from penna.sandbox.sandbox import SandboxPolicy, SandboxStatus
    from penna.tools.remote import RemoteWorkspace, RemoteWorktreeManager


_LAZY_IMPORTS: dict[str, tuple[str, str | None]] = {
    "RichConsole": ("rich.console", "Console"),
    "Text": ("rich.text", "Text"),
    "InputRouter": ("penna.cli.input_layer", "InputRouter"),
    "Choice": ("penna.cli.tui_state", "Choice"),
    "project_shell_rows": ("penna.cli.views", "project_shell_rows"),
    "single_slot_notice": ("penna.cli.views", "single_slot_notice"),
    "window_warnings": ("penna.cli.views", "window_warnings"),
    "evaluate_slot_memory_policy": ("penna.model.pool", "evaluate_slot_memory_policy"),
    "Renderer": ("penna.cli.render", "Renderer"),
    "JsonOutput": ("penna.cli.render", "JsonOutput"),
    "diagnostic_warning": ("penna.cli.render", "diagnostic_warning"),
    "render_approval_preview": ("penna.cli.render", "render_approval_preview"),
    "load_env": ("penna.context.config", "load_env"),
    "load_settings": ("penna.context.settings", "load_settings"),
    "sweep_stale_temp_artifacts": ("penna.context.session_gc", "sweep_stale_temp_artifacts"),
    "ensure_workspace_trust": ("penna.cli.trust_gate", "ensure_workspace_trust"),
    "ensure_remote_workspace_trust": ("penna.cli.trust_gate", "ensure_remote_workspace_trust"),
    "ev": ("penna.utils.events", None),
    "redact": ("penna.utils.redact", "redact"),
    "ALIASES": ("penna.cli.commands", "ALIASES"),
    "HANDLERS": ("penna.cli.commands", "HANDLERS"),
    "App": ("penna.cli.commands", "App"),
    "dispatch": ("penna.cli.commands", "dispatch"),
    "expand_inline_skills": ("penna.cli.commands", "expand_inline_skills"),
    "mode_changes": ("penna.cli.commands", "mode_changes"),
    "repetition_config": ("penna.cli.commands", "repetition_config"),
    "run_config_subcommand": ("penna.cli.commands", "run_config_subcommand"),
    "run_plugin_subcommand": ("penna.cli.commands", "run_plugin_subcommand"),
    "skill_command_prompt": ("penna.cli.commands", "skill_command_prompt"),
    "build_session_renderer": ("penna.cli.interactive", "build_session_renderer"),
    "create_session_router": ("penna.cli.interactive", "create_session_router"),
    "prepare_startup_memory": ("penna.cli.interactive", "prepare_startup_memory"),
    "print_startup_banner": ("penna.cli.interactive", "print_startup_banner"),
    "run_interactive_loop": ("penna.cli.interactive", "run_interactive_loop"),
    "run_once": ("penna.cli.interactive", "run_once"),
    "setup_interactive_ui": ("penna.cli.interactive", "setup_interactive_ui"),
    "start_mcp_and_notices": ("penna.cli.interactive", "start_mcp_and_notices"),
    "warn_trace_failure": ("penna.cli.interactive", "warn_trace_failure"),
    "wire_interactive_session": ("penna.cli.interactive", "wire_interactive_session"),
    "RequestInterrupter": ("penna.cli.lifecycle", "RequestInterrupter"),
    "ShutdownMode": ("penna.cli.lifecycle", "ShutdownMode"),
    "has_blocking_non_daemon_threads": ("penna.cli.lifecycle", "has_blocking_non_daemon_threads"),
    "_ShutdownState": ("penna.cli.lifecycle", "ShutdownState"),
    "_hard_exit": ("penna.cli.lifecycle", "hard_exit"),
    "_teardown_session": ("penna.cli.lifecycle", "teardown_session"),
    "_session_runner": ("penna.cli.session_runner", None),
    "_app_config": ("penna.cli.app_config", None),
    "_app_workspace": ("penna.cli.app_workspace", None),
    "_app_builder": ("penna.cli.app_builder", None),
    "RemoteWorktreeManager": ("penna.tools.remote.worktree", "RemoteWorktreeManager"),
}

_MISSING = object()
CYCLE_MODES = ("default", "acceptEdits", "auto", "plan")
PRINT_STDIN_MAX_CHARS = 1_000_000
_FAST_CONFIG_SUBCOMMANDS = frozenset({"list", "get", "set", "reset"})


def __getattr__(name: str) -> object:
    spec = _LAZY_IMPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    mod_name, attr_name = spec
    mod = importlib.import_module(mod_name)
    return mod if attr_name is None else getattr(mod, attr_name)


@overload
def _attr(name: Literal["Text"]) -> Callable[..., Text]: ...
@overload
def _attr(name: Literal["RichConsole"]) -> type[Console]: ...
@overload
def _attr(name: Literal["Choice"]) -> type[Choice]: ...
@overload
def _attr(name: Literal["JsonOutput"]) -> type[JsonOutput]: ...
@overload
def _attr(name: Literal["Renderer"]) -> type[Renderer]: ...
@overload
def _attr(name: Literal["InputRouter"]) -> type[InputRouter]: ...
@overload
def _attr(name: Literal["App"]) -> Callable[..., App]: ...
@overload
def _attr(name: Literal["RemoteWorktreeManager"]) -> type[RemoteWorktreeManager]: ...
@overload
def _attr(name: Literal["ShutdownMode"]) -> type[ShutdownMode]: ...
@overload
def _attr(
    name: Literal["ev", "_session_runner", "_app_config", "_app_workspace", "_app_builder"],
) -> ModuleType: ...
@overload
def _attr(name: Literal["load_env"]) -> Callable[[], LoadedEnv]: ...
@overload
def _attr(name: Literal["load_settings"]) -> Callable[..., Settings]: ...
@overload
def _attr(name: Literal["sweep_stale_temp_artifacts"]) -> Callable[[], object]: ...
@overload
def _attr(name: Literal["mode_changes"]) -> Callable[[str, str], dict[str, object]]: ...
@overload
def _attr(name: Literal["run_plugin_subcommand"]) -> Callable[..., int | None]: ...
@overload
def _attr(name: Literal["repetition_config"]) -> Callable[[Config], RepetitionConfig]: ...
@overload
def _attr(name: Literal["diagnostic_warning"]) -> Callable[..., Text]: ...
@overload
def _attr(name: Literal["render_approval_preview"]) -> Callable[..., None]: ...
@overload
def _attr(name: Literal["evaluate_slot_memory_policy"]) -> Callable[..., SlotMemoryPolicy]: ...
@overload
def _attr(name: Literal["run_config_subcommand"]) -> Callable[[str, str, App], Result | None]: ...
@overload
def _attr(name: Literal["has_blocking_non_daemon_threads"]) -> Callable[[], bool]: ...
@overload
def _attr(name: Literal["_hard_exit"]) -> Callable[[int], None]: ...
@overload
def _attr(name: str) -> object: ...
def _attr(name: str) -> object:
    val = globals().get(name, _MISSING)
    return __getattr__(name) if val is _MISSING else val


def _sr() -> ModuleType:
    return _attr("_session_runner")


def _ac() -> ModuleType:
    return _attr("_app_config")


def _aw() -> ModuleType:
    return _attr("_app_workspace")


def _ab() -> ModuleType:
    return _attr("_app_builder")


def _print_errors(
    console: Console | StartupBufferProto,
    errors: Sequence[str],
    label: str = "設定檔讀取失敗",
) -> None:
    if not errors:
        return
    text_cls = _attr("Text")
    for err in errors:
        console.print(text_cls(f"{label}：{err}", style="red"), soft_wrap=True)


async def connect_remote_target(args: argparse.Namespace) -> tuple[RemoteWorkspace, list[InstructionFile]]:
    """Connect the single-pipe SSH worker and read non-executable remote instruction files."""
    res: tuple[RemoteWorkspace, list[InstructionFile]] = await _ac().connect_remote_target(args)
    return res


def _sync_user_file(console: Console | StartupBufferProto, loaded: LoadedEnv) -> None:
    _ac().sync_user_file(console, loaded)


def _resolve_sandbox_config(cfg: Config, settings: Settings) -> SandboxConfigDict:
    res: SandboxConfigDict = _ac().resolve_sandbox_config(cfg, settings)
    return res


async def _start_sandbox_proxy(agent: Agent) -> SandboxAllowlistProxy | None:
    res: SandboxAllowlistProxy | None = await _ac().start_sandbox_proxy(agent)
    return res


def _load_config_and_settings(
    args: argparse.Namespace,
    console: Console | StartupBufferProto,
    *,
    resolve_node: bool = True,
    sync_user: bool = True,
    loaded_env: LoadedEnv | None = None,
    remote: RemoteWorkspace | None = None,
) -> LoadedConfigResult:
    res: LoadedConfigResult = _ac().load_config_and_settings(
        args,
        console,
        resolve_node=resolve_node,
        sync_user=sync_user,
        loaded_env=loaded_env,
        remote=remote,
        load_env_fn=_attr("load_env"),
        load_settings_fn=_attr("load_settings"),
    )
    return res


def _build_sandbox_and_perms(
    cfg: Config,
    settings: Settings,
    remote: RemoteWorkspace | None,
) -> tuple[SandboxPolicy | None, SandboxStatus, PermissionEngine]:
    res: tuple[SandboxPolicy | None, SandboxStatus, PermissionEngine] = _ac().build_sandbox_and_perms(
        cfg, settings, remote
    )
    return res


def _attach_workspace_features(
    agent: Agent,
    cfg: Config,
    settings: Settings,
    console: Console | StartupBufferProto,
    loaded: LoadedEnv,
    project_env_names: frozenset[str],
    child_env: ChildEnv,
    *,
    remote: RemoteWorkspace | None,
    remote_instructions: Sequence[InstructionFile],
) -> None:
    _aw().attach_workspace_features(
        agent,
        cfg,
        settings,
        console,
        loaded,
        project_env_names,
        child_env,
        remote=remote,
        remote_instructions=remote_instructions,
        remote_worktree_cls=_attr("RemoteWorktreeManager"),
    )


def build(
    args: argparse.Namespace,
    console: Console | StartupBufferProto,
    *,
    loaded_env: LoadedEnv | None = None,
    remote: RemoteWorkspace | None = None,
    remote_instructions: Sequence[InstructionFile] = (),
) -> tuple[Agent, Config]:
    """Assemble the Agent and Config for interactive, print, remote, or subcommand execution."""
    res: tuple[Agent, Config] = _ab().build(
        args,
        console,
        loaded_env=loaded_env,
        remote=remote,
        remote_instructions=remote_instructions,
        load_env_fn=_attr("load_env"),
        load_settings_fn=_attr("load_settings"),
        repetition_config_fn=_attr("repetition_config"),
    )
    return res


def _schedule_startup_memory_consolidation(
    proj_store: object,
    pool: object,
    *,
    workspace_root: Path,
    session: object = None,
) -> asyncio.Task[None]:
    task: asyncio.Task[None] = _aw().schedule_startup_memory_consolidation(
        proj_store,
        pool,
        workspace_root=workspace_root,
        session=session,
    )
    return task


def cycle_permission_mode(agent: Agent, *, console: Console | None = None) -> str:
    """Advance the agent's permission mode through CYCLE_MODES and record the change."""
    res: str = _aw().cycle_permission_mode(
        agent,
        console=console,
        mode_changes_fn=_attr("mode_changes"),
        diagnostic_warning_fn=_attr("diagnostic_warning"),
    )
    return res


def make_permission_prompt(
    console: Console,
    renderer: Renderer,
    router: object,
    lock: asyncio.Lock | None = None,
    *,
    interrupt_on_cancel: bool = True,
    workdir: Path | None = None,
    defer_when_drafting: bool = False,
) -> object:
    """Create the interactive tool permission prompt callback."""
    res: object = _aw().make_permission_prompt(
        console,
        renderer,
        router,
        lock,
        interrupt_on_cancel=interrupt_on_cancel,
        workdir=workdir,
        defer_when_drafting=defer_when_drafting,
        render_approval_preview_fn=_attr("render_approval_preview"),
    )
    return res


def make_background_permission_handler(can_use_tool: object) -> object:
    """Forward background subagent permission requests through the interactive permission callback."""
    res: object = _aw().make_background_permission_handler(can_use_tool)
    return res


def make_user_asker(renderer: Renderer, router: object, lock: asyncio.Lock) -> object:
    """Create the interactive AskUser callback serialized on the shared prompt lock."""
    res: object = _aw().make_user_asker(renderer, router, lock)
    return res


async def settle_other_nodes(agent: Agent) -> None:
    """Probe non-lead model nodes when multiple models are configured in the pool."""
    await _aw().settle_other_nodes(agent)


async def _probe_print_mode_lead(agent: Agent, lead: ModelClient) -> None:
    await _ab().probe_print_mode_lead(agent, lead)


def _apply_slot_memory_policy(
    agent: Agent,
    cfg: Config,
    *,
    force_warn: bool = False,
    allow_memory_extraction: bool = True,
) -> str | None:
    res: str | None = _ac().apply_slot_memory_policy(
        agent,
        cfg,
        force_warn=force_warn,
        allow_memory_extraction=allow_memory_extraction,
        evaluate_policy_fn=_attr("evaluate_slot_memory_policy"),
    )
    return res


def _emit_cli_error(
    args: argparse.Namespace | None,
    console: Console | StartupBufferProto | None,
    message: str,
    *,
    stop_reason: str = "error",
) -> None:
    text_cls = _attr("Text")
    if (
        args is not None
        and getattr(args, "prompt", None) is not None
        and getattr(args, "output_format", "text") != "text"
    ):
        _attr("JsonOutput")(args.output_format == "stream-json", "").emit_error(
            message, stop_reason=stop_reason
        )
        if console is not None and bool(getattr(console, "stderr", False)):
            console.print(text_cls(message, style="red"), soft_wrap=True)
        else:
            print(message, file=sys.stderr)
        return
    if console is not None:
        console.print(text_cls(message, style="red"), soft_wrap=True)
        return
    _attr("RichConsole")(highlight=False, stderr=True).print(text_cls(message, style="red"), soft_wrap=True)


def _truncate_error_echo(message: str, args: argparse.Namespace | None) -> str:
    raw_eff = getattr(args, "effort", None) if args is not None else None
    if raw_eff is not None:
        cleaned = str(raw_eff).strip()
        if len(cleaned) > 80:
            short = truncate_flag_value(cleaned)
            for candidate in (cleaned, cleaned.lower()):
                if repr(candidate) in message:
                    message = message.replace(repr(candidate), repr(short))
                elif candidate in message:
                    message = message.replace(candidate, short)
    return message


class _PrintKwargs(TypedDict, total=False):
    sep: str
    end: str
    style: str
    no_wrap: bool
    emoji: bool
    markup: bool
    highlight: bool
    width: int
    height: int
    crop: bool
    soft_wrap: bool
    new_line_start: bool


def _narrow_print_kwargs(raw: dict[str, object]) -> _PrintKwargs:
    out: _PrintKwargs = {}
    sep = raw.get("sep")
    if isinstance(sep, str):
        out["sep"] = sep
    end = raw.get("end")
    if isinstance(end, str):
        out["end"] = end
    style = raw.get("style")
    if isinstance(style, str):
        out["style"] = style
    no_wrap = raw.get("no_wrap")
    if isinstance(no_wrap, bool):
        out["no_wrap"] = no_wrap
    emoji = raw.get("emoji")
    if isinstance(emoji, bool):
        out["emoji"] = emoji
    markup = raw.get("markup")
    if isinstance(markup, bool):
        out["markup"] = markup
    highlight = raw.get("highlight")
    if isinstance(highlight, bool):
        out["highlight"] = highlight
    width = raw.get("width")
    if isinstance(width, int) and not isinstance(width, bool):
        out["width"] = width
    height = raw.get("height")
    if isinstance(height, int) and not isinstance(height, bool):
        out["height"] = height
    crop = raw.get("crop")
    if isinstance(crop, bool):
        out["crop"] = crop
    soft_wrap = raw.get("soft_wrap")
    if isinstance(soft_wrap, bool):
        out["soft_wrap"] = soft_wrap
    new_line_start = raw.get("new_line_start")
    if isinstance(new_line_start, bool):
        out["new_line_start"] = new_line_start
    return out


class _StartupBufferConsole:
    """Buffers Rich Console.print() calls during startup build so notices render below the welcome banner."""

    def __init__(self, console: Console) -> None:
        self._console = console
        self._buffer: list[tuple[tuple[object, ...], _PrintKwargs]] = []

    @property
    def is_terminal(self) -> bool:
        return self._console.is_terminal

    @property
    def width(self) -> int:
        return self._console.width

    @property
    def encoding(self) -> str:
        return self._console.encoding

    @property
    def file(self) -> IO[str]:
        return self._console.file

    @property
    def stderr(self) -> bool:
        return self._console.stderr

    def print(self, *objects: object, **kwargs: object) -> None:
        self._buffer.append((objects, _narrow_print_kwargs(kwargs)))

    def flush(self, target: Console | None = None) -> None:
        pending, self._buffer = self._buffer, []
        dest = self._console if target is None else target
        for objects, kwargs in pending:
            dest.print(*objects, **kwargs)


def try_build(
    args: argparse.Namespace,
    console: Console | StartupBufferProto,
    *,
    loaded_env: LoadedEnv | None = None,
    remote: RemoteWorkspace | None = None,
    remote_instructions: Sequence[InstructionFile] = (),
) -> tuple[Agent, Config] | None:
    """Build the Agent and Config, converting expected input errors into CLI error messages."""
    try:
        if remote is not None:
            return build(
                args,
                console,
                loaded_env=loaded_env,
                remote=remote,
                remote_instructions=remote_instructions,
            )
        return build(args, console, loaded_env=loaded_env) if loaded_env is not None else build(args, console)
    except (FileNotFoundError, ValueError) as exc:
        _emit_cli_error(args, console, _truncate_error_echo(str(exc), args), stop_reason="invalid_input")
        return None


def _parse_fast_config(subcommand: str) -> tuple[str, str] | None:
    if not subcommand or not subcommand.startswith("/config "):
        return None
    sub, _, rest = subcommand[len("/config ") :].strip().partition(" ")
    sub_l = sub.lower()
    return (sub_l, rest) if sub_l in _FAST_CONFIG_SUBCOMMANDS else None


def _parse_fast_plugin(subcommand: str) -> tuple[str, str] | None:
    if not subcommand:
        return None
    head, _, tail = subcommand.strip().partition(" ")
    if head.lower() not in ("/plugin", "/plugins"):
        return None
    sub, _, rest = tail.strip().partition(" ")
    return sub.lower(), rest


def _try_plugin_subcommand(args: argparse.Namespace, boot: BootstrapState, console: Console) -> int | None:
    res: int | None = _ac().try_plugin_subcommand(
        args,
        boot,
        console,
        run_plugin_subcommand_fn=_attr("run_plugin_subcommand"),
    )
    return res


def _try_config_subcommand(args: argparse.Namespace, boot: BootstrapState, console: Console) -> int | None:
    parsed = _parse_fast_config(args.subcommand)
    if parsed is None:
        return None
    sub, rest = parsed
    try:
        cfg, _settings, mode, *_ = _load_config_and_settings(args, console, resolve_node=False, sync_user=False)
    except (FileNotFoundError, ValueError) as exc:
        console.print(_attr("Text")(str(exc), style="red"))
        return 2
    boot.mark("agent_built")

    agent_stub = _ab().ConfigOnlyAgent(cfg, mode)
    app = _attr("App")(console=console, agent=agent_stub, renderer=None, cfg=cfg)
    res = _attr("run_config_subcommand")(sub, rest, app)
    return 1 if res is not None and res.error else 0


class _AppHost:
    """Thin composition-root adapter passing cli.app callables into cli.session_runner."""

    def print_errors(self, console: Console, errors: Sequence[str], label: str = "設定檔讀取失敗") -> None:
        _print_errors(console, errors, label)

    def setup_console(self) -> None:
        setup_windows_console()

    def emit_cli_error(
        self,
        args: argparse.Namespace | None,
        console: Console | None,
        message: str,
        *,
        stop_reason: str = "error",
    ) -> None:
        _emit_cli_error(args, console, message, stop_reason=stop_reason)

    def try_plugin_subcommand(self, args: argparse.Namespace, boot: BootstrapState, console: Console) -> int | None:
        return _try_plugin_subcommand(args, boot, console)

    def try_config_subcommand(self, args: argparse.Namespace, boot: BootstrapState, console: Console) -> int | None:
        return _try_config_subcommand(args, boot, console)

    def connect_remote_target(
        self, args: argparse.Namespace
    ) -> Awaitable[tuple[RemoteWorkspace, list[InstructionFile]]]:
        return connect_remote_target(args)

    def make_startup_buffer(self, console: Console) -> _StartupBufferConsole:
        return _StartupBufferConsole(console)

    def try_build(
        self,
        args: argparse.Namespace,
        console: Console | StartupBufferProto,
        *,
        remote: RemoteWorkspace | None = None,
        remote_instructions: Sequence[InstructionFile] = (),
    ) -> tuple[Agent, Config] | None:
        return try_build(args, console, remote=remote, remote_instructions=remote_instructions)

    def start_sandbox_proxy(self, agent: Agent) -> Awaitable[object]:
        return _start_sandbox_proxy(agent)

    def prepare_main(
        self,
        argv: Sequence[str] | None = None,
        *,
        boot: BootstrapState | None = None,
        args: argparse.Namespace | None = None,
        decision: TrustDecision | None = None,
    ) -> int | tuple[argparse.Namespace, BootstrapState, Console]:
        return _prepare_main(argv, boot=boot, args=args, decision=decision)

    def run_init(self, args: argparse.Namespace, console: Console) -> int:
        return run_init(args, console)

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
    ) -> Awaitable[int]:
        return run_session(args, boot, console, agent, cfg, screen=screen, startup_notices=startup_notices)

    def run_print_mode(
        self,
        args: argparse.Namespace,
        console: Console,
        agent: Agent,
        cfg: Config,
        out: Renderer | JsonOutput,
        *,
        json_out: bool,
    ) -> Awaitable[int]:
        return _run_print_mode(args, console, agent, cfg, out, json_out=json_out)

    def settle_other_nodes(self, agent: Agent) -> Awaitable[None]:
        return settle_other_nodes(agent)

    def probe_print_mode_lead(self, agent: Agent, lead: ModelClient) -> Awaitable[None]:
        return _probe_print_mode_lead(agent, lead)

    def apply_slot_memory_policy(
        self,
        agent: Agent,
        cfg: Config,
        *,
        force_warn: bool = False,
        allow_memory_extraction: bool = True,
    ) -> str | None:
        return _apply_slot_memory_policy(
            agent,
            cfg,
            force_warn=force_warn,
            allow_memory_extraction=allow_memory_extraction,
        )

    def schedule_startup_memory_consolidation(
        self,
        proj_store: object,
        pool: object,
        *,
        workspace_root: Path,
        session: object = None,
    ) -> asyncio.Task[None]:
        return _schedule_startup_memory_consolidation(
            proj_store,
            pool,
            workspace_root=workspace_root,
            session=session,
        )

    def cycle_permission_mode(self, agent: Agent, *, console: Console | None = None) -> str:
        return cycle_permission_mode(agent, console=console)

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
    ) -> object:
        return make_permission_prompt(
            console,
            renderer,
            router,
            lock,
            interrupt_on_cancel=interrupt_on_cancel,
            workdir=workdir,
            defer_when_drafting=defer_when_drafting,
        )

    def make_background_permission_handler(self, can_use_tool: object) -> object:
        return make_background_permission_handler(can_use_tool)

    def make_user_asker(self, renderer: Renderer, router: object, lock: asyncio.Lock) -> object:
        return make_user_asker(renderer, router, lock)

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
    ) -> Awaitable[tuple[Callable[[], None], Callable[[], None], Callable[[], None]]]:
        return _setup_interactive_ui(app, console, cfg, renderer, screen, interrupter, loop, unsub_ui_listeners)

    def get_input_router_cls(self) -> type[InputRouter]:
        return _attr("InputRouter")

    def get_renderer_cls(self) -> type[Renderer]:
        return _attr("Renderer")


_APP_HOST: SessionHost = _AppHost()


def run_init(args: argparse.Namespace, console: Console) -> int:
    """Delegate `penna --init` / `penna setup` to cli.session_runner."""
    result: int = _sr().run_init(args, console, host=_APP_HOST)
    return result


def compose_print_prompt(cli_prompt: str, stdin_text: str) -> str:
    """Combine `-p` prompt argument with piped stdin content for Unix pipe composability (ADR 0001)."""
    result: str = _sr().compose_print_prompt(cli_prompt, stdin_text)
    return result


def _prepare_main(
    argv: Sequence[str] | None = None,
    *,
    boot: BootstrapState | None = None,
    args: argparse.Namespace | None = None,
    decision: TrustDecision | None = None,
) -> int | tuple[argparse.Namespace, BootstrapState, Console]:
    result: int | tuple[argparse.Namespace, BootstrapState, Console] = _sr().prepare_main(
        argv, boot=boot, args=args, decision=decision, host=_APP_HOST
    )
    return result


async def amain(
    argv: Sequence[str] | None = None,
    *,
    boot: BootstrapState | None = None,
    args: argparse.Namespace | None = None,
    decision: TrustDecision | None = None,
) -> int:
    """Async CLI main entrypoint delegating to cli.session_runner."""
    result: int = await _sr().amain_impl(argv, boot=boot, args=args, decision=decision, host=_APP_HOST)
    return result


async def _run_print_mode(
    args: argparse.Namespace,
    console: Console,
    agent: Agent,
    cfg: Config,
    out: Renderer | JsonOutput,
    *,
    json_out: bool,
) -> int:
    result: int = await _sr().run_print_mode(
        args, console, agent, cfg, out, json_out=json_out, host=_APP_HOST
    )
    return result


async def _setup_interactive_ui(
    app: App,
    console: Console,
    cfg: Config,
    renderer: Renderer,
    screen: FullScreen | None,
    interrupter: RequestInterrupter,
    loop: asyncio.AbstractEventLoop,
    unsub_ui_listeners: list[Callable[[], None]],
) -> tuple[Callable[[], None], Callable[[], None], Callable[[], None]]:
    result: tuple[Callable[[], None], Callable[[], None], Callable[[], None]] = await _sr().setup_interactive_ui_impl(
        app, console, cfg, renderer, screen, interrupter, loop, unsub_ui_listeners
    )
    return result


async def run_session(
    args: argparse.Namespace,
    boot: BootstrapState,
    console: Console,
    agent: Agent,
    cfg: Config,
    *,
    screen: FullScreen | None = None,
    startup_notices: StartupBufferProto | None = None,
) -> int:
    """Run an interactive or print-mode CLI session with guaranteed teardown and error tracing."""
    import asyncio

    runner = _sr()
    ctx: SessionRunState = runner.init_session_run_state(
        args, boot, console, agent, cfg, screen=screen, startup_notices=startup_notices, host=_APP_HOST
    )
    main_task = asyncio.current_task()
    shutdown_mode = _attr("ShutdownMode")
    try:
        exit_code: int = await runner.run_session_body(args, boot, cfg, ctx, screen=screen, host=_APP_HOST)
        return exit_code
    except asyncio.CancelledError:
        if not ctx.interrupter.quit_requested:
            raise
        if main_task is not None:
            main_task.uncancel()
        ctx.state.mode = shutdown_mode.FORCED_CTRL_C
        ctx.state.exit_code = 130
    finally:
        exc = sys.exc_info()[1]
        if isinstance(exc, Exception):
            ctx.state.exit_code = 1
            if ctx.trace is not None:
                ctx.trace.record_error(exc, component="cli", operation="run_session", fatal=True)
        await runner.teardown_session_run(ctx, screen=screen)
    return ctx.state.exit_code


def main(
    argv: Sequence[str] | None = None,
    *,
    boot: BootstrapState | None = None,
    args: argparse.Namespace | None = None,
    decision: TrustDecision | None = None,
) -> None:
    """Synchronous CLI entrypoint managing event-loop lifecycle and console restoration."""
    import asyncio

    parsed: argparse.Namespace | None = args
    try:
        parsed = args if args is not None else parse_args(argv)
        if parsed.init or _parse_fast_config(parsed.subcommand) is not None or _parse_fast_plugin(parsed.subcommand) is not None:
            result = _prepare_main(argv, boot=boot, args=parsed, decision=decision)
            if isinstance(result, int):
                sys.exit(result)
        rc = asyncio.run(amain(argv, boot=boot, args=parsed, decision=decision))
        if rc == 130 and _attr("has_blocking_non_daemon_threads")():
            restore_windows_console()
            _attr("_hard_exit")(130)
        sys.exit(rc)
    except KeyboardInterrupt:
        restore_windows_console()
        if _attr("has_blocking_non_daemon_threads")():
            _attr("_hard_exit")(130)
        sys.exit(130)
    except (RuntimeError, OSError) as exc:
        restore_windows_console()
        _emit_cli_error(parsed, None, f"啟動失敗：{exc}", stop_reason="error")
        sys.exit(1)
    finally:
        restore_windows_console()
