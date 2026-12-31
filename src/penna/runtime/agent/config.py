"""Run configuration, inheritance policies, scope derivation, and background approval queue."""

from __future__ import annotations

import asyncio
import inspect
import itertools
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import _MISSING_TYPE, MISSING, Field, dataclass, field, fields, replace
from enum import Enum
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal, TypeVar, overload

from penna.config.defaults import (
    CONSTANTS,
    constant_overrides,
    float_constant,
    int_constant,
)
from penna.config.modes import never_asks
from penna.config.primitives import DEFAULT_LANGUAGE
from penna.context.compact import CompactionConfig
from penna.context.session import Session, SessionLayout, lead_wal_path_for
from penna.model.dialect import WindowFact
from penna.model.endpoint import ResizableSemaphore
from penna.model.pool import NoModelConfiguredError
from penna.runtime.limits import BudgetLedger, RunLimits, bounded_gather

if TYPE_CHECKING:
    from _typeshed import DataclassInstance

    from penna.context.project import Block
    from penna.model.client import ModelClient
    from penna.model.pool import SlotMemoryPolicy
    from penna.runtime.agent.agent import Agent
    from penna.runtime.usage import UsageTracker
    from penna.task.worktree import ActiveWorktreeState
    from penna.tools import ToolRegistry
    from penna.tools.plan_mode import ApprovePlanExitFn, OnModeChangeFn
    from penna.utils import events as ev

    AskUserFn = Callable[[ev.UserQuestion], Awaitable[list[ev.QuestionAnswer] | None]]
else:
    AskUserFn = Callable[[object], Awaitable[list[object] | None]]

POSITIVE_LIMITS = (
    "max_turns",
    "max_depth",
    "repeat_failure_limit",
    "max_parallel_tools",
    "max_concurrent_subagents",
    "max_total_subagents",
    "max_background_tasks",
    "max_background_jobs",
    "max_concurrent_in_progress_tasks",
)
SteerFn = Callable[[], list[str]]


def default_tool_timeout_s() -> float:
    return min(float_constant("DEFAULT_TOOL_TIMEOUT_S"), float_constant("MAX_TOOL_TIMEOUT"))


class Inherit(Enum):
    INHERIT = "inherit"
    RESET = "reset"
    DERIVE = "derive"


POLICY_KEY = "inherit"
_PolicyT = TypeVar("_PolicyT")


@overload
def policy(
    inherit_policy: Inherit,
    *,
    default_factory: Callable[[], _PolicyT],
    init: bool = ...,
    repr: bool = ...,
    hash: bool | None = ...,
    compare: bool = ...,
    kw_only: bool = ...,
) -> _PolicyT: ...


@overload
def policy(
    inherit_policy: Inherit,
    *,
    default: _PolicyT = ...,
    init: bool = ...,
    repr: bool = ...,
    hash: bool | None = ...,
    compare: bool = ...,
    kw_only: bool = ...,
) -> _PolicyT: ...


def policy(
    inherit_policy: Inherit,
    *,
    default: object = MISSING,
    default_factory: Callable[[], object] | _MISSING_TYPE = MISSING,
    init: bool = True,
    repr: bool = True,
    hash: bool | None = None,
    compare: bool = True,
    kw_only: bool | _MISSING_TYPE = MISSING,
) -> object:
    if not isinstance(default_factory, _MISSING_TYPE):
        return field(
            default_factory=default_factory,
            init=init,
            repr=repr,
            hash=hash,
            compare=compare,
            metadata={POLICY_KEY: inherit_policy},
            kw_only=kw_only,
        )
    if not isinstance(default, _MISSING_TYPE):
        return field(
            default=default,
            init=init,
            repr=repr,
            hash=hash,
            compare=compare,
            metadata={POLICY_KEY: inherit_policy},
            kw_only=kw_only,
        )
    return field(
        init=init,
        repr=repr,
        hash=hash,
        compare=compare,
        metadata={POLICY_KEY: inherit_policy},
        kw_only=kw_only,
    )


def policy_of(f: Field[object]) -> Inherit:
    found = f.metadata.get(POLICY_KEY)
    if not isinstance(found, Inherit):
        raise TypeError(f"field {f.name!r} has no Inherit marker")
    return found


