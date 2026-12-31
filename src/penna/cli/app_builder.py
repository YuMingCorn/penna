"""CLI agent assembly, config-only lightweight agent, and print-mode lead probing."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from rich.text import Text

from penna.cli.app_config import (
    ConsolePrintProto,
    build_sandbox_and_perms,
    load_config_and_settings,
    print_errors,
)
from penna.cli.app_workspace import attach_workspace_features, settle_other_nodes
from penna.config.primitives import ChildEnv, user_config_dir
from penna.context.config import (
    Config,
    LoadedEnv,
    compaction_for,
    migrate_legacy_project_folders,
    profile_guards,
    resolve_web_search_settings,
    traces_root,
)
from penna.context.session import Session
from penna.model.pool import ModelPool
from penna.model.repetition import RepetitionConfig
from penna.permission.checkpoint import CheckpointManager
from penna.runtime.agent.agent import Agent, RunConfig, RuntimeServices
from penna.runtime.core.hooks import HookDispatcher
from penna.tools import default_tools
from penna.tools.bash import JobManager
from penna.tools.mcp import MCPManager
from penna.tools.mcp.oauth import OAuthTokenStore
from penna.tools.remote.worktree import RemoteWorktreeManager
from penna.tools.web_search import SearchConfig, SearchError, validate_search_config

if TYPE_CHECKING:
    import argparse

    from penna.context.project import InstructionFile
    from penna.context.settings import Settings
    from penna.model.client import ModelClient
    from penna.tools.remote import RemoteWorkspace


def _normalize_memory_recall(
    raw: str | None,
) -> Literal["auto", "index_only", "keyword", "llm"] | None:
    if raw == "auto":
        return "auto"
    if raw == "index_only":
        return "index_only"
    if raw == "keyword":
        return "keyword"
    if raw == "llm":
        return "llm"
    return None


def _default_repetition_config(cfg: Config) -> RepetitionConfig:
    return RepetitionConfig(
        enabled=bool(cfg.repetition_guard),
        max_repeats=int(cfg.repetition_max_repeats),
        max_channel_chars=int(cfg.repetition_max_chars),
    )


def _open_session(
    args: argparse.Namespace,
    cfg: Config,
    *,
    sandbox_dict: dict[str, object],
    workspace_key: str | None,
) -> Session:
    if getattr(args, "trace", False):
        cfg.trace_enabled = True
    trace_root = traces_root(workspace_key if workspace_key is not None else cfg.workdir, cfg.trace_dir)
    if args.resume:
        return Session.load(
            cfg.workdir,
            args.resume,
            trace_root,
            trace_enabled=cfg.trace_enabled,
            sandbox_status=sandbox_dict,
            workspace_key=workspace_key,
        )
    if args.cont:
        return Session.latest(
            cfg.workdir,
            trace_root,
            trace_enabled=cfg.trace_enabled,
            sandbox_status=sandbox_dict,
            workspace_key=workspace_key,
        )
    return Session.create(
        cfg.workdir,
        traces_root=trace_root,
        trace_enabled=cfg.trace_enabled,
        sandbox_status=sandbox_dict,
        workspace_key=workspace_key,
    )


def _build_web_search_config(
    cfg: Config,
    settings: Settings,
    console: ConsolePrintProto,
    child_env: ChildEnv,
    project_env_names: frozenset[str],
) -> SearchConfig | None:
    ws_settings, ws_errors = resolve_web_search_settings(
        settings.web_search,
        cfg.source_inputs,
        project_env_names=project_env_names,
    )
    print_errors(console, ws_errors, "WebSearch 設定錯誤")
    if not ws_settings.is_configured:
        return None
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
        print_errors(console, [str(exc)], "WebSearch 設定錯誤")
        return None
    return candidate_ws


def build(
    args: argparse.Namespace,
    console: ConsolePrintProto,
    *,
    loaded_env: LoadedEnv | None = None,
    remote: RemoteWorkspace | None = None,
    remote_instructions: Sequence[InstructionFile] = (),
    load_env_fn: Callable[[], LoadedEnv] | None = None,
    load_settings_fn: Callable[..., Settings] | None = None,
    repetition_config_fn: Callable[[Config], RepetitionConfig] | None = None,
) -> tuple[Agent, Config]:
    """Assemble the Agent, ModelPool, PermissionEngine, Session, and workspace services."""
    print_mode = getattr(args, "prompt", None) is not None
    sync_user = (not print_mode) or (user_config_dir() / "settings.baseline.json").is_file()
    (
        cfg,
        settings,
        mode,
        loaded,
        child_env,
        project_env_names,
        default_node,
        node_errors,
        node_warnings,
    ) = load_config_and_settings(
        args,
        console,
        resolve_node=True,
        sync_user=sync_user,
        loaded_env=loaded_env,
        remote=remote,
        load_env_fn=load_env_fn,
        load_settings_fn=load_settings_fn,
    )

    is_remote = remote is not None
    workspace_key = remote.canonical_uri if remote is not None else None
    sandbox_policy, sandbox_status, perms = build_sandbox_and_perms(cfg, settings, remote)
    sandbox_dict = sandbox_status.to_dict()

    rep_cfg = (
        _default_repetition_config(cfg) if repetition_config_fn is None else repetition_config_fn(cfg)
    )
    pool = ModelPool.from_settings(
        settings,
        cfg,
        default_node=default_node,
        repetition_config=rep_cfg,
        inline_tool_calls=cfg.inline_tool_calls,
        child_env=child_env,
    )
    print_errors(console, [*node_errors, *pool.errors])
    for warning in dict.fromkeys([*node_warnings, *pool.warnings]):
        console.print(Text(warning, style="yellow"))
    lead_model = pool.for_role("lead") if pool.is_configured else None
    if not is_remote:
        for line in migrate_legacy_project_folders(cfg.workdir):
            console.print(Text(line, style="yellow"), soft_wrap=True)
    session = _open_session(args, cfg, sandbox_dict=sandbox_dict, workspace_key=workspace_key)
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
        console.print(Text(f"· {downgrade.tui_notice()}", style="yellow"), soft_wrap=True)
    run_config = RunConfig(
        mode=mode,
        max_turns=cfg.max_turns,
        compaction=compaction_for(cfg),
        language=cfg.language,
        guards=profile_guards(cfg),
        memory_select=cfg.memory_select,
        memory_recall=_normalize_memory_recall(cfg.memory_recall),
        memory_read_only=(
            True
            if (is_remote or (print_mode and not bool(getattr(args, "allow_memory_write", False))))
            else bool(cfg.restrict_project)
        ),
        memory_extraction_skip_external=cfg.memory_extraction_skip_external,
        llm_judges_enabled=cfg.llm_judges_enabled,
        default_subagent_background=not print_mode,
        token_budget=cfg.max_query_tokens or "auto",
    )
    checkpoints = (
        CheckpointManager(
            cfg.workdir,
            disabled_reason="Checkpoints are not supported on remote SSH targets in v1 (ADR 0011).",
        )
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
    web_search_cfg = _build_web_search_config(cfg, settings, console, child_env, project_env_names)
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
    attach_workspace_features(
        agent,
        cfg,
        settings,
        console,
        loaded,
        project_env_names,
        child_env,
        remote=remote,
        remote_instructions=remote_instructions,
        remote_worktree_cls=RemoteWorktreeManager,
    )
    return agent, cfg


async def probe_print_mode_lead(agent: Agent, lead: ModelClient) -> None:
    """Probe the lead context window (plus name/secondary nodes only when needed) in -p mode."""
    probe_tasks: list[Awaitable[object]] = []
    probe_fn = getattr(lead, "probe_context_window", None)
    if callable(probe_fn):
        res = probe_fn()
        if isinstance(res, Awaitable):
            probe_tasks.append(res)
    if not (getattr(lead, "name", "") or ""):
        resolve_fn = getattr(lead, "resolve_name", None)
        if callable(resolve_fn):
            res = resolve_fn()
            if isinstance(res, Awaitable):
                probe_tasks.append(res)
    pool = agent.services.model_pool
    if pool is not None and len(pool.models) > 1:
        probe_tasks.append(settle_other_nodes(agent))
    if probe_tasks:
        await asyncio.gather(*probe_tasks)
    if agent.scope.model is None:
        agent.scope.model = lead


@dataclass
class _ConfigOnlyModel:
    name: str
    provider: str
    base_url: str


@dataclass
class _ConfigOnlySession:
    persist: bool = False

    def record(self, _event: object) -> None:
        return None


@dataclass
class _ConfigOnlyScope:
    workdir: Path
    model: _ConfigOnlyModel
    session: _ConfigOnlySession


@dataclass
class _ConfigOnlyRunConfig:
    mode: str
    language: str
    max_turns: int


class _ConfigOnlyChildEnv:
    def register_credential(self, _value: object) -> None:
        return None


@dataclass
class _ConfigOnlyHooks:
    prompt_hooks_enabled: bool = False
    prompt_runner: object = None


@dataclass
class _ConfigOnlyPool:
    repetition_config: object = None

    def wire(self) -> None:
        return None

    def set_base_sampling(self, _sampling: object) -> None:
        return None

    def set_window_setting(self, _window: object) -> None:
        return None

    def set_repetition_config(self, _config: object) -> None:
        return None


@dataclass
class _ConfigOnlyServices:
    child_env: _ConfigOnlyChildEnv
    hooks: _ConfigOnlyHooks
    model_pool: _ConfigOnlyPool


class ConfigOnlyAgent:
    """Lightweight agent stub for `penna config list/get/set/reset` without building Agent or ModelPool."""

    def __init__(self, cfg: Config, mode: str) -> None:
        self.scope = _ConfigOnlyScope(
            workdir=cfg.workdir,
            model=_ConfigOnlyModel(
                name=cfg.model,
                provider="" if cfg.provider == "openai" else cfg.provider,
                base_url=cfg.base_url,
            ),
            session=_ConfigOnlySession(),
        )
        self.config = _ConfigOnlyRunConfig(mode=mode, language=cfg.language, max_turns=cfg.max_turns)
        self.services = _ConfigOnlyServices(
            child_env=_ConfigOnlyChildEnv(),
            hooks=_ConfigOnlyHooks(),
            model_pool=_ConfigOnlyPool(),
        )

    def reconfigure(self, **kwargs: object) -> None:
        """Apply supported config-only field updates without dynamic attribute mutation."""
        mode = kwargs.get("mode")
        if isinstance(mode, str):
            self.config.mode = mode
        language = kwargs.get("language")
        if isinstance(language, str):
            self.config.language = language
        max_turns = kwargs.get("max_turns")
        if isinstance(max_turns, int) and not isinstance(max_turns, bool):
            self.config.max_turns = max_turns
