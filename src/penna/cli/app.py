"""CLI application assembly, permission wiring, and session execution entrypoint."""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import TYPE_CHECKING, Any, Literal, overload

from penna.cli.args import (
    parse_args,
    truncate_flag_value,
)
from penna.cli.bootstrap import BootstrapState
from penna.cli.term import restore_windows_console, setup_windows_console
from penna.config.defaults import set_constant_overrides
from penna.config.modes import normalize_mode
from penna.config.primitives import (
    LOCAL_PROVIDER,
    USER_CONFIG_DIR_ENV,
    ChildEnv,
    env_raw,
    env_str,
    user_config_dir,
)

if TYPE_CHECKING:
    import argparse
    import asyncio

    from rich.console import Console

    from penna.cli.commands import App
    from penna.cli.input_layer import InputRouter
    from penna.cli.lifecycle import (
        RequestInterrupter,
        ShutdownMode,
    )
    from penna.cli.render import (
        JsonOutput,
        Renderer,
    )
    from penna.cli.screen.fullscreen import FullScreen
    from penna.cli.session_runner import (
        SessionHost,
        SessionRunState,
        StartupBufferProto,
    )
    from penna.cli.tui_state import Choice
    from penna.context.config import Config, LoadedEnv
    from penna.context.project import InstructionFile
    from penna.context.settings import Settings
    from penna.model.client import ModelClient
    from penna.permission.engine import PermissionEngine
    from penna.permission.trust import TrustDecision
    from penna.runtime.agent.agent import Agent
    from penna.sandbox.proxy import SandboxAllowlistProxy
    from penna.sandbox.sandbox import SandboxPolicy, SandboxStatus
    from penna.tools.remote import RemoteWorkspace, RemoteWorktreeManager
    from penna.utils import events as ev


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
    "CLASSIFIER_DISABLED_JUDGES_REASON": ("penna.permission.engine", "CLASSIFIER_DISABLED_JUDGES_REASON"),
    "CLASSIFIER_UNAVAILABLE_ROUTE_REASON": ("penna.permission.engine", "CLASSIFIER_UNAVAILABLE_ROUTE_REASON"),
    "HANDLERS": ("penna.cli.commands", "HANDLERS"),
    "App": ("penna.cli.commands", "App"),
    "dispatch": ("penna.cli.commands", "dispatch"),
    "expand_inline_skills": ("penna.cli.commands", "expand_inline_skills"),
    "mode_changes": ("penna.cli.commands", "mode_changes"),
    "repetition_config": ("penna.cli.commands", "repetition_config"),
    "resolve_classifier_model": ("penna.cli.commands", "resolve_classifier_model"),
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
    "RemoteWorktreeManager": ("penna.tools.remote.worktree", "RemoteWorktreeManager"),
}

_MISSING = object()


def __getattr__(name: str) -> object:
    spec = _LAZY_IMPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    mod_name, attr_name = spec
    mod = importlib.import_module(mod_name)
    return mod if attr_name is None else getattr(mod, attr_name)


@overload
def _attr(name: Literal["Text"]) -> Callable[..., object]: ...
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
def _attr(name: Literal["ev", "_session_runner"]) -> ModuleType: ...
@overload
def _attr(name: Literal["CLASSIFIER_DISABLED_JUDGES_REASON", "CLASSIFIER_UNAVAILABLE_ROUTE_REASON"]) -> str: ...
@overload
def _attr(name: Literal["load_env"]) -> Callable[[], LoadedEnv]: ...
@overload
def _attr(name: Literal["load_settings"]) -> Callable[..., Settings]: ...
@overload
def _attr(name: Literal["sweep_stale_temp_artifacts"]) -> Callable[[], object]: ...
@overload
def _attr(name: Literal["mode_changes"]) -> Callable[[str, str], dict[str, Any]]: ...
@overload
def _attr(name: Literal["run_plugin_subcommand"]) -> Callable[..., int | None]: ...
@overload
def _attr(
    name: Literal[
        "repetition_config",
        "resolve_classifier_model",
        "diagnostic_warning",
        "render_approval_preview",
        "evaluate_slot_memory_policy",
        "run_config_subcommand",
        "has_blocking_non_daemon_threads",
        "_hard_exit",
    ],
) -> Callable[..., Any]: ...
@overload
def _attr(name: str) -> object: ...
def _attr(name: str) -> object:
    val = globals().get(name, _MISSING)
    return __getattr__(name) if val is _MISSING else val


def _print_errors(console: Console, errors: Sequence[str], label: str = "設定檔讀取失敗") -> None:
    if not errors:
        return
    text_cls = _attr("Text")
    for err in errors:
        console.print(text_cls(f"{label}：{err}", style="red"), soft_wrap=True)


async def connect_remote_target(args: argparse.Namespace) -> tuple[RemoteWorkspace, list[InstructionFile]]:
    """Connect the single-pipe SSH worker and read non-executable remote instruction files."""
    from pathlib import PurePosixPath

    from penna.context.project import InstructionFile
    from penna.tools.remote import RemoteError, RemoteWorkspace
    from penna.utils.remote import parse_ssh_target

    target = parse_ssh_target(str(args.ssh), workdir_override=getattr(args, "workdir", None))
    remote = RemoteWorkspace(target)
    try:
        await remote.connect()
        raw_instructions = await remote.read_instruction_files()
    except (RemoteError, ValueError, OSError):
        await remote.aclose()
        raise
    instructions = [
        InstructionFile(path=PurePosixPath(posix_path), text=text)
        for posix_path, text in raw_instructions
    ]
    return remote, instructions


