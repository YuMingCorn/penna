"""Shared runtime services container and Agent lifecycle coordinator."""

from __future__ import annotations

import asyncio
import threading
import weakref
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from penna.context.compact import CompactionConfig
from penna.model.dialect import WindowFact
from penna.model.endpoint import ResizableSemaphore
from penna.model.pool import NoModelConfiguredError
from penna.model.pricing import estimate_cost_usd
from penna.runtime.agent.config import (
    CONFIG_DERIVATIONS,
    SCOPE_DERIVATIONS,
    AgentScope,
    AskUserFn,
    BackgroundPermissionDecision,
    BackgroundPermissionRequest,
    ChildSpec,
    RunConfig,
    SteerFn,
    child_session,
    derive,
    new_run_limits,
    resolve_subagent_token_budget,
)
from penna.runtime.agent.prompt_ops import (
    ReminderState,
    build_check_scope,
    build_main_request,
    build_system_prompt_blocks,
    build_system_reminder,
    discard_sidecar_state,
    handle_sidecar_changed,
    hides_tool,
    install_hook_runners,
    maybe_consolidate_project_store,
    memory_stores_and_headers,
    run_session_end_memory,
    schedule_post_extraction_consolidation,
    static_prefix_blocks,
)
from penna.runtime.agent.services import RuntimeServices
from penna.runtime.agent.wiring import (
    attach_browser,
    attach_plan_mode,
    attach_project,
    attach_subagents,
    attach_tasks,
    attach_worktrees,
    cancel_supervision_tree,
)
from penna.runtime.core.hook_origin import HookOrigin
from penna.runtime.usage import UsageTracker
from penna.tools import ToolRegistry, default_tools

if TYPE_CHECKING:
    from penna.context.memory.extract import ExtractionBoundary, ExtractionResult
    from penna.context.memory.store import FileMemoryStore, MemoryHeader
    from penna.context.precompute import Sidecar
    from penna.context.project import Block, ProjectContext
    from penna.context.session import Session
    from penna.model.client import ModelClient
    from penna.permission.engine import CheckScope
    from penna.runtime.agent.defs import AgentDefs
    from penna.runtime.core.compaction import Tokens
    from penna.task.store import TaskStore
    from penna.task.worktree import WorktreeManager
    from penna.tools.base import Tool
    from penna.tools.browser import BrowserSession
    from penna.tools.remote.backend import RemoteWorkspace
    from penna.tools.remote.worktree import RemoteWorktreeManager
    from penna.utils import events as ev


def _prompt_config_snapshot(cfg: RunConfig) -> dict[str, object]:
    """Static field snapshot matching PROMPT_CONFIG_FIELDS without dynamic getattr."""
    return {"language": cfg.language}


def _req_str(key: str, val: object) -> str:
    if not isinstance(val, str):
        raise TypeError(f"{key} must be str, got {type(val).__name__}")
    return val


def _req_opt_str(key: str, val: object) -> str | None:
    if val is not None and not isinstance(val, str):
        raise TypeError(f"{key} must be str | None, got {type(val).__name__}")
    return val


def _req_bool(key: str, val: object) -> bool:
    if not isinstance(val, bool):
        raise TypeError(f"{key} must be bool, got {type(val).__name__}")
    return val


def _req_opt_bool(key: str, val: object) -> bool | None:
    if val is not None and not isinstance(val, bool):
        raise TypeError(f"{key} must be bool | None, got {type(val).__name__}")
    return val


def _req_int(key: str, val: object) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise TypeError(f"{key} must be int, got {type(val).__name__}")
    return val


def _req_float(key: str, val: object) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise TypeError(f"{key} must be float, got {type(val).__name__}")
    return float(val)


def _set_compaction(cfg: RunConfig, val: object) -> RunConfig:
    if not isinstance(val, CompactionConfig):
        raise TypeError(f"compaction must be CompactionConfig, got {type(val).__name__}")
    return replace(cfg, compaction=val)


def _set_guards(cfg: RunConfig, val: object) -> RunConfig:
    if not isinstance(val, Mapping):
        raise TypeError(f"guards must be Mapping, got {type(val).__name__}")
    return replace(cfg, guards={str(k): v for k, v in val.items()})


def _set_memory_recall(cfg: RunConfig, val: object) -> RunConfig:
    if val is None:
        return replace(cfg, memory_recall=None)
    if val == "auto":
        return replace(cfg, memory_recall="auto")
    if val == "index_only":
        return replace(cfg, memory_recall="index_only")
    if val == "keyword":
        return replace(cfg, memory_recall="keyword")
    if val == "llm":
        return replace(cfg, memory_recall="llm")
    raise ValueError(f"invalid memory_recall: {val!r}")