@dataclass(frozen=True)
class RunConfig:
    mode: str = policy(Inherit.DERIVE, default="default")
    deny_asks: bool = policy(Inherit.DERIVE, default=False)
    pre_plan_mode: str | None = policy(Inherit.RESET, default=None)
    max_turns: int = policy(Inherit.DERIVE, default_factory=lambda: int_constant("DEFAULT_MAX_TURNS"))
    max_stop_continuations: int = policy(Inherit.INHERIT, default=3)
    compaction: CompactionConfig = policy(Inherit.INHERIT, default_factory=CompactionConfig)
    language: str = policy(Inherit.INHERIT, default=DEFAULT_LANGUAGE)
    guards: Mapping[str, object] = policy(Inherit.INHERIT, default_factory=lambda: MappingProxyType({}))
    memory_select: bool = policy(Inherit.INHERIT, default=True)
    memory_recall: Literal["auto", "index_only", "keyword", "llm"] | None = policy(Inherit.INHERIT, default=None)
    memory_read_only: bool = policy(Inherit.INHERIT, default=False)
    llm_judges_enabled: bool = policy(Inherit.INHERIT, default=False)
    default_subagent_background: bool = policy(Inherit.INHERIT, default=True)
    memory_extraction: bool = policy(Inherit.RESET, default=False)
    memory_extraction_skip_external: bool = policy(Inherit.INHERIT, default=True)
    max_depth: int = policy(Inherit.INHERIT, default_factory=lambda: int_constant("DEFAULT_MAX_DEPTH"))
    event_queue_maxsize: int = policy(Inherit.INHERIT, default_factory=lambda: int_constant("EVENT_QUEUE_MAXSIZE"))
    token_budget: int | Literal["auto"] = policy(Inherit.INHERIT, default="auto")
    repeat_failure_limit: int = policy(Inherit.INHERIT, default=3)
    tool_timeout_s: float = policy(Inherit.INHERIT, default_factory=default_tool_timeout_s)
    max_parallel_tools: int = policy(Inherit.INHERIT, default_factory=lambda: int_constant("MAX_PARALLEL_TOOLS"))
    max_concurrent_subagents: int = policy(Inherit.INHERIT, default_factory=lambda: int_constant("MAX_CONCURRENT_SUBAGENTS"))
    max_total_subagents: int = policy(Inherit.INHERIT, default_factory=lambda: int_constant("MAX_TOTAL_SUBAGENTS"))
    max_background_tasks: int = policy(Inherit.INHERIT, default_factory=lambda: int_constant("MAX_BACKGROUND_TASKS"))
    max_background_tasks_explicit: bool | None = policy(Inherit.INHERIT, default=None)
    max_background_jobs: int = policy(Inherit.INHERIT, default_factory=lambda: int_constant("MAX_BACKGROUND_JOBS"))
    max_concurrent_in_progress_tasks: int = policy(
        Inherit.INHERIT,
        default_factory=lambda: int_constant("MAX_CONCURRENT_IN_PROGRESS_TASKS"),
    )

    def effective_memory_recall(self) -> Literal["auto", "index_only", "keyword", "llm"]:
        if self.memory_recall is not None:
            return self.memory_recall
        return "auto" if self.memory_select else "index_only"

    def __post_init__(self) -> None:
        if not isinstance(self.guards, MappingProxyType):
            object.__setattr__(self, "guards", MappingProxyType(dict(self.guards)))
        for name, val in (
            ("max_turns", self.max_turns),
            ("max_depth", self.max_depth),
            ("repeat_failure_limit", self.repeat_failure_limit),
            ("max_parallel_tools", self.max_parallel_tools),
            ("max_concurrent_subagents", self.max_concurrent_subagents),
            ("max_total_subagents", self.max_total_subagents),
            ("max_background_tasks", self.max_background_tasks),
            ("max_background_jobs", self.max_background_jobs),
            ("max_concurrent_in_progress_tasks", self.max_concurrent_in_progress_tasks),
        ):
            if val < 1:
                raise ValueError(f"{name} must be >= 1, got {val}")
        max_timeout = float_constant("MAX_TOOL_TIMEOUT")
        if not 0 < self.tool_timeout_s <= max_timeout:
            raise ValueError(f"tool_timeout_s must be in (0, {max_timeout:g}], got {self.tool_timeout_s}")
        if self.token_budget != "auto" and self.token_budget < 1:
            raise ValueError(f"token_budget must be >= 1 or 'auto', got {self.token_budget}")
        if self.max_background_tasks_explicit is None:
            explicit = (
                "MAX_BACKGROUND_TASKS" in constant_overrides()
                or self.max_background_tasks != int(CONSTANTS["MAX_BACKGROUND_TASKS"].default)
            )
            object.__setattr__(self, "max_background_tasks_explicit", explicit)