def _sync_user_file(console: Console, loaded: LoadedEnv) -> None:
    """Create or update the complete User file (~/.penna/settings.json) and its baseline before settings are read.
    Never stops startup: a failure is printed and the file is read as it is."""
    from penna.context.user_file import sync_user_file

    text_cls = _attr("Text")
    files = {f.source: f for f in getattr(loaded, "dotenv", ())}
    report = sync_user_file(user_config_dir(), files.get("user_env"), files.get("packaged_env"))
    for line in report.notices():
        console.print(text_cls(line, style="yellow" if line.startswith("· 內建預設值有更新") else "dim"), soft_wrap=True)
    _print_errors(console, report.errors, "使用者設定檔")


_SANDBOX_CONFIG_DEFAULTS: dict[str, Any] = {
    "sandbox_backend": "auto",
    "sandbox_allow_network": False,
    "sandbox_allowed_domains": "",
    "sandbox_docker_image": "alpine:latest",
    "sandbox_wsl_distro": "",
}


def _resolve_sandbox_config(cfg: Config, settings: Settings) -> dict[str, Any]:
    """Return sandbox config values with project/local overrides ignored when restrict_project is True."""
    values = {key: getattr(cfg, key) for key in _SANDBOX_CONFIG_DEFAULTS}
    if not getattr(cfg, "restrict_project", False):
        return values
    from penna.context.config import resolve_config_settings

    safe_layers = {
        scope: vals for scope, vals in settings.layers.items() if scope not in ("project", "local")
    }
    safe_resolved = (
        resolve_config_settings(cfg.source_inputs, safe_layers, settings.generated_settings())
        if cfg.source_inputs is not None
        else None
    )
    user_layer = settings.layers.get("user", {})
    for key, default in _SANDBOX_CONFIG_DEFAULTS.items():
        if settings.config_scopes.get(key) in ("project", "local"):
            if safe_resolved is not None:
                values[key] = safe_resolved[key].value
            else:
                values[key] = user_layer.get(key, default)
    return values


async def _start_sandbox_proxy(agent: Agent) -> SandboxAllowlistProxy | None:
    """Start SandboxAllowlistProxy when network is disabled and allowed_domains is configured."""
    policy = agent.services.sandbox_policy
    if policy is None or policy.allow_network or not policy.allowed_domains or policy.proxy_url:
        return None
    existing = agent.services.sandbox_proxy
    if existing is not None:
        return existing
    from dataclasses import replace

    from penna.sandbox.proxy import SandboxAllowlistProxy

    proxy = SandboxAllowlistProxy(allowed_domains=policy.allowed_domains)
    proxy_url = await proxy.start()
    updated_policy = replace(policy, proxy_url=proxy_url, proxy_uds_path=proxy.uds_path)
    agent.services.sandbox_proxy = proxy
    agent.services.sandbox_policy = updated_policy
    if agent.services.hooks is not None:
        agent.services.hooks.sandbox_policy = updated_policy
    if agent.services.jobs is not None:
        agent.services.jobs.sandbox_policy = updated_policy
    if agent.services.mcp is not None:
        agent.services.mcp.sandbox_policy = updated_policy
    return proxy


