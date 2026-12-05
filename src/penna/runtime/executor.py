"""串流工具執行器：模型還在串流時，就先啟動唯讀、自動放行的工具呼叫。

每一輪建立一個執行器：
  maybe_launch(i, ...)  第 i 個呼叫的參數已完整（下一個呼叫開始串流時）就呼叫。參數能嚴格解析、對照 schema 沒有錯誤
                        也不需要轉型（tools.schema.validate_args）、`tool.is_read_only(args)` 為真、
                        而且前面的呼叫都已提早處理時，在背景跑
                        before_tool hook（套用 updatedInput、記下 additionalContext）與權限判定；
                        判定是 allow（不用詢問）且套用後仍唯讀，就立刻開始執行。這個方法不會阻塞串流。
  finish(calls)         依原本順序送出事件（ToolCall → hook／權限 → 工具轉送的事件 → ToolResult）。
                        等待已提早啟動的工具；其餘唯讀呼叫並行（bounded_gather），會修改狀態或出錯的
                        呼叫逐一執行；之後跑 after_tool（＋after_edit／on_error）。
finish 解析參數時（repair_tool_json 修 JSON 文字）再用 validate_args 對照 schema：能無損轉型的就轉（"5" → 5），
有明確不符的回錯誤給模型，說明每個欄位期望的型別與收到的值。延遲載入、還沒啟用的工具參數有錯時，錯誤多提示先用
ToolSearch 載入 schema；參數正確而且獲准執行時，和 ToolSearch 一樣啟用它（下一輪起送 schema）。
每個呼叫的 before_tool hook 與權限判定只跑一次，結果在 finish 重用。只有「前綴」的呼叫會提早執行：
一旦有一個呼叫不能提早，它後面的呼叫都留到 finish，避免唯讀呼叫跑在前面會修改檔案的呼叫之前。
上限（都來自 agent.config）：
  - 同時在跑的工具最多 max_parallel_tools 個（每個執行器一組名額，_run_tool 裡拿）；串流中提早處理的呼叫也最多這麼多個。
    名額放在每一次執行都會經過的 _run_tool：提早開始、但 finish 沒有認領的那一次（之後參數又變了）還在跑時，
    finish 執行的那一次也照樣排隊，加起來不會超過上限。
  - 每個呼叫拿到名額後才開始計時，超過 tool.timeout_s（沒宣告就是 tool_timeout_s）就取消並回報逾時。
  - CallBreaker：同一個呼叫（工具名稱＋正規化的參數）連續失敗 repeat_failure_limit 次後，之後一模一樣的呼叫
    不執行，直接回結構化的錯誤；成功一次就歸零。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable

from . import events as ev
from .limits import bounded_gather, settle
from .hooks import HookDispatcher, HookOrigin, ToolGate
from .trace import judge_scope
from ..model.client import repair_tool_json
from ..permission.engine import Decision
from ..tools.base import Tool, ToolContext, ToolOutput, ToolRegistry, limit_output
from ..tools.schema import validate_args
from ..utils.json_text import loads_untrusted

if TYPE_CHECKING:
    from .agent import Agent

# 串流中不提早啟動的工具：子 agent 可能寫檔，串流若被中止（重複迴圈）會留下做到一半的工作
NO_EARLY_LAUNCH = frozenset({"Agent"})
DEFAULT_QUEUE_MAXSIZE = 256

CheckPermission = Callable[[Tool, dict[str, Any], list[dict[str, Any]]], Awaitable[Decision]]
CallKey = tuple[str, str]


@dataclass
class CallBreaker:
    """同一個呼叫連續失敗 limit 次後，之後一模一樣的呼叫直接拒絕（不跑權限判定、不執行）。
    只有真的執行過的呼叫才算成功或失敗；被它拒絕、被權限拒絕或參數錯誤的呼叫都不算。
    成功的呼叫清掉自己的計數；成功而且可能改了狀態（不是唯讀）的呼叫清掉全部計數：工作區變了，
    同樣的參數可能有不同的結果（例如改完程式再跑一次同一個測試指令）。
    使用者在詢問時拒絕的呼叫另記在 denied：同一次請求、同一個權限模式下一模一樣的重複呼叫不再詢問，直接拒絕。
    一次請求、一個 agent 一份：TurnRunner 建立，傳給每一輪的執行器。"""
    limit: int
    streaks: dict[CallKey, int] = field(default_factory=dict)
    denied: dict[CallKey, str] = field(default_factory=dict)

    @staticmethod
    def key(name: str, args: dict[str, Any] | None, raw_args: str) -> CallKey:
        """(工具名稱, 正規化的參數 JSON)；參數解析不出來時用原始字串。"""
        if args is None:
            return name, raw_args
        return name, json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)

    def is_open(self, key: CallKey) -> bool:
        return self.streaks.get(key, 0) >= self.limit

    def record(self, key: CallKey, failed: bool, *, changed_state: bool) -> None:
        if failed:
            self.streaks[key] = self.streaks.get(key, 0) + 1
        elif changed_state:
            self.streaks.clear()
        else:
            self.streaks.pop(key, None)

    def refusal(self, key: CallKey) -> str:
        return (f"Error: [circuit_open] tool={key[0]} consecutive_failures={self.streaks.get(key, 0)}. "
                "The same call with exactly these arguments failed every time, so this call was not run. "
                "Do not repeat it: change the arguments, use a different tool or approach, or ask the user.")

    def note_denied(self, key: CallKey, mode: str) -> None:
        self.denied[key] = mode

    def forget_denials(self) -> None:
        self.denied.clear()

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


@dataclass
class Forwarded:
    """工具執行期間送出的事件（子 agent、進度回報）：保留原本的 agent 欄位。"""
    event: ev.Event


@dataclass
class ToolCallState:
    """一個工具呼叫在這一輪的狀態。args 是實際執行用的參數（已套用 before_tool 的 updatedInput）。"""
    id: str
    name: str
    raw_args: str
    args: dict[str, Any] | None = None
    error: str | None = None
    allowed: bool = False
    extra_content: dict[str, Any] | None = None
    result: ToolOutput | None = None
    index: int = -1
    hook_context: str = ""
    decision: tuple[str, str, str] = ("", "", "")   # (allow|deny, 誰判的, 理由)，給稽核紀錄
    audited: bool = False
    circuit_key: CallKey | None = None               # 有值 = 這個呼叫會被執行，結果要記進 CallBreaker


class EventQueue:
    """有上限的事件佇列。

    put() 是同步的、永遠不阻塞：佇列滿了就依序暫存到溢位區，消費端取走事件後再補回佇列，
    所以事件順序不變，也不會因為同步的 emit 而死結。aput() 給要真正背壓的非同步生產者：
    佇列（含溢位區）滿時等到消費端騰出空位。maxsize <= 0 表示不設上限。
    """

    def __init__(self, maxsize: int = DEFAULT_QUEUE_MAXSIZE):
        self.maxsize = max(0, int(maxsize or 0))
        self._queue: asyncio.Queue[Any] = asyncio.Queue(self.maxsize)
        self._overflow: deque[Any] = deque()
        self._space = asyncio.Event()
        self._space.set()

    def __len__(self) -> int:
        return self._queue.qsize() + len(self._overflow)

    def empty(self) -> bool:
        return self._queue.empty() and not self._overflow

    def put(self, event: Any) -> None:
        if self._overflow:
            self._overflow.append(event)
        else:
            try:
                self._queue.put_nowait(event)
            except asyncio.QueueFull:
                self._overflow.append(event)
        if self.maxsize and self._queue.full():
            self._space.clear()

    async def aput(self, event: Any) -> None:
        while self.maxsize and (self._overflow or self._queue.full()):
            self._space.clear()
            await self._space.wait()
        self.put(event)

    def get_nowait(self) -> Any:
        item = self._queue.get_nowait()
        self._refill()
        return item

    async def get(self) -> Any:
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


def _canonical(args: dict[str, Any]) -> str:
    return json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)


def _strict_args(tool: Tool, raw_args: str) -> dict[str, Any] | None:
    """嚴格解析（不修補）：要是 JSON 物件、對照 schema 沒有錯誤而且不需要轉型，否則回傳 None（留給 finish 處理）。
    轉型要靠 JSON 文字比對才看得出來：True == 1、5 == 5.0 在 Python 裡相等。"""
    try:
        args = loads_untrusted(raw_args or "{}")
    except ValueError:
        return None
    if not isinstance(args, dict):
        return None
    fitted, problems = validate_args(tool.parameters, args)
    if problems or _canonical(fitted) != _canonical(args):
        return None
    return args


def _invalid_arguments(tool: Tool, problems: list[str], registry: ToolRegistry) -> str:
    """參數對照 schema 有錯：每個欄位一行（期望的型別與模型給的值）。延遲載入、還沒啟用的工具，模型沒看過
    完整的 schema，多提示一句先用 ToolSearch 載入。"""
    lines = "\n".join(f"- {p}" for p in problems)
    text = f"Error: invalid arguments for {tool.name}:\n{lines}\nCall the tool again with valid arguments."
    if tool.defer and not registry.is_active(tool.name):
        text += f" Its full schema is not loaded: call ToolSearch with select:{tool.name} first."
    return text


def _changes_files(tool: Tool, args: dict[str, Any] | None) -> bool:
    """執行前要不要拍檢查點；判斷失敗（怪參數）時當成會改檔案。"""
    try:
        return tool.changes_files(args or {})
    except Exception:  # noqa: BLE001
        return True


def _read_only(tool: Tool | None, args: dict[str, Any] | None) -> bool:
    if tool is None or args is None:
        return False
    try:
        return bool(tool.is_read_only(args))
    except Exception:  # noqa: BLE001  read_only_fn 遇到怪參數時當成會修改狀態
        return False


@dataclass
class _Prepared:
    """maybe_launch 先做好的部分；finish 依 (index, id, name, raw_args) 認領。"""
    index: int
    id: str
    name: str
    raw_args: str
    args: dict[str, Any]
    run_args: dict[str, Any] | None = None
    gate: ToolGate | None = None
    hook_events: list[ev.HookRan] = field(default_factory=list)
    decision: Decision | None = None
    prep: asyncio.Future[bool] | None = None
    task: asyncio.Future[ToolOutput] | None = None


class StreamingToolExecutor:
    def __init__(self, registry: ToolRegistry, agent: Agent, hooks: HookDispatcher,
                 check_permission: CheckPermission | None = None, emit: EventQueue | None = None, *,
                 can_use_tool: Callable[[ev.PermissionRequest], Awaitable[PermissionResult]] | None = None,
                 turn: int = 0, cp_taken: list[bool] | None = None, cp_label: str = "",
                 breaker: CallBreaker | None = None):
        self.registry = registry
        self.agent = agent
        self.hooks = hooks
        # 預設的權限判定每次呼叫才讀 agent 現在的模式與工作目錄（agent.check_scope()），不在建立時綁死：
        # 同一批工具呼叫裡，前面的工具把模式改了，下一個呼叫就照新的模式判定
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
                                max_background_jobs=agent.config.max_background_jobs)
        self.breaker = breaker if breaker is not None else CallBreaker(agent.config.repeat_failure_limit)
        self.max_parallel = agent.config.max_parallel_tools
        self._slots = asyncio.Semaphore(self.max_parallel)   # 同時在跑的工具呼叫
        self._launched: dict[int, _Prepared] = {}
        self._attempted: set[int] = set()
        self._prefix_ok = True
        self._tail: _Prepared | None = None
        self._closed = False
        self._running: set[asyncio.Future[Any]] = set()

    async def _check_permission(self, tool: Tool, args: dict[str, Any], messages: list[dict[str, Any]]) -> Decision:
        agent = self.agent
        return await agent.services.permissions.check_async(agent.check_scope(), tool, args, messages)

    # ---- 串流中 -------------------------------------------------------------------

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
                or len(self._launched) >= self.max_parallel
                or self.breaker.is_open(CallBreaker.key(name, args, raw_args))):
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
        p.task = asyncio.ensure_future(self._run_tool(tool, p.run_args, self._call_ctx(p.id, p.name)))
        return True

    async def _prepare(self, p: _Prepared) -> None:
        """before_tool hook → 套用 updatedInput → 權限判定（deny 規則永遠優先於 hook）。"""
        tool = self.registry.get(p.name)
        if tool is None:   # 呼叫端只對已註冊的工具準備
            raise RuntimeError(f"cannot prepare unknown tool {p.name!r}")
        gate, events = await self.hooks.before_tool(self.origin, p.name, p.args)
        p.gate, p.hook_events = gate, events
        run_args = {**p.args, **(gate.updated_input or {})}
        p.run_args = run_args
        with judge_scope(self.session, self.agent_name):   # auto 分類器的模型呼叫記進這個對話的 trace
            d = await self.check_permission(tool, run_args, self.session.messages)
        if d.verdict != "deny" and gate.verdict is not None:
            if gate.blocked:
                d = Decision("deny", f"before_tool hook 阻擋：{gate.reason}", "hook")
            else:
                d = Decision(gate.verdict, f"before_tool hook：{gate.reason}" if gate.reason else "before_tool hook",
                             "hook")
        audit = self.agent.services.audit
        if audit is not None and audit.required and audit.failed:   # 管理員要求每個呼叫都要有紀錄
            d = Decision("deny", f"稽核紀錄寫不進去（{audit.failed}），管理員要求必須有紀錄；請通知 IT 後重新啟動",
                         "audit")
        p.decision = d

    def _call_ctx(self, call_id: str, name: str) -> ToolContext:
        return replace(self.tctx, tool_call_id=call_id, tool_name=name)

    # ---- 取消 ---------------------------------------------------------------------

    def _pending(self) -> list[asyncio.Future[Any]]:
        early = [t for p in self._launched.values() for t in (p.prep, p.task) if t is not None]
        return [t for t in (*early, *self._running) if not t.done()]

    def adopt_finished_early_results(self, calls: list[ToolCallState]) -> None:
        for c in calls:
            p = self._claim(c)
            task = p.task if p is not None else None
            if (c.result is None and c.error is None and task is not None and task.done()
                    and not task.cancelled() and task.exception() is None):
                c.result = task.result()

    def cancel_nowait(self) -> None:
        """同步取消所有提早啟動的工作（給 CancelledError／GeneratorExit 處理用，不 await）。"""
        self._closed = True
        for t in self._pending():
            t.cancel()

    async def cancel(self) -> None:
        """取消並等待所有提早啟動的工作結束，之後丟棄它們（串流中止時用）。"""
        self._closed = True
        pending = self._pending()
        for t in pending:
            t.cancel()
        await settle(pending)
        self._launched.clear()

    # ---- 串流結束後 ----------------------------------------------------------------

    def _claim(self, c: ToolCallState) -> _Prepared | None:
        p = self._launched.get(c.index)
        if p is not None and (p.id, p.name, p.raw_args) == (c.id, c.name, c.raw_args):
            return p
        return None

    async def finish(self, calls: list[ToolCallState]) -> AsyncIterator[Any]:
        """執行這一輪的所有呼叫並依序產生事件；工具轉送的事件包成 Forwarded。"""
        try:
            async for e in self._finish(calls):
                yield e
        finally:
            self.cancel_nowait()

    async def _finish(self, calls: list[ToolCallState]) -> AsyncIterator[Any]:
        claimed: dict[int, _Prepared] = {}
        for pos, c in enumerate(calls):
            tool = self.registry.get(c.name)
            if tool is None:
                c.error = f"Error: unknown tool {c.name!r}. Available tools: {', '.join(self.registry.names())}"
                continue
            p = self._claim(c)
            if p is not None:
                claimed[pos] = p
                c.args = dict(p.args)
            else:
                try:
                    args = repair_tool_json(c.raw_args or "{}")
                except (json.JSONDecodeError, ValueError) as exc:
                    c.error = (f"Error: invalid arguments for {c.name}: {exc}. "
                               "Call the tool again with a valid JSON object.")
                else:
                    args, problems = validate_args(tool.parameters, args)
                    if problems:
                        c.error = _invalid_arguments(tool, problems, self.registry)
                    else:
                        c.args = args
            yield ev.ToolCall(id=c.id, name=c.name, args=c.args or {"_raw": c.raw_args})

        for pos, c in enumerate(calls):
            if c.error:
                continue
            key = CallBreaker.key(c.name, c.args, c.raw_args)   # 模型給的參數（before_tool 改寫之前）
            if self.breaker.is_open(key):
                c.error = self.breaker.refusal(key)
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
            gate, d = p.gate, p.decision
            if tool is None or d is None:   # 第一個迴圈已把未知工具標成錯誤；_prepare 一定填好判定
                raise RuntimeError(f"tool call {c.id} reached permission without a tool or a decision")
            if gate is not None and gate.stop_reason is not None:
                self.hook_stop.append(gate.stop_reason)
            c.args = p.run_args
            c.hook_context = gate.context if gate is not None else ""
            async for event in self._resolve(c, tool, d, key):
                yield event
            if c.decision[0] == "deny":   # 只在這裡通知一次；參數錯誤與斷路器拒絕不經過這裡，也不算權限拒絕
                for e in await self.hooks.on_permission_denied(self.origin, tool_name=c.name, tool_input=c.args or {},
                                                               reason=c.decision[2]):
                    yield e
            if c.allowed and not c.error:
                c.circuit_key = key
                self.registry.activate([c.name])   # 延遲載入的工具參數正確、獲准執行：和 ToolSearch 一樣，下一輪起送 schema

        await self._checkpoint(calls)

        batches: list[list[ToolCallState]] = []
        last_parallel = False
        for c in calls:
            parallel = c.error is None and c.allowed and _read_only(self.registry.get(c.name), c.args)
            if parallel and last_parallel and batches:
                batches[-1].append(c)
            else:
                batches.append([c])
            last_parallel = parallel
        positions = {id(c): pos for pos, c in enumerate(calls)}
        for batch in batches:
            runs = [partial(self._run_call, c, claimed.get(positions[id(c)])) for c in batch]
            try:
                async for item in self._drain_while(bounded_gather(self.max_parallel, runs)):
                    if isinstance(item, Forwarded):
                        yield item
            except (asyncio.CancelledError, GeneratorExit):
                # 已完成的呼叫，結果在完成時就寫在呼叫上：上層把它們寫進對話，不會只剩「被中斷」的佔位訊息
                for c in batch:
                    self._audit(c, interrupted=c.result is None)
                raise
            for c in batch:
                result = c.result
                if result is None:   # bounded_gather 正常結束 = 每個呼叫都有結果
                    raise RuntimeError(f"tool call {c.id} finished without a result")
                if c.circuit_key is not None:
                    self.breaker.record(c.circuit_key, result.is_error,
                                        changed_state=not _read_only(self.registry.get(c.name), c.args))
                if (asked := self.registry.get(c.name)) is not None and asked.needs_user and not result.is_error:
                    self.breaker.forget_denials()
                async for e in self._post(c):
                    yield e
                if (problem := self._audit(c)):
                    yield ev.Notice(text=problem)
                result = c.result if c.result is not None else result
                yield ev.ToolResult(tool_call_id=c.id, name=c.name, content=result.content,
                                    is_error=result.is_error, exit_code=result.exit_code,
                                    duration_s=result.duration_s, output_path=result.output_path)

    async def _run_call(self, c: ToolCallState, p: _Prepared | None) -> None:
        """執行一個呼叫（或等它在串流中已經開始的那一次）。結果一出來就寫在呼叫上，取消時已完成的結果才不會丟掉。"""
        if p is not None and p.task is not None and c.allowed and not c.error:
            c.result = await p.task
        else:
            c.result = await self._execute(c)

    def _audit(self, c: ToolCallState, interrupted: bool = False) -> str:
        audit = self.agent.services.audit
        if audit is None or c.audited:
            return ""
        c.audited = True
        verdict, by, reason = c.decision
        return audit.tool_call(session=self.session.id, agent=self.agent_name,
                               workdir=str(self.agent.scope.workdir), model=self.agent.scope.model.name or "",
                               tool=c.name, args=c.args, decision=verdict or "invalid", by=by, reason=reason,
                               is_error=c.result is None or c.result.is_error, interrupted=interrupted)

    async def _resolve(self, c: ToolCallState, tool: Tool, d: Decision, key: CallKey) -> AsyncIterator[ev.Event]:
        """把權限判定變成 allow／deny：需要詢問時送出 PermissionRequest 並 await can_use_tool。"""
        perms = self.agent.services.permissions
        at = self.agent.check_scope()
        args = c.args if c.args is not None else {}
        if d.verdict == "ask":
            if self.breaker.repeats_denied(key, at.mode):
                c.error = self.breaker.denied_refusal(key)
                return
            req = ev.PermissionRequest(tool_call_id=c.id, tool=c.name, args=args, reason=d.reason,
                                       suggestion=[str(r) for r in perms.suggest_rules(at, tool, args)],
                                       persist=perms.persists(tool))
            yield req
            if self.can_use_tool is None:
                ans = PermissionResult(False, "非互動模式，無法向使用者確認")
                source = "non_interactive"
            else:
                ans = await self.can_use_tool(req)
                source = "user"
            rules: list[str] = []
            if ans.allow and ans.remember and req.suggestion:   # 只記有提供「一律允許」的呼叫（網頁可以送任何回答）
                rules = [str(r) for r in perms.remember(at, tool, args) or []]
            c.allowed = ans.allow
            reason = ans.message or ("" if ans.allow else "使用者拒絕")
            c.decision = ("allow" if ans.allow else "deny", source, reason)
            yield ev.PermissionDecision(tool_call_id=c.id, tool=c.name,
                                        verdict="allow" if ans.allow else "deny", reason=reason, source=source,
                                        remember=bool(ans.allow and ans.remember), rules=rules)
            if not ans.allow:
                c.error = f"Permission denied ({source}): {reason}"
                if source == "user":
                    self.breaker.note_denied(key, at.mode)
        elif d.verdict == "deny":
            c.decision = ("deny", d.source, d.reason)
            c.error = f"Permission denied: {d.reason}" if d.source != "hook" else d.reason
            yield ev.PermissionDecision(tool_call_id=c.id, tool=c.name, verdict="deny",
                                        reason=d.reason, source=d.source)
        else:
            c.allowed = True
            c.decision = ("allow", d.source, d.reason)
            if d.record:
                yield ev.PermissionDecision(tool_call_id=c.id, tool=c.name, verdict="allow",
                                            reason=d.reason, source=d.source)

    async def _checkpoint(self, calls: list[ToolCallState]) -> None:
        checkpoints = self.agent.services.checkpoints if self.agent.scope.depth == 0 else None   # 只有 lead 拍檢查點
        if checkpoints is None or self.cp_taken is None or self.cp_taken[0]:
            return
        has_mutating = any(
            c.allowed and not c.error and (t := self.registry.get(c.name)) is not None and _changes_files(t, c.args)
            for c in calls
        )
        if has_mutating:
            self.cp_taken[0] = True
            cp = await asyncio.to_thread(checkpoints.snapshot, self.cp_label, self.turn)
            if cp is not None:
                self.session.log("checkpoint", **cp.record())

    async def _drain_while(self, aw: Awaitable[Any]) -> AsyncIterator[Any]:
        """等待 aw 的同時轉送佇列裡的事件；最後產生 aw 的結果。被取消時一併取消 aw。"""
        runner = asyncio.ensure_future(aw)
        self._running.add(runner)
        runner.add_done_callback(self._running.discard)
        getter: asyncio.Future[Any] | None = None
        try:
            while not runner.done() or not self.queue.empty():
                if self.queue.empty():
                    getter = asyncio.ensure_future(self.queue.get())
                    await asyncio.wait({runner, getter}, return_when=asyncio.FIRST_COMPLETED)
                    if not getter.done():
                        getter.cancel()
                        await asyncio.gather(getter, return_exceptions=True)
                        continue
                    yield Forwarded(getter.result())
                else:
                    yield Forwarded(self.queue.get_nowait())
            result = runner.result()
        finally:
            # 等待佇列事件的 getter 也要收掉：取消剛好發生在 asyncio.wait 時它仍在等待
            leftovers = [t for t in (runner, getter) if t is not None and not t.done()]
            for t in leftovers:
                t.cancel()
            await settle(leftovers)
        yield result

    async def _post(self, c: ToolCallState) -> AsyncIterator[Any]:
        """已執行的呼叫：after_tool（＋成功改檔時 after_edit、錯誤時 on_error）；回饋附在結果後面。"""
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
        if fb.updated_output is not None:
            if tool is not None and tool.is_mcp:   # 只有 MCP 工具的輸出能被 hook 取代（原文仍在 trace 裡）
                content = limit_output(fb.updated_output, tool.max_output)
            elif warning := self.hooks.warn_ignored_output(c.name):   # 內建工具：忽略，整個會話只警告一次
                yield ev.Notice(text=warning)
        if c.hook_context:
            content += f"\n\n<before-tool-hook>\n{c.hook_context}\n</before-tool-hook>"
        if fb.feedback:
            content += f"\n\n<after-tool-hook>\n{fb.feedback}\n</after-tool-hook>"
        c.result = replace(c.result, content=content)
        if fb.stop_reason is not None:
            self.hook_stop.append(fb.stop_reason)

    async def _execute(self, c: ToolCallState) -> ToolOutput:
        if c.error:
            return ToolOutput(c.error, True)
        tool = self.registry.get(c.name)
        if tool is None or c.args is None:
            return ToolOutput(f"Error: unknown tool {c.name!r}", True)
        return await self._run_tool(tool, c.args, self._call_ctx(c.id, c.name))

    async def _run_tool(self, tool: Tool, args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
        """在一個並行名額內執行工具，拿到名額後才開始計時；超過時間上限就取消並回報逾時。
        完整輸出先寫進 trace，模型看到的內容再依 tool.max_output 保留頭尾。"""
        limit = tool.timeout_s if tool.timeout_s is not None else self.agent.config.tool_timeout_s
        async with self._slots:
            self.session.log("tool_started", tool_call_id=tctx.tool_call_id, name=tool.name,
                             read_only=_read_only(tool, args))   # 崩潰後載入時才分得出「跑到一半」與「唯讀」
            started = time.perf_counter()
            try:
                # 不用 asyncio.wait_for：3.11 的 wait_for 把工具包成另一個 task，外層被取消時等它做完卻丟掉結果，
                # 吞掉取消、做完才回傳的工具（git merge）的實際結果就進不了對話。asyncio.timeout 在 3.11 到 3.14
                # 都把取消直接丟進工具的協程，工具回傳的結果照樣拿得到。
                async with asyncio.timeout(limit):
                    res = await _call_tool(tool, args, tctx)
            except TimeoutError:   # 工具自己的 TimeoutError 已在 _call_tool 裡變成錯誤結果，這裡只會是時間上限
                res = ToolOutput(f"Error: {tool.name} did not finish within its time limit of {limit:g}s and was "
                                 "cancelled. Break the work into smaller steps, or run long commands in the background.",
                                 True)
        shown = ""
        trace = getattr(tctx.session, "trace", None)
        if trace is not None:   # 工具自己先截短過的（WebFetch、Browser）把截短前的原文放在 raw：trace 存的才是完整原始輸出
            raw = res.content if res.raw is None else res.raw
            full = trace.tool_output(tctx.tool_call_id, tool.name, raw, agent=tctx.agent_name)
            shown = _shown_path(full, tctx.workdir)
        return replace(res, content=limit_output(res.content, tool.max_output, shown), output_path=shown,
                       duration_s=round(time.perf_counter() - started, 3), raw=None)


async def _call_tool(tool: Tool, args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
    try:
        res = await tool.run(args, tctx)
    except asyncio.CancelledError:
        raise
    except Exception as e:  # noqa: BLE001  工具內部錯誤回饋給模型，不讓整個請求掛掉
        return ToolOutput(f"Error: {type(e).__name__}: {e}", True)
    return ToolOutput(res, res.startswith("Error")) if isinstance(res, str) else res


def _shown_path(path: Path, workdir: Path) -> str:
    """給模型看的路徑：在工作目錄內就用相對路徑（Read 不用詢問），否則用絕對路徑。"""
    try:
        return Path(path).resolve().relative_to(Path(workdir).resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()
