"""Session hooks, MCP manager, and remote disablement wiring for Web sessions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from penna.config.modes import normalize_mode
from penna.config.primitives import ChildEnv, user_config_dir
from penna.context.plugins import approved_plugin_hooks, approved_plugin_mcp
from penna.context.session_mode import (
    compute_trust_downgrade,
    replayed_permission_mode,
    resolve_replayed_permission_mode,
)
from penna.context.settings import Settings, local_settings_path
from penna.permission.checkpoint import CheckpointManager
from penna.permission.engine import PermissionEngine
from penna.runtime.core.hooks import HookDispatcher
from penna.sandbox.sandbox import SandboxPolicy, SandboxStatus, detect_sandbox_status
from penna.task.runner import NoticePriority
from penna.task.store import TaskStore
from penna.task.worktree import WorktreeManager
from penna.tools import ToolRegistry, default_tools
from penna.tools.bash import JobManager
from penna.tools.mcp import MCPManager
from penna.tools.mcp.oauth import OAuthTokenStore
from penna.utils.remote import is_remote_uri

if TYPE_CHECKING:
    from collections.abc import Sequence

    from penna.context.project import ProjectContext
    from penna.context.session import Session
    from penna.context.settings import RiskItem
    from penna.runtime.agent.agent import RuntimeServices
    from penna.tools.remote.backend import RemoteWorkspace

__all__ = [
    "IDLE_WAKE_DEBOUNCE_S",
    "MAX_AUTO_WAKES",
    "NoticePriority",
    "SessionToolsBundle",
    "WebIdleWake",
    "build_session_hooks_and_mcp",
    "build_session_tools_and_sandbox",
    "build_trust_downgrade_payload",
    "replay_session_permission_mode",
    "wire_session_hooks_and_mcp",
]

MAX_AUTO_WAKES = 5
IDLE_WAKE_DEBOUNCE_S = 0.15
IDLE_WAKE_SETTLE_POLL_S = 0.03
IDLE_WAKE_SETTLE_WAIT_S = 1.0


@dataclass(slots=True)
class WebIdleWake:
    """Debounced idle wakeup coordinator for Web Studio background subagent/job notices."""

    has_notices: Callable[[], bool]
    can_wake: Callable[[], bool]
    on_wake: Callable[[], None]
    on_cap_reached: Callable[[str], None]
    notice_priority: Callable[[], NoticePriority | None] | None = None
    limit: int = MAX_AUTO_WAKES
    debounce_s: float = IDLE_WAKE_DEBOUNCE_S
    settle_wait_s: float = IDLE_WAKE_SETTLE_WAIT_S
    settle_poll_s: float = IDLE_WAKE_SETTLE_POLL_S
    streak: int = 0
    capped: bool = False
    _task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _urgent: bool = field(default=False, init=False, repr=False)

    def reset(self) -> None:
        """Reset auto-wake streak when a real user turn is submitted."""
        self.streak = 0
        self.capped = False

    def cancel(self) -> None:
        """Cancel any pending debounced wakeup timer."""
        task = self._task
        self._task = None
        self._urgent = False
        if task is not None and not task.done():
            task.cancel()

    def _effective_priority(self, explicit: NoticePriority | None) -> NoticePriority | None:
        if explicit is not None:
            return explicit
        if self.notice_priority is not None:
            return self.notice_priority()
        return None

    def schedule(
        self,
        *,
        wait_for_settle: bool = False,
        priority: NoticePriority | None = None,
    ) -> None:
        """Schedule a debounced wakeup check; P2+ urgent notices preempt pending P3 waits."""
        is_urgent = priority is not None and priority <= NoticePriority.P2_QUESTION
        if self._task is not None and not self._task.done():
            if is_urgent and not self._urgent:
                self._task.cancel()
                self._task = None
            else:
                return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._urgent = is_urgent
        self._task = loop.create_task(
            self._run_check(
                wait_for_settle=False if is_urgent else wait_for_settle,
                priority=priority,
            )
        )

    async def _run_check(
        self,
        *,
        wait_for_settle: bool,
        priority: NoticePriority | None = None,
    ) -> None:
        current = asyncio.current_task()
        try:
            delay = min(self.debounce_s, 0.02) if (priority is not None and priority <= NoticePriority.P2_QUESTION) else self.debounce_s
            await asyncio.sleep(delay)
            if wait_for_settle and not self.has_notices() and self.settle_wait_s > 0:
                waited = 0.0
                while waited < self.settle_wait_s and not self.has_notices():
                    if not self.can_wake():
                        return
                    step = min(self.settle_poll_s, self.settle_wait_s - waited)
                    await asyncio.sleep(step)
                    waited += step
            if not self.has_notices() or not self.can_wake():
                return
            eff_prio = self._effective_priority(priority)
            if eff_prio is not None and eff_prio <= NoticePriority.P2_QUESTION:
                self.on_wake()
                return
            if self.streak >= self.limit:
                if not self.capped:
                    self.capped = True
                    self.on_cap_reached(
                        f"已連續自動處理 {self.limit} 次背景通知，暫停自動喚醒；輸入任何訊息即可一併送給模型。"
                    )
                return
            self.streak += 1
            self.on_wake()
        except asyncio.CancelledError:
            return
        finally:
            if self._task is current:
                self._task = None
                self._urgent = False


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


@dataclass(frozen=True, slots=True)
class SessionToolsBundle:
    """Constructed sandbox, permission, checkpoint, job, tool, task, and worktree components."""

    sandbox_policy: SandboxPolicy
    sandbox_status: SandboxStatus
    permissions: PermissionEngine
    checkpoints: CheckpointManager
    jobs: JobManager
    tools: ToolRegistry
    tasks: TaskStore
    worktrees: WorktreeManager
    effective_mode: str
    clamped_session_mode: str | None


def build_session_tools_and_sandbox(
    workdir: Path,
    settings: Settings,
    session: Session,
    *,
    configured_mode: str,
    restricted: bool,
    replay_mode: bool,
    edit_reindent: bool,
) -> SessionToolsBundle:
    """Assemble sandbox, permission engine, checkpoints, jobs, tools, tasks, and worktree manager."""
    sandbox_policy = SandboxPolicy(workspace_root=workdir)
    sandbox_status = detect_sandbox_status(sandbox_policy)
    perms = PermissionEngine.from_strings(settings.allow, settings.ask, settings.deny, settings.rule_sources)
    perms.local_settings = local_settings_path(workdir)
    perms.sandbox_status = sandbox_status

    checkpoints = CheckpointManager(workdir)
    checkpoints.adopt(session.checkpoint_records())

    if replay_mode:
        effective_mode, clamped_session_mode = replay_session_permission_mode(
            session.path,
            configured_mode=configured_mode,
            restricted=restricted,
        )
    else:
        effective_mode, clamped_session_mode = normalize_mode(configured_mode), None

    return SessionToolsBundle(
        sandbox_policy=sandbox_policy,
        sandbox_status=sandbox_status,
        permissions=perms,
        checkpoints=checkpoints,
        jobs=JobManager(sandbox_policy=sandbox_policy),
        tools=default_tools(edit_reindent=edit_reindent),
        tasks=TaskStore.for_workdir(workdir, session.id),
        worktrees=WorktreeManager(workdir),
        effective_mode=effective_mode,
        clamped_session_mode=clamped_session_mode,
    )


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
