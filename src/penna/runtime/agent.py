from __future__ import annotations

import inspect
import itertools
import threading
import time
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import MISSING, Field, dataclass, field, fields, replace
from enum import Enum
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, TypeVar

if TYPE_CHECKING:
    import asyncio
    from _typeshed import DataclassInstance

    from . import events as ev
    from .agent_defs import AgentDefs
    from .agent_registry import AgentRegistry
    from .hooks import HookDispatcher
    from .limits import RunLimits
    from ..context.compact import CompactionConfig
    from ..context.config import ChildEnv
    from ..context.memory_extract import ExtractionBoundary, ExtractionResult, MemoryExtractor
    from ..context.precompute import Sidecar
    from ..context.project import Block, ProjectContext
    from ..context.session import Session
    from ..model.client import ModelClient
    from ..model.endpoint import ResizableSemaphore
    from ..model.pool import ModelPool
    from ..permission.checkpoint import CheckpointManager
    from ..permission.engine import CheckScope, PermissionEngine
    from ..task.runner import BackgroundTaskRunner
    from ..task.store import TaskStore
    from ..task.worktree import WorktreeManager
    from ..tools import ToolRegistry
    from ..tools.base import Tool
    from ..tools.bash import JobManager
    from ..tools.browser import BrowserSession
    from ..tools.mcp import MCPManager
    from .usage import UsageTracker

    AskUserFn = Callable[[ev.UserQuestion], Awaitable[list[ev.QuestionAnswer] | None]]   # 每題一個回答；None = 全都沒有回答
else:
    AskUserFn = Callable[[Any], Awaitable[list[Any] | None]]

POSITIVE_LIMITS = ("max_turns", "max_depth", "repeat_failure_limit", "max_parallel_tools", "max_concurrent_subagents",
                   "max_total_subagents", "max_background_tasks", "max_background_jobs",
                   "max_concurrent_in_progress_tasks")
SteerFn = Callable[[], list[str]]


def _int_constant(name: str) -> int:
    from ..config.defaults import int_constant
    return int_constant(name)


def _default_tool_timeout_s() -> float:
    from ..config.defaults import float_constant
    return min(float_constant("DEFAULT_TOOL_TIMEOUT_S"), float_constant("MAX_TOOL_TIMEOUT"))