def _most_urgent_failure(failures: list[BaseException]) -> BaseException:
    exc_failures = [failure for failure in failures if isinstance(failure, Exception)]
    interrupts = [failure for failure in failures if not isinstance(failure, Exception)]
    if not interrupts:
        return exc_failures[0] if len(exc_failures) == 1 else ExceptionGroup("closers failed", exc_failures)
    winner = next((failure for failure in interrupts if isinstance(failure, asyncio.CancelledError)), interrupts[0])
    others = [failure for failure in failures if failure is not winner]
    if others:
        winner.__cause__ = BaseExceptionGroup("other closers also failed", others)
    return winner


async def run_all_closers(closers: Iterable[Callable[[], Awaitable[None]]], timeout_s: float | None = None) -> None:
    """Run all closers concurrently (with optional per-closer timeout) and raise failures after all settle."""
    async def guarded(close: Callable[[], Awaitable[None]]) -> BaseException | None:
        try:
            if timeout_s is None:
                await close()
            else:
                async with asyncio.timeout(timeout_s):
                    await close()
        except (Exception, KeyboardInterrupt, SystemExit) as failure:
            return failure
        return None

    results = await bounded_gather(int_constant("IO_FANOUT"), [partial(guarded, c) for c in list(closers)])
    failures = [r for r in results if isinstance(r, BaseException)]
    if failures:
        raise _most_urgent_failure(failures)


@dataclass(frozen=True)
class BackgroundPermissionDecision:
    allow: bool
    message: str = ""
    remember: bool = False


@dataclass
class BackgroundPermissionRequest:
    request_id: str
    agent_name: str
    tool_name: str
    args: dict[str, object]
    reason: str
    tool_call_id: str = ""
    suggestion: tuple[str, ...] = ()
    persist: bool = False
    source: str = ""
    created_at: float = field(default_factory=time.time)
    _future: asyncio.Future[BackgroundPermissionDecision] | None = field(default=None, repr=False, compare=False)