def _load_config_and_settings(
    args: argparse.Namespace,
    console: Console,
    *,
    resolve_node: bool = True,
    sync_user: bool = True,
    loaded_env: LoadedEnv | None = None,
    remote: RemoteWorkspace | None = None,
):
    from penna.config.sources import describe, hidden_by_environment
    from penna.context.config import (
        Config,
        apply_model_profile,
        collect_sources,
        env_workdir,
        explicit_profile_fields,
        flags_from_args,
        resolve_config_settings,
        user_project_dir,
    )
    from penna.model.dialect import parse_engine

    restricted = bool(getattr(args, "restricted", False))
    is_remote = remote is not None
    child_env = ChildEnv()
    if loaded_env is not None:
        loaded = loaded_env
    else:
        load_env_fn = _attr("load_env")
        if restricted or is_remote:
            from penna.permission.trust import without_project_dotenv

            with without_project_dotenv():
                loaded = load_env_fn()
        else:
            loaded = load_env_fn()
    text_cls = _attr("Text")
    if loaded.unreadable:
        console.print(text_cls(f"· .env 檔不是 UTF-8，已略過：{'、'.join(loaded.unreadable)}（請另存成 UTF-8）", style="yellow"),
                      soft_wrap=True)
    child_env.dotenv_names |= loaded.names | set(getattr(args, "dotenv_names", ()))
    project_env_names = loaded.project_dotenv_names | frozenset(getattr(args, "dotenv_project_names", ()))
    if remote is not None:
        workdir = user_project_dir(remote.canonical_uri)
        workdir.mkdir(parents=True, exist_ok=True)
    else:
        workdir = Path(args.workdir).expanduser().resolve() if args.workdir else env_workdir()
    if sync_user:
        _sync_user_file(console, loaded)
    if is_remote:
        settings = _attr("load_settings")(workdir, restrict_project=True, include_project=False)
    else:
        settings = _attr("load_settings")(workdir, restrict_project=restricted)
    set_constant_overrides(settings.constants)      # 設定值的預設值要看得到覆寫，所以放在解析之前
    inputs = collect_sources(loaded, child_env.dotenv_names, flags_from_args(args))
    effective_layers = (
        {
            scope: (
                {k: v for k, v in vals.items() if k not in _SANDBOX_CONFIG_DEFAULTS}
                if scope in ("project", "local")
                else vals
            )
            for scope, vals in settings.layers.items()
        }
        if (restricted or is_remote)
        else settings.layers
    )
    resolved = resolve_config_settings(inputs, effective_layers, settings.generated_settings())
    cfg = Config.from_resolved(resolved)
    cfg.workdir = workdir
    cfg.source_inputs = inputs
    cfg.restrict_project = restricted
    _print_errors(console, settings.errors)
    if hidden := {key: hidden_by_environment(r) for key, r in resolved.items() if hidden_by_environment(r)}:
        console.print(text_cls("· 設定檔的值被更高優先的來源蓋過：" + "、".join(
            f"{key}（{describe(resolved[key])} 蓋過 {'、'.join(c.source for c in found)} 範圍的設定）"
            for key, found in hidden.items()) + "；/config get <鍵> 可看細節", style="yellow"), soft_wrap=True)

    try:
        cfg.engine = parse_engine(cfg.engine)
    except ValueError as e:
        console.print(text_cls(f"AGENT_ENGINE：{e}；改用 auto", style="red"))
        cfg.engine = "auto"
    node_errors: list[str] = []
    node_warnings: list[str] = []
    default_node = None
    needs_node = resolve_node or bool((settings.nodes or {}).get("default")) or (
        (cfg.provider or LOCAL_PROVIDER).strip().lower() != LOCAL_PROVIDER)
    if needs_node:
        from penna.model.pool import default_node_config, resolve_api_key

        default_node = default_node_config(settings, cfg, node_errors, node_warnings)
        cfg.base_url, cfg.model, cfg.engine = default_node.base_url, default_node.model, default_node.engine
        cfg.provider = default_node.provider
        cfg.api_key = resolve_api_key(default_node)[0]
    apply_model_profile(cfg, str(resolved["model_profile"].value), explicit_profile_fields(resolved))
    mode = normalize_mode(cfg.mode)
    return cfg, settings, mode, loaded, child_env, project_env_names, default_node, node_errors, node_warnings


def _build_sandbox_and_perms(
    cfg: Config,
    settings: Settings,
    remote: RemoteWorkspace | None,
) -> tuple[SandboxPolicy | None, SandboxStatus, PermissionEngine]:
    from penna.context.settings import local_settings_path
    from penna.permission.engine import PermissionEngine
    from penna.sandbox.sandbox import (
        SandboxPolicy,
        detect_sandbox_status,
        parse_allowed_domains,
        remote_ssh_sandbox_status,
    )

    if remote is not None:
        sandbox_policy: SandboxPolicy | None = None
        sandbox_status = remote_ssh_sandbox_status(remote.target.display_label())
    else:
        sandbox_cfg = _resolve_sandbox_config(cfg, settings)
        sandbox_policy = SandboxPolicy(
            workspace_root=cfg.workdir,
            allow_network=bool(sandbox_cfg["sandbox_allow_network"]),
            allowed_domains=parse_allowed_domains(str(sandbox_cfg["sandbox_allowed_domains"])),
            backend_preference=str(sandbox_cfg["sandbox_backend"]),
            docker_image=str(sandbox_cfg["sandbox_docker_image"]),
            wsl_distro=str(sandbox_cfg["sandbox_wsl_distro"]),
        )
        sandbox_status = detect_sandbox_status(sandbox_policy)
    perms = PermissionEngine.from_strings(
        settings.allow,
        settings.ask,
        settings.deny,
        settings.rule_sources,
    )
    perms.local_settings = None if remote is not None else local_settings_path(cfg.workdir)
    perms.sandbox_status = sandbox_status
    return sandbox_policy, sandbox_status, perms