def _accepts_kwarg(fn: Any, kw: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return kw in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _default_compaction() -> CompactionConfig:
    from ..context.compact import CompactionConfig
    return CompactionConfig()


def _default_language() -> str:
    from ..context.config import DEFAULT_LANGUAGE
    return DEFAULT_LANGUAGE


def _default_jobs() -> JobManager:
    from ..tools.bash import JobManager
    return JobManager()


def _default_background_tasks() -> BackgroundTaskRunner:
    from ..task.runner import BackgroundTaskRunner
    return BackgroundTaskRunner()


def _default_agent_registry() -> AgentRegistry:
    from .agent_registry import AgentRegistry
    return AgentRegistry()


def _default_memory_extractor() -> MemoryExtractor:
    from ..context.memory_extract import MemoryExtractor
    return MemoryExtractor()


def _default_child_env() -> ChildEnv:
    from ..context.config import ChildEnv
    return ChildEnv()


class Inherit(Enum):
    INHERIT = "inherit"
    RESET = "reset"
    DERIVE = "derive"


POLICY_KEY = "inherit"


def _policy(policy: Inherit, **kwargs: Any) -> Any:
    return field(metadata={POLICY_KEY: policy}, **kwargs)


def policy_of(f: Field[Any]) -> Inherit:
    found = f.metadata.get(POLICY_KEY)
    if not isinstance(found, Inherit):
        raise TypeError(f"field {f.name!r} has no Inherit marker")
    return found


@dataclass(frozen=True)
class RunConfig:
    mode: str = _policy(Inherit.DERIVE, default="default")
    deny_asks: bool = _policy(Inherit.DERIVE, default=False)   # 從不詢問，不跟著模式走（見 CheckScope.deny_asks）
    pre_plan_mode: str | None = _policy(Inherit.RESET, default=None)
    max_turns: int = _policy(Inherit.DERIVE, default_factory=lambda: _int_constant("DEFAULT_MAX_TURNS"))
    max_stop_continuations: int = _policy(Inherit.INHERIT, default=3)
    compaction: CompactionConfig = _policy(Inherit.INHERIT, default_factory=_default_compaction)
    language: str = _policy(Inherit.INHERIT, default_factory=_default_language)
    guards: Mapping[str, Any] = _policy(Inherit.INHERIT, default_factory=lambda: MappingProxyType({}))
    memory_select: bool = _policy(Inherit.INHERIT, default=True)
    memory_recall: Literal["index_only", "keyword", "llm"] | None = _policy(Inherit.INHERIT, default=None)
    memory_read_only: bool = _policy(Inherit.INHERIT, default=False)
    llm_judges_enabled: bool = _policy(Inherit.INHERIT, default=False)
    default_subagent_background: bool = _policy(Inherit.INHERIT, default=True)
    memory_extraction: bool = _policy(Inherit.RESET, default=False)
    memory_extraction_skip_external: bool = _policy(Inherit.INHERIT, default=True)
    max_depth: int = _policy(Inherit.INHERIT, default_factory=lambda: _int_constant("DEFAULT_MAX_DEPTH"))
    event_queue_maxsize: int = _policy(Inherit.INHERIT, default_factory=lambda: _int_constant("EVENT_QUEUE_MAXSIZE"))
    token_budget: int | Literal["auto"] = _policy(Inherit.INHERIT, default="auto")
    repeat_failure_limit: int = _policy(Inherit.INHERIT, default=3)
    tool_timeout_s: float = _policy(Inherit.INHERIT, default_factory=_default_tool_timeout_s)
    max_parallel_tools: int = _policy(Inherit.INHERIT, default_factory=lambda: _int_constant("MAX_PARALLEL_TOOLS"))
    max_concurrent_subagents: int = _policy(Inherit.INHERIT, default_factory=lambda: _int_constant("MAX_CONCURRENT_SUBAGENTS"))
    max_total_subagents: int = _policy(Inherit.INHERIT, default_factory=lambda: _int_constant("MAX_TOTAL_SUBAGENTS"))
    max_background_tasks: int = _policy(Inherit.INHERIT, default_factory=lambda: _int_constant("MAX_BACKGROUND_TASKS"))
    max_background_tasks_explicit: bool | None = _policy(Inherit.INHERIT, default=None)
    max_background_jobs: int = _policy(Inherit.INHERIT, default_factory=lambda: _int_constant("MAX_BACKGROUND_JOBS"))
    max_concurrent_in_progress_tasks: int = _policy(Inherit.INHERIT, default_factory=lambda: _int_constant("MAX_CONCURRENT_IN_PROGRESS_TASKS"))

    def effective_memory_recall(self) -> Literal["index_only", "keyword", "llm"]:
        if self.memory_recall is not None:
            return self.memory_recall
        return "llm" if self.memory_select else "index_only"

    def __post_init__(self) -> None:
        from ..config.defaults import CONSTANTS, constant_overrides, float_constant
        if not isinstance(self.guards, MappingProxyType):
            object.__setattr__(self, "guards", MappingProxyType(dict(self.guards)))
        for name in POSITIVE_LIMITS:
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be >= 1, got {getattr(self, name)}")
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
    import asyncio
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
    """同時跑所有 closer（每個可各自設上限秒數），全部結束後才把失敗彙整丟出；中斷類例外優先。"""
    import asyncio
    from ..config.defaults import int_constant
    from .limits import bounded_gather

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
    args: dict[str, Any]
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
        self._handler: Callable[[BackgroundPermissionRequest], Any] | None = None
        self._pending: dict[str, BackgroundPermissionRequest] = {}

    @property
    def has_handler(self) -> bool:
        return self._handler is not None

    def set_handler(self, handler: Callable[[BackgroundPermissionRequest], Any] | None) -> None:
        self._handler = handler
        if handler is None:
            self.deny_all("互動介面已關閉，無法向使用者確認")

    def pending(self) -> list[BackgroundPermissionRequest]:
        return list(self._pending.values())

    def pending_count(self) -> int:
        return len(self._pending)

    @staticmethod
    def _coerce_decision(value: Any) -> BackgroundPermissionDecision | None:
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
        args: dict[str, Any],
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
        import asyncio
        import inspect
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
        handler_task: asyncio.Task[Any] | None = None
        try:
            outcome = handler(item)
            if inspect.isawaitable(outcome):
                async def _drive_handler() -> None:
                    try:
                        res = await outcome
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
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
class RuntimeServices:
    permissions: PermissionEngine = _policy(Inherit.INHERIT)
    hooks: HookDispatcher = _policy(Inherit.INHERIT)
    model_pool: ModelPool = _policy(Inherit.INHERIT)
    jobs: JobManager = _policy(Inherit.INHERIT, default_factory=_default_jobs)
    background_tasks: BackgroundTaskRunner = _policy(Inherit.INHERIT, default_factory=_default_background_tasks)
    agent_registry: AgentRegistry = _policy(Inherit.INHERIT, default_factory=_default_agent_registry)
    permission_queue: BackgroundPermissionQueue = _policy(Inherit.INHERIT, default_factory=BackgroundPermissionQueue)
    memory_extractor: MemoryExtractor = _policy(Inherit.INHERIT, default_factory=_default_memory_extractor)
    project: ProjectContext | None = _policy(Inherit.INHERIT, default=None)
    agent_defs: AgentDefs | None = _policy(Inherit.INHERIT, default=None)
    tasks: TaskStore | None = _policy(Inherit.INHERIT, default=None)
    browser: BrowserSession | None = _policy(Inherit.INHERIT, default=None)
    worktrees: WorktreeManager | None = _policy(Inherit.INHERIT, default=None)
    checkpoints: CheckpointManager | None = _policy(Inherit.INHERIT, default=None)
    mcp: MCPManager | None = _policy(Inherit.INHERIT, default=None)
    child_env: ChildEnv = _policy(Inherit.INHERIT, default_factory=_default_child_env)
    owner_ids: Iterator[int] = _policy(Inherit.INHERIT, default_factory=lambda: itertools.count(1), repr=False)
    _foreground_promoters: dict[str, Callable[[], str | None]] = _policy(Inherit.INHERIT, default_factory=dict, repr=False)
    _background_event_sink: Callable[[ev.Event], None] | None = _policy(Inherit.INHERIT, default=None, repr=False)
    _shared_workspace_locks: dict[str, asyncio.Lock] = _policy(Inherit.INHERIT, default_factory=dict, repr=False)
    _bg_subagent_slots: Any = _policy(Inherit.INHERIT, default=None, repr=False)

    def __post_init__(self) -> None:
        if getattr(self.memory_extractor, "activity_registry", None) is None:
            self.memory_extractor.activity_registry = self.agent_registry
        if getattr(self.hooks, "activity_registry", None) is None:
            self.hooks.activity_registry = self.agent_registry

    @classmethod
    def minimal(cls, workdir: Path, model: ModelClient | None = None,
                model_pool: ModelPool | None = None) -> RuntimeServices:
        from ..context.config import ChildEnv
        from ..model.pool import ModelPool
        from ..permission.engine import PermissionEngine
        from .hooks import HookDispatcher
        child_env = ChildEnv()
        pool = (model_pool if model_pool is not None
                else ModelPool.single(model, child_env=child_env) if model is not None
                else ModelPool(child_env=child_env))
        return cls(permissions=PermissionEngine(), hooks=HookDispatcher(workdir, child_env=child_env),
                   model_pool=pool, child_env=child_env)

    def next_owner_id(self) -> int:
        return next(self.owner_ids)

    def shared_workspace_lock(self, workdir: Path) -> asyncio.Lock:
        import asyncio
        import os
        key = os.path.normcase(str(Path(workdir).resolve()))
        lock = self._shared_workspace_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._shared_workspace_locks[key] = lock
        return lock

    def bg_subagent_slots(self, limit: int) -> Any:
        from ..model.endpoint import ResizableSemaphore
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
        pool: Any,
        cfg: Any,
        fg_slots: ResizableSemaphore | None = None,
    ) -> int:
        from ..config.defaults import int_constant
        from .subagent import effective_max_background_tasks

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
            except Exception:  # noqa: BLE001
                pass

    def register_foreground_subagent(self, name: str, promote: Callable[[], str | None]) -> None:
        self._foreground_promoters[name] = promote

    def unregister_foreground_subagent(self, name: str) -> None:
        self._foreground_promoters.pop(name, None)

    def has_foreground_subagents(self) -> bool:
        return bool(self._foreground_promoters)

    def background_foreground_subagents(self) -> list[str]:
        """Promote all currently running foreground subagents into BackgroundTaskRunner; returns new task IDs."""
        promoted: list[str] = []
        for name, promote in list(self._foreground_promoters.items()):
            task_id = promote()
            if task_id is not None:
                promoted.append(task_id)
                self._foreground_promoters.pop(name, None)
        return promoted

    async def aclose(self, closer_timeout_s: float = 2.5) -> None:
        self.permission_queue.deny_all("shutdown")
        await run_all_closers([
            self.jobs.shutdown,     # 最先：背景 shell 一定要收，後面的 closer 卡住也不能讓它餓死
            *([self.browser.close] if self.browser is not None else []),
            *([self.mcp.close_all] if self.mcp is not None else []),
            self.background_tasks.shutdown,
            self.memory_extractor.aclose,
            self.model_pool.aclose,
        ], timeout_s=closer_timeout_s)


