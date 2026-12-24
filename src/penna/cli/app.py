from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable, Coroutine, Sequence
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from penna import __version__
from penna.cli.args import (
    parse_args,
    truncate_flag_value,
    validate_base_url,
    validate_cli_args,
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
    mask_url_password,
    user_config_dir,
)

if TYPE_CHECKING:
    import argparse
    import asyncio

    from rich.console import Console

    from penna.cli.input_layer import InputRouter
    from penna.cli.lifecycle import (
        RequestInterrupter,
    )
    from penna.cli.render import (
        Renderer,
    )
    from penna.context.config import Config, LoadedEnv
    from penna.context.project import InstructionFile
    from penna.context.settings import Settings
    from penna.model.client import ModelClient
    from penna.permission.engine import PermissionEngine
    from penna.permission.trust import TrustDecision
    from penna.runtime.agent.agent import Agent
    from penna.sandbox.sandbox import SandboxPolicy, SandboxStatus
    from penna.tools.remote import RemoteWorkspace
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
    "ensure_workspace_trust": ("penna.cli.trust_gate", "ensure_workspace_trust"),
    "ensure_remote_workspace_trust": ("penna.cli.trust_gate", "ensure_remote_workspace_trust"),
    "ev": ("penna.utils.events", None),
    "redact": ("penna.utils.redact", "redact"),
    "ALIASES": ("penna.cli.commands", "ALIASES"),
    "CLASSIFIER_DISABLED_JUDGES_REASON": ("penna.cli.commands", "CLASSIFIER_DISABLED_JUDGES_REASON"),
    "CLASSIFIER_UNAVAILABLE_ROUTE_REASON": ("penna.cli.commands", "CLASSIFIER_UNAVAILABLE_ROUTE_REASON"),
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
}

_MISSING = object()


def __getattr__(name: str) -> Any:
    spec = _LAZY_IMPORTS.get(name)
    if spec is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    mod_name, attr_name = spec
    mod = importlib.import_module(mod_name)
    return mod if attr_name is None else getattr(mod, attr_name)


def _attr(name: str) -> Any:
    val = globals().get(name, _MISSING)
    return __getattr__(name) if val is _MISSING else val


def _print_errors(console: Console, errors, label: str = "設定檔讀取失敗") -> None:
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


def _sync_user_file(console: Console, loaded: Any) -> None:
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


def _resolve_sandbox_config(cfg: Any, settings: Any) -> dict[str, Any]:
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
        if getattr(cfg, "source_inputs", None) is not None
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


async def _start_sandbox_proxy(agent: Agent) -> Any:
    """Start SandboxAllowlistProxy when network is disabled and allowed_domains is configured."""
    policy = agent.services.sandbox_policy
    if policy is None or policy.allow_network or not policy.allowed_domains or policy.proxy_url:
        return None
    existing = getattr(agent.services, "sandbox_proxy", None)
    if existing is not None:
        return existing
    from dataclasses import replace

    from penna.sandbox.proxy import SandboxAllowlistProxy

    proxy = SandboxAllowlistProxy(allowed_domains=policy.allowed_domains)
    proxy_url = await proxy.start()
    updated_policy = replace(policy, proxy_url=proxy_url)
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
    from penna.context.config import legacy_dirs, user_project_dir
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

    tasks = (
        TaskStore(user_project_dir(workspace_key) / "tasks" / cfg.task_list)
        if workspace_key is not None
        else TaskStore.for_workdir(cfg.workdir, cfg.task_list)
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
    if cfg.worktrees and not is_remote:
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
        perms.classifier = PermissionClassifier(classifier_model, timeout=cfg.classifier_timeout, pool=pool)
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
    proj_store: Any,
    pool: Any,
    *,
    workspace_root: Path,
    session: Any = None,
) -> Any:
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
            if session is not None:
                try:
                    session.log("memory_consolidation_error", error=f"{type(exc).__name__}: {exc}")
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


