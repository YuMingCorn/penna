"""Shared runtime services container and Agent lifecycle coordinator."""

from __future__ import annotations

import asyncio
import itertools
import logging
import os
import threading
import time
import weakref
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

logger = logging.getLogger(__name__)

from penna.config.defaults import int_constant
from penna.config.modes import never_asks
from penna.config.primitives import ChildEnv
from penna.context import precompute
from penna.context.memory.extract import (
    MemoryExtractor,
    maybe_consolidate_project_store,
)
from penna.context.precompute import SidecarState
from penna.context.project import Block
from penna.context.prompt import static_system_blocks, system_reminder
from penna.model.dialect import WindowFact
from penna.model.endpoint import ResizableSemaphore
from penna.model.pool import ModelPool, NoModelConfiguredError
from penna.model.pricing import estimate_cost_usd
from penna.permission.engine import CheckScope, PermissionEngine
from penna.runtime.agent.config import (
    CONFIG_DERIVATIONS,
    PROMPT_CONFIG_FIELDS,
    SCOPE_DERIVATIONS,
    AgentScope,
    AskUserFn,
    BackgroundPermissionDecision,
    BackgroundPermissionQueue,
    BackgroundPermissionRequest,
    ChildSpec,
    Inherit,
    RunConfig,
    SteerFn,
    child_session,
    derive,
    new_run_limits,
    policy,
    resolve_subagent_token_budget,
    run_all_closers,
)
from penna.runtime.agent.wiring import (
    attach_browser,
    attach_plan_mode,
    attach_project,
    attach_subagents,
    attach_tasks,
    attach_worktrees,
)
from penna.runtime.core.hook_origin import HookOrigin
from penna.runtime.core.hooks import HookDispatcher, ask_model
from penna.runtime.subagent.registry import DONE, FAILED, STOPPED, AgentRegistry
from penna.runtime.subagent.slots import effective_max_background_tasks
from penna.runtime.usage import UsageTracker
from penna.task.runner import BackgroundTaskRunner
from penna.tools import ToolRegistry, default_tools
from penna.tools.base import CallCounter
from penna.tools.bash import JobManager
from penna.utils.async_ops import accepts_kwarg
from penna.utils.attachments import hydrate_messages
from penna.utils.redact import redact
from penna.utils.shell import Shell

if TYPE_CHECKING:
    from penna.context.compact import CompactionConfig
    from penna.context.memory.extract import ExtractionBoundary, ExtractionResult
    from penna.context.precompute import Sidecar
    from penna.context.project import ProjectContext
    from penna.context.session import Session
    from penna.model.client import ModelClient
    from penna.permission.checkpoint import CheckpointManager
    from penna.runtime.agent.defs import AgentDefs
    from penna.runtime.core.compaction import Tokens
    from penna.sandbox.proxy import SandboxAllowlistProxy
    from penna.sandbox.sandbox import SandboxPolicy, SandboxStatus
    from penna.task.store import TaskStore
    from penna.task.worktree import WorktreeManager
    from penna.tools.base import Tool
    from penna.tools.browser import BrowserSession
    from penna.tools.mcp import MCPManager
    from penna.tools.remote.backend import RemoteWorkspace
    from penna.tools.remote.worktree import RemoteWorktreeManager
    from penna.utils import events as ev


_PLAN_MODE_TOOLS = frozenset({"EnterPlanMode", "ExitPlanMode"})
_LEAD_WORKTREE_TOOLS = frozenset({"EnterWorktree", "ExitWorktree"})