def _set_token_budget(cfg: RunConfig, val: object) -> RunConfig:
    if val == "auto":
        return replace(cfg, token_budget="auto")
    if isinstance(val, int) and not isinstance(val, bool):
        return replace(cfg, token_budget=val)
    raise TypeError(f"token_budget must be int or 'auto', got {val!r}")


_ConfigSetter = Callable[[RunConfig, object], RunConfig]

_CONFIG_SETTERS: dict[str, _ConfigSetter] = {
    "mode": lambda c, v: replace(c, mode=_req_str("mode", v)),
    "deny_asks": lambda c, v: replace(c, deny_asks=_req_bool("deny_asks", v)),
    "pre_plan_mode": lambda c, v: replace(c, pre_plan_mode=_req_opt_str("pre_plan_mode", v)),
    "max_turns": lambda c, v: replace(c, max_turns=_req_int("max_turns", v)),
    "max_stop_continuations": lambda c, v: replace(c, max_stop_continuations=_req_int("max_stop_continuations", v)),
    "compaction": _set_compaction,
    "language": lambda c, v: replace(c, language=_req_str("language", v)),
    "guards": _set_guards,
    "memory_select": lambda c, v: replace(c, memory_select=_req_bool("memory_select", v)),
    "memory_recall": _set_memory_recall,
    "memory_read_only": lambda c, v: replace(c, memory_read_only=_req_bool("memory_read_only", v)),
    "llm_judges_enabled": lambda c, v: replace(c, llm_judges_enabled=_req_bool("llm_judges_enabled", v)),
    "default_subagent_background": lambda c, v: replace(
        c, default_subagent_background=_req_bool("default_subagent_background", v)
    ),
    "memory_extraction": lambda c, v: replace(c, memory_extraction=_req_bool("memory_extraction", v)),
    "memory_extraction_skip_external": lambda c, v: replace(
        c, memory_extraction_skip_external=_req_bool("memory_extraction_skip_external", v)
    ),
    "max_depth": lambda c, v: replace(c, max_depth=_req_int("max_depth", v)),
    "event_queue_maxsize": lambda c, v: replace(c, event_queue_maxsize=_req_int("event_queue_maxsize", v)),
    "token_budget": _set_token_budget,
    "repeat_failure_limit": lambda c, v: replace(c, repeat_failure_limit=_req_int("repeat_failure_limit", v)),
    "tool_timeout_s": lambda c, v: replace(c, tool_timeout_s=_req_float("tool_timeout_s", v)),
    "max_parallel_tools": lambda c, v: replace(c, max_parallel_tools=_req_int("max_parallel_tools", v)),
    "max_concurrent_subagents": lambda c, v: replace(
        c, max_concurrent_subagents=_req_int("max_concurrent_subagents", v)
    ),
    "max_total_subagents": lambda c, v: replace(c, max_total_subagents=_req_int("max_total_subagents", v)),
    "max_background_tasks": lambda c, v: replace(c, max_background_tasks=_req_int("max_background_tasks", v)),
    "max_background_tasks_explicit": lambda c, v: replace(
        c, max_background_tasks_explicit=_req_opt_bool("max_background_tasks_explicit", v)
    ),
    "max_background_jobs": lambda c, v: replace(c, max_background_jobs=_req_int("max_background_jobs", v)),
    "max_concurrent_in_progress_tasks": lambda c, v: replace(
        c, max_concurrent_in_progress_tasks=_req_int("max_concurrent_in_progress_tasks", v)
    ),
}


def _apply_config_changes(cfg: RunConfig, changes: Mapping[str, object]) -> RunConfig:
    """Validate and apply keyword overrides onto a frozen RunConfig without Any."""
    cur = cfg
    for key, val in changes.items():
        setter = _CONFIG_SETTERS.get(key)
        if setter is None:
            raise TypeError(f"RunConfig has no field {key!r}")
        cur = setter(cur, val)
    return cur