def _attach_workspace_features(
    agent: Agent,
    cfg: Config,
    settings: Settings,
    console: Console,
    loaded: LoadedEnv,
    project_env_names: frozenset[str],
    child_env: ChildEnv,
    *,
    remote: RemoteWorkspace | None,
    remote_instructions: Sequence[InstructionFile],
) -> None:
    from penna.context.config import legacy_dirs
    from penna.context.memory.store import resolve_stores
    from penna.context.plugins import approved_plugin_hooks, approved_plugin_mcp
    from penna.context.project import ProjectContext
    from penna.runtime.agent.defs import load_agent_defs
    from penna.runtime.core.checks import (
        edit_check_hook,
        edit_check_timeout,
        parse_checks,
    )
    from penna.task.store import TaskStore

    is_remote = remote is not None
    workspace_key = remote.canonical_uri if remote is not None else None
    text_cls = _attr("Text")
    stores = (
        []
        if is_remote
        else (
            resolve_stores(cfg.workdir, trusted_dir=settings.auto_memory_directory,
                           project_env_names=project_env_names)
            if cfg.auto_memory else []
        )
    )
    try:
        home = None if env_raw(USER_CONFIG_DIR_ENV) else Path.home()
    except RuntimeError:
        home = None
    project = ProjectContext.load(
        cfg.workdir,
        home=home,
        max_instruction_chars=cfg.instruction_max_chars,
        skill_paths=settings.skill_paths,
        memory_stores=() if is_remote else stores,
        trusted=False if is_remote else not cfg.restrict_project,
        include_bundled=True,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        approved_plugin_exec=settings.approved_plugin_exec,
        memory_read_only=True if is_remote else bool(agent.config.memory_read_only),
        remote_workdir=remote.cwd if remote is not None else None,
        remote_instructions=remote_instructions if is_remote else (),
    )
    agent.use_project(project)
    for err in project.errors:
        console.print(text_cls(f"Skill 讀取問題：{err}", style="yellow"))
    if project.plugin_discovery is not None:
        for notice in project.plugin_discovery.notices:
            if notice.code in ("skipped:hooks", "skipped:mcpServers") or notice.code.startswith("security:"):
                console.print(text_cls(f"· Plugin Pack 通知 [{notice.code}]：{notice.message}", style="yellow"), soft_wrap=True)
    if loaded.ignored_names:
        console.print(text_cls(f"· 專案 .env 裡的 {'、'.join(sorted(loaded.ignored_names))} 已忽略（控制程式行為的名稱只信任你自己的環境）",
                               style="yellow"), soft_wrap=True)
    if not is_remote:
        for old_dir in legacy_dirs(cfg.workdir):
            console.print(text_cls(f"· {old_dir} 是改名前的資料夾，penna 已不再讀它；要沿用裡面的設定請自己搬到 .penna",
                                   style="yellow"), soft_wrap=True)
    for line in agent.scope.session.recovery.notices():
        console.print(text_cls(line, style="yellow"), soft_wrap=True)

    tasks = TaskStore.for_workdir(
        workspace_key if workspace_key is not None else cfg.workdir,
        cfg.task_list,
    )
    if released := tasks.release_dead_claims():
        named = "、".join(f"#{t.id} {t.subject[:30]}" for t in released[:5])
        more = f" 等 {len(released)} 個" if len(released) > 5 else ""
        console.print(text_cls(f"· 前一次工作階段留下 {len(released)} 個進行中的任務，認領它的程序已不在，已放回待辦：{named}{more}",
                               style="yellow"), soft_wrap=True)
    agent.use_tasks(tasks, cfg.task_reminder_turns)
    agent_defs = load_agent_defs(
        cfg.workdir,
        home,
        trusted=False if is_remote else not cfg.restrict_project,
        plugin_paths=settings.plugin_paths,
        disabled_plugins=settings.disabled_plugins,
        plugin_discovery=project.plugin_discovery,
    )
    _print_errors(console, agent_defs.errors, "Agent 定義問題")
    for warning in agent_defs.warnings:
        console.print(text_cls(f"Agent 定義提示：{warning}", style="yellow"), soft_wrap=True)
    agent.enable_subagents(cfg.subagent_max_turns, agent_defs)
    if cfg.worktrees:
        if is_remote and remote is not None:
            agent.use_worktrees(_attr("RemoteWorktreeManager")(remote))
        elif not is_remote:
            from penna.task.worktree import WorktreeManager

            agent.use_worktrees(WorktreeManager(cfg.workdir))
    if cfg.browser:
        from penna.tools.browser import (
            BrowserSession,
            PlaywrightBackend,
            playwright_available,
        )

        if playwright_available():
            agent.use_browser(BrowserSession(PlaywrightBackend(headless=cfg.browser_headless)))

    merged_hooks = list(settings.hooks)
    if project.plugin_discovery is not None:
        merged_hooks.extend(approved_plugin_hooks(project.plugin_discovery))
        for mname, mcfg in approved_plugin_mcp(project.plugin_discovery).items():
            if mname not in settings.mcp_servers:
                settings.mcp_servers[mname] = mcfg
            if agent.services.mcp is not None and mname not in agent.services.mcp.configs:
                agent.services.mcp.configs[mname] = mcfg
    agent.services.hooks.load_settings(merged_hooks)

    check_errors: list[str] = []
    if not is_remote:
        checks, check_errors = parse_checks(settings.post_edit_checks)
        if checks:
            agent.services.hooks.add("after_edit", edit_check_hook(checks, cfg.workdir, child_env),
                                     timeout=edit_check_timeout(checks))
    _print_errors(console, [*agent.services.hooks.errors, *check_errors], "hook 設定錯誤")