@dataclass(eq=False)
class RuntimeServices:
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
            except Exception:  # noqa: BLE001 - isolate background event sink errors
                logger.debug("background event sink failed", exc_info=True)

    async def aclose(self, closer_timeout_s: float = 2.5) -> None:
        self.permission_queue.deny_all("shutdown")
        await run_all_closers(
            [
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


@dataclass(eq=False)
class Agent:
    config: RunConfig
    services: RuntimeServices
    scope: AgentScope
    _frozen_prompt: tuple[list[Block], list[str]] | None = field(default=None, init=False, repr=False)
    _last_reminded_state: tuple[str, str, str, bool, str] | None = field(default=None, init=False, repr=False)
    _tokens: Tokens | None = field(default=None, init=False, repr=False)
    sidecar: Sidecar | None = field(default=None, init=False, repr=False)
    session_context: str = field(default="", init=False, repr=False)
    _session_open: bool = field(default=False, init=False, repr=False)
    _consolidation_task: asyncio.Task[object] | None = field(default=None, init=False, repr=False)
    _pending_sidecar_writes: list[Callable[[], Any]] = field(default_factory=list, init=False, repr=False)
    _sidecar_disk_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @classmethod
    def create(
        cls,
        workdir: Path,
        model: ModelClient | None,
        session: Session,
        *,
        config: RunConfig | None = None,
        services: RuntimeServices | None = None,
        tools: ToolRegistry | None = None,
        name: str = "lead",
        ask_user: AskUserFn | None = None,
        steer: SteerFn | None = None,
        system_prompt_extra: str = "",
    ) -> Agent:
        root = Path(workdir).resolve()
        cfg = config if config is not None else RunConfig()
        registry = tools if tools is not None else default_tools()
        svc = services if services is not None else RuntimeServices.minimal(root, model)
        resolved_model = model
        if resolved_model is None and svc.model_pool.is_configured:
            try:
                resolved_model = svc.model_pool.for_role("lead")
            except NoModelConfiguredError:
                resolved_model = None
        scope = AgentScope(
            workdir=root,
            model=resolved_model,
            tools=registry,
            session=session,
            usage=UsageTracker(name),
            run=new_run_limits(cfg, 0),
            subagent_slots=ResizableSemaphore(cfg.max_concurrent_subagents),
            name=name,
            task_owner=name,
            system_prompt_extra=system_prompt_extra,
            ask_user=ask_user,
            steer=steer,
        )
        agent = cls(cfg, svc, scope)
        if scope.is_lead and hasattr(svc.model_pool, "add_slot_listener"):
            agent_ref = weakref.ref(agent)

            def _on_slots_changed() -> None:
                live = agent_ref()
                if live is not None:
                    live.services.sync_concurrency(
                        pool=live.services.model_pool,
                        cfg=live.config,
                        fg_slots=live.scope.subagent_slots,
                    )

            svc.model_pool.add_slot_listener(_on_slots_changed)
        agent.adopt_session(session)
        agent.install_hook_runners()
        return agent

    def install_hook_runners(self) -> None:
        """Bind the prompt-hook LLM runner onto services.hooks when llm_judges_enabled is active."""
        hooks = self.services.hooks
        if hooks.prompt_hooks_enabled is None:
            hooks.prompt_hooks_enabled = bool(self.config.llm_judges_enabled)
        if not hooks.prompt_hooks_enabled:
            hooks.prompt_runner = None
            return
        if hooks.prompt_runner is None:
            def _prompt_model_name() -> str:
                pool = self.services.model_pool
                if pool is None or not pool.is_configured:
                    return ""
                try:
                    if hasattr(pool, "preview_auxiliary"):
                        decision = pool.preview_auxiliary("hook", deferrable=False, background=False)
                        if decision is not None:
                            return str(getattr(decision.model, "name", "") or "")
                    return str(getattr(pool.for_role("compact"), "name", "") or "")
                except NoModelConfiguredError:
                    return ""

            hooks.prompt_model_name = _prompt_model_name

            async def prompt_runner(prompt: str) -> str:
                usage = self.scope.usage.root().child("hook")
                on_usage = lambda u: usage.call(u.prompt_tokens, u.completion_tokens, u.cached_tokens)
                pool = self.services.model_pool
                if pool is not None and hasattr(pool, "dispatch_auxiliary") and pool.is_configured:
                    decision = await pool.dispatch_auxiliary("hook", deferrable=False, background=False)
                    if decision is None:
                        raise RuntimeError("hook auxiliary dispatch returned None")
                    res = decision.reservation
                    lead_ep = pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None
                    shared = lead_ep is not None and res is not None and res.endpoint is lead_ep
                    model = pool.failover(decision.model, role="hook")
                    try:
                        if res is not None:
                            async with res.hold(shared_with_lead=shared, background=False):
                                return await ask_model(model, prompt, on_usage)
                        return await ask_model(model, prompt, on_usage)
                    finally:
                        if res is not None:
                            res.release()
                return await ask_model(pool.failover(pool.for_role("compact"), role="hook"), prompt, on_usage)

            hooks.prompt_runner = prompt_runner

    @property
    def is_remote(self) -> bool:
        return self.services.remote is not None

    @property
    def remote(self) -> RemoteWorkspace | None:
        return self.services.remote

    @property
    def lead_model(self) -> ModelClient | None:
        """Return the bound model, or resolve lazily from model_pool when configured; None if unconfigured."""
        if self.scope.model is not None:
            return self.scope.model
        pool = self.services.model_pool
        if pool is not None and pool.is_configured:
            role = "lead" if self.scope.is_lead else "subagent"
            try:
                return pool.for_role(role)
            except NoModelConfiguredError:
                return None
        return None

    def adopt_session(self, session: Session) -> None:
        self.discard_sidecar("conversation changed")
        self.scope.session = session
        self.scope.injected_memories.clear()
        self.services.memory_extractor.reset(len(session.messages))
        self.services.web_search_counter.reset()
        self._last_reminded_state = None
        self._tokens = None
        self.refresh_system_prompt()
        self.scope.usage.reset()
        if self.services.checkpoints is not None:
            self.services.checkpoints.adopt(session.checkpoint_records())

    def take_system_reminder(self, *, today: str | None = None) -> str:
        """Return a late-bound <system-reminder> on first turn or whenever date, mode, or workspace state changes."""
        date_str = today or time.strftime("%Y-%m-%d")
        remote = self.services.remote
        if remote is not None and remote.worker_info is not None:
            remote_target = remote.canonical_uri
            remote_workdir = remote.cwd
            is_git_repo = bool(remote.is_git_repo)
            workdir_str = remote_workdir or str(self.scope.workdir)
        else:
            remote_target = ""
            remote_workdir = None
            is_git_repo = (self.scope.workdir / ".git").exists()
            workdir_str = str(self.scope.workdir)
        state = (date_str, self.config.mode, remote_target, is_git_repo, workdir_str)
        if self._last_reminded_state == state:
            return ""
        self._last_reminded_state = state
        return system_reminder(
            self.config.mode,
            today=date_str,
            is_lead=self.scope.is_lead,
            workdir=self.scope.workdir,
            is_git_repo=is_git_repo,
            remote_target=remote_target or None,
            remote_workdir=remote_workdir,
            remote_is_git_repo=is_git_repo if remote_target else None,
        )

    async def begin_session(self, source: str) -> list[ev.HookRan]:
        origin = HookOrigin(self.scope.session, self.scope.name, self.scope.depth)
        self.session_context, events = await self.services.hooks.session_start(origin, source=source)
        self._session_open = True
        return self._recorded(events)

    async def end_session(
        self,
        reason: str,
        *,
        snapshot_messages: Sequence[dict[str, Any]] | None = None,
    ) -> list[ev.HookRan]:
        if not self._session_open:
            return []
        if self.scope.is_lead and self.config.memory_extraction:
            pool = self.services.model_pool
            lease = None
            gated_by_scheduler = False
            if pool is not None and hasattr(pool, "scheduler"):
                mem_model: object = None
                if hasattr(pool, "preview_auxiliary"):
                    decision = pool.preview_auxiliary("memory", deferrable=True, background=True)
                    if decision is not None:
                        mem_model = decision.model
                if mem_model is None:
                    try:
                        mem_model = pool.for_role("memory")
                    except NoModelConfiguredError:
                        mem_model = self.lead_model
                if mem_model is not None:
                    mem_key, mem_cap, mem_iso = pool.scheduler_target_for(mem_model)
                    lead_key, _, _ = pool.scheduler_target_for(self.lead_model)
                    isolated = mem_iso or (bool(lead_key) and bool(mem_key) and mem_key != lead_key)
                    gated_by_scheduler = bool(mem_key) and not isolated
                    lease = pool.scheduler.try_acquire_idle(
                        mem_key,
                        mem_cap,
                        kv_isolated=isolated,
                        session_boundary=True,
                        task_id=f"{self.scope.name}:memory_wal_p3",
                    )
            if lease is not None:
                async with lease:
                    await self.run_memory_extraction("session_end", messages=snapshot_messages)
            elif not gated_by_scheduler:
                await self.run_memory_extraction("session_end", messages=snapshot_messages)
        self._session_open = False
        self.session_context = ""
        events = await self.services.hooks.session_end(
            HookOrigin(self.scope.session, self.scope.name, self.scope.depth),
            reason=reason,
        )
        return self._recorded(events)

    def take_session_context(self) -> str:
        context, self.session_context = self.session_context, ""
        return context

    def take_memory_notices(self) -> list[str]:
        return self.services.memory_extractor.take_notices() if self.scope.is_lead else []

    def _memory_stores_and_headers(self) -> tuple[Sequence[Any], Sequence[Any]]:
        proj = self.services.project
        if proj is not None and proj.memory_stores:
            return proj.memory_stores, proj.memories
        return self.services.permissions.memory_stores, ()

    def _schedule_post_extraction_consolidation(self, res: ExtractionResult | None) -> None:
        if res is None or not res.written_project or not self.scope.is_lead or self.config.memory_read_only:
            return
        stores, _ = self._memory_stores_and_headers()
        proj_store = next((s for s in stores if s.scope == "project"), None)
        if proj_store is None:
            return
        existing = self._consolidation_task
        if existing is not None and not existing.done():
            return

        async def _run() -> object:
            try:
                return await maybe_consolidate_project_store(
                    proj_store,
                    self.services.model_pool,
                    workspace_root=self.scope.workdir,
                    session=self.scope.session,
                )
            except asyncio.CancelledError:
                raise
            except (OSError, TimeoutError, RuntimeError, ValueError) as exc:
                try:
                    self.scope.session.log("memory_consolidation_error", error=f"{type(exc).__name__}: {exc}")
                except OSError:
                    pass
                return None

        try:
            task = asyncio.get_running_loop().create_task(_run())
        except RuntimeError:
            return
        self._consolidation_task = task

    async def run_memory_extraction(
        self,
        boundary: ExtractionBoundary,
        *,
        messages: Sequence[dict[str, Any]] | None = None,
    ) -> ExtractionResult | None:
        if not (self.scope.is_lead and self.config.memory_extraction and not self.config.memory_read_only):
            return None
        stores, headers = self._memory_stores_and_headers()
        self.services.memory_extractor.enabled = True
        self.services.memory_extractor.skip_external_taint = self.config.memory_extraction_skip_external
        res = await self.services.memory_extractor.extract(
            messages=self.scope.session.messages if messages is None else messages,
            stores=stores,
            pool=self.services.model_pool,
            boundary=boundary,
            existing_headers=headers,
            workdir=self.scope.workdir,
            session=self.scope.session,
        )
        if boundary != "session_end":
            self._schedule_post_extraction_consolidation(res)
        return res

    def schedule_memory_extraction(self, boundary: ExtractionBoundary) -> None:
        if not (self.scope.is_lead and self.config.memory_extraction and not self.config.memory_read_only):
            return
        stores, headers = self._memory_stores_and_headers()
        self.services.memory_extractor.enabled = True
        self.services.memory_extractor.skip_external_taint = self.config.memory_extraction_skip_external
        self.services.memory_extractor.schedule(
            messages=self.scope.session.messages,
            stores=stores,
            pool=self.services.model_pool,
            boundary=boundary,
            existing_headers=headers,
            workdir=self.scope.workdir,
            on_written=None if boundary == "session_end" else self._schedule_post_extraction_consolidation,
            session=self.scope.session,
        )

    def _recorded(self, events: list[ev.HookRan]) -> list[ev.HookRan]:
        for e in events:
            self.scope.session.record(e)
        return events

    def reconfigure(self, **changes: Any) -> None:
        if "memory_recall" in changes and "memory_select" not in changes:
            changes["memory_select"] = changes["memory_recall"] != "index_only"
        elif "memory_select" in changes and "memory_recall" not in changes:
            changes["memory_recall"] = "auto" if changes["memory_select"] else "index_only"
        shown = any(k in PROMPT_CONFIG_FIELDS and getattr(self.config, k) != v for k, v in changes.items())
        strategy = self.config.compaction.strategy
        before = {k: getattr(self.config, k) for k in changes if k in PROMPT_CONFIG_FIELDS}
        self.config = replace(self.config, **changes)
        if shown:
            self.refresh_system_prompt()
            if any(k != "mode" and getattr(self.config, k) != old for k, old in before.items()):
                self.discard_sidecar("system prompt changed")
        if self.config.compaction.strategy != strategy:
            self.discard_sidecar("compaction strategy changed")
        if (
            "max_concurrent_subagents" in changes
            or "max_background_tasks" in changes
            or "max_background_tasks_explicit" in changes
        ):
            self.services.sync_concurrency(
                pool=self.services.model_pool,
                cfg=self.config,
                fg_slots=self.scope.subagent_slots,
            )

    def check_scope(self) -> CheckScope:
        session = self.scope.session
        trace = session.trace
        roots: list[Path] = []
        if bool(getattr(session, "persist", False)):
            layout = getattr(session, "layout", None)
            spills_dir = getattr(layout, "spills_dir", None)
            if isinstance(spills_dir, Path):
                roots.append(spills_dir)
        ephemeral = getattr(session, "ephemeral_root", None)
        if isinstance(ephemeral, Path) and ephemeral not in roots:
            roots.append(ephemeral)
        base_read_roots = tuple(roots)
        remote = self.services.remote
        if remote is not None and remote.worker_info is not None:
            return CheckScope(
                self.config.mode,
                self.scope.workdir,
                trace.root / "outputs" if trace is not None else None,
                self.config.deny_asks,
                is_lead=self.scope.is_lead,
                memory_read_only=self.config.memory_read_only,
                extra_read_roots=base_read_roots,
                remote_workdir=remote.cwd,
                remote_home=remote.home,
                remote_repo_root=remote.git_root,
                remote_platform=remote.platform or "linux",
            )
        project = self.services.project
        skill_read_roots = project.verified_skill_read_roots() if project is not None else ()
        return CheckScope(
            self.config.mode,
            self.scope.workdir,
            trace.root / "outputs" if trace is not None else None,
            self.config.deny_asks,
            is_lead=self.scope.is_lead,
            memory_read_only=self.config.memory_read_only,
            extra_read_roots=base_read_roots + skill_read_roots,
        )

    def window_tokens(self) -> int:
        fact = getattr(self.lead_model, "window", None)
        return fact.tokens if isinstance(fact, WindowFact) else 0

    def start_request(self) -> None:
        self.scope.run = new_run_limits(self.config, self.window_tokens())

    def record_model_call(
        self,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int = 0,
        *,
        update_context: bool = True,
    ) -> None:
        model_name = getattr(self.lead_model, "name", "") or ""
        cost = estimate_cost_usd(model_name, prompt_tokens or 0, completion_tokens or 0, cached_tokens or 0)
        self.scope.usage.call(
            prompt_tokens,
            completion_tokens,
            cached_tokens,
            cost_usd=cost,
            update_context=update_context,
        )
        self.scope.run.charge((prompt_tokens or 0) + (completion_tokens or 0))
        self.scope.session.log(
            "usage_delta",
            agent=self.scope.name,
            prompt_tokens=prompt_tokens or 0,
            completion_tokens=completion_tokens or 0,
            cached_tokens=cached_tokens or 0,
            cost_usd=cost,
        )

    def effective_compaction(self) -> CompactionConfig:
        comp = self.config.compaction
        if not self.scope.is_lead:
            comp = comp.as_sync(self.window_tokens())
        return comp.at_window(self.window_tokens())

    def discard_sidecar(self, reason: str, *, defer_disk: bool = False) -> Callable[[], None] | None:
        """Cancel and drop the background Summary, pending or ready."""
        sidecar, self.sidecar = self.sidecar, None
        if sidecar is None:
            return None
        with self._sidecar_disk_lock:
            before = len(self._pending_sidecar_writes)
        if defer_disk and accepts_kwarg(sidecar.discard, "defer_disk"):
            sidecar.discard(reason, defer_disk=True)
        else:
            sidecar.discard(reason)
        if not defer_disk:
            return None
        with self._sidecar_disk_lock:
            queued = list(self._pending_sidecar_writes[before:])
        if not queued:
            return None

        def _flush() -> None:
            to_run: list[Callable[[], Any]] = []
            with self._sidecar_disk_lock:
                for fn in queued:
                    if fn in self._pending_sidecar_writes:
                        self._pending_sidecar_writes.remove(fn)
                        to_run.append(fn)
            for fn in to_run:
                fn()

        return _flush

    def flush_pending_sidecar_disk(self) -> None:
        """Flush any sidecar trace JSON / log writes deferred by optimistic clear."""
        with self._sidecar_disk_lock:
            pending = list(self._pending_sidecar_writes)
            self._pending_sidecar_writes.clear()
        for fn in pending:
            fn()

    def sidecar_changed(self, sidecar: Sidecar, *, defer_disk: bool = False) -> Callable[[], None] | None:
        """Log and track every Sidecar state transition."""
        session = self.scope.session
        log_fields: dict[str, Any] = {
            "agent": self.scope.name,
            "state": sidecar.state.value,
            "snapshot": sidecar.snapshot,
            "error": redact(sidecar.error),
            "reason": sidecar.reason,
        }
        deferred: list[Callable[[], Any]] = []
        if defer_disk:
            if accepts_kwarg(session.log, "defer_disk"):
                session.log("sidecar", defer_disk=True, **log_fields)
            else:
                deferred.append(lambda: session.log("sidecar", **log_fields))
            if session.trace is not None and sidecar.state is not SidecarState.PENDING:
                trace_root = session.trace.root
                deferred.append(lambda: precompute.write_sidecar_json(trace_root, sidecar))
            if deferred:
                def _write_deferred() -> None:
                    for fn in deferred:
                        fn()

                with self._sidecar_disk_lock:
                    self._pending_sidecar_writes.append(_write_deferred)
        else:
            session.log("sidecar", **log_fields)
            if session.trace is not None and sidecar.state is not SidecarState.PENDING:
                precompute.write_sidecar_json(session.trace.root, sidecar)
        reg = self.services.agent_registry
        if sidecar.state is SidecarState.PENDING:
            if not sidecar.activity_id:
                sidecar.activity_id = f"summary-{id(sidecar)}"

            def _cancel_sidecar() -> None:
                sidecar.discard("cancelled by user")

            reg.register_activity(
                sidecar.activity_id,
                kind="summary",
                model=sidecar.model,
                summary=f"預先摘要 ({sidecar.snapshot} 則)",
                cancel_fn=_cancel_sidecar,
            )
        elif sidecar.activity_id:
            if sidecar.state is SidecarState.READY:
                reg.finish_activity(sidecar.activity_id, status=DONE, summary="背景摘要就緒")
            elif sidecar.state is SidecarState.FAILED:
                err = redact(sidecar.error).strip().splitlines()[0][:80] if sidecar.error else "摘要失敗"
                reg.finish_activity(sidecar.activity_id, status=FAILED, summary=err)
            elif sidecar.state is SidecarState.DISCARDED:
                reason = sidecar.reason.strip()[:80] if sidecar.reason else "已取消"
                reg.finish_activity(sidecar.activity_id, status=STOPPED, summary=reason)
        if defer_disk and deferred:
            return self._pending_sidecar_writes[-1]
        return None

    def use_tasks(self, store: TaskStore, reminder_every: int = 3) -> None:
        attach_tasks(self, store, reminder_every=reminder_every)

    def use_browser(self, session: BrowserSession | None = None) -> None:
        attach_browser(self, session)

    def use_worktrees(self, manager: WorktreeManager | RemoteWorktreeManager) -> None:
        attach_worktrees(self, manager)

    def use_plan_mode(self) -> None:
        attach_plan_mode(self)

    def use_project(self, project: ProjectContext) -> None:
        attach_project(self, project)

    def enable_subagents(self, max_turns: int = 50, defs: AgentDefs | None = None) -> None:
        attach_subagents(self, max_turns=max_turns, defs=defs)

    async def take_pre_build_checkpoint(self) -> str | None:
        """Create a local git ``pre-build`` checkpoint when enabled and return its string id."""
        mgr = self.services.checkpoints
        if mgr is None or mgr.disabled_reason or self.services.remote is not None:
            return None
        cp = await asyncio.to_thread(mgr.snapshot, "pre-build", len(self.scope.session.messages))
        if cp is None:
            return None
        self.scope.session.log("checkpoint", **cp.record())
        return str(cp.id)

    def spawn_child(
        self,
        name: str,
        *,
        model: ModelClient | None = None,
        tools: ToolRegistry | None = None,
        exclude_tools: Collection[str] = (),
        session: Session | None = None,
        mode: str | None = None,
        max_turns: int | None = None,
        system_prompt_extra: str = "",
        can_ask: bool = True,
        workdir: Path | None = None,
        include_skills: bool = True,
        include_memory: bool = True,
        inherit_static_prefix: bool = False,
        parent_agent: str = "",
        parent_tool_call_id: str = "",
    ) -> Agent:
        if tools is None:
            if exclude_tools:
                tools = ToolRegistry().add(*(t for t in self.scope.tools.tools.values() if t.name not in exclude_tools))
            else:
                tools = self.scope.tools
        child_model = model if model is not None else self.scope.model
        inherited_prefix: tuple[Block, ...] | None = None
        if inherit_static_prefix and include_skills and include_memory:
            child_workdir = Path(workdir).resolve() if workdir is not None else self.scope.workdir
            effective_model = child_model
            if effective_model is None and self.services.model_pool is not None and self.services.model_pool.is_configured:
                try:
                    effective_model = self.services.model_pool.for_role("subagent")
                except NoModelConfiguredError:
                    effective_model = None
            fact = getattr(effective_model, "window", None)
            child_window = fact.tokens if isinstance(fact, WindowFact) else 0
            if child_workdir == self.scope.workdir and child_window == self.window_tokens():
                inherited_prefix = self.static_prefix_blocks()
        spec = ChildSpec(
            name=name,
            model=child_model,
            tools=tools,
            session=session if session is not None else child_session(self.scope.session, name),
            mode=mode if mode is not None else self.config.mode,
            max_turns=max_turns if max_turns is not None else self.config.max_turns,
            system_prompt_extra=system_prompt_extra,
            can_ask=can_ask,
            workdir=Path(workdir).resolve() if workdir is not None else None,
            include_skills=include_skills,
            include_memory=include_memory,
            inherited_static_prefix=inherited_prefix,
            parent_agent=parent_agent or self.scope.name,
            parent_tool_call_id=parent_tool_call_id,
        )
        return Agent(
            config=derive(RunConfig, self.config, CONFIG_DERIVATIONS, self, spec),
            services=self.services,
            scope=derive(AgentScope, self.scope, SCOPE_DERIVATIONS, self, spec),
        )

    def hides_tool(self, tool: Tool) -> bool:
        if tool.name in _PLAN_MODE_TOOLS:
            if (
                not self.scope.is_lead
                or self.scope.approve_plan_exit is None
                or self.scope.on_mode_change is None
                or never_asks(self.config.mode, self.config.deny_asks)
            ):
                return True
            return self.services.permissions.hidden_from_model(tool)
        if tool.name in _LEAD_WORKTREE_TOOLS and not self.scope.is_lead:
            return True
        if tool.needs_user and self.scope.ask_user is None:
            return True
        if self.config.mode == "plan" and self.services.permissions.hidden_in_plan(tool):
            return True
        return self.services.permissions.hidden_from_model(tool)

    def system_prompt_blocks(self) -> list[Block]:
        """Return the frozen system prompt blocks, rebuilding only when tool names change or invalidated."""
        names = sorted(self.scope.tools.names())
        frozen = self._frozen_prompt
        if frozen is None or frozen[1] != names:
            frozen = self._frozen_prompt = (self._build_system_prompt_blocks(), names)
        return list(frozen[0])

    def refresh_system_prompt(self) -> None:
        """Drop the frozen system prompt so the next access rebuilds it."""
        self._frozen_prompt = None

    def static_prefix_blocks(self) -> tuple[Block, ...]:
        dynamic = ("額外上下文（system_prompt_extra）", "延遲載入工具目錄", "權限模式", "plan 模式提示", "auto 模式提示")
        prefix: list[Block] = []
        for block in self.system_prompt_blocks():
            if block.name in dynamic:
                break
            prefix.append(block)
        return tuple(prefix)

    def _build_system_prompt_blocks(self) -> list[Block]:
        cfg, scope = self.config, self.scope
        if scope.inherited_static_prefix is not None:
            blocks = list(scope.inherited_static_prefix)
        else:
            remote = self.services.remote
            if remote is not None and remote.worker_info is not None:
                blocks = static_system_blocks(
                    scope.workdir,
                    shell=Shell("bash", remote.shell_label),
                    language=cfg.language,
                    context_tokens=self.window_tokens(),
                    lean=not scope.include_skills and not scope.include_memory,
                    remote_target=remote.canonical_uri,
                    remote_workdir=remote.cwd,
                    remote_platform=remote.platform or "linux",
                    remote_is_git_repo=remote.is_git_repo,
                )
            else:
                blocks = static_system_blocks(
                    scope.workdir,
                    language=cfg.language,
                    context_tokens=self.window_tokens(),
                    lean=not scope.include_skills and not scope.include_memory,
                )
            if self.services.project:
                blocks += self.services.project.section_texts(
                    tool_names=scope.tools.names(),
                    context_tokens=self.window_tokens(),
                    include_skills=scope.include_skills,
                    include_memory=scope.include_memory,
                    memory_read_only=cfg.memory_read_only,
                )
        if scope.system_prompt_extra.strip():
            blocks.append(Block("額外上下文（system_prompt_extra）", scope.system_prompt_extra.strip()))
        catalog = scope.tools.render_deferred_catalog(self.hides_tool)
        if catalog:
            blocks.append(Block("延遲載入工具目錄", catalog))
        return blocks

    def system_prompt(self) -> str:
        return "\n\n".join(text for _, text in self.system_prompt_blocks())

    def main_request(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Return messages and tool schemas for the next main model request."""
        session = self.scope.session
        messages: list[dict[str, object]] = [
            {"role": "system", "content": self.system_prompt()},
            *hydrate_messages(
                session.model_messages(),
                session_id=session.id,
                attachments_dir=session.layout.attachments_dir,
            ),
        ]
        return messages, self.scope.tools.schemas(include_deferred=False, hide=self.hides_tool)

    def system_prompt_without_mode(self) -> str:
        """The frozen system prompt (mode and date now live in late-bound <system-reminder> blocks)."""
        return self.system_prompt()


__all__ = [
    "Agent",
    "AskUserFn",
    "BackgroundPermissionDecision",
    "BackgroundPermissionRequest",
    "RunConfig",
    "RuntimeServices",
    "SteerFn",
    "child_session",
    "resolve_subagent_token_budget",
]
