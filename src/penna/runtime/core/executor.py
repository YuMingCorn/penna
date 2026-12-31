"""Streaming tool executor with early read launch, write serialization, and circuit breaking."""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    NamedTuple,
    TypeVar,
)

from penna.config.defaults import int_constant
from penna.model.json_repair import repair_tool_json
from penna.model.scheduler import bind_tool_timeout
from penna.permission.engine import CheckScope, Decision
from penna.runtime.core.compaction_fork import effective_tool_output_limit
from penna.runtime.core.hook_origin import HookOrigin
from penna.runtime.core.hooks import HookDispatcher, ToolGate
from penna.runtime.core.loop_guard import LoopBreak, LoopGuard
from penna.runtime.core.turn_lease import enter_fanout_group, pause_for_human_wait
from penna.runtime.limits import bounded_gather, settle
from penna.tools.base import Tool, ToolContext, ToolOutput, ToolRegistry, limit_output
from penna.tools.schema import format_example_hint, validate_args
from penna.trace.recorder import judge_scope, spill_ephemeral_output
from penna.utils import events as ev
from penna.utils.json_text import loads_untrusted

if TYPE_CHECKING:
    from penna.runtime.agent.agent import Agent
    from penna.tools.base import Runner

NO_EARLY_LAUNCH = frozenset({"Agent", "EnterPlanMode", "EnterWorktree", "ExitWorktree"})

DONT_ASK_NOTE = ("This call was not run: dontAsk mode does not ask the user. Do not retry it: continue without it, "
                 "or tell the user it needs approval.")
# 判定本身就是拒絕、沒有人可問的來源：模式（plan、dontAsk）、deny 規則、硬拒絕清單。hook 與分類器的判定會變，不算
POLICY_DENIAL_SOURCES = frozenset({"mode", "rule", "hard_deny"})
CheckPermission = Callable[[Tool, dict[str, object], Sequence[Mapping[str, object]]], Awaitable[Decision]]
CallKey = tuple[str, str]
_T = TypeVar("_T")
_PendingFuture = asyncio.Future[bool] | asyncio.Future[ToolOutput] | asyncio.Future[object]


@dataclass
class CallBreaker:
    limit: int
    streaks: dict[CallKey, int] = field(default_factory=dict)
    denied: dict[CallKey, str] = field(default_factory=dict)
    policy_denials: dict[CallKey, tuple[str, int]] = field(default_factory=dict)

    @staticmethod
    def key(name: str, args: dict[str, object] | None, raw_args: str) -> CallKey:
        if args is None:
            return name, raw_args
        return name, json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)

    def is_open(self, key: CallKey) -> bool:
        return self.streaks.get(key, 0) >= self.limit

    def record(self, key: CallKey, failed: bool, *, changed_state: bool, output_text: str = "") -> None:
        _ = output_text
        if failed:
            self.streaks[key] = self.streaks.get(key, 0) + 1
        elif changed_state:
            self.streaks.clear()
            self.policy_denials.clear()
        else:
            self.streaks.pop(key, None)

    def refusal(self, key: CallKey) -> str:
        return (f"Error: [circuit_open] tool={key[0]} consecutive_failures={self.streaks.get(key, 0)}. "
                "The same call with exactly these arguments failed every time, so this call was not run. "
                "Do not repeat it: change the arguments, use a different tool or approach, or ask the user.")

    def note_denied(self, key: CallKey, mode: str) -> None:
        self.denied[key] = mode

    def note_policy_denial(self, key: CallKey, mode: str) -> int:
        seen_mode, count = self.policy_denials.get(key, (mode, 0))
        count = count + 1 if seen_mode == mode else 1
        self.policy_denials[key] = (mode, count)
        return count

    def policy_denial_stops_at(self) -> int:
        return max(2, self.limit)

    def policy_denial_refusal(self, key: CallKey, count: int) -> str:
        return (f"Error: [denied_repeat] tool={key[0]}. This exact call was denied {count} times by the permission "
                "settings and nobody can be asked about it, so the run stops here. "
                "Do not repeat it: continue without it, or report to the user that it needs approval.")

    def forget_denials(self) -> None:
        self.denied.clear()
        self.policy_denials.clear()
        self.streaks.clear()

    def repeats_denied(self, key: CallKey, mode: str) -> bool:
        return self.denied.get(key) == mode

    def denied_refusal(self, key: CallKey) -> str:
        return (f"Error: [denied_repeat] tool={key[0]}. The user already refused this exact call, so it was not run "
                "and the user was not asked again. "
                "Do not repeat it: change the arguments, use a different tool or approach, or ask the user.")


@dataclass
class PermissionResult:
    allow: bool
    message: str = ""
    remember: bool = False
    source: str = ""


@dataclass
class Forwarded:
    event: ev.Event


class CallDecision(NamedTuple):
    verdict: str
    decided_by: str
    reason: str


@dataclass
class ToolCallState:
    id: str
    name: str
    raw_args: str
    args: dict[str, object] | None = None
    error: str | None = None
    allowed: bool = False
    extra_content: dict[str, object] | None = None
    result: ToolOutput | None = None
    index: int = -1
    hook_context: str = ""
    decision: CallDecision = CallDecision("", "", "")
    circuit_key: CallKey | None = None
    guard_args: dict[str, object] | None = None