def build(
    args: argparse.Namespace,
    console: Console,
    *,
    loaded_env: LoadedEnv | None = None,
    remote: RemoteWorkspace | None = None,
    remote_instructions: Sequence[InstructionFile] = (),
) -> tuple[Agent, Config]:
    from penna.context.config import (
        compaction_for,
        migrate_legacy_project_folders,
        profile_guards,
        resolve_web_search_settings,
        traces_root,
    )
    from penna.context.session import Session
    from penna.model.classifier import PermissionClassifier
    from penna.model.pool import ModelPool
    from penna.permission.checkpoint import CheckpointManager
    from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
    from penna.runtime.core.hooks import HookDispatcher
    from penna.tools import default_tools
    from penna.tools.bash import JobManager
    from penna.tools.mcp import MCPManager
    from penna.tools.mcp.oauth import OAuthTokenStore
    from penna.tools.web_search import SearchConfig, SearchError, validate_search_config

    print_mode = getattr(args, "prompt", None) is not None
    sync_user = (not print_mode) or (user_config_dir() / "settings.baseline.json").is_file()
    (cfg, settings, mode, loaded, child_env, project_env_names,
     default_node, node_errors, node_warnings) = _load_config_and_settings(
        args, console, resolve_node=True, sync_user=sync_user, loaded_env=loaded_env, remote=remote
    )

    is_remote = remote is not None
    workspace_key = remote.canonical_uri if remote is not None else None
    sandbox_policy, sandbox_status, perms = _build_sandbox_and_perms(cfg, settings, remote)
    sandbox_dict = sandbox_status.to_dict()

    text_cls = _attr("Text")
    rep_cfg = _attr("repetition_config")(cfg)
    pool = ModelPool.from_settings(settings, cfg, default_node=default_node, repetition_config=rep_cfg,
                                   inline_tool_calls=cfg.inline_tool_calls, child_env=child_env)
    _print_errors(console, [*node_errors, *pool.errors])
    for warning in dict.fromkeys([*node_warnings, *pool.warnings]):
        console.print(text_cls(warning, style="yellow"))
    lead_model = pool.for_role("lead") if pool.is_configured else None

    classifier_model = _attr("resolve_classifier_model")(pool, cfg, rep_cfg=rep_cfg)
    if not cfg.llm_judges_enabled:
        perms.classifier = None
        perms.classifier_disabled_reason = _attr("CLASSIFIER_DISABLED_JUDGES_REASON")
    elif classifier_model is None:
        perms.classifier = None
        perms.classifier_disabled_reason = _attr("CLASSIFIER_UNAVAILABLE_ROUTE_REASON")
    else:
        perms.classifier = PermissionClassifier(
            classifier_model,
            timeout=cfg.classifier_timeout,
            pool=pool,
            two_stage=bool(cfg.classifier_two_stage),
        )
        perms.classifier_disabled_reason = ""
    perms.classifier_fail_limit = cfg.classifier_fail_limit
    perms.classifier_retry_after = cfg.classifier_retry_after
    if not is_remote:
        for line in migrate_legacy_project_folders(cfg.workdir):     # 要在第一次用到新鍵的資料夾之前
            console.print(text_cls(line, style="yellow"), soft_wrap=True)
    if getattr(args, "trace", False):
        cfg.trace_enabled = True
    trace_root = traces_root(workspace_key if workspace_key is not None else cfg.workdir, cfg.trace_dir)
    if args.resume:
        session = Session.load(cfg.workdir, args.resume, trace_root, trace_enabled=cfg.trace_enabled,
                               sandbox_status=sandbox_dict, workspace_key=workspace_key)
    elif args.cont:
        session = Session.latest(cfg.workdir, trace_root, trace_enabled=cfg.trace_enabled,
                                 sandbox_status=sandbox_dict, workspace_key=workspace_key)
    else:
        session = Session.create(cfg.workdir, traces_root=trace_root, trace_enabled=cfg.trace_enabled,
                                 sandbox_status=sandbox_dict, workspace_key=workspace_key)
    mode, clamped_session_mode = settings.resolve_startup_mode(
        mode,
        session.path,
        restricted=bool(cfg.restrict_project),
        replay=bool(args.resume or args.cont),
        explicit_override=bool(getattr(args, "mode", None)),
    )
    downgrade = settings.trust_downgrade(
        restricted=bool(cfg.restrict_project),
        clamped_session_mode=clamped_session_mode,
    )
    if downgrade.downgraded:
        console.print(text_cls(f"· {downgrade.tui_notice()}", style="yellow"), soft_wrap=True)
    run_config = RunConfig(mode=mode, max_turns=cfg.max_turns, compaction=compaction_for(cfg), language=cfg.language,
                           guards=profile_guards(cfg), memory_select=cfg.memory_select,
                           memory_recall=cfg.memory_recall,
                           memory_read_only=(
                               True
                               if (is_remote or (print_mode and not bool(getattr(args, "allow_memory_write", False))))
                               else bool(cfg.restrict_project)
                           ),
                           memory_extraction_skip_external=cfg.memory_extraction_skip_external,
                           llm_judges_enabled=cfg.llm_judges_enabled,
                           default_subagent_background=not print_mode,
                           token_budget=cfg.max_query_tokens or "auto")
    checkpoints = (
        CheckpointManager(cfg.workdir, disabled_reason="Checkpoints are not supported on remote SSH targets in v1 (ADR 0011).")
        if is_remote
        else CheckpointManager(cfg.workdir)
    )
    services = RuntimeServices(
        permissions=perms,
        hooks=HookDispatcher(cfg.workdir, child_env=child_env, sandbox_policy=sandbox_policy),
        model_pool=pool,
        jobs=JobManager(sandbox_policy=sandbox_policy),
        checkpoints=checkpoints,
        mcp=MCPManager(
            settings.mcp_servers,
            workdir=cfg.workdir,
            child_env=child_env,
            sandbox_policy=sandbox_policy,
            oauth_token_store=OAuthTokenStore(user_config_dir() / "mcp_oauth_tokens.json"),
        ),
        child_env=child_env,
        sandbox_policy=sandbox_policy,
        sandbox_status=sandbox_status,
        remote=remote,
    )
    ws_settings, ws_errors = resolve_web_search_settings(
        settings.web_search,
        cfg.source_inputs,
        project_env_names=project_env_names,
    )
    _print_errors(console, ws_errors, "WebSearch 設定錯誤")
    web_search_cfg: SearchConfig | None = None
    if ws_settings.is_configured:
        child_env.register_credential(ws_settings.api_key)
        candidate_ws = SearchConfig(
            provider=ws_settings.provider,
            base_url=ws_settings.base_url,
            api_key=ws_settings.api_key,
            timeout_s=ws_settings.timeout_s,
        )
        try:
            validate_search_config(candidate_ws)
        except SearchError as exc:
            _print_errors(console, [str(exc)], "WebSearch 設定錯誤")
        else:
            web_search_cfg = candidate_ws
    agent = Agent.create(
        cfg.workdir,
        lead_model,
        session,
        config=run_config,
        services=services,
        tools=default_tools(
            edit_reindent=cfg.edit_reindent,
            web_search=web_search_cfg,
            is_remote=is_remote,
            remote_shell_label=(remote.shell_label if remote is not None else None),
        ),
    )
    if isinstance(perms.classifier, PermissionClassifier):
        perms.classifier.on_usage = lambda p, c: agent.scope.usage.root().child("classifier").call(p, c)
        perms.classifier.activity_registry = agent.services.agent_registry
    _attach_workspace_features(
        agent,
        cfg,
        settings,
        console,
        loaded,
        project_env_names,
        child_env,
        remote=remote,
        remote_instructions=remote_instructions,
    )
    if print_mode:
        defer_in_print = ["TaskCreate", "TaskUpdate", "TaskGet", "KillShell"]
        if agent.services.project is not None and not agent.services.project.skills:
            defer_in_print.append("Skill")
        agent.scope.tools.set_deferred(defer_in_print, True)
        agent.refresh_system_prompt()
    return agent, cfg


