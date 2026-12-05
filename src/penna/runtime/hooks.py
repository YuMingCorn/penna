"""Hooks：Agent 迴圈的六個生命週期點，全部經過一個 HookDispatcher。

生命週期點（HOOK_EVENTS）：
  before_tool  權限判定前。可以擋下（deny）、改寫判定（allow／deny／ask）、改寫工具輸入（updatedInput）、
               附上額外上下文；`continue: false` 讓這一批工具跑完後結束請求。
  after_tool   每個已執行的工具呼叫之後（成功或失敗都跑）。回饋附在工具結果後面。
               回 `updatedOutput`（字串）可取代工具輸出，但只對 MCP 工具（名稱 mcp__ 開頭）生效；內建工具的輸出不會被改，
               整個會話只記一則警告（Notice 與 errors）。多個 hook 都回時，註冊順序在後的為準。
  after_edit   改檔工具（kind == "edit"）成功之後，例如格式化、lint。回饋附在工具結果後面。
  on_stop      模型不再呼叫工具、準備結束時（主 agent 與子 agent 都跑，payload 有 agent_name 與 depth）。
               擋下（decision: block）＝把理由交給模型繼續做，最多 max_stop_continuations 次。
  on_error     工具結果是錯誤（source="tool"，回饋附在結果後面），或請求因模型呼叫失敗或重複迴圈中止
               而以 error 結束（source="model"，只通知）。
  on_permission_denied
               一個工具呼叫被拒絕時（deny 規則、硬拒絕清單、模式、before_tool hook、使用者或非互動模式的拒絕）。
               payload 有 tool_name、tool_input、reason；只通知，結果不影響判定。參數錯誤、不存在的工具與重複失敗的
               斷路器拒絕不算權限拒絕，不觸發。matcher 比對工具名稱。

settings.json 的格式（結構與 Claude Code 相同，事件名稱只接受上面六個；其他名稱記進 errors，不載入）：
  "hooks": {"before_tool": [{"matcher": "Bash|Edit", "hooks": [{"type": "command", "command": "...", "timeout": 60}]}]}

執行類型（EXECUTORS 登錄表）：
  command  shell 指令。stdin 收到 payload JSON；exit 0 時 stdout 若是 JSON 物件依欄位處理；exit 2 是擋下（stderr 是理由）；
           其他 exit code 或逾時是不擋下的錯誤。
  http     POST payload JSON；2xx 的本文照 command 的 stdout 規則解析，其他狀態碼是不擋下的錯誤。
  prompt   單次 LLM 判斷（不會多輪、不會呼叫工具、不會派生 agent），由 HookDispatcher.prompt_runner 執行。
  python   程式內部註冊的函式（add），例如任務提醒、編輯後檢查；不能從設定檔載入。
每個 hook 都有逾時：command／http 最多 TIMEOUT_CAP 秒，prompt 最多 PROMPT_TIMEOUT_CAP 秒。
一個事件最多 MAX_HOOKS_PER_EVENT 個設定檔 hook（command／http／prompt）；程式內部註冊的 python hook 數量固定，不計入。
同一事件符合 matcher 的 hooks 並行執行，結果依註冊順序合併。
matcher 是正規表示式（完整比對），空字串或 "*" 代表全部；on_stop 以外的事件比對工具名稱。
"""

from __future__ import annotations

import asyncio
from functools import partial
import contextvars
import inspect
import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal

import httpx

from . import events as ev
from .limits import IO_FANOUT, bounded_gather
from .trace import judge_scope, traced_judge
from ..context.config import ChildEnv, scrub_error_text
from ..tools.shell import collect, decode, spawn
from ..utils.json_text import loads_untrusted

HookEvent = Literal["before_tool", "after_tool", "after_edit", "on_stop", "on_error", "on_permission_denied"]
HOOK_EVENTS: tuple[HookEvent, ...] = ("before_tool", "after_tool", "after_edit", "on_stop", "on_error",
                                      "on_permission_denied")