class EventQueue:
    """有上限的事件佇列。

    put() 是同步的、永遠不阻塞：佇列滿了就依序暫存到溢位區，消費端取走事件後再補回佇列，
    所以事件順序不變，也不會因為同步的 emit 而死結。aput() 給要真正背壓的非同步生產者：
    佇列（含溢位區）滿時等到消費端騰出空位。maxsize <= 0 表示不設上限。
    """

    def __init__(self, maxsize: int | None = None):
        self.maxsize = max(0, int_constant("EVENT_QUEUE_MAXSIZE") if maxsize is None else int(maxsize))
        self._queue: asyncio.Queue[ev.Event] = asyncio.Queue(self.maxsize)
        self._overflow: deque[ev.Event] = deque()
        self._space = asyncio.Event()
        self._space.set()
        self._closed = False
        self._item_waiters: list[Callable[[], None]] = []

    def _subscribe_item(self, cb: Callable[[], None]) -> Callable[[], None]:
        self._item_waiters.append(cb)

        def _unsub() -> None:
            try:
                self._item_waiters.remove(cb)
            except ValueError:
                pass

        return _unsub

    def close(self) -> None:
        self._closed = True
        self._space.set()

    def __len__(self) -> int:
        return self._queue.qsize() + len(self._overflow)

    def empty(self) -> bool:
        return self._queue.empty() and not self._overflow

    def put(self, event: ev.Event) -> None:
        if self._closed:
            return
        if self._overflow:
            self._overflow.append(event)
        else:
            try:
                self._queue.put_nowait(event)
            except asyncio.QueueFull:
                self._overflow.append(event)
        if self.maxsize and self._queue.full():
            self._space.clear()
        if self._item_waiters:
            for cb in tuple(self._item_waiters):
                cb()

    async def aput(self, event: ev.Event) -> None:
        if self._closed:
            return
        while not self._closed and self.maxsize and (self._overflow or self._queue.full()):
            self._space.clear()
            await self._space.wait()
        self.put(event)

    def get_nowait(self) -> ev.Event:
        item = self._queue.get_nowait()
        self._refill()
        return item

    async def get(self) -> ev.Event:
        item = await self._queue.get()
        self._refill()
        return item

    def _refill(self) -> None:
        while self._overflow:
            try:
                self._queue.put_nowait(self._overflow[0])
            except asyncio.QueueFull:
                break
            self._overflow.popleft()
        if not self._overflow and not (self.maxsize and self._queue.full()):
            self._space.set()


_DEGENERATE_EMPTY_ARGS = frozenset({"", "null", "none", "undefined"})
_BENIGN_EMPTY_COMPACT = frozenset({"[]", '""', "''", "{}"})


def _carries_no_arguments(compact: str) -> bool:
    """去掉空白後的 payload 是否完全不帶資訊：空容器（可重複，例如 "{}{}"、"{}[]"）或裸的數字／布林／空字串。"""
    if compact in _BENIGN_EMPTY_COMPACT:
        return True
    rest = compact
    while rest[:2] in ("{}", "[]"):
        rest = rest[2:]
    if not rest and compact:
        return True
    try:
        value = json.loads(compact)
    except (ValueError, RecursionError):
        return False
    return isinstance(value, (bool, int, float)) or value == ""


def _canonical(args: dict[str, object]) -> str:
    return json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)


def _strict_args(tool: Tool, raw_args: str) -> dict[str, object] | None:
    try:
        args = loads_untrusted(raw_args or "{}")
    except ValueError:
        return None
    if not isinstance(args, dict):
        return None
    normalized = tool.normalize_args(args) if tool.normalize_args is not None else args
    fitted, problems = validate_args(tool.parameters, normalized)
    if problems or _canonical(fitted) != _canonical(args):
        return None
    if tool.validate_args is not None and tool.validate_args(fitted) is not None:
        return None
    return fitted


def _parse_call_args(tool: Tool, raw_args: str) -> dict[str, object]:
    stripped = (raw_args or "").strip()
    if stripped.lower() in _DEGENERATE_EMPTY_ARGS:
        return {}
    try:
        return repair_tool_json(stripped)
    except (json.JSONDecodeError, ValueError):
        has_required = bool(tool.parameters.get("required") or [])
        if not has_required and _carries_no_arguments("".join(stripped.split())):
            return {}
        raise


def _invalid_arguments(tool: Tool, problems: list[str], registry: ToolRegistry) -> str:
    lines = "\n".join(f"- {p}" for p in problems)
    text = f"Error: invalid arguments for {tool.name}:\n{lines}\nCall the tool again with valid arguments."
    if tool.defer and not registry.is_active(tool.name):
        text += f" Its full schema is not loaded: call ToolSearch with select:{tool.name} first."
    if tool.example_args is not None:
        text += f"\n{format_example_hint(tool.name, tool.parameters, tool.example_args)}"
    return text


def _may_change_files(tool: Tool, args: dict[str, object] | None, mode: str) -> bool:
    try:
        return tool.changes_files(args or {}, mode)
    except Exception:  # noqa: BLE001 - fail-safe isolation for tool predicate callback
        return True


def _read_only(tool: Tool | None, args: dict[str, object] | None) -> bool:
    if tool is None or args is None:
        return False
    try:
        return bool(tool.is_read_only(args))
    except Exception:  # noqa: BLE001 - fail-safe isolation for tool predicate callback
        return False


def _parallel_safe(tool: Tool | None, args: dict[str, object] | None) -> bool:
    if tool is None or args is None:
        return False
    try:
        return bool(tool.is_parallel_safe(args))
    except Exception:  # noqa: BLE001 - fail-safe isolation for tool predicate callback
        return False