def _schedule_startup_memory_consolidation(
    proj_store: object,
    pool: object,
    *,
    workspace_root: Path,
    session: object = None,
) -> asyncio.Task[None]:
    import asyncio

    from penna.context.memory.extract import maybe_consolidate_project_store
    from penna.context.memory.store import record_session_for_consolidation

    async def _run() -> None:
        try:
            await asyncio.to_thread(record_session_for_consolidation, proj_store)
            await maybe_consolidate_project_store(proj_store, pool, workspace_root=workspace_root)
        except asyncio.CancelledError:
            raise
        except (OSError, TimeoutError, RuntimeError, ValueError) as exc:
            log = getattr(session, "log", None)
            if callable(log):
                try:
                    log("memory_consolidation_error", error=f"{type(exc).__name__}: {exc}")
                except OSError:
                    pass

    return asyncio.create_task(_run())


CYCLE_MODES = ("default", "acceptEdits", "auto", "plan")


def cycle_permission_mode(agent: Agent, *, console: Console | None = None) -> str:
    ev_mod = _attr("ev")
    current = agent.config.mode
    nxt = CYCLE_MODES[(CYCLE_MODES.index(current) + 1) % len(CYCLE_MODES)] if current in CYCLE_MODES else CYCLE_MODES[0]
    agent.reconfigure(mode=nxt, **_attr("mode_changes")(current, nxt))
    agent.scope.session.record(ev_mod.SettingChanged(scope="session", key="permission_mode", old=current, new=nxt,
                                                     source="shift_tab"))
    if nxt == "auto" and not bool(getattr(agent.config, "llm_judges_enabled", False)):
        warn = "auto 模式需在使用者設定啟用 llm_judges_enabled（/config set llm_judges_enabled true）；目前維持 fail-closed"
        if console is not None:
            console.print(_attr("diagnostic_warning")(warn, console=console), soft_wrap=True)
        return "權限模式：auto（llm_judges_enabled 未啟用，維持 fail-closed；Shift+Tab 切換）"
    return f"權限模式：{nxt}（Shift+Tab 切換）"


def make_permission_prompt(console: Console, renderer: Renderer, router: object,
                           lock: asyncio.Lock | None = None, *, interrupt_on_cancel: bool = True,
                           workdir: Path | None = None, defer_when_drafting: bool = False):
    import asyncio

    from penna.runtime.core.loop import PermissionResult

    choice_cls = _attr("Choice")
    text_cls = _attr("Text")
    preview_fn = _attr("render_approval_preview")
    lock = asyncio.Lock() if lock is None else lock

    async def can_use_tool(req: ev.PermissionRequest) -> PermissionResult:
        wait_slot = getattr(router, "wait_for_approval_slot", None)
        if wait_slot is not None:
            await wait_slot(defer_when_drafting=defer_when_drafting)
        async with lock:
            renderer.end_stream()
            is_remote = bool(getattr(renderer, "is_remote", False))
            preview_fn(console, req, workdir=None if is_remote else workdir, is_remote=is_remote)
            can_always = bool(req.suggestion)
            suggestion = ", ".join("修改這個資料夾裡的檔案，penna 設定、.git、.env、AGENTS.md 除外" if s == "Edit(./**)" else s
                                   for s in req.suggestion) if can_always else ""
            if can_always:
                where = "會嘗試寫進 ~/.penna/projects/.../settings.local.json，之後都不再問" if req.persist else "本次對話有效"
                console.print(text_cls(f"  [a] 會一律允許：{suggestion}（{where}）", style="dim"), soft_wrap=True)
            choices = [
                choice_cls("y", "允許"),
                *([choice_cls("a", f"一律允許 ({suggestion})")] if can_always else []),
                choice_cls("n", "拒絕並輸入替代指示", "直接打字附上理由讓回合繼續；Esc 拒絕並中斷"),
            ]
            try:
                ans = (await router.ask_choice("  允許？", choices, default="y", allow_free_text=True)).strip()
            except EOFError:
                if interrupt_on_cancel and not router.eof and router.on_interrupt is not None:
                    router.on_interrupt()      # Esc / Ctrl-C：拒絕並停止這個回合；附理由的拒絕才讓回合繼續
                return PermissionResult(False, "使用者取消")
            low = ans.lower()
            if low in ("y", "yes", "是"):
                return PermissionResult(True)
            if low in ("a", "always") and can_always:
                return PermissionResult(True, remember=True)
            if low in ("n", "no", "否", ""):
                return PermissionResult(False, "使用者拒絕")
            if low.startswith("n ") or low.startswith("n:"):
                return PermissionResult(False, ans[2:].strip())
            return PermissionResult(False, ans)         # 自由輸入的文字就是拒絕理由
    return can_use_tool


