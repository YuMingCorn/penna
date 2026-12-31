"""Shared runtime services container, concurrency slots, and lifecycle teardown."""

from __future__ import annotations

import asyncio
import itertools
import logging
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from penna.config.defaults import int_constant
from penna.config.primitives import ChildEnv
from penna.context.memory.extract import MemoryExtractor
from penna.model.endpoint import ResizableSemaphore
from penna.model.pool import ModelPool
from penna.permission.engine import PermissionEngine
from penna.runtime.agent.config import (
    BackgroundPermissionQueue,
    Inherit,
    RunConfig,
    policy,
    run_all_closers,
)
from penna.runtime.agent.wiring import close_subagent_resources
from penna.runtime.core.hooks import HookDispatcher
from penna.runtime.subagent.registry import AgentRegistry
from penna.runtime.subagent.slots import effective_max_background_tasks
from penna.task.runner import BackgroundTaskRunner
from penna.tools.base import CallCounter
from penna.tools.bash import JobManager

if TYPE_CHECKING:
    from penna.context.project import ProjectContext
    from penna.model.client import ModelClient
    from penna.permission.checkpoint import CheckpointManager
    from penna.runtime.agent.defs import AgentDefs
    from penna.sandbox.proxy import SandboxAllowlistProxy
    from penna.sandbox.sandbox import SandboxPolicy, SandboxStatus
    from penna.task.store import TaskStore
    from penna.task.worktree import WorktreeManager
    from penna.tools.browser import BrowserSession
    from penna.tools.mcp import MCPManager
    from penna.tools.remote.backend import RemoteWorkspace
    from penna.tools.remote.worktree import RemoteWorktreeManager
    from penna.utils import events as ev

logger = logging.getLogger(__name__)