@dataclass
class _Prepared:
    index: int
    id: str
    name: str
    raw_args: str
    args: dict[str, object]
    run_args: dict[str, object] | None = None
    gate: ToolGate | None = None
    hook_events: list[ev.HookRan] = field(default_factory=list)
    decision: Decision | None = None
    validation_error: str | None = None
    prep: asyncio.Future[bool] | None = None
    task: asyncio.Future[ToolOutput] | None = None
    thread_task: asyncio.Future[str | ToolOutput] | None = None
    scope: CheckScope | None = None


class StreamingToolExecutor:
    def __init__(self, registry: ToolRegistry, agent: Agent, hooks: HookDispatcher,
                 check_permission: CheckPermission | None = None, emit: EventQueue | None = None, *,
                 can_use_tool: Callable[[ev.PermissionRequest], Awaitable[PermissionResult]] | None = None,
                 turn: int = 0, cp_taken: list[bool] | None = None, cp_label: str = "",
                 breaker: CallBreaker | None = None, loop_guard: LoopGuard | None = None):
        self.registry = registry
        self.agent = agent
        self.hooks = hooks
        self.check_permission: CheckPermission = check_permission or self._check_permission
        self.queue = emit if emit is not None else EventQueue(agent.config.event_queue_maxsize)
        self.session = agent.scope.session
        self.can_use_tool = can_use_tool
        self.turn = turn
        self.cp_taken = cp_taken
        self.cp_label = cp_label
        self.agent_name = agent.scope.name
        self.origin = HookOrigin(self.session, agent.scope.name, agent.scope.depth)
        self.hook_stop: list[str] = []
        self.tctx = ToolContext(workdir=agent.scope.workdir, agent_name=agent.scope.name, jobs=agent.services.jobs,
                                emit=self.queue.put, aemit=self.queue.aput, can_use_tool=can_use_tool,
                                agent=agent, session=self.session, child_env=agent.services.child_env,
                                max_background_jobs=agent.config.max_background_jobs,
                                read_mtimes=agent.scope.read_mtimes,
                                sandbox_policy=agent.services.sandbox_policy,
                                remote=agent.services.remote,
                                remote_mtimes=agent.scope.remote_mtimes,
                                web_search_counter=agent.services.web_search_counter)
        self.breaker = breaker if breaker is not None else CallBreaker(agent.config.repeat_failure_limit)
        self.loop_guard = loop_guard
        self.loop_break_stop: str | None = None
        self.max_parallel = agent.config.max_parallel_tools
        self._slots = asyncio.Semaphore(self.max_parallel)
        self._launched: dict[int, _Prepared] = {}
        self._attempted: set[int] = set()
        self._prefix_ok = True
        self._tail: _Prepared | None = None
        self._closed = False
        self._running: set[asyncio.Future[object]] = set()
        # 一般（非提前啟動）同步工具的執行緒：cancel() 時要等它結束
        self._threads: set[asyncio.Future[str | ToolOutput]] = set()

    @property
    def is_lead(self) -> bool:
        return bool(self.agent.scope.is_lead)

    def _scope_for(self, scope: CheckScope | None = None) -> CheckScope:
        cfg = self.agent.config
        remote = self.agent.services.remote
        expected_remote_workdir = (
            remote.active_cwd if (remote is not None and remote.worker_info is not None) else None
        )
        if (
            scope is not None
            and scope.mode == cfg.mode
            and scope.deny_asks == cfg.deny_asks
            and scope.memory_read_only == cfg.memory_read_only
            and scope.workdir == self.agent.scope.workdir
            and scope.remote_workdir == expected_remote_workdir
        ):
            return scope
        return self.agent.check_scope()

    async def _check_permission(
        self, tool: Tool, args: dict[str, object], messages: Sequence[Mapping[str, object]]
    ) -> Decision:
        agent = self.agent
        return await agent.services.permissions.decide_async(agent.check_scope(), tool, args, messages)

    def maybe_launch(self, call_index: int, call_id: str, name: str, raw_args: str) -> bool:
        """參數已完整的呼叫：符合條件就在背景開始處理並回傳 True。不會 await，串流不會被卡住。"""
        if call_index in self._attempted:
            return call_index in self._launched
        self._attempted.add(call_index)
        if self._closed or not self._prefix_ok:
            return False
        tool = self.registry.get(name)
        args = _strict_args(tool, raw_args) if tool is not None else None
        if (tool is None or args is None or name in NO_EARLY_LAUNCH or not _read_only(tool, args)
                or len(self._launched) >= self.max_parallel):
            self._prefix_ok = False
            return False
        key = CallBreaker.key(name, args, raw_args)
        looping = self.loop_guard is not None and self.loop_guard.check_before_call(name, args) is not None
        if self.breaker.is_open(key) or looping:
            self._prefix_ok = False
            return False
        p = _Prepared(call_index, call_id, name, raw_args, args)
        p.prep = asyncio.ensure_future(self._prepare_early(p, self._tail))
        self._launched[call_index] = p
        self._tail = p
        return True

    async def _prepare_early(self, p: _Prepared, prev: _Prepared | None) -> bool:
        await self._prepare(p)
        tool = self.registry.get(p.name)
        ok = (p.decision is not None and p.decision.verdict == "allow"
              and p.gate is not None and not p.gate.blocked and _read_only(tool, p.run_args))
        if ok and prev is not None and prev.prep is not None:
            ok = bool(await prev.prep)
        if not ok or self._closed or tool is None or p.run_args is None:
            return False
        p.task = asyncio.ensure_future(
            self._run_tool(tool, p.run_args, self._call_ctx(p.id, p.name),
                           on_thread=lambda fut: setattr(p, "thread_task", fut)))
        return True

    async def _prepare(self, p: _Prepared) -> None:
        tool = self.registry.get(p.name)
        if tool is None:
            raise RuntimeError(f"cannot prepare unknown tool {p.name!r}")
        if tool.validate_args is not None and (val_err := tool.validate_args(p.args)) is not None:
            p.validation_error = val_err
            return
        gate, events = await self.hooks.before_tool(self.origin, p.name, p.args)
        p.gate, p.hook_events = gate, events
        run_args = {**p.args, **(gate.updated_input or {})}
        p.run_args = run_args
        if gate.updated_input and tool.validate_args is not None and (val_err := tool.validate_args(run_args)) is not None:
            p.validation_error = val_err
            return
        perms = self.agent.services.permissions
        at = self._scope_for(p.scope)
        p.scope = at
        with judge_scope(self.session, self.agent_name):
            if self.check_permission == self._check_permission:
                d = await perms.decide_async(at, tool, run_args, self.session.messages)   # 還沒套 dontAsk 的轉換
            else:
                d = await self.check_permission(tool, run_args, self.session.messages)   # 還沒套 dontAsk 的轉換
        if d.verdict != "deny" and gate.verdict is not None:
            if gate.blocked:
                d = Decision("deny", f"before_tool hook 阻擋：{gate.reason}", "hook")
            elif gate.verdict != "allow" or d.verdict == "allow" or perms.mode_default_ask(at, tool, run_args, d):
                # hook 的 allow 只預先批准「模式預設要問」的 ask，每個模式都一樣；ask 規則、受保護的檔案等照舊要問
                d = Decision(gate.verdict, f"before_tool hook：{gate.reason}" if gate.reason else "before_tool hook",
                             "hook")
        p.decision = perms.convert_ask(at, tool, run_args, d)   # dontAsk：剩下的 ask（含 hook 的 ask）一律拒絕

    def _call_ctx(self, call_id: str, name: str) -> ToolContext:
        def progress(message: str, percent: float | None = None) -> None:
            self.queue.put(ev.ToolProgress(tool_call_id=call_id, name=name, message=message, percent=percent,
                                           agent=self.agent_name))

        return replace(
            self.tctx,
            workdir=self.agent.scope.workdir,
            tool_call_id=call_id,
            tool_name=name,
            on_progress=progress,
        )

    def _pending(self) -> list[_PendingFuture]:
        early: list[_PendingFuture] = [
            t for p in self._launched.values() for t in (p.prep, p.task) if t is not None
        ]
        return [t for t in (*early, *self._running) if not t.done()]

    def adopt_finished_early_results(self, calls: list[ToolCallState]) -> None:
        for c in calls:
            p = self._claim(c)
            task = p.task if p is not None else None
            if (c.result is None and c.error is None and task is not None and task.done()
                    and not task.cancelled() and task.exception() is None):
                c.result = task.result()

    def cancel_nowait(self) -> None:
        self._closed = True
        self.queue.close()
        for t in self._pending():
            t.cancel()

    async def cancel(self) -> None:
        self._closed = True
        self.queue.close()
        launched = list(self._launched.values())
        pending = self._pending()
        for t in pending:
            t.cancel()
        await settle(pending)
        threads = [p.thread_task for p in launched if p.thread_task is not None and not p.thread_task.done()]
        threads += [t for t in self._threads if not t.done()]
        if threads:
            await settle(threads)
        self._launched.clear()

    async def _settle_unclaimed(self, claimed: dict[int, _Prepared]) -> None:
        kept = {id(p) for p in claimed.values()}
        unclaimed = [self._launched.pop(idx) for idx, p in list(self._launched.items()) if id(p) not in kept]
        if not unclaimed:
            return
        pending = [t for p in unclaimed for t in (p.prep, p.task) if t is not None and not t.done()]
        for t in pending:
            t.cancel()
        await settle(pending)
        stragglers = [p.task for p in unclaimed if p.task is not None and not p.task.done()]
        for t in stragglers:
            t.cancel()
        if stragglers:
            await settle(stragglers)
        threads = [p.thread_task for p in unclaimed if p.thread_task is not None and not p.thread_task.done()]
        if threads:
            await settle(threads)

    def _claim(self, c: ToolCallState, args: dict[str, object] | None = None) -> _Prepared | None:
        p = self._launched.get(c.index)
        if p is None or (p.id, p.name) != (c.id, c.name):
            return None
        if args is not None:
            return p if p.args == args and _canonical(p.args) == _canonical(args) else None
        if p.raw_args == c.raw_args:
            return p
        tool = self.registry.get(c.name)
        if tool is None:
            return None
        try:
            parsed = repair_tool_json(c.raw_args or "{}")
        except (json.JSONDecodeError, ValueError):
            return None
        if tool.normalize_args is not None:
            parsed = tool.normalize_args(parsed)
        fitted, problems = validate_args(tool.parameters, parsed)
        if (not problems
                and (tool.validate_args is None or tool.validate_args(fitted) is None)
                and p.args == fitted and _canonical(p.args) == _canonical(fitted)):
            return p
        return None

    def _record_format_error(self, c: ToolCallState) -> None:
        if self.loop_guard is None or not c.error:
            return
        brk = self.loop_guard.record_format_error(c.name, c.error)
        if brk is None:
            return
        if brk.should_stop:
            c.error = f"{c.error}\n{brk.notice}"
            if self.loop_break_stop is None:
                self.loop_break_stop = brk.notice
        elif brk.strategy_note:
            c.error = f"{c.error}\n{brk.strategy_note}"

    async def finish(self, calls: list[ToolCallState]) -> AsyncIterator[ev.Event | Forwarded]:
        try:
            async for e in self._finish(calls):
                yield e
        finally:
            self.cancel_nowait()

    def _apply_loop_break(self, c: ToolCallState, brk: LoopBreak) -> None:
        if brk.should_stop:
            if self.loop_break_stop is None:
                self.loop_break_stop = brk.notice
        elif brk.strategy_note:
            c.error = f"{c.error}\n{brk.strategy_note}"

    async def _finish(self, calls: list[ToolCallState]) -> AsyncIterator[ev.Event | Forwarded]:
        claimed: dict[int, _Prepared] = {}
        event: ev.Event | Forwarded
        async for event in self._parse_and_claim_calls(calls, claimed):
            yield event
        async for event in self._gate_and_resolve_permissions(calls, claimed):
            yield event
        await self._settle_unclaimed(claimed)
        await self._checkpoint(calls)
        async for event in self._dispatch_batches(calls, claimed):
            yield event

    async def _parse_and_claim_calls(
        self, calls: list[ToolCallState], claimed: dict[int, _Prepared]
    ) -> AsyncIterator[ev.ToolCall]:
        for pos, c in enumerate(calls):
            tool = self.registry.get(c.name)
            if tool is None:
                c.error = f"Error: unknown tool {c.name!r}. Available tools: {', '.join(self.registry.names())}"
                continue
            try:
                args = _parse_call_args(tool, c.raw_args)
            except (json.JSONDecodeError, ValueError) as exc:
                c.error = (f"Error: invalid arguments for {c.name}: {exc}. "
                           "Call the tool again with a valid JSON object.")
                if tool.example_args is not None:
                    c.error += f"\n{format_example_hint(tool.name, tool.parameters, tool.example_args)}"
            else:
                if tool.normalize_args is not None:
                    args = tool.normalize_args(args)
                args, problems = validate_args(tool.parameters, args)
                if problems:
                    c.error = _invalid_arguments(tool, problems, self.registry)
                else:
                    c.args = args
                    if tool.validate_args is not None and (val_err := tool.validate_args(args)) is not None:
                        c.error = val_err
                    else:
                        p = self._claim(c, args)
                        if p is not None:
                            claimed[pos] = p
                            c.args = dict(p.args)
            if c.error:
                self._record_format_error(c)
            elif self.loop_guard is not None:
                self.loop_guard.reset_format_errors()
            yield ev.ToolCall(id=c.id, name=c.name, args=c.args if c.args is not None else {"_raw": c.raw_args})

    async def _gate_and_resolve_permissions(
        self, calls: list[ToolCallState], claimed: dict[int, _Prepared]
    ) -> AsyncIterator[ev.Event]:
        for pos, c in enumerate(calls):
            if c.error:
                continue
            key = CallBreaker.key(c.name, c.args, c.raw_args)   # 模型給的參數（before_tool 改寫之前）
            c.guard_args = dict(c.args or {})
            if self.breaker.is_open(key):
                c.error = self.breaker.refusal(key)
                if self.loop_guard is not None:
                    self._apply_loop_break(c, self.loop_guard.record_circuit_open(c.name, self.breaker.streaks.get(key, 0)))
                claimed.pop(pos, None)
                continue
            if self.loop_guard is not None:
                intercept = self.loop_guard.check_before_call(c.name, c.guard_args)
                if intercept is not None:
                    brk = self.loop_guard.record_intercept(intercept)
                    c.error = intercept.message
                    self._apply_loop_break(c, brk)
                    claimed.pop(pos, None)
                    continue
            tool = self.registry.get(c.name)
            p = claimed.get(pos)
            if p is not None and p.prep is not None:
                outcome = (await asyncio.gather(p.prep, return_exceptions=True))[0]
                if isinstance(outcome, BaseException) or p.decision is None or p.gate is None:
                    claimed.pop(pos, None)
                    p = None
            if p is None:
                p = _Prepared(c.index, c.id, c.name, c.raw_args, dict(c.args or {}))
                await self._prepare(p)
            for e in p.hook_events:
                yield e
            if p.validation_error is not None:
                c.error = p.validation_error
                self._record_format_error(c)
                claimed.pop(pos, None)
                continue
            gate, d = p.gate, p.decision
            if tool is None or d is None:   # 第一個迴圈已把未知工具標成錯誤；_prepare 一定填好判定
                raise RuntimeError(f"tool call {c.id} reached permission without a tool or a decision")
            if gate is not None and gate.stop_reason is not None:
                self.hook_stop.append(gate.stop_reason)
            c.args = p.run_args
            c.hook_context = gate.context if gate is not None else ""
            async for event in self._resolve(c, tool, d, key, scope=p.scope):
                yield event
            if c.decision[0] == "deny":   # 只在這裡通知一次；參數錯誤與斷路器拒絕不經過這裡，也不算權限拒絕
                for e in await self.hooks.on_permission_denied(self.origin, tool_name=c.name, tool_input=c.args or {},
                                                               reason=c.decision[2]):
                    yield e
            if c.allowed and not c.error:
                c.circuit_key = key
                self.registry.activate([c.name])   # 延遲載入的工具參數正確、獲准執行：和 ToolSearch 一樣，下一輪起送 schema

    async def _dispatch_batches(
        self, calls: list[ToolCallState], claimed: dict[int, _Prepared]
    ) -> AsyncIterator[ev.Event | Forwarded]:
        batches: list[list[ToolCallState]] = []
        last_parallel = False
        for c in calls:
            parallel = c.error is None and c.allowed and _parallel_safe(self.registry.get(c.name), c.args)
            if parallel and last_parallel and batches:
                batches[-1].append(c)
            else:
                batches.append([c])
            last_parallel = parallel
        positions = {id(c): pos for pos, c in enumerate(calls)}
        for batch in batches:
            runs = [partial(self._run_call, c, claimed.get(positions[id(c)])) for c in batch]
            fg_agent_calls = 0
            for c in batch:
                if c.name != "Agent":
                    continue
                args = c.args or {}
                action = str(args.get("action") or "spawn").strip().lower()
                if action != "spawn":
                    continue
                raw_bg = args.get("background")
                is_bg = (
                    bool(self.agent.config.default_subagent_background)
                    if raw_bg is None
                    else (
                        raw_bg.strip().lower() in ("1", "true", "yes", "on")
                        if isinstance(raw_bg, str)
                        else bool(raw_bg)
                    )
                )
                if not is_bg:
                    fg_agent_calls += 1
            try:
                async with enter_fanout_group(self.agent, fg_agent_calls):
                    async for item in self._drain_while(bounded_gather(self.max_parallel, runs)):
                        if isinstance(item, Forwarded):
                            yield item
            except (asyncio.CancelledError, GeneratorExit):
                # 已完成的呼叫，結果在完成時就寫在呼叫上：上層把它們寫進對話，不會只剩「被中斷」的佔位訊息
                raise
            for c in batch:
                async for e in self._complete(c):
                    yield e

    async def _complete(self, c: ToolCallState) -> AsyncIterator[ev.Event | Forwarded]:
        result = c.result
        if result is None:   # bounded_gather 正常結束 = 每個呼叫都有結果
            raise RuntimeError(f"tool call {c.id} finished without a result")
        if c.circuit_key is not None:
            changed_state = not _read_only(self.registry.get(c.name), c.args)
            self.breaker.record(c.circuit_key, result.is_error,
                                changed_state=changed_state,
                                output_text=result.content)
            if self.loop_guard is not None:
                self.loop_guard.record_call(
                    c.name,
                    c.guard_args if c.guard_args is not None else (c.args or {}),
                    result.content,
                    is_error=result.is_error,
                    mutates=changed_state,
                )
        if (asked := self.registry.get(c.name)) is not None and asked.needs_user and not result.is_error:
            self.breaker.forget_denials()
        async for e in self._post(c):
            yield e
        result = c.result if c.result is not None else result
        yield ev.ToolResult(tool_call_id=c.id, name=c.name, content=result.content,
                            is_error=result.is_error, exit_code=result.exit_code,
                            duration_s=result.duration_s, output_path=result.output_path)

    async def _run_call(self, c: ToolCallState, p: _Prepared | None) -> None:
        if p is not None and p.task is not None and c.allowed and not c.error:
            c.result = await p.task
        else:
            c.result = await self._execute(c)

    async def _ask_user_permission(
        self,
        c: ToolCallState,
        tool: Tool,
        args: dict[str, object],
        key: CallKey,
        *,
        reason: str,
        source: str,
        scope: CheckScope | None = None,
    ) -> AsyncIterator[ev.Event]:
        perms = self.agent.services.permissions
        at = self._scope_for(scope)
        req = ev.PermissionRequest(tool_call_id=c.id, tool=c.name, args=args, reason=reason,
                                   suggestion=[str(r) for r in perms.suggest_rules(at, tool, args)],
                                   persist=perms.persists(tool), source=source)
        yield req
        if self.can_use_tool is None:
            msg = f"非互動模式，無法向使用者確認：{reason}" if reason else "非互動模式，無法向使用者確認"
            ans = PermissionResult(False, msg)
            decided_source = "non_interactive"
        else:
            async with pause_for_human_wait(self.agent):
                ans = await self.can_use_tool(req)
            decided_source = ans.source or "user"
        rules: list[str] = []
        if ans.allow and ans.remember and req.suggestion:
            rules = [str(r) for r in perms.remember(at, tool, args) or []]
        c.allowed = ans.allow
        decided_reason = ans.message or ("" if ans.allow else "使用者拒絕")
        c.decision = CallDecision("allow" if ans.allow else "deny", decided_source, decided_reason)
        yield ev.PermissionDecision(tool_call_id=c.id, tool=c.name,
                                    verdict="allow" if ans.allow else "deny", reason=decided_reason,
                                    source=decided_source, remember=bool(ans.allow and ans.remember), rules=rules)
        if ans.allow:
            if self.loop_guard is not None:
                self.loop_guard.record_allowed()
            return
        c.error = f"Permission denied ({decided_source}): {decided_reason}"
        if decided_source == "user":
            self.breaker.note_denied(key, at.mode)
        elif decided_source == "non_interactive":
            count = self.breaker.note_policy_denial(key, at.mode)
            if count >= self.breaker.policy_denial_stops_at():
                c.error += "\n" + self.breaker.policy_denial_refusal(key, count)
                if self.loop_break_stop is None:
                    self.loop_break_stop = (
                        f"工具 {c.name} 的同一個呼叫在非互動模式下被拒絕了 {count} 次，已停止這次請求以避免空轉；"
                        "請調整權限（例如 /allow）或改用互動模式。"
                    )

    async def _resolve(
        self,
        c: ToolCallState,
        tool: Tool,
        d: Decision,
        key: CallKey,
        *,
        scope: CheckScope | None = None,
    ) -> AsyncIterator[ev.Event]:
        at = self._scope_for(scope)
        args = c.args if c.args is not None else {}
        if d.verdict == "ask":
            if self.breaker.repeats_denied(key, at.mode):
                c.error = self.breaker.denied_refusal(key)
                return
            async for event in self._ask_user_permission(c, tool, args, key, reason=d.reason, source=d.source, scope=at):
                yield event
        elif d.verdict == "deny":
            if self.loop_guard is not None and d.source == "hook":
                action = self.loop_guard.record_permission_denial(
                    c.name,
                    d.source,
                    is_interactive_lead=bool(self.is_lead and self.can_use_tool is not None),
                )
                if action.action == "stop":
                    c.decision = CallDecision("deny", d.source, d.reason)
                    c.error = f"Permission denied: {d.reason}" if d.source != "hook" else d.reason
                    if d.asked:
                        c.error += "\n" + DONT_ASK_NOTE
                        if d.rules:
                            c.error += " The user can permit it with: " + ", ".join(f"/allow {r}" for r in d.rules)
                    c.error += f"\n{action.notice}"
                    if self.loop_break_stop is None:
                        self.loop_break_stop = action.notice
                    yield ev.PermissionDecision(tool_call_id=c.id, tool=c.name, verdict="deny",
                                                reason=d.reason, source=d.source, rules=list(d.rules))
                    return
            c.decision = CallDecision("deny", d.source, d.reason)
            c.error = f"Permission denied: {d.reason}" if d.source != "hook" else d.reason
            if d.asked:
                c.error += "\n" + DONT_ASK_NOTE
                if d.rules:
                    c.error += " The user can permit it with: " + ", ".join(f"/allow {r}" for r in d.rules)
            if d.source in POLICY_DENIAL_SOURCES:
                count = self.breaker.note_policy_denial(key, at.mode)
                if count >= self.breaker.policy_denial_stops_at():   # 小模型原樣重送同一個被拒的呼叫：停下來，不空轉到輪數上限
                    c.error += "\n" + self.breaker.policy_denial_refusal(key, count)
                    if self.loop_break_stop is None:
                        self.loop_break_stop = (f"工具 {c.name} 的同一個呼叫被權限設定拒絕了 {count} 次，已停止這次請求以避免空轉；"
                                                "請調整權限（例如 /allow）或指示下一步。")
            yield ev.PermissionDecision(tool_call_id=c.id, tool=c.name, verdict="deny",
                                        reason=d.reason, source=d.source, rules=list(d.rules))
        else:
            c.allowed = True
            c.decision = CallDecision("allow", d.source, d.reason)
            if self.loop_guard is not None:
                self.loop_guard.record_allowed()
            if d.record:
                yield ev.PermissionDecision(tool_call_id=c.id, tool=c.name, verdict="allow",
                                            reason=d.reason, source=d.source)

    async def _checkpoint(self, calls: list[ToolCallState]) -> None:
        checkpoints = self.agent.services.checkpoints if self.agent.scope.is_lead else None
        if checkpoints is None or self.cp_taken is None or self.cp_taken[0]:
            return
        has_mutating = any(
            c.allowed and not c.error and (t := self.registry.get(c.name)) is not None and _may_change_files(t, c.args, self.agent.config.mode)
            for c in calls
        )
        if has_mutating:
            self.cp_taken[0] = True
            msg_index = next(
                (i for i in range(len(self.session.messages) - 1, -1, -1)
                 if self.session.messages[i].get("role") == "user"),
                None,
            )
            cp = await asyncio.to_thread(
                checkpoints.snapshot,
                self.cp_label,
                self.turn,
                msg_index=msg_index,
                epoch=self.session.rewind_epoch,
            )
            if cp is not None:
                self.session.log("checkpoint", **cp.record())

    async def _drain_while(self, aw: Awaitable[object]) -> AsyncIterator[object]:
        runner = asyncio.ensure_future(aw)
        self._running.add(runner)
        runner.add_done_callback(self._running.discard)
        wake = asyncio.Event()

        def _on_done(_fut: asyncio.Future[object]) -> None:
            wake.set()

        runner.add_done_callback(_on_done)
        unsub = self.queue._subscribe_item(wake.set)
        result: object = None
        try:
            while True:
                while not self.queue.empty():
                    yield Forwarded(self.queue.get_nowait())
                if runner.done():
                    break
                wake.clear()
                if not self.queue.empty() or runner.done():
                    continue
                await wake.wait()
            result = runner.result()
        finally:
            unsub()
            runner.remove_done_callback(_on_done)
            if not runner.done():
                runner.cancel()
                await settle([runner])
        while not self.queue.empty():
            yield Forwarded(self.queue.get_nowait())
        yield result

    async def _post(self, c: ToolCallState) -> AsyncIterator[ev.Event | Forwarded]:
        if not c.allowed or c.error or c.result is None:
            return
        tool = self.registry.get(c.name)
        fb, hook_events = await self.hooks.after_call(
            self.origin, tool_name=c.name, tool_input=c.args or {}, content=c.result.content,
            is_error=c.result.is_error, edited=tool is not None and tool.kind == "edit", turn=self.turn)
        for e in hook_events:
            yield e
        while not self.queue.empty():
            yield Forwarded(self.queue.get_nowait())
        content = c.result.content
        output_path = c.result.output_path
        if fb.updated_output is not None:
            if tool is not None and tool.is_mcp:
                out_limit = effective_tool_output_limit(self.agent, tool.output_limit())
                updated_path = ""
                trace = getattr(self.session, "trace", None)
                if trace is not None:
                    full = trace.tool_output(c.id, tool.name, fb.updated_output, agent=self.agent_name)
                    updated_path = _workdir_relative_path(full, self.agent.scope.workdir)
                elif len(fb.updated_output) > out_limit:
                    spilled = spill_ephemeral_output(self.session, c.id, tool.name, fb.updated_output, agent=self.agent_name)
                    updated_path = spilled.as_posix() if spilled is not None else ""
                output_path = updated_path
                content = limit_output(fb.updated_output, out_limit, updated_path)
            elif warning := self.hooks.warn_ignored_output(c.name):
                yield ev.Notice(text=warning)
        if c.hook_context:
            content += f"\n\n<before-tool-hook>\n{c.hook_context}\n</before-tool-hook>"
        if fb.feedback:
            content += f"\n\n<after-tool-hook>\n{fb.feedback}\n</after-tool-hook>"
        c.result = replace(c.result, content=content, output_path=output_path)
        if fb.stop_reason is not None:
            self.hook_stop.append(fb.stop_reason)

    async def _execute(self, c: ToolCallState) -> ToolOutput:
        if c.error:
            return ToolOutput(c.error, True)
        tool = self.registry.get(c.name)
        if tool is None or c.args is None:
            return ToolOutput(f"Error: unknown tool {c.name!r}", True)

        def on_thread(fut: asyncio.Future[str | ToolOutput]) -> None:
            self._threads.add(fut)

        return await self._run_tool(tool, c.args, self._call_ctx(c.id, c.name), on_thread=on_thread)

    async def _run_tool(self, tool: Tool, args: dict[str, object], tctx: ToolContext, *,
                        on_thread: Callable[[asyncio.Future[str | ToolOutput]], None] | None = None) -> ToolOutput:
        limit = tool.timeout_s if tool.timeout_s is not None else self.agent.config.tool_timeout_s
        async with self._slots:
            self.session.log("tool_started", tool_call_id=tctx.tool_call_id, name=tool.name,
                             read_only=_read_only(tool, args))
            started = time.perf_counter()
            try:
                # 不用 asyncio.wait_for：3.11 的 wait_for 把工具包成另一個 task，外層被取消時等它做完卻丟掉結果，
                # 吞掉取消、做完才回傳的工具（git merge）的實際結果就進不了對話。asyncio.timeout 在 3.11 到 3.14
                # 都把取消直接丟進工具的協程，工具回傳的結果照樣拿得到。
                async with asyncio.timeout(limit) as to_ctx:
                    with bind_tool_timeout(to_ctx):
                        if tool.needs_user:
                            async with pause_for_human_wait(self.agent):
                                res = await _call_tool(tool, args, tctx, on_thread=on_thread)
                        else:
                            res = await _call_tool(tool, args, tctx, on_thread=on_thread)
            except TimeoutError:
                res = ToolOutput(f"Error: {tool.name} did not finish within its time limit of {limit:g}s and was "
                                 "cancelled. Break the work into smaller steps, or run long commands in the background.",
                                 True)
        out_limit = effective_tool_output_limit(self.agent, tool.output_limit())
        shown = ""
        trace = getattr(tctx.session, "trace", None)
        raw = res.content if res.untruncated is None else res.untruncated
        if trace is not None:
            full = trace.tool_output(tctx.tool_call_id, tool.name, raw, agent=tctx.agent_name)
            shown = _workdir_relative_path(full, tctx.workdir)
        elif tctx.session is not None and len(raw) > out_limit:
            spilled = spill_ephemeral_output(tctx.session, tctx.tool_call_id, tool.name, raw, agent=tctx.agent_name)
            if spilled is not None:
                shown = spilled.as_posix()
        return replace(res, content=limit_output(res.content, out_limit, shown), output_path=shown,
                       duration_s=round(time.perf_counter() - started, 3), untruncated=None)


