"""串流工具執行器：模型還在串流時，就先啟動唯讀、自動放行的工具呼叫。

每一輪建立一個執行器：
  maybe_launch(i, ...)  第 i 個呼叫的參數已完整（下一個呼叫開始串流時）就呼叫。參數能嚴格解析、
                        `tool.is_read_only(args)` 為真、而且前面的呼叫都已提早處理時，在背景跑
                        before_tool hook（套用 updatedInput、記下 additionalContext）與權限判定；
                        判定是 allow（不用詢問）且套用後仍唯讀，就立刻開始執行。這個方法不會阻塞串流。
  finish(calls)         依原本順序送出事件（ToolCall → hook／權限 → 工具轉送的事件 → ToolResult）。
                        等待已提早啟動的工具；其餘唯讀呼叫用 asyncio.gather 並行，會修改狀態或出錯的
                        呼叫逐一執行；之後跑 after_tool（＋after_edit／on_error）。
每個呼叫的 before_tool hook 與權限判定只跑一次，結果在 finish 重用。只有「前綴」的呼叫會提早執行：
一旦有一個呼叫不能提早，它後面的呼叫都留到 finish，避免唯讀呼叫跑在前面會修改檔案的呼叫之前。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import deque
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable

from . import events as ev
from .hooks import HookDispatcher, HookOrigin, ToolGate
from .trace import judge_scope
from ..model.client import repair_tool_json
from ..permission.engine import Decision
from ..tools.base import Tool, ToolContext, ToolOutput, ToolRegistry, limit_output

if TYPE_CHECKING:
    from .agent import Agent

# 串流中不提早啟動的工具：子 agent 可能寫檔，串流若被中止（重複迴圈）會留下做到一半的工作
NO_EARLY_LAUNCH = frozenset({"Agent"})
DEFAULT_QUEUE_MAXSIZE = 256

CheckPermission = Callable[[Tool, dict, list], Awaitable[Decision]]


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
    args: dict | None = None
    error: str | None = None
    allowed: bool = False
    extra_content: dict | None = None
    result: ToolOutput | None = None
    index: int = -1
    hook_context: str = ""
    decision: tuple[str, str, str] = ("", "", "")   # (allow|deny, 誰判的, 理由)，給稽核紀錄
    audited: bool = False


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
        self.high_water = 0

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
        self.high_water = max(self.high_water, len(self))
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


def _strict_args(tool: Tool, raw_args: str) -> dict | None:
    """嚴格解析（不修補）：要是 JSON 物件且必要參數齊全，否則回傳 None（留給 finish 用修補解析）。"""
    try:
        args = json.loads(raw_args or "{}")
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(args, dict):
        return None
    if any(k not in args for k in tool.parameters.get("required", [])):
        return None
    return args


def _changes_files(tool: Tool, args: dict | None) -> bool:
    """執行前要不要拍檢查點；判斷失敗（怪參數）時當成會改檔案。"""
    try:
        return tool.changes_files(args or {})
    except Exception:  # noqa: BLE001
        return True


def _read_only(tool: Tool | None, args: dict | None) -> bool:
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
    args: dict
    run_args: dict | None = None
    gate: ToolGate | None = None
    hook_events: list[ev.HookRan] = field(default_factory=list)
    decision: Decision | None = None
    prep: asyncio.Future[bool] | None = None
    task: asyncio.Future[ToolOutput] | None = None


class StreamingToolExecutor:
    def __init__(self, registry: ToolRegistry, agent: Agent, hooks: HookDispatcher,
                 check_permission: CheckPermission | None = None, emit: EventQueue | None = None, *,
                 can_use_tool: Callable[[ev.PermissionRequest], Awaitable[PermissionResult]] | None = None,
                 turn: int = 0, cp_taken: list[bool] | None = None, cp_label: str = ""):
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
        self.started_early = 0           # 在串流中就開始執行的工具數
        self.tctx = ToolContext(workdir=agent.scope.workdir, agent_name=agent.scope.name, jobs=agent.services.jobs,
                                emit=self.queue.put, aemit=self.queue.aput, can_use_tool=can_use_tool,
                                agent=agent, session=self.session, turn=turn, child_env=agent.services.child_env)
        self._launched: dict[int, _Prepared] = {}
        self._attempted: set[int] = set()
        self._prefix_ok = True
        self._tail: _Prepared | None = None
        self._closed = False
        self._running: set[asyncio.Future[Any]] = set()

    async def _check_permission(self, tool: Tool, args: dict, messages: list) -> Decision:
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
        if tool is None or args is None or name in NO_EARLY_LAUNCH or not _read_only(tool, args):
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
        self.started_early += 1
        return True

    async def _prepare(self, p: _Prepared) -> None:
        """before_tool hook → 套用 updatedInput → 權限判定（deny 規則永遠優先於 hook）。"""
        tool = self.registry.get(p.name)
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
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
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
                    missing = [k for k in tool.parameters.get("required", []) if k not in args]
                    if missing:
                        raise ValueError(f"missing required argument(s): {', '.join(missing)}")
                    c.args = args
                except (json.JSONDecodeError, ValueError) as e:
                    c.error = (f"Error: invalid arguments for {c.name}: {e}. "
                               "Call the tool again with a valid JSON object.")
            yield ev.ToolCall(id=c.id, name=c.name, args=c.args or {"_raw": c.raw_args})

        for pos, c in enumerate(calls):
            if c.error:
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
            if gate is not None and gate.stop_reason is not None:
                self.hook_stop.append(gate.stop_reason)
            c.args = p.run_args
            c.hook_context = gate.context if gate is not None else ""
            async for e in self._resolve(c, tool, d):
                yield e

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
            futs: list[asyncio.Future[ToolOutput]] = []
            for c in batch:
                p = claimed.get(positions[id(c)])
                if p is not None and p.task is not None and c.allowed and not c.error:
                    futs.append(p.task)
                else:
                    futs.append(asyncio.ensure_future(self._execute(c)))
            outputs: list[ToolOutput] = []
            try:
                async for item in self._drain_while(asyncio.gather(*futs)):
                    if isinstance(item, Forwarded):
                        yield item
                    else:
                        outputs = item
            except (asyncio.CancelledError, GeneratorExit):
                # 被取消的 gather 就算子任務已正常結束也會丟出 CancelledError：先把已完成呼叫的結果留在呼叫上，
                # 讓上層寫進對話，不要只剩「被中斷」的佔位訊息
                for c, f in zip(batch, futs):
                    if f.done() and not f.cancelled() and f.exception() is None:
                        c.result = f.result()
                    self._audit(c, interrupted=c.result is None)
                raise
            for c, out in zip(batch, outputs):
                c.result = out
            for c in batch:
                async for e in self._post(c):
                    yield e
                if (problem := self._audit(c)):
                    yield ev.Notice(text=problem)
                yield ev.ToolResult(tool_call_id=c.id, name=c.name, content=c.result.content,
                                    is_error=c.result.is_error, exit_code=c.result.exit_code,
                                    duration_s=c.result.duration_s, output_path=c.result.output_path)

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

    async def _resolve(self, c: ToolCallState, tool: Tool, d: Decision) -> AsyncIterator[ev.Event]:
        """把權限判定變成 allow／deny：需要詢問時送出 PermissionRequest 並 await can_use_tool。"""
        perms = self.agent.services.permissions
        at = self.agent.check_scope()
        if d.verdict == "ask":
            req = ev.PermissionRequest(tool_call_id=c.id, tool=c.name, args=c.args, reason=d.reason,
                                       suggestion=[str(r) for r in perms.suggest_rules(at, tool, c.args)],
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
                rules = [str(r) for r in perms.remember(at, tool, c.args) or []]
            c.allowed = ans.allow
            reason = ans.message or ("" if ans.allow else "使用者拒絕")
            c.decision = ("allow" if ans.allow else "deny", source, reason)
            yield ev.PermissionDecision(tool_call_id=c.id, tool=c.name,
                                        verdict="allow" if ans.allow else "deny", reason=reason, source=source,
                                        remember=bool(ans.allow and ans.remember), rules=rules)
            if not ans.allow:
                c.error = f"Permission denied ({source}): {reason}"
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
            await asyncio.to_thread(checkpoints.snapshot, self.cp_label, self.turn)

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
            if leftovers:
                await asyncio.gather(*leftovers, return_exceptions=True)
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

    @staticmethod
    async def _run_tool(tool: Tool, args: dict, tctx: ToolContext) -> ToolOutput:
        """執行工具；完整輸出先寫進 trace，模型看到的內容再依 tool.max_output 保留頭尾。"""
        started = time.perf_counter()
        try:
            res = await tool.run(args, tctx)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001  工具內部錯誤回饋給模型，不讓整個請求掛掉
            res = ToolOutput(f"Error: {type(e).__name__}: {e}", True)
        if isinstance(res, str):
            res = ToolOutput(res, res.startswith("Error"))
        shown = ""
        trace = getattr(tctx.session, "trace", None)
        if trace is not None:   # 工具自己先截短過的（WebFetch、Browser）把截短前的原文放在 raw：trace 存的才是完整原始輸出
            raw = res.content if res.raw is None else res.raw
            full = trace.tool_output(tctx.tool_call_id, tool.name, raw, agent=tctx.agent_name)
            shown = _shown_path(full, tctx.workdir)
        return replace(res, content=limit_output(res.content, tool.max_output, shown), output_path=shown,
                       duration_s=round(time.perf_counter() - started, 3), raw=None)


def _shown_path(path: Path, workdir: Path) -> str:
    """給模型看的路徑：在工作目錄內就用相對路徑（Read 不用詢問），否則用絕對路徑。"""
    try:
        return Path(path).resolve().relative_to(Path(workdir).resolve()).as_posix()
    except ValueError:
        return Path(path).as_posix()
