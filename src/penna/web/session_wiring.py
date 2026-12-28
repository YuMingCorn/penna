"""Session hooks, MCP manager, and remote disablement wiring for Web sessions."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from penna.config.primitives import ChildEnv, user_config_dir
from penna.context.plugins import approved_plugin_hooks, approved_plugin_mcp
from penna.context.session_mode import (
    compute_trust_downgrade,
    replayed_permission_mode,
    resolve_replayed_permission_mode,
)
from penna.runtime.core.hooks import HookDispatcher
from penna.tools.mcp import MCPManager
from penna.tools.mcp.oauth import OAuthTokenStore
from penna.utils.remote import is_remote_uri

if TYPE_CHECKING:
    from collections.abc import Sequence

    from penna.context.project import ProjectContext
    from penna.context.settings import RiskItem, Settings
    from penna.runtime.agent.agent import RuntimeServices
    from penna.sandbox.sandbox import SandboxPolicy
    from penna.tools.remote.backend import RemoteWorkspace

__all__ = [
    "build_session_hooks_and_mcp",
    "build_trust_downgrade_payload",
    "replay_session_permission_mode",
    "wire_session_hooks_and_mcp",
]


def replay_session_permission_mode(
    wal_path: Path | None,
    *,
    configured_mode: str,
    restricted: bool,
) -> tuple[str, str | None]:
    """Replay the latest persisted session permission_mode from WAL, clamping unprompted modes when untrusted."""
    replayed = replayed_permission_mode(wal_path)
    return resolve_replayed_permission_mode(
        configured_mode,
        replayed_mode=replayed,
        restricted=restricted,
    )


def build_trust_downgrade_payload(
    skipped: Sequence[RiskItem],
    *,
    restricted: bool,
    clamped_session_mode: str | None = None,
) -> dict[str, object] | None:
    """Return serialized trustDowngrade payload when untrusted restriction stripped rules or clamped modes."""
    info = compute_trust_downgrade(
        skipped,
        restricted=restricted,
        clamped_session_mode=clamped_session_mode,
    )
    return info.to_payload() if info.downgraded else None


def build_session_hooks_and_mcp(
    workdir: Path,
    settings: Settings,
    *,
    child_env: ChildEnv,
    sandbox_policy: SandboxPolicy,
    project_path: str,
    remote: RemoteWorkspace | None = None,
) -> tuple[HookDispatcher, MCPManager | None, bool]:
    """Construct the session HookDispatcher and optional MCPManager while resolving remote mode."""
    is_remote = (remote is not None) or is_remote_uri(project_path)
    mcp_mgr = (
        None
        if is_remote
        else MCPManager(
            settings.mcp_servers,
            workdir=workdir,
            child_env=child_env,
            sandbox_policy=sandbox_policy,
            oauth_token_store=OAuthTokenStore(user_config_dir() / "mcp_oauth_tokens.json"),
        )
    )
    hooks = HookDispatcher(workdir, child_env=child_env, sandbox_policy=sandbox_policy)
    return hooks, mcp_mgr, is_remote


def wire_session_hooks_and_mcp(
    services: RuntimeServices,
    settings: Settings,
    proj_ctx: ProjectContext,
    *,
    is_remote: bool,
) -> None:
    """Wire approved plugin/user hooks and MCP server configs while honoring ADR 0011 remote disablement."""
    if is_remote:
        services.mcp = None
        return
    merged_hooks = list(settings.hooks)
    if proj_ctx.plugin_discovery is not None:
        merged_hooks.extend(approved_plugin_hooks(proj_ctx.plugin_discovery))
        if services.mcp is not None:
            for mname, mcfg in approved_plugin_mcp(proj_ctx.plugin_discovery).items():
                if mname not in services.mcp.configs:
                    services.mcp.configs[mname] = mcfg
    services.hooks.load_settings(merged_hooks)