class BackgroundPermissionQueue:
    """Queue for ask-gated permission requests originating from background subagents.

    When an interactive UI handler is attached via `set_handler`, background subagents
    enqueue a `BackgroundPermissionRequest` and await an `asyncio.Future` decision.
    When no handler is attached (headless/-p mode or non-interactive tests), `request()`
    returns `None` so the executor falls back cleanly to non-interactive denial.
    """

    def __init__(self) -> None:
        self._ids = itertools.count(1)
        self._handler: Callable[[BackgroundPermissionRequest], object] | None = None
        self._pending: dict[str, BackgroundPermissionRequest] = {}

    def set_handler(self, handler: Callable[[BackgroundPermissionRequest], object] | None) -> None:
        self._handler = handler
        if handler is None:
            self.deny_all("互動介面已關閉，無法向使用者確認")

    def pending(self) -> list[BackgroundPermissionRequest]:
        return list(self._pending.values())

    @staticmethod
    def _coerce_decision(value: object) -> BackgroundPermissionDecision | None:
        if value is None:
            return None
        if isinstance(value, BackgroundPermissionDecision):
            return value
        if isinstance(value, bool):
            return BackgroundPermissionDecision(allow=value)
        if hasattr(value, "allow"):
            return BackgroundPermissionDecision(
                allow=bool(getattr(value, "allow")),
                message=str(getattr(value, "message", "") or ""),
                remember=bool(getattr(value, "remember", False)),
            )
        return BackgroundPermissionDecision(allow=bool(value))

    def resolve(self, request_id: str, *, allow: bool, message: str = "", remember: bool = False) -> bool:
        req = self._pending.get(request_id)
        if req is None or req._future is None or req._future.done():
            return False
        req._future.set_result(BackgroundPermissionDecision(allow=allow, message=message, remember=remember))
        return True

    def deny_all(self, reason: str = "cancelled") -> int:
        denied = 0
        for req in list(self._pending.values()):
            if req._future is not None and not req._future.done():
                req._future.set_result(BackgroundPermissionDecision(allow=False, message=reason))
                denied += 1
        return denied

    async def request(
        self,
        agent_name: str,
        tool_name: str,
        args: dict[str, object],
        reason: str,
        *,
        tool_call_id: str = "",
        suggestion: Sequence[str] = (),
        persist: bool = False,
        source: str = "",
    ) -> BackgroundPermissionDecision | None:
        handler = self._handler
        if handler is None:
            return None
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[BackgroundPermissionDecision] = loop.create_future()
        req_id = f"perm_{next(self._ids)}"
        item = BackgroundPermissionRequest(
            request_id=req_id,
            agent_name=agent_name,
            tool_name=tool_name,
            args=dict(args),
            reason=reason,
            tool_call_id=tool_call_id,
            suggestion=tuple(suggestion),
            persist=persist,
            source=source,
            _future=fut,
        )
        self._pending[req_id] = item
        handler_task: asyncio.Task[None] | None = None
        try:
            outcome = handler(item)
            if inspect.isawaitable(outcome):
                async def _drive_handler() -> None:
                    try:
                        res = await outcome
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 - isolate UI permission handler errors into denial
                        if not fut.done():
                            fut.set_result(BackgroundPermissionDecision(allow=False, message=f"{type(exc).__name__}: {exc}"))
                        return
                    decision = self._coerce_decision(res)
                    if decision is not None and not fut.done():
                        fut.set_result(decision)

                handler_task = asyncio.create_task(_drive_handler())
            else:
                decision = self._coerce_decision(outcome)
                if decision is not None and not fut.done():
                    fut.set_result(decision)
            return await fut
        finally:
            self._pending.pop(req_id, None)
            if handler_task is not None and not handler_task.done():
                handler_task.cancel()
                await asyncio.gather(handler_task, return_exceptions=True)


@dataclass(eq=False)
class AgentScope:
    workdir: Path = policy(Inherit.DERIVE)
    model: ModelClient | None = policy(Inherit.DERIVE)
    tools: ToolRegistry = policy(Inherit.DERIVE)
    session: Session = policy(Inherit.DERIVE)
    usage: UsageTracker = policy(Inherit.DERIVE)
    run: RunLimits = policy(Inherit.DERIVE)
    subagent_slots: ResizableSemaphore = policy(Inherit.DERIVE)
    name: str = policy(Inherit.DERIVE, default="lead")
    depth: int = policy(Inherit.DERIVE, default=0)
    task_owner: str = policy(Inherit.DERIVE, default="lead")
    system_prompt_extra: str = policy(Inherit.DERIVE, default="")
    ask_user: AskUserFn | None = policy(Inherit.DERIVE, default=None)
    active_worktree: ActiveWorktreeState | None = policy(Inherit.RESET, default=None)
    on_mode_change: OnModeChangeFn | None = policy(Inherit.RESET, default=None)
    approve_plan_exit: ApprovePlanExitFn | None = policy(Inherit.RESET, default=None)
    steer: SteerFn | None = policy(Inherit.RESET, default=None)
    steer_ack: Callable[[list[str]], None] | None = policy(Inherit.RESET, default=None)
    steer_return: Callable[[list[str]], None] | None = policy(Inherit.RESET, default=None)
    read_mtimes: dict[Path, float] = policy(Inherit.DERIVE, default_factory=dict)
    remote_mtimes: dict[str, float] = policy(Inherit.DERIVE, default_factory=dict)
    injected_memories: set[tuple[str, str]] = policy(Inherit.DERIVE, default_factory=set)
    include_skills: bool = policy(Inherit.DERIVE, default=True)
    include_memory: bool = policy(Inherit.DERIVE, default=True)
    inherited_static_prefix: tuple[Block, ...] | None = policy(Inherit.DERIVE, default=None)
    parent_agent: str = policy(Inherit.DERIVE, default="")
    parent_tool_call_id: str = policy(Inherit.DERIVE, default="")

    @property
    def is_lead(self) -> bool:
        return self.depth == 0