@dataclass(eq=False)
class AgentScope:
    workdir: Path = _policy(Inherit.DERIVE)
    model: ModelClient | None = _policy(Inherit.DERIVE)
    tools: ToolRegistry = _policy(Inherit.DERIVE)
    session: Session = _policy(Inherit.DERIVE)
    usage: UsageTracker = _policy(Inherit.DERIVE)
    run: RunLimits = _policy(Inherit.DERIVE)
    subagent_slots: ResizableSemaphore = _policy(Inherit.DERIVE)
    name: str = _policy(Inherit.DERIVE, default="lead")
    depth: int = _policy(Inherit.DERIVE, default=0)
    task_owner: str = _policy(Inherit.DERIVE, default="lead")
    system_prompt_extra: str = _policy(Inherit.DERIVE, default="")
    ask_user: AskUserFn | None = _policy(Inherit.DERIVE, default=None)
    steer: SteerFn | None = _policy(Inherit.RESET, default=None)
    # 請求在注入前就停了（hook、上限、中斷）：已取出、還沒注入的待送訊息交還輸入層，不會默默消失
    steer_return: Callable[[list[str]], None] | None = _policy(Inherit.RESET, default=None)
    # 讀過或寫過的檔案當時的修改時間：跨回合、跨請求保留，Edit 才能發現「上一輪讀完之後檔案被別人改過」
    read_mtimes: dict[Path, float] = _policy(Inherit.DERIVE, default_factory=dict)
    # 這個對話已經透過 memory_select 注入過的記憶 (scope, rel)：避免每輪重複貼進 session.messages（adopt_session 會清空）
    injected_memories: set[tuple[str, str]] = _policy(Inherit.DERIVE, default_factory=set)
    include_skills: bool = _policy(Inherit.DERIVE, default=True)
    include_memory: bool = _policy(Inherit.DERIVE, default=True)
    inherited_static_prefix: tuple[Block, ...] | None = _policy(Inherit.DERIVE, default=None)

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


