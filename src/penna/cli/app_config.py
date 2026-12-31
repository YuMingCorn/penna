"""CLI configuration loading, remote SSH connection, sandbox policy, and slot-memory policy helpers."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Protocol, TypedDict

from rich.text import Text

from penna.config.defaults import set_constant_overrides
from penna.config.modes import normalize_mode
from penna.config.primitives import LOCAL_PROVIDER, ChildEnv, env_str, user_config_dir
from penna.config.sources import describe, hidden_by_environment
from penna.context.config import (
    Config,
    LoadedEnv,
    apply_model_profile,
    collect_sources,
    env_workdir,
    explicit_profile_fields,
    flags_from_args,
    load_env,
    resolve_config_settings,
    user_project_dir,
)
from penna.context.project import InstructionFile
from penna.context.settings import Settings, load_settings, local_settings_path
from penna.context.user_file import sync_user_file as sync_user_file_store
from penna.model.dialect import parse_engine
from penna.model.pool import (
    ModelNodeConfig,
    SlotMemoryPolicy,
    default_node_config,
    evaluate_slot_memory_policy,
    resolve_api_key,
)
from penna.permission.engine import PermissionEngine
from penna.permission.trust import TrustStore, without_project_dotenv
from penna.sandbox.proxy import SandboxAllowlistProxy
from penna.sandbox.sandbox import (
    SandboxPolicy,
    SandboxStatus,
    detect_sandbox_status,
    parse_allowed_domains,
    remote_ssh_sandbox_status,
)
from penna.tools.remote import RemoteError, RemoteWorkspace
from penna.utils.remote import parse_ssh_target

if TYPE_CHECKING:
    import argparse

    from rich.console import Console

    from penna.cli.bootstrap import BootstrapState
    from penna.runtime.agent.agent import Agent


class ConsolePrintProto(Protocol):
    """Minimal console printing contract shared by Rich Console and startup notice buffers."""

    def print(self, *objects: object, soft_wrap: bool | None = None) -> None: ...


class SandboxConfigDict(TypedDict):
    """Resolved sandbox configuration fields after trust-boundary filtering."""

    sandbox_backend: str
    sandbox_allow_network: bool
    sandbox_allowed_domains: str
    sandbox_docker_image: str
    sandbox_wsl_distro: str


LoadedConfigResult = tuple[
    Config,
    Settings,
    str,
    LoadedEnv,
    ChildEnv,
    frozenset[str],
    ModelNodeConfig | None,
    list[str],
    list[str],
]

_SANDBOX_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "sandbox_backend",
        "sandbox_allow_network",
        "sandbox_allowed_domains",
        "sandbox_docker_image",
        "sandbox_wsl_distro",
    }
)

_FAST_CONFIG_SUBCOMMANDS: frozenset[str] = frozenset({"list", "get", "set", "reset"})


def print_errors(
    console: ConsolePrintProto,
    errors: Sequence[str],
    label: str = "設定檔讀取失敗",
) -> None:
    """Print each configuration or validation error line to the console."""
    for err in errors:
        console.print(Text(f"{label}：{err}", style="red"), soft_wrap=True)


async def connect_remote_target(args: argparse.Namespace) -> tuple[RemoteWorkspace, list[InstructionFile]]:
    """Connect the single-pipe SSH worker and read non-executable remote instruction files."""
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


def sync_user_file(console: ConsolePrintProto, loaded: LoadedEnv) -> None:
    """Create or update ~/.penna/settings.json and its baseline before settings are read."""
    files = {f.source: f for f in getattr(loaded, "dotenv", ())}
    report = sync_user_file_store(user_config_dir(), files.get("user_env"), files.get("packaged_env"))
    for line in report.notices():
        style = "yellow" if line.startswith("· 內建預設值有更新") else "dim"
        console.print(Text(line, style=style), soft_wrap=True)
    print_errors(console, report.errors, "使用者設定檔")


def _safe_str_value(
    key: str,
    default: str,
    safe_resolved: Mapping[str, object] | None,
    user_layer: Mapping[str, object],
) -> str:
    if safe_resolved is not None and key in safe_resolved:
        entry = safe_resolved[key]
        raw = getattr(entry, "value", default)
        return raw if isinstance(raw, str) else str(raw)
    raw_user = user_layer.get(key, default)
    return raw_user if isinstance(raw_user, str) else str(raw_user)


def _safe_bool_value(
    key: str,
    default: bool,
    safe_resolved: Mapping[str, object] | None,
    user_layer: Mapping[str, object],
) -> bool:
    if safe_resolved is not None and key in safe_resolved:
        entry = safe_resolved[key]
        raw = getattr(entry, "value", default)
        return bool(raw)
    return bool(user_layer.get(key, default))


def resolve_sandbox_config(cfg: Config, settings: Settings) -> SandboxConfigDict:
    """Return sandbox config values with project/local overrides ignored when restrict_project is True."""
    values: SandboxConfigDict = {
        "sandbox_backend": cfg.sandbox_backend,
        "sandbox_allow_network": cfg.sandbox_allow_network,
        "sandbox_allowed_domains": cfg.sandbox_allowed_domains,
        "sandbox_docker_image": cfg.sandbox_docker_image,
        "sandbox_wsl_distro": cfg.sandbox_wsl_distro,
    }
    if not getattr(cfg, "restrict_project", False):
        return values
    safe_layers = {
        scope: vals for scope, vals in settings.layers.items() if scope not in ("project", "local")
    }
    safe_resolved: Mapping[str, object] | None = (
        resolve_config_settings(cfg.source_inputs, safe_layers, settings.generated_settings())
        if cfg.source_inputs is not None
        else None
    )
    user_layer = settings.layers.get("user", {})
    scopes = settings.config_scopes
    if scopes.get("sandbox_backend") in ("project", "local"):
        values["sandbox_backend"] = _safe_str_value("sandbox_backend", "auto", safe_resolved, user_layer)
    if scopes.get("sandbox_allow_network") in ("project", "local"):
        values["sandbox_allow_network"] = _safe_bool_value(
            "sandbox_allow_network", False, safe_resolved, user_layer
        )
    if scopes.get("sandbox_allowed_domains") in ("project", "local"):
        values["sandbox_allowed_domains"] = _safe_str_value(
            "sandbox_allowed_domains", "", safe_resolved, user_layer
        )
    if scopes.get("sandbox_docker_image") in ("project", "local"):
        values["sandbox_docker_image"] = _safe_str_value(
            "sandbox_docker_image", "alpine:latest", safe_resolved, user_layer
        )
    if scopes.get("sandbox_wsl_distro") in ("project", "local"):
        values["sandbox_wsl_distro"] = _safe_str_value(
            "sandbox_wsl_distro", "", safe_resolved, user_layer
        )
    return values


async def start_sandbox_proxy(agent: Agent) -> SandboxAllowlistProxy | None:
    """Start SandboxAllowlistProxy when network is disabled and allowed_domains is configured."""
    policy = agent.services.sandbox_policy
    if policy is None or policy.allow_network or not policy.allowed_domains or policy.proxy_url:
        return None
    existing = agent.services.sandbox_proxy
    if existing is not None:
        return existing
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


def _load_env_for_scope(
    loaded_env: LoadedEnv | None,
    *,
    restricted: bool,
    is_remote: bool,
    load_env_fn: Callable[[], LoadedEnv],
) -> LoadedEnv:
    if loaded_env is not None:
        return loaded_env
    if restricted or is_remote:
        with without_project_dotenv():
            return load_env_fn()
    return load_env_fn()


def _resolve_workdir(args: argparse.Namespace, remote: RemoteWorkspace | None) -> Path:
    if remote is not None:
        workdir = user_project_dir(remote.canonical_uri)
        workdir.mkdir(parents=True, exist_ok=True)
        return workdir
    return Path(args.workdir).expanduser().resolve() if args.workdir else env_workdir()


def _filter_effective_layers(
    settings: Settings,
    *,
    restricted: bool,
    is_remote: bool,
) -> dict[str, dict[str, object]]:
    if not (restricted or is_remote):
        return settings.layers
    return {
        scope: (
            {k: v for k, v in vals.items() if k not in _SANDBOX_CONFIG_KEYS}
            if scope in ("project", "local")
            else vals
        )
        for scope, vals in settings.layers.items()
    }


def _resolve_default_node_if_needed(
    cfg: Config,
    settings: Settings,
    *,
    resolve_node: bool,
) -> tuple[ModelNodeConfig | None, list[str], list[str]]:
    node_errors: list[str] = []
    node_warnings: list[str] = []
    needs_node = (
        resolve_node
        or bool((settings.nodes or {}).get("default"))
        or ((cfg.provider or LOCAL_PROVIDER).strip().lower() != LOCAL_PROVIDER)
    )
    if not needs_node:
        return None, node_errors, node_warnings
    default_node = default_node_config(settings, cfg, node_errors, node_warnings)
    cfg.base_url, cfg.model, cfg.engine = default_node.base_url, default_node.model, default_node.engine
    cfg.provider = default_node.provider
    cfg.api_key = resolve_api_key(default_node)[0]
    return default_node, node_errors, node_warnings


def load_config_and_settings(
    args: argparse.Namespace,
    console: ConsolePrintProto,
    *,
    resolve_node: bool = True,
    sync_user: bool = True,
    loaded_env: LoadedEnv | None = None,
    remote: RemoteWorkspace | None = None,
    load_env_fn: Callable[[], LoadedEnv] | None = None,
    load_settings_fn: Callable[..., Settings] | None = None,
) -> LoadedConfigResult:
    """Load dotenv, user/project settings, resolved Config, and optional default model node."""
    restricted = bool(getattr(args, "restricted", False))
    is_remote = remote is not None
    child_env = ChildEnv()
    loaded = _load_env_for_scope(
        loaded_env,
        restricted=restricted,
        is_remote=is_remote,
        load_env_fn=load_env if load_env_fn is None else load_env_fn,
    )
    if loaded.unreadable:
        joined = "、".join(loaded.unreadable)
        console.print(
            Text(f"· .env 檔不是 UTF-8，已略過：{joined}（請另存成 UTF-8）", style="yellow"),
            soft_wrap=True,
        )
    child_env.dotenv_names |= loaded.names | set(getattr(args, "dotenv_names", ()))
    project_env_names = loaded.project_dotenv_names | frozenset(getattr(args, "dotenv_project_names", ()))
    workdir = _resolve_workdir(args, remote)
    if sync_user:
        sync_user_file(console, loaded)
    settings_loader = load_settings if load_settings_fn is None else load_settings_fn
    settings = (
        settings_loader(workdir, restrict_project=True, include_project=False)
        if is_remote
        else settings_loader(workdir, restrict_project=restricted)
    )
    set_constant_overrides(settings.constants)
    inputs = collect_sources(loaded, child_env.dotenv_names, flags_from_args(args))
    effective_layers = _filter_effective_layers(settings, restricted=restricted, is_remote=is_remote)
    resolved = resolve_config_settings(inputs, effective_layers, settings.generated_settings())
    cfg = Config.from_resolved(resolved)
    cfg.workdir = workdir
    cfg.source_inputs = inputs
    cfg.restrict_project = restricted
    print_errors(console, settings.errors)
    hidden = {key: found for key, r in resolved.items() if (found := hidden_by_environment(r))}
    if hidden:
        summary = "、".join(
            f"{key}（{describe(resolved[key])} 蓋過 {'、'.join(c.source for c in found)} 範圍的設定）"
            for key, found in hidden.items()
        )
        console.print(
            Text(f"· 設定檔的值被更高優先的來源蓋過：{summary}；/config get <鍵> 可看細節", style="yellow"),
            soft_wrap=True,
        )
    try:
        cfg.engine = parse_engine(cfg.engine)
    except ValueError as exc:
        console.print(Text(f"AGENT_ENGINE：{exc}；改用 auto", style="red"))
        cfg.engine = "auto"
    default_node, node_errors, node_warnings = _resolve_default_node_if_needed(
        cfg, settings, resolve_node=resolve_node
    )
    apply_model_profile(cfg, str(resolved["model_profile"].value), explicit_profile_fields(resolved))
    mode = normalize_mode(cfg.mode)
    return cfg, settings, mode, loaded, child_env, project_env_names, default_node, node_errors, node_warnings


def build_sandbox_and_perms(
    cfg: Config,
    settings: Settings,
    remote: RemoteWorkspace | None,
) -> tuple[SandboxPolicy | None, SandboxStatus, PermissionEngine]:
    """Build sandbox policy/status and the PermissionEngine for local or remote workspaces."""
    if remote is not None:
        sandbox_policy: SandboxPolicy | None = None
        sandbox_status = remote_ssh_sandbox_status(remote.target.display_label())
    else:
        sandbox_cfg = resolve_sandbox_config(cfg, settings)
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


def _desired_memory_targets(
    cfg: Config,
    *,
    allow_memory_extraction: bool,
) -> tuple[str, bool, bool]:
    desired_recall = (
        cfg.memory_recall
        if cfg.memory_recall is not None
        else ("auto" if cfg.memory_select else "index_only")
    )
    desired_select = desired_recall != "index_only"
    desired_extraction = bool(
        allow_memory_extraction and cfg.auto_memory and cfg.memory_extraction and not cfg.restrict_project
    )
    return desired_recall, desired_select, desired_extraction


def apply_slot_memory_policy(
    agent: Agent,
    cfg: Config,
    *,
    force_warn: bool = False,
    allow_memory_extraction: bool = True,
    evaluate_policy_fn: Callable[..., SlotMemoryPolicy] | None = None,
) -> str | None:
    """Enforce or restore runtime recall policy from total pool slots without mutating settings.json."""
    pool = getattr(getattr(agent, "services", None), "model_pool", None)
    if pool is None:
        return None
    desired_recall, desired_select, desired_extraction = _desired_memory_targets(
        cfg, allow_memory_extraction=allow_memory_extraction
    )
    evaluator = evaluate_slot_memory_policy if evaluate_policy_fn is None else evaluate_policy_fn
    policy = evaluator(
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
        has_known_fn = getattr(pool, "has_known_slots", None)
        known = callable(has_known_fn) and bool(has_known_fn())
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


def parse_fast_config(subcommand: str) -> tuple[str, str] | None:
    """Parse `/config <list|get|set|reset> <rest>` subcommands eligible for lightweight execution."""
    if not subcommand or not subcommand.startswith("/config "):
        return None
    sub, _, rest = subcommand[len("/config ") :].strip().partition(" ")
    sub_l = sub.lower()
    return (sub_l, rest) if sub_l in _FAST_CONFIG_SUBCOMMANDS else None


def parse_fast_plugin(subcommand: str) -> tuple[str, str] | None:
    """Parse `/plugin` or `/plugins` CLI subcommands eligible for lightweight execution."""
    if not subcommand:
        return None
    head, _, tail = subcommand.strip().partition(" ")
    if head.lower() not in ("/plugin", "/plugins"):
        return None
    sub, _, rest = tail.strip().partition(" ")
    return sub.lower(), rest


def try_plugin_subcommand(
    args: argparse.Namespace,
    boot: BootstrapState,
    console: Console,
    *,
    run_plugin_subcommand_fn: Callable[..., int | None],
) -> int | None:
    """Execute a lightweight `penna plugin ...` subcommand without constructing an Agent."""
    parsed = parse_fast_plugin(args.subcommand)
    if parsed is None:
        return None
    sub, rest = parsed
    workdir = Path(args.workdir).expanduser().resolve() if args.workdir else Path.cwd()
    env_trust = env_str("AGENT_TRUST").lower() in ("1", "true", "yes", "on")
    trusted = bool(args.trust) or env_trust or TrustStore.load().is_trusted(workdir)
    boot.mark("agent_built")
    return run_plugin_subcommand_fn(sub, rest, console, workdir=workdir, trusted=trusted)