@dataclass(eq=False)
class Agent:
    config: RunConfig
    services: RuntimeServices
    scope: AgentScope
    _frozen_prompt: tuple[list[Block], list[str]] | None = field(default=None, init=False, repr=False)
    _last_reminded_state: ReminderState | None = field(default=None, init=False, repr=False)
    _tokens: Tokens | None = field(default=None, init=False, repr=False)
    sidecar: Sidecar | None = field(default=None, init=False, repr=False)
    session_context: str = field(default="", init=False, repr=False)
    _session_open: bool = field(default=False, init=False, repr=False)
    _consolidation_task: asyncio.Task[object] | None = field(default=None, init=False, repr=False)
    _pending_sidecar_writes: list[Callable[[], None]] = field(default_factory=list, init=False, repr=False)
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
        install_hook_runners(self)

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
        state, reminder = build_system_reminder(self, today=today, last_state=self._last_reminded_state)
        self._last_reminded_state = state
        return reminder

    async def begin_session(self, source: str) -> list[ev.HookRan]:
        origin = HookOrigin(self.scope.session, self.scope.name, self.scope.depth)
        self.session_context, events = await self.services.hooks.session_start(origin, source=source)
        self._session_open = True
        return self._recorded(events)

    async def end_session(
        self,
        reason: str,
        *,
        snapshot_messages: Sequence[Mapping[str, object]] | None = None,
    ) -> list[ev.HookRan]:
        if not self._session_open:
            return []
        if self.scope.is_lead and self.config.memory_extraction:
            await run_session_end_memory(self, snapshot_messages=snapshot_messages)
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

    async def cancel_supervision_tree(self, *, reason: str = "user_cancelled") -> tuple[object, ...]:
        """Cancel active subagents, shell jobs, barriers, approvals, and Lead's unclaimed inbox items."""
        return await cancel_supervision_tree(self, reason=reason)

    def take_memory_notices(self) -> list[str]:
        return self.services.memory_extractor.take_notices() if self.scope.is_lead else []

    def _memory_stores_and_headers(self) -> tuple[Sequence[FileMemoryStore], Sequence[MemoryHeader]]:
        return memory_stores_and_headers(self)

    def _schedule_post_extraction_consolidation(self, res: ExtractionResult | None) -> None:
        schedule_post_extraction_consolidation(self, res, consolidate_fn=maybe_consolidate_project_store)

    async def run_memory_extraction(
        self,
        boundary: ExtractionBoundary,
        *,
        messages: Sequence[Mapping[str, object]] | None = None,
    ) -> ExtractionResult | None:
        if not (self.scope.is_lead and self.config.memory_extraction and not self.config.memory_read_only):
            return None
        stores, headers = self._memory_stores_and_headers()
        self.services.memory_extractor.enabled = True
        self.services.memory_extractor.skip_external_taint = self.config.memory_extraction_skip_external
        source_messages: Sequence[Mapping[str, object]] = (
            self.scope.session.messages if messages is None else messages
        )
        res = await self.services.memory_extractor.extract(
            messages=source_messages,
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

    def reconfigure(self, **changes: object) -> None:
        if "memory_recall" in changes and "memory_select" not in changes:
            changes["memory_select"] = changes["memory_recall"] != "index_only"
        elif "memory_select" in changes and "memory_recall" not in changes:
            changes["memory_recall"] = "auto" if changes["memory_select"] else "index_only"
        before_prompt = _prompt_config_snapshot(self.config)
        strategy = self.config.compaction.strategy
        self.config = _apply_config_changes(self.config, changes)
        after_prompt = _prompt_config_snapshot(self.config)
        if after_prompt != before_prompt:
            self.refresh_system_prompt()
            if any(k != "mode" and after_prompt[k] != before_prompt[k] for k in after_prompt):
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
        return build_check_scope(self)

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
        return discard_sidecar_state(self, reason, defer_disk=defer_disk)

    def flush_pending_sidecar_disk(self) -> None:
        """Flush any sidecar trace JSON / log writes deferred by optimistic clear."""
        with self._sidecar_disk_lock:
            pending = list(self._pending_sidecar_writes)
            self._pending_sidecar_writes.clear()
        for fn in pending:
            fn()

    def sidecar_changed(self, sidecar: Sidecar, *, defer_disk: bool = False) -> Callable[[], None] | None:
        """Log and track every Sidecar state transition."""
        return handle_sidecar_changed(self, sidecar, defer_disk=defer_disk)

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
        return hides_tool(self, tool)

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
        return static_prefix_blocks(self.system_prompt_blocks())

    def _build_system_prompt_blocks(self) -> list[Block]:
        return build_system_prompt_blocks(self)

    def system_prompt(self) -> str:
        return "\n\n".join(text for _, text in self.system_prompt_blocks())

    def main_request(self) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        """Return messages and tool schemas for the next main model request."""
        return build_main_request(self)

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