_EVENT_BY_NAME: dict[str, HookEvent] = {e: e for e in HOOK_EVENTS}
TOOL_EVENTS = frozenset({"before_tool", "after_tool", "after_edit", "on_error", "on_permission_denied"})   # matcher 比對 tool_name
REQUIRED_FIELD = {"command": "command", "prompt": "prompt", "http": "url"}
HOOK_TYPES = tuple(REQUIRED_FIELD)
DEFAULT_TIMEOUT = 60
TIMEOUT_CAP = 600
PROMPT_TIMEOUT_CAP = 60
MAX_HOOKS_PER_EVENT = 16
PLACEHOLDER_RX = re.compile(r"\$ARGUMENTS|\{\{\s*([A-Za-z_][\w.]*)\s*\}\}")
FENCE_RX = re.compile(r"```(?:json)?\s*(.*?)```", re.S)
PROMPT_HOOK_SYSTEM = (
    "You evaluate one lifecycle event of a coding agent and decide whether it may proceed. "
    'Reply with a single JSON object only: {"ok": true} to allow, or {"ok": false, "reason": "..."} to block. '
    'To rewrite the tool input, add "updatedInput": {...} with the fields to replace.'
)


@dataclass
class HookOutcome:
    """一個 hook 的結果（Python hook 直接回傳；其他類型由 exit code、回應或回覆 JSON 轉成）。"""
    block: bool = False
    reason: str = ""
    additional_context: str = ""
    permission_decision: str | None = None
    stop: bool = False
    stop_reason: str = ""
    error: str = ""
    updated_input: dict[str, Any] | None = None
    updated_output: str | None = None   # after_tool：取代工具輸出（只對 MCP 工具生效，見執行器 _post）


HookResult = HookOutcome | str | None
Func = Callable[[dict[str, Any]], "Awaitable[HookResult] | HookResult"]
PromptRunner = Callable[[str], Awaitable[str]]


@dataclass
class HookSpec:
    event: HookEvent
    matcher: str = ""
    command: str | None = None
    func: Func | None = None
    timeout: int = DEFAULT_TIMEOUT
    name: str = ""
    source: str = ""
    kind: str = "command"
    config: dict[str, Any] = field(default_factory=dict)

    def matches(self, tool_name: str | None) -> bool:
        if self.event not in TOOL_EVENTS or self.matcher in ("", "*"):
            return True
        try:
            return tool_name is not None and re.fullmatch(self.matcher, tool_name) is not None
        except re.error:
            return tool_name == self.matcher


@dataclass
class HookRun:
    spec: HookSpec
    outcome: HookOutcome
    exit_code: int | None
    duration_ms: int


@dataclass
class HookResults:
    """同一事件所有 hooks 的合併結果。updated_input 依註冊順序合併（同一個鍵以後面的為準）。"""
    runs: list[HookRun] = field(default_factory=list)

    @property
    def updated_input(self) -> dict[str, Any] | None:
        merged: dict[str, Any] | None = None
        for r in self.runs:
            if r.outcome.updated_input is not None:
                merged = {**(merged or {}), **r.outcome.updated_input}
        return merged

    @property
    def updated_output(self) -> str | None:
        """要取代工具輸出的文字；多個 hook 都給時註冊順序在後的為準，沒有 hook 給時是 None。"""
        found = [r.outcome.updated_output for r in self.runs if r.outcome.updated_output is not None]
        return found[-1] if found else None

    @property
    def blocked(self) -> bool:
        return any(r.outcome.block for r in self.runs)

    @property
    def reason(self) -> str:
        return "\n".join(r.outcome.reason for r in self.runs if r.outcome.block and r.outcome.reason)

    @property
    def additional_context(self) -> str:
        return "\n".join(r.outcome.additional_context for r in self.runs if r.outcome.additional_context)

    @property
    def stop_reason(self) -> str | None:
        """有 hook 要求結束請求（continue: false）時是它的理由（可能是空字串）；沒有時是 None。"""
        return next((r.outcome.stop_reason for r in self.runs if r.outcome.stop), None)

    @property
    def permission_decision(self) -> tuple[str, str] | None:
        """多個 hook 給出不同決定時：deny > ask > allow。"""
        found = [(r.outcome.permission_decision, r.outcome.reason) for r in self.runs if r.outcome.permission_decision]
        for want in ("deny", "ask", "allow"):
            for d, why in found:
                if d == want:
                    return d, why
        return None

    def feedback(self) -> str:
        """附在工具結果後面的文字：擋下的理由與額外上下文，依註冊順序。"""
        return "\n".join(x for r in self.runs
                         for x in (r.outcome.reason if r.outcome.block else "", r.outcome.additional_context) if x)