@dataclass(frozen=True)
class ChildSpec:
    name: str
    model: ModelClient | None
    tools: ToolRegistry
    session: Session
    mode: str
    max_turns: int
    system_prompt_extra: str = ""
    can_ask: bool = True
    workdir: Path | None = None
    include_skills: bool = True
    include_memory: bool = True
    inherited_static_prefix: tuple[Block, ...] | None = None
    parent_agent: str = ""
    parent_tool_call_id: str = ""


PROMPT_CONFIG_FIELDS = frozenset({"language"})

Derivation = Callable[["Agent", ChildSpec], object]


def _derive_deny_asks(parent: Agent, _spec: ChildSpec) -> bool:
    return never_asks(parent.config.mode, parent.config.deny_asks)


def _derive_subagent_slots(parent: Agent, _spec: ChildSpec) -> ResizableSemaphore:
    return ResizableSemaphore(parent.config.max_concurrent_subagents)


def _derive_run_limits(parent: Agent, spec: ChildSpec) -> RunLimits:
    child_model = spec.model
    if child_model is None and parent.services.model_pool is not None and parent.services.model_pool.is_configured:
        try:
            child_model = parent.services.model_pool.for_role("subagent")
        except NoModelConfiguredError:
            child_model = None
    fact = getattr(child_model, "window", None)
    window_tokens = fact.tokens if isinstance(fact, WindowFact) else 0
    return new_subagent_run_limits(parent.config, parent.scope.run, window_tokens)


CONFIG_DERIVATIONS: Mapping[str, Derivation] = MappingProxyType({
    "mode": lambda parent, spec: spec.mode,
    "deny_asks": _derive_deny_asks,
    "max_turns": lambda parent, spec: min(parent.config.max_turns, spec.max_turns),
})

SCOPE_DERIVATIONS: Mapping[str, Derivation] = MappingProxyType({
    "workdir": lambda parent, spec: spec.workdir if spec.workdir is not None else parent.scope.workdir,
    "model": lambda parent, spec: spec.model,
    "tools": lambda parent, spec: spec.tools,
    "session": lambda parent, spec: spec.session,
    "usage": lambda parent, spec: parent.scope.usage.child(spec.name),
    "run": _derive_run_limits,
    "subagent_slots": _derive_subagent_slots,
    "name": lambda parent, spec: spec.name,
    "depth": lambda parent, spec: parent.scope.depth + 1,
    "task_owner": lambda parent, spec: f"{spec.name}#{parent.services.next_owner_id()}",
    "system_prompt_extra": lambda parent, spec: spec.system_prompt_extra,
    "ask_user": lambda parent, spec: parent.scope.ask_user if spec.can_ask else None,
    "read_mtimes": lambda parent, spec: {},
    "remote_mtimes": lambda _p, _s: {},
    "injected_memories": lambda parent, spec: set(),
    "include_skills": lambda parent, spec: spec.include_skills,
    "include_memory": lambda parent, spec: spec.include_memory,
    "inherited_static_prefix": lambda parent, spec: spec.inherited_static_prefix,
    "parent_agent": lambda parent, spec: spec.parent_agent or parent.scope.name,
    "parent_tool_call_id": lambda parent, spec: spec.parent_tool_call_id,
})

D = TypeVar("D", bound="DataclassInstance")


def _field_default(f: Field[object]) -> object:
    if f.default is not MISSING:
        return f.default
    if f.default_factory is not MISSING:
        return f.default_factory()
    raise TypeError(f"RESET field {f.name!r} needs a default")


def derive(cls: type[D], current: D, derivations: Mapping[str, Derivation], parent: Agent, spec: ChildSpec) -> D:
    values: dict[str, object] = {}
    current_vars = vars(current)
    for f in fields(cls):
        inherit_policy = policy_of(f)
        if inherit_policy is Inherit.INHERIT:
            values[f.name] = current_vars[f.name]
        elif inherit_policy is Inherit.RESET:
            values[f.name] = _field_default(f)
        else:
            values[f.name] = derivations[f.name](parent, spec)
    return cls(**values)