def make_background_permission_handler(can_use_tool: object) -> object:
    """將背景子代理的 ask 權限請求轉交給互動式權限確認介面（共用同一把 prompt_lock）。"""
    from penna.runtime.agent.agent import (
        BackgroundPermissionDecision,
        BackgroundPermissionRequest,
    )

    ev_mod = _attr("ev")

    async def handle_bg_permission(req: BackgroundPermissionRequest) -> BackgroundPermissionDecision:
        perm_req = ev_mod.PermissionRequest(
            agent=req.agent_name,
            tool_call_id=req.tool_call_id or req.request_id,
            tool=req.tool_name,
            args=req.args,
            reason=req.reason,
            suggestion=list(req.suggestion),
            persist=req.persist,
            source=req.source,
        )
        res = await can_use_tool(perm_req)
        return BackgroundPermissionDecision(
            allow=bool(res.allow),
            message=str(res.message or ""),
            remember=bool(res.remember),
        )

    return handle_bg_permission


def make_user_asker(renderer: Renderer, router: object, lock: asyncio.Lock):
    async def ask_user(q: ev.UserQuestion) -> list[ev.QuestionAnswer]:
        async with lock:
            renderer.end_stream()
            who = "penna" if q.agent == "lead" else q.agent
            return await router.ask_questions(q.questions, who=who)
    return ask_user


async def settle_other_nodes(agent: Agent) -> None:
    pool = agent.services.model_pool
    if len(pool.models) > 1:
        await pool.probe_non_lead(lead=agent.lead_model)


async def _probe_print_mode_lead(agent: Agent, lead: ModelClient) -> None:
    """Probe the lead context window (plus name/secondary nodes only when needed) in -p mode."""
    import asyncio

    probe_tasks: list[Coroutine[object, object, object]] = [lead.probe_context_window()]
    if not (getattr(lead, "name", "") or ""):
        probe_tasks.append(lead.resolve_name())
    pool = agent.services.model_pool
    if pool is not None and len(pool.models) > 1:
        probe_tasks.append(settle_other_nodes(agent))
    await asyncio.gather(*probe_tasks)
    if agent.scope.model is None:
        agent.scope.model = lead


def _apply_slot_memory_policy(
    agent: Agent,
    cfg: Config,
    *,
    force_warn: bool = False,
    allow_memory_extraction: bool = True,
) -> str | None:
    """Enforce or restore runtime recall policy from total pool slots without mutating settings.json.

    On single-slot endpoints, auto/llm recall degrades to zero-slot `keyword` matching while keeping
    `memory_extraction` active for idle `pre_compact` and clean `/exit` `session_end` boundaries
    (`turn_batch` yields in `loop.py`).
    """
    pool = getattr(getattr(agent, "services", None), "model_pool", None)
    if pool is None:
        return None
    desired_recall = (
        cfg.memory_recall
        if cfg.memory_recall is not None
        else ("auto" if cfg.memory_select else "index_only")
    )
    desired_select = desired_recall != "index_only"
    desired_extraction = bool(
        allow_memory_extraction and cfg.auto_memory and cfg.memory_extraction and not cfg.restrict_project
    )
    policy = _attr("evaluate_slot_memory_policy")(
        pool,
        memory_recall=desired_recall,
        memory_select=desired_select,
        memory_extraction=desired_extraction,
    )
    if policy.total_slots == 0:
        return None
    if policy.single_slot_limited:
        updates: dict[str, object] = {}
        if agent.config.effective_memory_recall() in ("auto", "llm"):
            updates["memory_recall"] = "keyword"
            updates["memory_select"] = True
        if allow_memory_extraction and agent.config.memory_extraction != desired_extraction:
            updates["memory_extraction"] = desired_extraction
        if updates:
            agent.reconfigure(**updates)
        known = hasattr(pool, "has_known_slots") and bool(pool.has_known_slots())
        return policy.warning if (force_warn or known) else None
    restore: dict[str, object] = {}
    if agent.config.effective_memory_recall() != desired_recall or agent.config.memory_select != desired_select:
        restore["memory_recall"] = desired_recall
        restore["memory_select"] = desired_select
    if allow_memory_extraction and agent.config.memory_extraction != desired_extraction:
        restore["memory_extraction"] = desired_extraction
    if restore:
        agent.reconfigure(**restore)
    return None