# ---- 每個生命週期點交給迴圈的結果 ---------------------------------------------------

Verdict = Literal["allow", "deny", "ask"]


@dataclass(frozen=True)
class ToolGate:
    """before_tool 的結果。verdict：hook 改寫的權限判定（None＝沒改寫）；blocked 時 verdict 一定是 deny。"""
    verdict: Verdict | None = None
    reason: str = ""
    blocked: bool = False
    updated_input: dict[str, Any] | None = None
    context: str = ""
    stop_reason: str | None = None


@dataclass(frozen=True)
class CallFeedback:
    """after_tool／after_edit／on_error（工具）的合併結果：要附在工具結果後面的回饋，以及要不要結束請求。"""
    feedback: str = ""
    stop_reason: str | None = None
    updated_output: str | None = None   # after_tool hook 要用來取代工具輸出的文字（只有 after_tool 這一階段算）


@dataclass(frozen=True)
class StopVerdict:
    """on_stop 的結果。finish：照常結束；continue：把 reason 交給模型再做一輪；stop：hook 要求結束（hook_stop）。"""
    kind: Literal["finish", "continue", "stop"] = "finish"
    reason: str = ""


@dataclass(frozen=True)
class HookOrigin:
    """觸發 hook 的對話與 agent：payload 的 session_id／transcript_path／agent_name，以及 prompt hook 的 trace 去處。"""
    session: Any
    agent_name: str
    depth: int = 0