SUBAGENT_AUTO_BUDGET_WINDOW_MULTIPLE = 25
SUBAGENT_FALLBACK_TOKEN_BUDGET = 2_000_000


def resolve_token_budget(config: RunConfig, window_tokens: int) -> int:
    if config.token_budget != "auto":
        return config.token_budget
    if window_tokens > 0:
        return window_tokens * int_constant("AUTO_BUDGET_WINDOW_MULTIPLE")
    return int_constant("FALLBACK_TOKEN_BUDGET")


def resolve_subagent_token_budget(config: RunConfig, window_tokens: int) -> int:
    base = window_tokens * SUBAGENT_AUTO_BUDGET_WINDOW_MULTIPLE if window_tokens > 0 else SUBAGENT_FALLBACK_TOKEN_BUDGET
    if config.token_budget != "auto":
        return min(base, config.token_budget)
    return base


def new_run_limits(config: RunConfig, window_tokens: int) -> RunLimits:
    return RunLimits(
        BudgetLedger(resolve_token_budget(config, window_tokens)),
        config.max_total_subagents,
        hard_outer_budget=(config.token_budget != "auto"),
    )


def new_subagent_run_limits(config: RunConfig, parent_run: RunLimits, window_tokens: int) -> RunLimits:
    outer = parent_run.outer_ledger if parent_run.outer_ledger is not None else parent_run.ledger
    return RunLimits(
        ledger=BudgetLedger(resolve_subagent_token_budget(config, window_tokens)),
        max_subagents=parent_run.max_subagents,
        outer_ledger=outer,
        hard_outer_budget=parent_run.hard_outer_budget or (config.token_budget != "auto"),
        _parent=parent_run,
    )


def enforce_single_slot_memory_policy(config: RunConfig, policy_result: SlotMemoryPolicy) -> RunConfig:
    """Return a copy of `config` degrading auto/llm recall to zero-slot keyword on single-slot endpoints.

    Preserves `memory_extraction` so bounded `pre_compact` and clean `/exit` `session_end` extraction still run
    while `turn_batch` extraction yields on single-slot endpoints.
    """
    if not policy_result.single_slot_limited:
        return config
    if config.effective_memory_recall() in ("auto", "llm"):
        return replace(config, memory_recall="keyword", memory_select=True)
    return config


def child_session(parent: Session, name: str) -> Session:
    lead_wal = lead_wal_path_for(parent.path)
    lead_lease_id = parent.controller_lease.lease_id if parent.controller_lease is not None else ""
    if parent.layout.is_bundle:
        child_layout = SessionLayout.for_bundle_subagent(parent.layout, name, traces_root=parent.traces_root)
        return Session(
            child_layout.wal_path,
            persist=parent.persist,
            workdir=parent.workdir,
            traces_root=parent.traces_root,
            trace_enabled=bool(parent.trace),
            layout=child_layout,
            lead_wal_path=lead_wal,
            lead_controller_lease_id=lead_lease_id,
        )
    return Session(
        parent.path.with_name(f"{parent.id}.{name}.jsonl"),
        persist=parent.persist,
        workdir=parent.workdir,
        traces_root=parent.traces_root,
        trace_enabled=bool(parent.trace),
        lead_wal_path=lead_wal,
        lead_controller_lease_id=lead_lease_id,
    )


__all__ = [
    "CONFIG_DERIVATIONS",
    "POLICY_KEY",
    "POSITIVE_LIMITS",
    "PROMPT_CONFIG_FIELDS",
    "SCOPE_DERIVATIONS",
    "SUBAGENT_AUTO_BUDGET_WINDOW_MULTIPLE",
    "SUBAGENT_FALLBACK_TOKEN_BUDGET",
    "AgentScope",
    "AskUserFn",
    "BackgroundPermissionDecision",
    "BackgroundPermissionQueue",
    "BackgroundPermissionRequest",
    "ChildSpec",
    "Derivation",
    "Inherit",
    "RunConfig",
    "SteerFn",
    "child_session",
    "default_tool_timeout_s",
    "derive",
    "enforce_single_slot_memory_policy",
    "new_run_limits",
    "new_subagent_run_limits",
    "policy",
    "policy_of",
    "resolve_subagent_token_budget",
    "resolve_token_budget",
    "run_all_closers",
]