def make_permission_prompt(console: Console, renderer: Renderer, router: InputRouter,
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
                where = "會嘗試寫進 .penna/settings.local.json，之後都不再問" if req.persist else "本次對話有效"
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


def make_background_permission_handler(can_use_tool):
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


def make_user_asker(renderer: Renderer, router: InputRouter, lock: asyncio.Lock):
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

    def __getattr__(self, name: str) -> Any:
        return getattr(self._console, name)


def try_build(
    args: argparse.Namespace,
    console: Console,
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


def run_init(args: argparse.Namespace, console: Console) -> int:
    """`penna --init` / `penna setup`: write the complete User file, put endpoint and model from the flags into it as
    Explicit Values, and put only the key into ~/.penna/.env (an existing .env is never touched)."""
    import json

    from penna.context.config import init_user_env, user_dotenv_file
    from penna.context.settings import save_local_node, save_setting
    from penna.context.user_file import sync_user_file

    text_cls = _attr("Text")
    redact_fn = _attr("redact")
    for flag, value in (("--base-url", args.base_url), ("--model", args.model)):
        if value and (mask_url_password(value) != value or redact_fn(value) != value):
            console.print(text_cls(f"{flag} 的值含密碼或金鑰，不能寫進 settings.json（金鑰只放 .env 或環境變數）", style="red"))
            return 1
    normalized_base_url = ""
    if getattr(args, "base_url", None) is not None:
        try:
            normalized_base_url = validate_base_url(str(args.base_url))
        except ValueError as e:
            console.print(text_cls(str(e), style="red"), soft_wrap=True)
            return 1
    try:
        folder = user_config_dir()
        env_path, env_created = init_user_env(args.api_key or "")
        report = sync_user_file(folder, user_dotenv_file())
        _print_errors(console, report.errors, "使用者設定檔")
        if report.errors:
            return 1
        settings_path = Path(report.path)
        given = {key: value for key, value in (("base_url", normalized_base_url),
                                               ("model", (args.model or "").strip())) if value}
        written = [key for key, value in given.items() if save_setting(key, value, "user", Path.cwd(), path=settings_path)]
        if failed := [key for key in given if key not in written]:
            console.print(text_cls(f"{'、'.join(failed)} 沒有寫進 {report.path}（檔案寫入失敗）", style="red"), soft_wrap=True)
            return 1
        existing_default: dict[str, Any] | None = None
        try:
            raw_settings = json.loads(settings_path.read_text(encoding="utf-8-sig"))
            nodes = raw_settings.get("models", {}).get("nodes", {}) if isinstance(raw_settings, dict) else {}
            if isinstance(nodes, dict) and isinstance(nodes.get("default"), dict):
                existing_default = dict(nodes["default"])
        except (OSError, ValueError):
            existing_default = None
        if "base_url" in given or ("model" in given and existing_default is not None):
            node_dict = dict(existing_default) if existing_default is not None else {"tier": "tier1"}
            node_dict.setdefault("tier", "tier1")
            if "base_url" in given:
                node_dict["base_url"] = given["base_url"]
            if "model" in given:
                node_dict["model"] = given["model"]
            if not save_local_node(settings_path, "default", node_dict):
                console.print(text_cls(f"default 模型節點沒有寫進 {report.path}（檔案寫入失敗）", style="red"), soft_wrap=True)
                return 1
    except (ValueError, RuntimeError, OSError) as e:
        console.print(text_cls(f"初始化失敗：{e}", style="red"), soft_wrap=True)
        return 1
    console.print(f"{'已建立' if report.created else '已更新' if report.changed else '已存在，沒有變動'}：{report.path}"
                  + ("（每個設定與常數都寫出內建預設值）" if report.created else ""), soft_wrap=True)
    console.print(f"{'已建立（只放金鑰）' if env_created else '已存在，未覆寫'}：{env_path}", soft_wrap=True)
    if args.api_key and not env_created:
        console.print(text_cls(f"{env_path} 已存在，--api-key 沒有寫入；請自己在裡面加上 OPENAI_API_KEY=…", style="yellow"), soft_wrap=True)
    if written:
        console.print("已寫入 " + "、".join(f"{key} = {given[key]}" for key in written) + "（你的選擇，升級時不會被預設值取代）", soft_wrap=True)
    console.print("用文字編輯器打開 settings.json 調整設定（端點位址用 model.base_url），金鑰放在 .env 的 OPENAI_API_KEY；"
                  "之後執行 penna。", soft_wrap=True)
    return 0


PRINT_STDIN_MAX_CHARS = 1_000_000


def compose_print_prompt(cli_prompt: str, stdin_text: str) -> str:
    """Combine `-p` prompt argument with piped stdin content for Unix pipe composability (ADR 0001)."""
    head = (cli_prompt or "").strip()
    piped = (stdin_text or "").strip()
    if head and piped:
        return f"{head}\n\n<stdin>\n{stdin_text.rstrip()}\n</stdin>"
    if piped:
        return piped
    return head


def _stdin_pipe_has_data(stream: Any, wait_s: float = 0.05) -> bool:
    """Return True if a non-TTY stdin stream has immediate data or is a regular file/in-memory stream.
    Returns False when stdin is an idle open pipe (e.g. parent subprocess.PIPE left open without EOF)."""
    import select
    import stat

    try:
        fd = stream.fileno()
        mode = os.fstat(fd).st_mode
    except (OSError, ValueError, AttributeError):
        return True  # StringIO or custom test stream: read normally
    if stat.S_ISREG(mode):
        return True
    if sys.platform == "win32":
        if not stat.S_ISFIFO(mode):
            return True
        try:
            import ctypes
            import msvcrt

            handle = msvcrt.get_osfhandle(fd)
            avail = ctypes.c_ulong(0)
            kernel32 = ctypes.windll.kernel32
            deadline = time.monotonic() + max(0.0, wait_s)
            while True:
                ok = kernel32.PeekNamedPipe(ctypes.c_void_p(handle), None, 0, None, ctypes.byref(avail), None)
                if avail.value > 0:
                    return True
                if not ok:
                    # ERROR_BROKEN_PIPE (109) means writer closed EOF with no unread bytes.
                    return kernel32.GetLastError() != 109
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.01)
        except (OSError, ValueError, AttributeError):
            return True
    try:
        ready, _, _ = select.select([fd], [], [], max(0.0, wait_s))
        return bool(ready)
    except (OSError, ValueError):
        return True


def _read_piped_stdin(max_chars: int = PRINT_STDIN_MAX_CHARS, *, has_cli_prompt: bool = False) -> str:
    stream = sys.stdin
    if stream is None:
        return ""
    try:
        if stream.isatty():
            return ""
        if has_cli_prompt and not _stdin_pipe_has_data(stream):
            return ""
        return stream.read(max_chars)
    except (OSError, ValueError):
        return ""


def _prepare_main(argv=None, *, boot: BootstrapState | None = None, args: argparse.Namespace | None = None,
                  decision: TrustDecision | None = None) -> int | tuple[argparse.Namespace, BootstrapState, Console]:
    boot = boot if boot is not None else BootstrapState.start()
    args = args if args is not None else parse_args(argv)
    setup_windows_console()
    print_mode = args.prompt is not None
    console = _attr("RichConsole")(highlight=False, stderr=print_mode)            # -p：stdout 只留答案（或 json），其餘一律走 stderr
    if (arg_err := validate_cli_args(args)) is not None:
        code, msg, stop_reason = arg_err
        _emit_cli_error(args, console, msg, stop_reason=stop_reason)
        return code
    if decision is None:
        boot.mark("args_parsed")
    try:
        cfg_dir = user_config_dir()
        if cfg_dir.exists() and not cfg_dir.is_dir():
            raise FileExistsError(f"PENNA_HOME 必須是資料夾，不能是檔案：{cfg_dir}")
        if args.init:
            return run_init(args, console)
        if getattr(args, "ssh", None):
            args.restricted = True
            return args, boot, console
        if args.subcommand:
            plugin_rc = _try_plugin_subcommand(args, boot, console)
            if plugin_rc is not None:
                return plugin_rc
        target_workdir = Path(args.workdir or env_raw("AGENT_WORKDIR") or os.getcwd()).expanduser().resolve()
        non_interactive = print_mode or not sys.stdin.isatty()
        boot.workdir = target_workdir
        if decision is None:
            decision = _attr("ensure_workspace_trust")(
                target_workdir,
                _attr("RichConsole")(highlight=False, stderr=True) if non_interactive else console,
                explicit_trust=bool(args.trust),
                interactive=not non_interactive,
            )
            boot.mark("trust_checked")
        args.restricted = decision.restricted
        if args.subcommand:
            fast_rc = _try_config_subcommand(args, boot, console)
            if fast_rc is not None:
                return fast_rc
    except (RuntimeError, OSError) as exc:
        _emit_cli_error(args, console, f"啟動失敗：{exc}", stop_reason="error")
        return 1
    return args, boot, console


async def amain(argv=None, *, boot: BootstrapState | None = None, args: argparse.Namespace | None = None,
                decision: TrustDecision | None = None) -> int:
    prepared = _prepare_main(argv, boot=boot, args=args, decision=decision)
    if isinstance(prepared, int):
        return prepared
    args, boot, console = prepared
    remote: RemoteWorkspace | None = None
    remote_instructions: list[InstructionFile] = []
    if getattr(args, "ssh", None):
        try:
            remote, remote_instructions = await connect_remote_target(args)
        except (RuntimeError, ValueError, OSError) as exc:
            _emit_cli_error(args, console, f"SSH 連線失敗：{exc}", stop_reason="error")
            return 1
    interactive = not args.prompt and not args.subcommand
    startup_buf = _StartupBufferConsole(console) if interactive else None
    try:
        if remote is not None:
            non_interactive = (args.prompt is not None) or not sys.stdin.isatty()
            trust_decision = _attr("ensure_remote_workspace_trust")(
                remote.canonical_uri,
                _attr("RichConsole")(highlight=False, stderr=True) if non_interactive else console,
                explicit_trust=bool(args.trust),
                interactive=not non_interactive,
            )
            args.restricted = trust_decision.restricted
            boot.mark("trust_checked")
        built = try_build(
            args,
            startup_buf if startup_buf is not None else console,
            remote=remote,
            remote_instructions=remote_instructions,
        )
    except (RuntimeError, OSError) as exc:
        if remote is not None:
            await remote.aclose()
        if startup_buf is not None:
            startup_buf.flush()
        _emit_cli_error(args, console, f"啟動失敗：{exc}", stop_reason="error")
        return 1
    except BaseException:
        if remote is not None:
            await remote.aclose()
        if startup_buf is not None:
            startup_buf.flush()
        raise
    if built is None:
        if remote is not None:
            await remote.aclose()
        if startup_buf is not None:
            startup_buf.flush()
        return 2
    agent, cfg = built
    boot.mark("agent_built")
    if args.subcommand:
        agent.scope.session.persist = False
        sub_remote = getattr(agent.services, "remote", None)
        app = _attr("App")(
            console=console,
            agent=agent,
            renderer=_attr("Renderer")(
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
                await _start_sandbox_proxy(agent)
            return 1 if (await _attr("dispatch")(args.subcommand, app)).error else 0
        finally:
            agent.discard_sidecar("shutdown")
            await agent.services.aclose()
    return await run_session(args, boot, console, agent, cfg, startup_notices=startup_buf)


def _load_cli_output_schema(args: argparse.Namespace, console: Console, out: Any, *,
                            json_out: bool) -> tuple[Any, int | None]:
    raw_path = getattr(args, "output_schema", None)
    if not raw_path:
        return None, None
    from penna.model.structured import load_output_schema

    try:
        schema = load_output_schema(raw_path)
    except (OSError, ValueError) as exc:
        msg = f"無法載入 --output-schema：{exc}"
        if json_out:
            out.emit_error(msg, stop_reason="invalid_input")
        else:
            console.print(_attr("Text")(msg, style="red"), soft_wrap=True)
        return None, 2
    if hasattr(out, "defer_done"):
        out.defer_done = True
    return schema, None


def _finalize_cli_output_schema(schema: Any, done: Any, console: Console, out: Any, *,
                                json_out: bool) -> int:
    if schema is None:
        return 0 if done and done.stop_reason == "end_turn" else 1
    if not done or done.stop_reason != "end_turn":
        if hasattr(out, "flush_done"):
            out.flush_done()
        return 1
    from penna.model.client import repair_tool_json
    from penna.model.structured import extract_structured_json

    text_cls = _attr("Text")
    try:
        parsed = extract_structured_json(done.final_text)
    except ValueError as exc:
        try:
            parsed = repair_tool_json(done.final_text)
        except ValueError:
            msg = f"模型輸出不是有效的 JSON：{exc}"
            if json_out:
                out.emit_error(msg, stop_reason="schema_validation_failed")
            else:
                console.print(text_cls(msg, style="red"), soft_wrap=True)
            return 1
    errors = schema.validate(parsed)
    if errors:
        msg = "模型輸出不符合 JSON Schema：" + "; ".join(errors[:5])
        if json_out:
            out.emit_error(msg, stop_reason="schema_validation_failed")
        else:
            console.print(text_cls(msg, style="red"), soft_wrap=True)
        return 1
    if hasattr(out, "set_structured_output"):
        out.set_structured_output(parsed)
        out.flush_done()
    return 0


def _emit_print_mode_slot_warnings(agent: Agent, cfg: Config, console: Console) -> None:
    text_cls = _attr("Text")
    diag_warn = _attr("diagnostic_warning")
    for note in _attr("window_warnings")(agent):
        console.print(diag_warn(note, console=console), soft_wrap=True)
    if (slot_note := _attr("single_slot_notice")(agent)) is not None:
        console.print(text_cls(slot_note, style="dim"))
    if (slot_mem_warn := _apply_slot_memory_policy(agent, cfg, force_warn=True, allow_memory_extraction=False)) is not None:
        console.print(diag_warn(slot_mem_warn, console=console), soft_wrap=True)


async def _run_print_mode(args: argparse.Namespace, console: Console, agent: Agent, cfg: Config, out: Any, *,
                          json_out: bool) -> int:
    text_cls = _attr("Text")
    ev_mod = _attr("ev")
    output_schema, schema_rc = _load_cli_output_schema(args, console, out, json_out=json_out)
    if schema_rc is not None:
        return schema_rc

    _emit_print_mode_slot_warnings(agent, cfg, console)

    for ran in await agent.begin_session("resume" if agent.scope.session.messages else "startup"):
        out.handle(ran)
    from penna.permission.trust import TrustStore

    is_remote = getattr(agent.services, "remote", None) is not None
    explicitly_trusted = (
        False
        if is_remote
        else (bool(getattr(args, "trust", False)) or TrustStore.load().is_trusted(cfg.workdir))
    )
    allow_print_mem_write = (
        not is_remote
        and bool(getattr(args, "allow_memory_write", False))
        and explicitly_trusted
        and not cfg.restrict_project
    )
    agent.reconfigure(
        memory_extraction=False,
        memory_read_only=not allow_print_mem_write,
    )
    if agent.services.mcp is not None and agent.services.mcp.configs:
        await agent.services.mcp.start_all(agent.scope.tools)
    raw_cli_prompt = str(args.prompt or "")
    piped_stdin = _read_piped_stdin(has_cli_prompt=bool(raw_cli_prompt.strip()))
    prompt = compose_print_prompt(raw_cli_prompt, piped_stdin)
    if not prompt:
        msg = "-p 需要提供提示文字或從標準輸入管線傳入內容。"
        if json_out:
            out.emit_error(msg, stop_reason="invalid_input")
        else:
            console.print(text_cls(msg, style="red"))
        return 2
    expanded_skill = False
    if "/" in prompt:
        proj = agent.services.project
        if proj is not None and proj.is_stale():
            agent.use_project(proj.reloaded())
        try:
            replaced = (
                _attr("skill_command_prompt")(
                    prompt, agent.services.project, agent.scope.session,
                    tool_names=agent.scope.tools.names(),
                    notify=lambda msg: console.print(text_cls(msg, style="yellow"), soft_wrap=True))
                if prompt.lstrip().startswith("/") else None
            )
            if not replaced:
                replaced = _attr("expand_inline_skills")(
                    prompt, agent.services.project, agent.scope.session,
                    tool_names=agent.scope.tools.names(),
                    notify=lambda msg: console.print(text_cls(msg, style="yellow"), soft_wrap=True))
        except OSError as e:
            msg = f"無法讀取 skill：{e}"
            if json_out:
                out.emit_error(msg)
            else:
                console.print(text_cls(msg, style="red"))
            return 1
        if replaced:
            prompt = replaced
            expanded_skill = True
    if not expanded_skill and (head := prompt.split(None, 1)[0] if prompt.strip() else "").startswith("/"):
        aliases = _attr("ALIASES")
        handlers = _attr("HANDLERS")
        if aliases.get(head.lower(), head.lower()) in handlers:
            msg = f"-p 不支援內建指令 {head}；請在互動模式使用，或把它寫成一般的問題。"
            if json_out:
                out.emit_error(msg, stop_reason="invalid_input")
            else:
                console.print(text_cls(msg, style="red"))
            return 2
    run_once_fn = _attr("run_once")
    if (args.cont or args.resume) and agent.scope.session.persist:
        from penna.context.session import session_turn_lock

        with session_turn_lock(agent.scope.session.path):
            agent.scope.session.reload_from_disk()
            done = await run_once_fn(prompt, agent, out, None, output_schema=output_schema)
    else:
        done = await run_once_fn(prompt, agent, out, None, output_schema=output_schema)
    if running_jobs := [j for j in agent.services.jobs.jobs.values() if not j.done]:   # -p does not wait for them
        out.handle(ev_mod.Notice(text=f"{len(running_jobs)} background job(s) and monitor(s) were still running and are "
                                      "stopped now: " + ", ".join(f"{j.id} ({j.command[:60]})" for j in running_jobs)))
    if running_subs := [r for r in agent.services.background_tasks.list_records() if not r.done]:
        for r in running_subs:
            agent.services.background_tasks.kill(r.id)
        out.handle(ev_mod.Notice(text=f"{len(running_subs)} detached background subagent(s) were still running in -p mode "
                                      "and were cancelled on exit: "
                                      + ", ".join(f"{r.id} ({r.agent_name or r.name})" for r in running_subs)))
    _attr("warn_trace_failure")(agent.scope.session, console)
    return _finalize_cli_output_schema(output_schema, done, console, out, json_out=json_out)



async def _setup_interactive_ui(
    app: Any, console: Console, cfg: Config, renderer: Any, screen: Any,
    interrupter: RequestInterrupter, loop: Any, unsub_ui_listeners: list[Callable[[], None]],
) -> tuple[Callable[[], None], Callable[[], None], Callable[[], None]]:
    return await _attr("setup_interactive_ui")(
        app,
        console,
        cfg,
        renderer,
        screen,
        interrupter,
        loop,
        unsub_ui_listeners,
        project_shell_rows_fn=_attr("project_shell_rows"),
    )


async def run_session(args: argparse.Namespace, boot: BootstrapState, console: Console, agent: Agent, cfg: Config, *,
                      screen=None, startup_notices: _StartupBufferConsole | None = None) -> int:
    import asyncio

    shutdown_mode = _attr("ShutdownMode")
    print_mode = args.prompt is not None
    json_out = print_mode and args.output_format != "text"
    renderer, out = _attr("build_session_renderer")(
        console, agent, cfg, screen,
        renderer_cls=_attr("Renderer"),
        print_mode=print_mode,
        json_out=json_out,
        stream_json=args.output_format == "stream-json",
        session_id=agent.scope.session.id,
    )
    interrupter = _attr("RequestInterrupter")()
    create_router = _attr("create_session_router")
    router = (
        create_router(console, agent, router_cls=_attr("InputRouter"), screen=screen, interrupter=interrupter)
        if screen is not None else None
    )
    trace = agent.scope.session.trace
    if trace is not None:
        boot.flush_to(trace)
        trace.sample_resources(active_children=agent.services.jobs.live_count(),
                               active_tasks=agent.services.background_tasks.live_count(), phase="startup")
    state = _attr("_ShutdownState")()
    main_task = asyncio.current_task()
    loop = asyncio.get_running_loop()
    interactive_tty = screen is not None or sys.stdin.isatty()

    def _request_forced_exit(*, from_screen: bool = False) -> None:
        state.mode = shutdown_mode.FORCED_CTRL_C
        state.exit_code = 130
        interrupter.quit_requested = True
        interrupter.forced_exit = True
        if state.in_shutdown:
            if state.normal_end_task is not None and not state.normal_end_task.done():
                state.normal_end_task.cancel()
            return
        if from_screen and router is not None and getattr(router, "_waiters", None):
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
    app: Any = None
    consolidation_task: asyncio.Task[Any] | None = None
    probe_task: asyncio.Task[Any] | None = None
    unsub_ui_listeners: list[Callable[[], None]] = []
    try:
        if screen is not None and screen.forced_exit_requested:
            state.mode = shutdown_mode.FORCED_CTRL_C
            state.exit_code = 130
            return 130
        remote = getattr(agent.services, "remote", None)
        if remote is not None:
            ev_mod = _attr("ev")
            remote.set_diagnostic_callback(
                lambda msg: agent.services.emit_background_event(ev_mod.Notice(text=msg))
            )
        else:
            await _start_sandbox_proxy(agent)
        lead = agent.lead_model
        if print_mode:
            if lead is not None:
                await _probe_print_mode_lead(agent, lead)
            return await _run_print_mode(args, console, agent, cfg, out, json_out=json_out)

        if lead is not None and agent.scope.model is None:
            agent.scope.model = lead
        emitted_window_notes: set[str] = set()
        emitted_slot_memory_warning = False
        probe_wait_done = False
        banner_ready = asyncio.Event()

        async def _probe_models_bg() -> None:
            nonlocal emitted_slot_memory_warning
            if lead is None:
                return
            try:
                results = await asyncio.gather(
                    lead.resolve_name(),
                    lead.probe_context_window(),
                    settle_other_nodes(agent),
                    return_exceptions=True,
                )
                for res in results:
                    if isinstance(res, asyncio.CancelledError):
                        raise res
                    if isinstance(res, Exception) and trace is not None:
                        trace.record_error(res, component="cli", operation="probe_models_bg", fatal=False)
                if state.in_shutdown or interrupter.quit_requested:
                    return
                if not probe_wait_done:
                    return
                await banner_ready.wait()
                if state.in_shutdown or interrupter.quit_requested:
                    return
                slot_warn = _apply_slot_memory_policy(agent, cfg, force_warn=True)
                if slot_warn and not emitted_slot_memory_warning:
                    emitted_slot_memory_warning = True
                    console.print(_attr("diagnostic_warning")(slot_warn, console=console), soft_wrap=True)
                if screen is not None:
                    screen.invalidate_status()
                    if hasattr(screen, "mark_dirty"):
                        screen.mark_dirty("status", "transcript")
                    diag_warn = _attr("diagnostic_warning")
                    for note in _attr("window_warnings")(agent):
                        if note not in emitted_window_notes:
                            emitted_window_notes.add(note)
                            console.print(diag_warn(note, console=console), soft_wrap=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if trace is not None:
                    trace.record_error(exc, component="cli", operation="probe_models_bg", fatal=False)

        if lead is not None:
            probe_task = asyncio.create_task(_probe_models_bg())
            try:
                await asyncio.wait_for(asyncio.shield(probe_task), timeout=0.5)
            except asyncio.TimeoutError:
                pass
        probe_wait_done = True

        name = (lead.name or cfg.model or "") if lead is not None else ""
        raw_window_notes = list(_attr("window_warnings")(agent))
        if probe_task is not None and not probe_task.done():
            startup_window_notes = [n for n in raw_window_notes if "尚未探測" not in n]
        else:
            startup_window_notes = raw_window_notes
        emitted_window_notes.update(startup_window_notes)
        startup_slot_note = _attr("single_slot_notice")(agent)
        startup_hook_events = await agent.begin_session("resume" if agent.scope.session.messages else "startup")
        consolidation_task = _attr("prepare_startup_memory")(
            agent, cfg, schedule_consolidation_fn=_schedule_startup_memory_consolidation,
        )
        startup_slot_memory_warn = _apply_slot_memory_policy(agent, cfg, force_warn=False)
        emitted_slot_memory_warning = bool(startup_slot_memory_warn)
        if startup_slot_memory_warn:
            startup_window_notes.append(startup_slot_memory_warn)
        pool_obj = getattr(getattr(agent, "services", None), "model_pool", None)
        if pool_obj is not None and hasattr(pool_obj, "add_slot_listener"):
            def _on_slots_changed() -> None:
                nonlocal emitted_slot_memory_warning
                if state.in_shutdown or interrupter.quit_requested:
                    return
                warn = _apply_slot_memory_policy(agent, cfg, force_warn=False)
                if warn and not emitted_slot_memory_warning:
                    emitted_slot_memory_warning = True
                    console.print(_attr("diagnostic_warning")(warn, console=console), soft_wrap=True)

            pool_obj.add_slot_listener(_on_slots_changed)
        if router is None:
            router = create_router(console, agent, router_cls=_attr("InputRouter"))
        app, can_use_tool = _attr("wire_interactive_session")(
            console, agent, cfg, renderer, router, interrupter,
            screen=screen,
            make_permission_prompt_fn=make_permission_prompt,
            make_bg_handler_fn=make_background_permission_handler,
            make_user_asker_fn=make_user_asker,
            cycle_mode_fn=cycle_permission_mode,
        )
        attach_ui_callbacks: Callable[[], None] | None = None
        invalidate_tasks: Callable[[], None] | None = None
        mark_tasks_turn_boundary: Callable[[], None] | None = None
        if interactive_tty:
            attach_ui_callbacks, invalidate_tasks, mark_tasks_turn_boundary = await _setup_interactive_ui(
                app, console, cfg, renderer, screen, interrupter, loop, unsub_ui_listeners,
            )
        with (screen.suspend_frames() if screen is not None else nullcontext()):
            _attr("print_startup_banner")(
                console, agent, cfg,
                version=__version__, model_name=name, screen=screen,
                startup_notices=startup_notices,
                startup_window_notes=startup_window_notes,
                startup_slot_note=startup_slot_note,
                startup_hook_events=startup_hook_events,
                out=out, attach_ui_callbacks=attach_ui_callbacks,
            )
        banner_ready.set()
        if screen is not None:
            screen.flush_now()
        await _attr("start_mcp_and_notices")(console, agent, router)
        await _attr("run_interactive_loop")(
            app, console, agent, renderer, router, screen, interrupter, can_use_tool, boot, trace,
            interactive_tty=interactive_tty,
            invalidate_tasks=invalidate_tasks,
            mark_tasks_turn_boundary=mark_tasks_turn_boundary,
            probe_task=probe_task,
        )
    except asyncio.CancelledError:
        if not interrupter.quit_requested:
            raise
        if main_task is not None:
            main_task.uncancel()
        state.mode = shutdown_mode.FORCED_CTRL_C
        state.exit_code = 130
    except Exception as exc:
        state.exit_code = 1
        if trace is not None:
            trace.record_error(exc, component="cli", operation="run_session", fatal=True)
        raise
    finally:
        if probe_task is not None and not probe_task.done():
            probe_task.cancel()
            await asyncio.gather(probe_task, return_exceptions=True)
        await _attr("_teardown_session")(
            state, console, agent, out, app, router, screen, interrupter, loop, trace,
            consolidation_task, unsub_ui_listeners,
            print_mode=print_mode, interactive_tty=interactive_tty, startup_notices=startup_notices,
        )
    return state.exit_code


def main(argv=None, *, boot: BootstrapState | None = None, args: argparse.Namespace | None = None,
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