def _sync_runner(run: Runner) -> Callable[[dict[str, object], ToolContext], str | ToolOutput] | None:
    fn = getattr(run, "sync_fn", None)
    if not callable(fn):
        return None

    def _call(args: dict[str, object], ctx: ToolContext) -> str | ToolOutput:
        res = fn(args, ctx)
        if not isinstance(res, (str, ToolOutput)):
            raise TypeError(f"sync tool runner must return str or ToolOutput, got {type(res).__name__}")
        return res

    return _call


def _discard_task_exception(task: asyncio.Future[_T]) -> None:
    if not task.cancelled():
        task.exception()


async def _call_tool(tool: Tool, args: dict[str, object], tctx: ToolContext, *,
                     on_thread: Callable[[asyncio.Future[str | ToolOutput]], None] | None = None) -> ToolOutput:
    try:
        if on_thread is not None and tctx.remote is None and (sync_fn := _sync_runner(tool.run)) is not None:
            inner = asyncio.ensure_future(asyncio.to_thread(sync_fn, args, tctx))
            inner.add_done_callback(_discard_task_exception)
            on_thread(inner)
            res = await asyncio.shield(inner)
        else:
            res = await tool.run(args, tctx)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001 - isolate arbitrary tool execution errors into ToolOutput
        trace = getattr(tctx.session, "trace", None)
        if trace is not None:
            trace.record_error(e, component="executor", operation=f"tool:{tool.name}",
                               state={"tool_call_id": tctx.tool_call_id, "agent": tctx.agent_name})
        return ToolOutput(f"Error: {type(e).__name__}: {e}", True)
    return ToolOutput(res, res.startswith("Error")) if isinstance(res, str) else res


def _workdir_relative_path(path: Path, workdir: Path) -> str:
    try:
        return Path(path).resolve().relative_to(Path(workdir).resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()


workdir_relative_path = _workdir_relative_path