def _emit_cli_error(
    args: argparse.Namespace | None,
    console: Console | None,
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
        _attr("JsonOutput")(args.output_format == "stream-json", "").emit_error(message, stop_reason=stop_reason)
        if console is not None and console.stderr:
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


class _StartupBufferConsole:
    """Buffers Rich Console.print() calls during startup build so notices render below the welcome banner."""

    def __init__(self, console: Console) -> None:
        self._console = console
        self._buffer: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def print(self, *args: Any, **kwargs: Any) -> None:
        self._buffer.append((args, kwargs))

    def flush(self) -> None:
        pending, self._buffer = self._buffer, []
        for args, kwargs in pending:
            self._console.print(*args, **kwargs)

    def __getattr__(self, name: str) -> object:
        return getattr(self._console, name)


def try_build(
    args: argparse.Namespace,
    console: Console | StartupBufferProto,
    *,
    loaded_env: LoadedEnv | None = None,
    remote: RemoteWorkspace | None = None,
    remote_instructions: Sequence[InstructionFile] = (),
) -> tuple[Agent, Config] | None:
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
    except (FileNotFoundError, ValueError) as e:
        _emit_cli_error(args, console, _truncate_error_echo(str(e), args), stop_reason="invalid_input")
        return None


_FAST_CONFIG_SUBCOMMANDS = frozenset({"list", "get", "set", "reset"})


def _parse_fast_config(subcommand: str) -> tuple[str, str] | None:
    if not subcommand or not subcommand.startswith("/config "):
        return None
    sub, _, rest = subcommand[len("/config "):].strip().partition(" ")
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
    parsed = _parse_fast_plugin(args.subcommand)
    if parsed is None:
        return None
    sub, rest = parsed
    from penna.permission.trust import TrustStore

    workdir = Path(args.workdir).expanduser().resolve() if args.workdir else Path.cwd()
    env_trust = env_str("AGENT_TRUST").lower() in ("1", "true", "yes", "on")
    trusted = bool(args.trust) or env_trust or TrustStore.load().is_trusted(workdir)
    boot.mark("agent_built")
    return _attr("run_plugin_subcommand")(sub, rest, console, workdir=workdir, trusted=trusted)


class _ConfigOnlyAgent:
    """輕量代理物件：只給 penna config list/get/set/reset 子指令用，避免建構整個 Agent 與 ModelPool。"""

    def __init__(self, cfg: Config, mode: str) -> None:
        self.scope = SimpleNamespace(
            workdir=cfg.workdir,
            model=SimpleNamespace(name=cfg.model, provider="" if cfg.provider == "openai" else cfg.provider,
                                  base_url=cfg.base_url),
            session=SimpleNamespace(record=lambda _event: None, persist=False),
        )
        self.config = SimpleNamespace(mode=mode, language=cfg.language, max_turns=cfg.max_turns)
        self.services = SimpleNamespace(
            child_env=SimpleNamespace(register_credential=lambda _v: None),
            hooks=SimpleNamespace(prompt_hooks_enabled=False, prompt_runner=None),
            model_pool=SimpleNamespace(
                wire=lambda: None,
                set_base_sampling=lambda _s: None,
                set_window_setting=lambda _w: None,
                repetition_config=None,
                set_repetition_config=lambda _r: None,
            ),
        )

    def reconfigure(self, **kwargs: Any) -> None:
        for k, v in kwargs.items():
            if hasattr(self.config, k):
                setattr(self.config, k, v)


def _try_config_subcommand(args: argparse.Namespace, boot: BootstrapState, console: Console) -> int | None:
    parsed = _parse_fast_config(args.subcommand)
    if parsed is None:
        return None
    sub, rest = parsed
    try:
        cfg, _settings, mode, *_ = _load_config_and_settings(args, console, resolve_node=False, sync_user=False)
    except (FileNotFoundError, ValueError) as e:
        console.print(_attr("Text")(str(e), style="red"))
        return 2
    boot.mark("agent_built")

    app = _attr("App")(console=console, agent=_ConfigOnlyAgent(cfg, mode), renderer=None, cfg=cfg)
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
        res: asyncio.Task[None] = _schedule_startup_memory_consolidation(
            proj_store,
            pool,
            workspace_root=workspace_root,
            session=session,
        )
        return res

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
        cls: type[InputRouter] = _attr("InputRouter")
        return cls

    def get_renderer_cls(self) -> type[Renderer]:
        cls: type[Renderer] = _attr("Renderer")
        return cls


_APP_HOST: SessionHost = _AppHost()
PRINT_STDIN_MAX_CHARS = 1_000_000


def _sr() -> ModuleType:
    mod: ModuleType = _attr("_session_runner")
    return mod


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
    except Exception as exc:
        ctx.state.exit_code = 1
        if ctx.trace is not None:
            ctx.trace.record_error(exc, component="cli", operation="run_session", fatal=True)
        raise
    finally:
        await runner.teardown_session_run(ctx, screen=screen)
    return ctx.state.exit_code


def main(argv: Sequence[str] | None = None, *, boot: BootstrapState | None = None, args: argparse.Namespace | None = None,
         decision: TrustDecision | None = None) -> None:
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