# 系統提示會顯示的 RunConfig 欄位：回覆語言。換了值就要重組系統提示（Agent.reconfigure）；
# 權限模式與日期改由每輪尾端的 <system-reminder> 動態注入，不再改動凍結的系統前綴。
PROMPT_CONFIG_FIELDS = frozenset({"language"})

Derivation = Callable[["Agent", ChildSpec], Any]

def _derive_deny_asks(parent: Agent, _spec: ChildSpec) -> bool:
    from ..permission.modes import never_asks
    return never_asks(parent.config.mode, parent.config.deny_asks)


def _derive_subagent_slots(parent: Agent, _spec: ChildSpec) -> ResizableSemaphore:
    from ..model.endpoint import ResizableSemaphore
    return ResizableSemaphore(parent.config.max_concurrent_subagents)


def _derive_run_limits(parent: Agent, spec: ChildSpec) -> RunLimits:
    from ..model.dialect import WindowFact
    child_model = spec.model
    if child_model is None and parent.services.model_pool is not None and parent.services.model_pool.is_configured:
        from ..model.pool import NoModelConfiguredError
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
    "read_mtimes": lambda parent, spec: {},   # 子 agent 沒看過上層讀到的內容，自己從頭記
    "injected_memories": lambda parent, spec: set(),
    "include_skills": lambda parent, spec: spec.include_skills,
    "include_memory": lambda parent, spec: spec.include_memory,
    "inherited_static_prefix": lambda parent, spec: spec.inherited_static_prefix,
})

D = TypeVar("D", bound="DataclassInstance")


def _field_default(f: Field[Any]) -> Any:
    if f.default is not MISSING:
        return f.default
    if f.default_factory is not MISSING:
        return f.default_factory()
    raise TypeError(f"RESET field {f.name!r} needs a default")


def derive(cls: type[D], current: D, derivations: Mapping[str, Derivation], parent: Agent, spec: ChildSpec) -> D:
    values: dict[str, Any] = {}
    for f in fields(cls):
        policy = policy_of(f)
        if policy is Inherit.INHERIT:
            values[f.name] = getattr(current, f.name)
        elif policy is Inherit.RESET:
            values[f.name] = _field_default(f)
        else:
            values[f.name] = derivations[f.name](parent, spec)
    return cls(**values)


SUBAGENT_AUTO_BUDGET_WINDOW_MULTIPLE = 25
SUBAGENT_FALLBACK_TOKEN_BUDGET = 2_000_000