@dataclass(eq=False)
class RuntimeServices:
    """Shared process-level services inherited by the lead agent and its subagents."""

    permissions: PermissionEngine = policy(Inherit.INHERIT)
    hooks: HookDispatcher = policy(Inherit.INHERIT)
    model_pool: ModelPool = policy(Inherit.INHERIT)
    jobs: JobManager = policy(Inherit.INHERIT, default_factory=JobManager)
    web_search_counter: CallCounter = policy(Inherit.INHERIT, default_factory=CallCounter)
    background_tasks: BackgroundTaskRunner = policy(Inherit.INHERIT, default_factory=BackgroundTaskRunner)
    agent_registry: AgentRegistry = policy(Inherit.INHERIT, default_factory=AgentRegistry)
    permission_queue: BackgroundPermissionQueue = policy(Inherit.INHERIT, default_factory=BackgroundPermissionQueue)
    memory_extractor: MemoryExtractor = policy(Inherit.INHERIT, default_factory=MemoryExtractor)
    project: ProjectContext | None = policy(Inherit.INHERIT, default=None)
    agent_defs: AgentDefs | None = policy(Inherit.INHERIT, default=None)
    tasks: TaskStore | None = policy(Inherit.INHERIT, default=None)
    browser: BrowserSession | None = policy(Inherit.INHERIT, default=None)
    worktrees: WorktreeManager | RemoteWorktreeManager | None = policy(Inherit.INHERIT, default=None)
    checkpoints: CheckpointManager | None = policy(Inherit.INHERIT, default=None)
    mcp: MCPManager | None = policy(Inherit.INHERIT, default=None)
    child_env: ChildEnv = policy(Inherit.INHERIT, default_factory=ChildEnv)
    sandbox_policy: SandboxPolicy | None = policy(Inherit.INHERIT, default=None)
    sandbox_status: SandboxStatus | None = policy(Inherit.INHERIT, default=None)
    sandbox_proxy: SandboxAllowlistProxy | None = policy(Inherit.INHERIT, default=None)
    remote: RemoteWorkspace | None = policy(Inherit.INHERIT, default=None)
    owner_ids: Iterator[int] = policy(Inherit.INHERIT, default_factory=lambda: itertools.count(1), repr=False)
    subagent_handles: dict[str, object] = policy(Inherit.INHERIT, default_factory=dict, repr=False)
    _background_event_sink: Callable[[ev.Event], None] | None = policy(Inherit.INHERIT, default=None, repr=False)
    _shared_workspace_locks: dict[str, asyncio.Lock] = policy(Inherit.INHERIT, default_factory=dict, repr=False)
    _bg_subagent_slots: ResizableSemaphore | None = policy(Inherit.INHERIT, default=None, repr=False)

    def __post_init__(self) -> None:
        if getattr(self.memory_extractor, "activity_registry", None) is None:
            self.memory_extractor.activity_registry = self.agent_registry
        if getattr(self.hooks, "activity_registry", None) is None:
            self.hooks.activity_registry = self.agent_registry

    @classmethod
    def minimal(
        cls,
        workdir: Path,
        model: ModelClient | None = None,
        model_pool: ModelPool | None = None,
    ) -> RuntimeServices:
        child_env = ChildEnv()
        pool = (
            model_pool
            if model_pool is not None
            else ModelPool.single(model, child_env=child_env)
            if model is not None
            else ModelPool(child_env=child_env)
        )
        return cls(
            permissions=PermissionEngine(),
            hooks=HookDispatcher(workdir, child_env=child_env),
            model_pool=pool,
            child_env=child_env,
        )

    def next_owner_id(self) -> int:
        return next(self.owner_ids)

    def shared_workspace_lock(self, workdir: Path) -> asyncio.Lock:
        key = os.path.normcase(str(Path(workdir).resolve()))
        lock = self._shared_workspace_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._shared_workspace_locks[key] = lock
        return lock

    def bg_subagent_slots(self, limit: int) -> ResizableSemaphore:
        cap = max(1, int(limit))
        sem = self._bg_subagent_slots
        if sem is None:
            sem = ResizableSemaphore(cap)
            self._bg_subagent_slots = sem
        else:
            sem.set_limit(cap)
        return sem

    def sync_concurrency(
        self,
        *,
        pool: ModelPool | None,
        cfg: RunConfig,
        fg_slots: ResizableSemaphore | None = None,
    ) -> int:
        active_pool = self.model_pool if pool is None else pool
        bg_configured = getattr(cfg, "max_background_tasks", None)
        if bg_configured is None:
            bg_configured = int_constant("MAX_BACKGROUND_TASKS")
        explicit = bool(getattr(cfg, "max_background_tasks_explicit", False))
        cap = effective_max_background_tasks(active_pool, int(bg_configured), explicit=explicit)
        if self._bg_subagent_slots is not None:
            self._bg_subagent_slots.set_limit(cap)
        if fg_slots is not None:
            fg_limit = getattr(cfg, "max_concurrent_subagents", None)
            if fg_limit is None:
                fg_limit = int_constant("MAX_CONCURRENT_SUBAGENTS")
            fg_slots.set_limit(max(1, int(fg_limit)))
        return cap

    def set_background_event_sink(self, sink: Callable[[ev.Event], None] | None) -> None:
        self._background_event_sink = sink

    def emit_background_event(self, event: ev.Event) -> None:
        sink = self._background_event_sink
        if sink is not None:
            try:
                sink(event)
            except (RuntimeError, ValueError, OSError, TypeError):
                logger.debug("background event sink failed", exc_info=True)

    async def aclose(self, closer_timeout_s: float = 2.5) -> None:
        self.permission_queue.deny_all("shutdown")
        await run_all_closers(
            [
                lambda: close_subagent_resources(self),
                self.jobs.shutdown,
                *([self.browser.close] if self.browser is not None else []),
                *([self.mcp.close_all] if self.mcp is not None else []),
                *([self.sandbox_proxy.stop] if self.sandbox_proxy is not None else []),
                *([self.remote.aclose] if self.remote is not None else []),
                self.background_tasks.shutdown,
                self.memory_extractor.aclose,
                self.model_pool.aclose,
            ],
            timeout_s=closer_timeout_s,
        )


__all__ = ["RuntimeServices"]