def _loads_object(text: str) -> dict[str, Any] | None:
    try:
        data = loads_untrusted(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def outcome_from_json(event: str, data: dict[str, Any]) -> HookOutcome:
    """hook 回傳的 JSON 物件 → HookOutcome（command 的 stdout、http 回應本文、prompt 的回覆共用）。"""
    out = HookOutcome()
    if data.get("continue") is False:
        out.stop, out.stop_reason = True, str(data.get("stopReason") or "")
    if data.get("decision") == "block":
        out.block, out.reason = True, str(data.get("reason") or "")
    elif data.get("decision") == "approve" and event == "before_tool":
        out.permission_decision, out.reason = "allow", str(data.get("reason") or "")
    specific = data.get("hookSpecificOutput")
    specific = specific if isinstance(specific, dict) else {}
    if specific.get("permissionDecision") in ("allow", "deny", "ask"):
        out.permission_decision = specific["permissionDecision"]
        out.reason = str(specific.get("permissionDecisionReason") or out.reason)
    if specific.get("additionalContext"):
        out.additional_context = str(specific["additionalContext"])
    updates = [u for u in (data.get("updatedInput"), specific.get("updatedInput")) if isinstance(u, dict)]
    if updates:
        out.updated_input = {k: v for u in updates for k, v in u.items()}
    if event == "after_tool":   # 取代輸出只有 after_tool 看得懂；其他事件回了也當沒有
        replaced = [u for u in (data.get("updatedOutput"), specific.get("updatedOutput")) if u is not None]
        if replaced:
            last = replaced[-1]
            out.updated_output = last if isinstance(last, str) else json.dumps(last, ensure_ascii=False)
    return out


def parse_outcome(event: str, exit_code: int | None, stdout: str, stderr: str) -> HookOutcome:
    """把 shell hook 的 exit code 與輸出轉成 HookOutcome（Claude Code 相容）。"""
    if exit_code == 2:
        return HookOutcome(block=True, reason=stderr.strip() or f"{event} hook 以 exit code 2 阻擋")
    if exit_code != 0:
        return HookOutcome(error=stderr.strip() or f"exit code {exit_code}")
    text = stdout.strip()
    data = _loads_object(text) if text.startswith("{") else None
    return outcome_from_json(event, data) if data is not None else HookOutcome()


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """從 LLM 回覆取出 JSON 物件（容許 ``` 圍欄或前後說明文字）。"""
    s = text.strip()
    fence = FENCE_RX.search(s)
    if fence:
        s = fence.group(1).strip()
    found = _loads_object(s)
    if found is None:
        a, b = s.find("{"), s.rfind("}")
        if a != -1 and b > a:
            found = _loads_object(s[a:b + 1])
    return found


def decision_outcome(event: str, reply: str) -> HookOutcome:
    """prompt hook 的回覆 → HookOutcome。回覆不是 JSON 物件時是不擋下的錯誤。"""
    data = _extract_json_object(reply)
    if data is None:
        return HookOutcome(error=f"hook 回覆不是 JSON 物件：{reply.strip()[:200]}")
    out = outcome_from_json(event, data)
    if data.get("ok") is False and not out.block:
        out.block, out.reason = True, str(data.get("reason") or f"{event} hook 判定不通過")
    return out


def render_template(template: str, payload: dict[str, Any]) -> str:
    """$ARGUMENTS → 整個 payload 的 JSON；{{欄位}} 或 {{a.b}} → payload 的值（非字串轉成 JSON）。
    找不到的佔位符原樣保留；不用 str.format，所以範本裡的 JSON 大括號不受影響。"""
    def fill(m: re.Match[str]) -> str:
        if m.group(1) is None:
            return json.dumps(payload, ensure_ascii=False)
        cur: Any = payload
        for part in m.group(1).split("."):
            if not isinstance(cur, dict) or part not in cur:
                return m.group(0)
            cur = cur[part]
        return cur if isinstance(cur, str) else json.dumps(cur, ensure_ascii=False)

    return PLACEHOLDER_RX.sub(fill, template)


def hook_prompt(template: str, payload: dict[str, Any]) -> str:
    """prompt hook 實際送出的文字：套用範本；範本沒有 $ARGUMENTS 時把 payload JSON 附在最後。"""
    text = render_template(template, payload)
    if "$ARGUMENTS" in template:
        return text
    return f"{text}\n\n<hook-input>\n{json.dumps(payload, ensure_ascii=False)}\n</hook-input>"


def _coerce(result: Any) -> HookOutcome:
    if result is None:
        return HookOutcome()
    if isinstance(result, HookOutcome):
        return result
    if isinstance(result, str):
        return HookOutcome(additional_context=result)
    raise TypeError(f"Python hook 必須回傳 None、str 或 HookOutcome，收到 {type(result).__name__}")


def _ran_events(results: HookResults, event: str, agent_name: str) -> list[ev.HookRan]:
    return [ev.HookRan(event=event, name=r.spec.name, exit_code=r.exit_code, blocked=r.outcome.block,
                       reason=r.outcome.reason, error=r.outcome.error, additional_context=r.outcome.additional_context,
                       duration_ms=r.duration_ms, agent=agent_name)
            for r in results.runs]


def settings_event(name: str) -> HookEvent | None:
    """設定檔裡的事件名稱 → 生命週期點；不認得是 None。"""
    return _EVENT_BY_NAME.get(name)


@dataclass
class HookDispatcher:
    """所有 hook 的唯一入口：載入設定、註冊內部 hook，並在六個生命週期點執行、合併成迴圈要的結果。"""
    workdir: Path
    specs: list[HookSpec] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    prompt_runner: PromptRunner | None = None
    http_transport: httpx.AsyncBaseTransport | None = None
    child_env: ChildEnv = field(default_factory=ChildEnv)   # command hook 的子程序環境變數（會話共用的那一個由建立方放進來）
    _output_warned: bool = field(default=False, repr=False)   # 執行器每一輪重建，所以「只警告一次」記在這裡

    # ---- 註冊 -------------------------------------------------------------------

    def _register(self, spec: HookSpec) -> HookSpec:
        configured = sum(1 for s in self.specs if s.event == spec.event and s.kind != "python")
        if spec.kind != "python" and configured >= MAX_HOOKS_PER_EVENT:
            raise ValueError(f"{spec.event} 最多 {MAX_HOOKS_PER_EVENT} 個設定檔 hook")
        self.specs.append(spec)
        return spec

    def add(self, event: HookEvent, func: Func, matcher: str = "", name: str = "",
            timeout: int = DEFAULT_TIMEOUT) -> HookSpec:
        """註冊程式內部的 Python hook。func(payload) 回傳 None、字串（額外上下文）或 HookOutcome。"""
        if event not in HOOK_EVENTS:
            raise ValueError(f"unknown hook event {event!r}; choose from {', '.join(HOOK_EVENTS)}")
        return self._register(HookSpec(event, matcher, func=func, timeout=min(timeout, TIMEOUT_CAP),
                                       name=name or getattr(func, "__name__", "python"), source="python", kind="python"))

    def add_hook(self, event: str, config: dict[str, Any], matcher: str = "", source: str = "") -> HookSpec:
        """加入一個 settings.json 格式的 hook 條目（type 為 command / prompt / http，預設 command）。
        事件或類型不明、必填欄位缺漏或格式不對時丟 ValueError。"""
        name = settings_event(event)
        if name is None:
            raise ValueError(f"unknown hook event {event!r}; choose from {', '.join(HOOK_EVENTS)}")
        kind = str(config.get("type") or "command")
        need = REQUIRED_FIELD.get(kind)
        if need is None:
            raise ValueError(f"unknown hook type {kind!r}; choose from {', '.join(HOOK_TYPES)}")
        if not config.get(need):
            raise ValueError(f"{kind} hook 需要 {need!r} 欄位")
        timeout = int(config.get("timeout") or DEFAULT_TIMEOUT)
        if timeout <= 0:
            raise ValueError("timeout 必須是正整數")
        timeout = min(timeout, PROMPT_TIMEOUT_CAP if kind == "prompt" else TIMEOUT_CAP)
        if kind == "http" and not isinstance(config.get("headers") or {}, dict):
            raise ValueError("http hook 的 headers 必須是物件")
        if kind == "command":
            return self._register(HookSpec(name, matcher, command=str(config["command"]), timeout=timeout,
                                           name=str(config["command"]), source=source))
        label = str(config[need]).split("?")[0] if kind == "http" else " ".join(str(config[need]).split())
        return self._register(HookSpec(name, matcher, timeout=timeout, name=f"{kind}: {label[:60]}", source=source,
                                       kind=kind, config=dict(config)))

    def load_settings(self, blocks: list[tuple[str, Any]]) -> None:
        """blocks：[(來源路徑, settings.json 的 "hooks" 物件), ...]，依讀取順序全部加入；問題記進 errors。"""
        for source, hooks in blocks:
            if not isinstance(hooks, dict):
                self.errors.append(f"{source}: hooks 必須是物件")
                continue
            for event, groups in hooks.items():
                if settings_event(event) is None:
                    self.errors.append(f"{source}: 不支援的 hook 事件 {event!r}（可用：{'、'.join(HOOK_EVENTS)}）")
                    continue
                for group in groups if isinstance(groups, list) else []:
                    if not isinstance(group, dict):
                        continue
                    matcher = str(group.get("matcher") or "")
                    for h in group.get("hooks") or []:
                        try:
                            if not isinstance(h, dict):
                                raise ValueError("hook 條目必須是物件")
                            self.add_hook(event, h, matcher, source)
                        except (ValueError, TypeError) as e:
                            self.errors.append(f"{source}: {event} 有無法使用的 hook 條目 {h!r}（{e}）")

    def count(self, event: str | None = None) -> int:
        return sum(1 for s in self.specs if event is None or s.event == event)

    # ---- 六個生命週期點 -----------------------------------------------------------

    async def before_tool(self, origin: HookOrigin, tool_name: str,
                          tool_input: dict[str, Any]) -> tuple[ToolGate, list[ev.HookRan]]:
        results, events = await self._run(origin, "before_tool", {"tool_name": tool_name, "tool_input": tool_input})
        decided = results.permission_decision
        verdict: Verdict | None = None
        why = ""
        if results.blocked:
            verdict, why = "deny", results.reason
        elif decided is not None:
            verdict = "allow" if decided[0] == "allow" else "deny" if decided[0] == "deny" else "ask"
            why = decided[1]
        return ToolGate(verdict=verdict, reason=why, blocked=results.blocked, updated_input=results.updated_input,
                        context=results.additional_context, stop_reason=results.stop_reason), events

    async def after_call(self, origin: HookOrigin, *, tool_name: str, tool_input: dict[str, Any], content: str,
                         is_error: bool, edited: bool, turn: int) -> tuple[CallFeedback, list[ev.HookRan]]:
        """一個已執行的工具呼叫之後：after_tool，成功改檔時再跑 after_edit，結果是錯誤時再跑 on_error。"""
        response = {"content": content, "is_error": is_error}
        base = {"tool_name": tool_name, "tool_input": tool_input, "turn": turn, "tool_response": response}
        stages: list[tuple[HookEvent, dict[str, Any]]] = [("after_tool", base)]
        if edited and not is_error:
            stages.append(("after_edit", base))
        if is_error:
            stages.append(("on_error", {**base, "source": "tool", "error": content}))
        feedback: list[str] = []
        stop: str | None = None
        replaced: str | None = None
        events: list[ev.HookRan] = []
        for event, payload in stages:
            results, ran = await self._run(origin, event, payload)
            events += ran
            if text := results.feedback():
                feedback.append(text)
            if stop is None:
                stop = results.stop_reason
            if event == "after_tool":
                replaced = results.updated_output
        return CallFeedback(feedback="\n".join(feedback), stop_reason=stop, updated_output=replaced), events

    async def on_permission_denied(self, origin: HookOrigin, *, tool_name: str, tool_input: dict[str, Any],
                                   reason: str) -> list[ev.HookRan]:
        """一個工具呼叫被拒絕：on_permission_denied，只通知（hook 的結果不影響判定）。"""
        _, events = await self._run(origin, "on_permission_denied",
                                    {"tool_name": tool_name, "tool_input": tool_input, "reason": reason})
        return events

    def warn_ignored_output(self, tool_name: str) -> str:
        """after_tool hook 對內建工具回了 updatedOutput：只有 MCP 工具的輸出能被取代，這次被忽略。
        整個會話只警告一次：第一次回傳警告文字（也記進 errors），之後回傳空字串。"""
        if self._output_warned:
            return ""
        self._output_warned = True
        warning = (f"after_tool hook 對內建工具 {tool_name} 回了 updatedOutput，已忽略："
                   "只有 MCP 工具的輸出能被取代。這則警告整個會話只顯示一次。")
        self.errors.append(warning)
        return warning

    async def on_stop(self, origin: HookOrigin, *, stop_hook_active: bool,
                      final_text: str) -> tuple[StopVerdict, list[ev.HookRan]]:
        results, events = await self._run(origin, "on_stop", {"stop_hook_active": stop_hook_active,
                                                               "final_text": final_text})
        if results.stop_reason is not None:
            return StopVerdict("stop", results.stop_reason), events
        if results.blocked:
            return StopVerdict("continue", results.reason), events
        return StopVerdict(), events

    async def on_model_error(self, origin: HookOrigin, error: str) -> list[ev.HookRan]:
        """請求因模型呼叫失敗而結束：on_error（source="model"），只通知。"""
        _, events = await self._run(origin, "on_error", {"source": "model", "tool_name": "", "error": error})
        return events

    # ---- 執行 -------------------------------------------------------------------

    async def _run(self, origin: HookOrigin, event: HookEvent,
                   payload: dict[str, Any]) -> tuple[HookResults, list[ev.HookRan]]:
        specs = [s for s in self.specs if s.event == event and s.matches(payload.get("tool_name"))]
        if not specs:
            return HookResults(), []
        full = {"session_id": getattr(origin.session, "id", ""),
                "transcript_path": str(getattr(origin.session, "path", "")),
                "cwd": str(self.workdir), "hook_event_name": event, "agent_name": origin.agent_name,
                "depth": origin.depth, **payload}
        with judge_scope(origin.session, origin.agent_name):   # prompt hook 的模型呼叫記進這個對話的 trace
            runs = await bounded_gather(IO_FANOUT, [partial(self._run_one, s, full) for s in specs])
        results = HookResults(list(runs))
        return results, _ran_events(results, event, origin.agent_name)

    async def _run_one(self, spec: HookSpec, payload: dict[str, Any]) -> HookRun:
        t0 = time.monotonic()
        kind = "python" if spec.func is not None else spec.kind
        executor = EXECUTORS.get(kind)
        try:
            if executor is None:
                outcome, code = HookOutcome(error=f"不支援的 hook 類型 {kind!r}"), None
            else:
                outcome, code = await executor(self, spec, payload)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            outcome, code = HookOutcome(error=f"逾時（{spec.timeout} 秒）"), None
        except Exception as e:  # noqa: BLE001
            outcome, code = HookOutcome(error=scrub_error_text(f"{type(e).__name__}: {e}")), None
        return HookRun(spec, outcome, code, int((time.monotonic() - t0) * 1000))

    async def _run_command(self, spec: HookSpec, payload: dict[str, Any]) -> tuple[HookOutcome, int | None]:
        env = {**self.child_env.build(), "PENNA_PROJECT_DIR": str(self.workdir), "AGENT_PROJECT_DIR": str(self.workdir)}
        try:
            proc, tree = await spawn(spec.command or "", self.workdir, env=env, stdin_pipe=True, separate_stderr=True)
        except OSError as e:
            return HookOutcome(error=f"無法執行：{e}"), None
        # 用 ASCII 跳脫：Windows 上的 hook 程式常以 cp950 讀 stdin，非 ASCII 字元會解碼失敗
        data = json.dumps(payload, ensure_ascii=True).encode("ascii")
        res = await collect(proc, tree, spec.timeout, data)   # 結束時一律收掉整棵行程樹
        if res.timed_out:
            return HookOutcome(error=f"逾時（{spec.timeout} 秒）"), None
        return parse_outcome(spec.event, res.returncode, decode(res.stdout), decode(res.stderr)), res.returncode


# ---- 執行類型登錄表 -----------------------------------------------------------
# 每個執行器回傳 (HookOutcome, exit_code)；非 command 類型成功是 0、錯誤是 None。

Executor = Callable[[HookDispatcher, HookSpec, dict[str, Any]], Awaitable[tuple[HookOutcome, int | None]]]


def _with_code(outcome: HookOutcome) -> tuple[HookOutcome, int | None]:
    return outcome, (None if outcome.error else 0)


async def _call_in_daemon_thread(func: Callable[[dict[str, Any]], Any], payload: dict[str, Any],
                                 timeout: float) -> Any:
    """在 daemon 執行緒跑同步函式，最多等 timeout 秒。卡住的函式會被放棄：daemon 執行緒不會擋住行程結束
    （預設 executor 的執行緒會在 asyncio.run 結束時被 join）。"""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[Any] = loop.create_future()
    context = contextvars.copy_context()

    def settle(value: Any, error: BaseException | None) -> None:
        if fut.done():
            return
        if error is not None:
            fut.set_exception(error)
        else:
            fut.set_result(value)

    def target() -> None:
        value: Any = None
        error: BaseException | None = None
        try:
            value = context.run(func, payload)
        except Exception as e:  # noqa: BLE001  錯誤照常交給呼叫端
            error = e
        except BaseException as e:  # noqa: BLE001  SystemExit 這類不能放進 Future
            error = RuntimeError(f"{type(e).__name__}: {e}")
        try:
            loop.call_soon_threadsafe(settle, value, error)
        except RuntimeError:
            pass   # 事件迴圈已經關閉：沒有人在等這個結果

    threading.Thread(target=target, name=f"hook-{getattr(func, '__name__', 'python')}", daemon=True).start()
    return await asyncio.wait_for(fut, timeout)


async def _run_python(manager: HookDispatcher, spec: HookSpec,
                      payload: dict[str, Any]) -> tuple[HookOutcome, int | None]:
    """Python hook 也有逾時：非同步函式用 wait_for；同步函式在 daemon 執行緒跑，
    因為卡在事件迴圈執行緒上的同步函式，wait_for 救不了。逾時由 _run_one 轉成錯誤。"""
    if spec.func is None:
        return HookOutcome(error="Python hook 沒有函式"), None
    deadline = time.monotonic() + spec.timeout
    res = spec.func(payload) if inspect.iscoroutinefunction(spec.func) else \
        await _call_in_daemon_thread(spec.func, payload, spec.timeout)
    if inspect.isawaitable(res):
        res = await asyncio.wait_for(res, max(0.0, deadline - time.monotonic()))
    return _coerce(res), 0


async def ask_model(model: Any, prompt: str, on_usage: Callable[[ev.Usage], None] | None = None) -> str:
    """用小模型串流一次 prompt hook 的判斷；on_usage 給呼叫端記帳。"""
    messages = [{"role": "system", "content": PROMPT_HOOK_SYSTEM}, {"role": "user", "content": prompt}]
    return await ev.stream_text(traced_judge(model, "hook_prompt").stream(messages, []), on_usage)


async def _run_prompt(manager: HookDispatcher, spec: HookSpec,
                      payload: dict[str, Any]) -> tuple[HookOutcome, int | None]:
    if manager.prompt_runner is None:
        return HookOutcome(error="prompt hook 沒有可用的模型，已略過"), None
    prompt = hook_prompt(str(spec.config["prompt"]), payload)
    reply = await asyncio.wait_for(manager.prompt_runner(prompt), spec.timeout)
    return _with_code(decision_outcome(spec.event, reply))


async def _run_http(manager: HookDispatcher, spec: HookSpec,
                    payload: dict[str, Any]) -> tuple[HookOutcome, int | None]:
    headers = {str(k): str(v) for k, v in (spec.config.get("headers") or {}).items()}
    try:
        async with httpx.AsyncClient(timeout=spec.timeout, transport=manager.http_transport) as client:
            resp = await client.post(str(spec.config["url"]), json=payload, headers=headers)
    except httpx.TimeoutException:
        return HookOutcome(error=f"逾時（{spec.timeout} 秒）"), None
    except httpx.HTTPError as e:
        return HookOutcome(error=scrub_error_text(f"HTTP 請求失敗：{type(e).__name__}: {e}")), None
    if not resp.is_success:
        return HookOutcome(error=scrub_error_text(f"HTTP {resp.status_code}：{resp.text.strip()[:200]}")), None
    return _with_code(parse_outcome(spec.event, 0, resp.text, ""))


EXECUTORS: dict[str, Executor] = {
    "python": _run_python,
    "command": HookDispatcher._run_command,
    "prompt": _run_prompt,
    "http": _run_http,
}