def resolve_token_budget(config: RunConfig, window_tokens: int) -> int:
    from ..config.defaults import int_constant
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
    from .limits import BudgetLedger, RunLimits
    return RunLimits(
        BudgetLedger(resolve_token_budget(config, window_tokens)),
        config.max_total_subagents,
        hard_outer_budget=(config.token_budget != "auto"),
    )


def new_subagent_run_limits(config: RunConfig, parent_run: RunLimits, window_tokens: int) -> RunLimits:
    from .limits import BudgetLedger, RunLimits
    outer = parent_run.outer_ledger if parent_run.outer_ledger is not None else parent_run.ledger
    return RunLimits(
        ledger=BudgetLedger(resolve_subagent_token_budget(config, window_tokens)),
        max_subagents=parent_run.max_subagents,
        outer_ledger=outer,
        hard_outer_budget=parent_run.hard_outer_budget or (config.token_budget != "auto"),
        _parent=parent_run,
    )


def child_session(parent: Session, name: str) -> Session:
    from ..context.session import Session
    return Session(parent.path.with_name(f"{parent.id}.{name}.jsonl"), persist=parent.persist,
                   workdir=parent.workdir, traces_root=parent.traces_root)


@dataclass(eq=False)
class Agent:
    config: RunConfig
    services: RuntimeServices
    scope: AgentScope
    # 凍結的系統提示（區塊, 凍結當下的工具名稱）；None = 下次要用時重組。見 system_prompt_blocks / refresh_system_prompt
    _frozen_prompt: tuple[list[Block], list[str]] | None = field(default=None, init=False, repr=False)
    # 最近一次已透過 <system-reminder> 注入的 (YYYY-MM-DD, mode)；adopt_session 重置，僅首輪或狀態變更時再注入
    _last_reminded_state: tuple[str, str] | None = field(default=None, init=False, repr=False)
    # precompute 策略的背景摘要：要比單次 query（TurnRunner）活得久，所以由 Agent 持有。只有 lead 會用到
    sidecar: Sidecar | None = field(default=None, init=False, repr=False)
    # session_start hook 給模型的上下文：下一則沒被擋下的使用者訊息帶一次（TurnRunner.start 取走）；_session_open：begin_session 之後、end_session 之前
    session_context: str = field(default="", init=False, repr=False)
    _session_open: bool = field(default=False, init=False, repr=False)
    _pending_sidecar_writes: list[Callable[[], Any]] = field(default_factory=list, init=False, repr=False)
    _sidecar_disk_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @classmethod
    def create(cls, workdir: Path, model: ModelClient | None, session: Session, *, config: RunConfig | None = None,
               services: RuntimeServices | None = None, tools: ToolRegistry | None = None, name: str = "lead",
               ask_user: AskUserFn | None = None, steer: SteerFn | None = None,
               system_prompt_extra: str = "") -> Agent:
        import weakref
        from ..model.endpoint import ResizableSemaphore
        from ..model.pool import NoModelConfiguredError
        from ..tools import default_tools
        from .usage import UsageTracker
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
        scope = AgentScope(workdir=root, model=resolved_model, tools=registry, session=session, usage=UsageTracker(name),
                           run=new_run_limits(cfg, 0), subagent_slots=ResizableSemaphore(cfg.max_concurrent_subagents),
                           name=name, task_owner=name, system_prompt_extra=system_prompt_extra, ask_user=ask_user,
                           steer=steer)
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
        return agent

    @property
    def lead_model(self) -> ModelClient | None:
        """Return the bound model, or resolve lazily from model_pool when configured; None if unconfigured."""
        if self.scope.model is not None:
            return self.scope.model
        pool = self.services.model_pool
        if pool is not None and pool.is_configured:
            from ..model.pool import NoModelConfiguredError
            role = "lead" if self.scope.is_lead else "subagent"
            try:
                return pool.for_role(role)
            except NoModelConfiguredError:
                return None
        return None

    def has_foreground_subagents(self) -> bool:
        return self.services.has_foreground_subagents()

    def background_foreground_subagents(self) -> list[str]:
        return self.services.background_foreground_subagents()

    def adopt_session(self, session: Session) -> None:
        self.discard_sidecar("conversation changed")   # 換對話：背景摘要寫的是舊的那一段，記錄也寫進舊對話
        self.scope.session = session
        self.scope.injected_memories.clear()
        self.services.memory_extractor.reset(len(session.messages))
        self._last_reminded_state = None
        self.refresh_system_prompt()   # 新的對話：訊息從頭開始，前綴快取本來就是空的，這時才換新的系統提示
        self.scope.usage.reset()
        if self.services.checkpoints is not None:
            self.services.checkpoints.adopt(session.checkpoint_records())

    def take_system_reminder(self, *, today: str | None = None) -> str:
        """Return a late-bound <system-reminder> on first turn or whenever date/permission mode changes."""
        from ..context.prompt import system_reminder
        date_str = today or time.strftime("%Y-%m-%d")
        state = (date_str, self.config.mode)
        if self._last_reminded_state == state:
            return ""
        self._last_reminded_state = state
        return system_reminder(self.config.mode, today=date_str)

    async def begin_session(self, source: str) -> list[ev.HookRan]:
        """一段對話開始時跑 session_start hook（source：startup／resume／clear）。hook 的上下文留在 session_context，
        等下一則使用者訊息一起送給模型；回傳的事件已記進這段對話，呼叫端只要顯示。"""
        from .hooks import HookOrigin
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
        """一段對話結束時跑 session_end hook（reason：exit／clear／other），要在換掉或清掉對話之前呼叫。
        沒有 begin_session 過（啟動就失敗）的對話不跑；同一段對話只跑一次。"""
        if not self._session_open:
            return []
        if self.scope.is_lead and self.config.memory_extraction:
            await self.run_memory_extraction("session_end", messages=snapshot_messages)
        self._session_open = False
        self.session_context = ""
        from .hooks import HookOrigin
        events = await self.services.hooks.session_end(
            HookOrigin(self.scope.session, self.scope.name, self.scope.depth), reason=reason)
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
        return await self.services.memory_extractor.extract(
            messages=self.scope.session.messages if messages is None else messages,
            stores=stores,
            pool=self.services.model_pool,
            boundary=boundary,
            existing_headers=headers,
        )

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
        )

    def _recorded(self, events: list[ev.HookRan]) -> list[ev.HookRan]:
        for e in events:
            self.scope.session.record(e)
        return events

    def reconfigure(self, **changes: Any) -> None:
        if "memory_recall" in changes and "memory_select" not in changes:
            changes["memory_select"] = changes["memory_recall"] != "index_only"
        elif "memory_select" in changes and "memory_recall" not in changes:
            changes["memory_recall"] = "llm" if changes["memory_select"] else "index_only"
        shown = any(k in PROMPT_CONFIG_FIELDS and getattr(self.config, k) != v for k, v in changes.items())
        strategy = self.config.compaction.strategy
        before = {k: getattr(self.config, k) for k in changes if k in PROMPT_CONFIG_FIELDS}
        self.config = replace(self.config, **changes)
        if shown:
            self.refresh_system_prompt()
            # A mode switch keeps the Sidecar: the summary text does not depend on the mode.
            if any(k != "mode" and getattr(self.config, k) != old for k, old in before.items()):
                self.discard_sidecar("system prompt changed")
        if self.config.compaction.strategy != strategy:
            self.discard_sidecar("compaction strategy changed")
        if ("max_concurrent_subagents" in changes or "max_background_tasks" in changes
                or "max_background_tasks_explicit" in changes):
            self.services.sync_concurrency(
                pool=self.services.model_pool,
                cfg=self.config,
                fg_slots=self.scope.subagent_slots,
            )

    def check_scope(self) -> CheckScope:
        from ..permission.engine import CheckScope
        trace = self.scope.session.trace
        return CheckScope(self.config.mode, self.scope.workdir, trace.root / "outputs" if trace is not None else None,
                          self.config.deny_asks, is_lead=self.scope.is_lead,
                          memory_read_only=self.config.memory_read_only)

    def window_tokens(self) -> int:
        from ..model.dialect import WindowFact
        fact = getattr(self.lead_model, "window", None)
        return fact.tokens if isinstance(fact, WindowFact) else 0

    def start_request(self) -> None:
        """depth 0 的 agent 開始一次新的請求：換一份新的 token 帳本與子 agent 計數（依現在的設定與模型視窗）。
        派生的 agent 沿用上層的那一份，不呼叫這個。"""
        self.scope.run = new_run_limits(self.config, self.window_tokens())

    def record_model_call(self, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0, *,
                          update_context: bool = True) -> None:
        """update_context=False：這次呼叫不是主對話的請求（背景摘要），不要拿它的 prompt 數去動上下文進度條。"""
        from ..utils.pricing import estimate_cost_usd
        model_name = getattr(self.lead_model, "name", "") or ""
        cost = estimate_cost_usd(model_name, prompt_tokens or 0, completion_tokens or 0, cached_tokens or 0)
        self.scope.usage.call(prompt_tokens, completion_tokens, cached_tokens, cost_usd=cost,
                              update_context=update_context)
        self.scope.run.charge((prompt_tokens or 0) + (completion_tokens or 0))
        self.scope.session.log("usage_delta", agent=self.scope.name, prompt_tokens=prompt_tokens or 0,
                               completion_tokens=completion_tokens or 0, cached_tokens=cached_tokens or 0,
                               cost_usd=cost)

    def effective_compaction(self) -> CompactionConfig:
        comp = self.config.compaction
        if not self.scope.is_lead:   # a subagent compacts synchronously, whatever strategy the lead runs (Q15)
            comp = comp.as_sync(self.window_tokens())
        return comp.at_window(self.window_tokens())

    def discard_sidecar(self, reason: str, *, defer_disk: bool = False) -> Callable[[], None] | None:
        """Cancel and drop the background Summary, pending or ready: what it describes is gone or has changed."""
        sidecar, self.sidecar = self.sidecar, None
        if sidecar is None:
            return None
        with self._sidecar_disk_lock:
            before = len(self._pending_sidecar_writes)
        if defer_disk and _accepts_kwarg(sidecar.discard, "defer_disk"):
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
        """Every Sidecar state change: one record in the conversation log and a debug copy in the trace directory."""
        from ..context import precompute as _precompute
        from ..context.precompute import SidecarState
        from ..utils.redact import redact
        from .agent_registry import DONE, FAILED, STOPPED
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
            if _accepts_kwarg(session.log, "defer_disk"):
                session.log("sidecar", defer_disk=True, **log_fields)
            else:
                deferred.append(lambda: session.log("sidecar", **log_fields))
            if session.trace is not None and sidecar.state is not SidecarState.PENDING:
                trace_root = session.trace.root
                deferred.append(lambda: _precompute.write_sidecar_json(trace_root, sidecar))
            if deferred:
                def _write_deferred() -> None:
                    for fn in deferred:
                        fn()

                with self._sidecar_disk_lock:
                    self._pending_sidecar_writes.append(_write_deferred)
        else:
            session.log("sidecar", **log_fields)
            if session.trace is not None and sidecar.state is not SidecarState.PENDING:
                _precompute.write_sidecar_json(session.trace.root, sidecar)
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
        from ..tools.tasks import task_reminder_hook, task_tools
        self.services.tasks = store
        self.scope.tools.add(*task_tools(store))
        if reminder_every > 0:
            self.services.hooks.add("after_tool", task_reminder_hook(store, reminder_every), name="task_reminder")

    def use_browser(self, session: BrowserSession | None = None) -> None:
        from ..tools.browser import BrowserSession, browser_tool
        self.services.browser = session if session is not None else BrowserSession()
        self.scope.tools.add(browser_tool(self.services.browser))

    def use_worktrees(self, manager: WorktreeManager) -> None:
        from ..tools.worktree import merge_tool
        self.services.worktrees = manager
        self.scope.tools.add(merge_tool(manager, self.services.tasks))

    def use_project(self, project: ProjectContext) -> None:
        from ..tools.project import skill_tool
        self.services.project = project
        self.refresh_system_prompt()
        self.discard_sidecar("project_reloaded")
        self.services.permissions.memory_stores = project.memory_stores
        self.scope.tools.add(skill_tool(project))

    def enable_subagents(self, max_turns: int = 50, defs: AgentDefs | None = None) -> None:
        from .agent_defs import default_agent_defs
        from .subagent import agent_tool
        if defs is None:
            defs = default_agent_defs()
        self.services.agent_defs = defs
        self.scope.tools.add(agent_tool(max_turns, defs))

    def spawn_child(self, name: str, *, model: ModelClient | None = None, tools: ToolRegistry | None = None,
                    exclude_tools: Collection[str] = (), session: Session | None = None, mode: str | None = None,
                    max_turns: int | None = None, system_prompt_extra: str = "", can_ask: bool = True,
                    workdir: Path | None = None, include_skills: bool = True, include_memory: bool = True,
                    inherit_static_prefix: bool = False) -> Agent:
        if tools is None:
            if exclude_tools:
                from ..tools import ToolRegistry
                tools = ToolRegistry().add(*(t for t in self.scope.tools.tools.values() if t.name not in exclude_tools))
            else:
                tools = self.scope.tools
        child_model = model if model is not None else self.scope.model
        inherited_prefix: tuple[Block, ...] | None = None
        if inherit_static_prefix and include_skills and include_memory:
            from ..model.dialect import WindowFact
            child_workdir = Path(workdir).resolve() if workdir is not None else self.scope.workdir
            effective_model = child_model
            if effective_model is None and self.services.model_pool is not None and self.services.model_pool.is_configured:
                from ..model.pool import NoModelConfiguredError
                try:
                    effective_model = self.services.model_pool.for_role("subagent")
                except NoModelConfiguredError:
                    effective_model = None
            fact = getattr(effective_model, "window", None)
            child_window = fact.tokens if isinstance(fact, WindowFact) else 0
            if child_workdir == self.scope.workdir and child_window == self.window_tokens():
                inherited_prefix = self.static_prefix_blocks()
        spec = ChildSpec(name=name, model=child_model, tools=tools,
                         session=session if session is not None else child_session(self.scope.session, name),
                         mode=mode if mode is not None else self.config.mode,
                         max_turns=max_turns if max_turns is not None else self.config.max_turns,
                         system_prompt_extra=system_prompt_extra, can_ask=can_ask,
                         workdir=Path(workdir).resolve() if workdir is not None else None,
                         include_skills=include_skills, include_memory=include_memory,
                         inherited_static_prefix=inherited_prefix)
        return Agent(config=derive(RunConfig, self.config, CONFIG_DERIVATIONS, self, spec), services=self.services,
                     scope=derive(AgentScope, self.scope, SCOPE_DERIVATIONS, self, spec))

    def hides_tool(self, tool: Tool) -> bool:
        if tool.needs_user and self.scope.ask_user is None:
            return True
        if self.config.mode == "plan" and self.services.permissions.hidden_in_plan(tool):
            return True
        return self.services.permissions.hidden_from_model(tool)

    def system_prompt_blocks(self) -> list[Block]:
        """這段對話現在送給模型的系統提示，拆成 (區塊名稱, 文字)，給 /context 逐區塊估 token。

        本機伺服器只有一個 slot，KV cache 靠前綴比對，系統提示在對話中途差一個位元組，整段對話都要重新 prefill
        （實測：寫一則記憶讓索引多一行，就重算了 8803 tokens）。所以系統提示每段對話只組一次，之後每次請求
        （含壓縮的摘要請求）都用同一份，記憶索引、延遲載入工具目錄也就停在組出來的那一刻。
        只有對話的訊息本來就要整段重算、或使用者明確改了提示會顯示的東西時才重組（refresh_system_prompt 的呼叫點）：
        新對話與接續對話（adopt_session）、/clear、壓縮之後（compaction.compact_context）、換權限模式／語言／助理類型（reconfigure）、
        專案上下文重讀（use_project）。工具登錄表多了或少了工具（MCP 連線、/mcp reconnect）也重組：
        工具名稱和凍結當下不同就算變了；ToolSearch 啟用延遲工具不算（登錄表的名單沒變），目錄照舊不縮短。"""
        names = sorted(self.scope.tools.names())   # 順序不算：/mcp reconnect 移除再加回同一批工具不必重組
        frozen = self._frozen_prompt
        if frozen is None or frozen[1] != names:
            frozen = self._frozen_prompt = (self._build_system_prompt_blocks(), names)
        return list(frozen[0])

    def refresh_system_prompt(self) -> None:
        """丟掉凍結的系統提示：下一次需要時才重組（這裡不組，連續多個重組的原因只會組一次）。"""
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
        """現組一份系統提示的區塊（100% 凍結靜態前綴；日期與權限模式改由 <system-reminder> 延後注入）。

        順序照「多久變一次」由慢到快排，本機伺服器的 KV cache 靠前綴比對：
        固定的指令與環境 → 專案說明檔、Skill、記憶索引 → 額外上下文 → 延遲載入工具目錄。"""
        from ..context.project import Block
        from ..context.prompt import static_system_blocks
        cfg, scope = self.config, self.scope
        if scope.inherited_static_prefix is not None:
            blocks = list(scope.inherited_static_prefix)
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
        """主對話下一次請求送出的 messages（系統提示加歷史）與工具清單。主請求與沿用主對話前綴的摘要請求都從這裡取，兩邊的前綴才會逐字相同。"""
        messages = [{"role": "system", "content": self.system_prompt()}, *self.scope.session.model_messages()]
        return messages, self.scope.tools.schemas(include_deferred=False, hide=self.hides_tool)

    def system_prompt_without_mode(self) -> str:
        """The frozen system prompt (mode and date now live in late-bound <system-reminder> blocks)."""
        return self.system_prompt()
