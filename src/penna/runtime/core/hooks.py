"""Lifecycle Hook dispatcher covering the thirteen agent loop events.

Hooks：Agent 迴圈的十三個生命週期點，全部經過一個 HookDispatcher。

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
  session_start
               一段對話開始：啟動（startup）、接續舊對話（resume）、/clear 之後（clear）。payload 有 source，matcher 比對 source。
               回傳的上下文（additionalContext）在下一則沒被擋下的使用者訊息裡送給模型一次（<session-start-hook>）。
               -p 與互動模式都在啟動時、第一則訊息之前跑；/clear、/new、/resume 在切換完成後跑。
  session_end  一段對話結束：離開程式（exit）、/clear（clear）、/new 或 /resume 換掉它（other）。payload 有 reason，matcher 比對 reason。
               在舊對話被換掉或清掉之前跑；只通知。
  user_prompt_submit
               使用者訊息送給模型之前（只有主 agent）。payload 有 prompt；不看 matcher。擋下（exit 2 或 decision: block）＝
               這則訊息不送給模型、不寫進對話，把理由顯示給使用者，這次請求以 hook_stop 結束；回傳的上下文附在這則訊息後面
               （<user-prompt-submit-hook>）。
  subagent_start
               子 agent 開始前（origin 是父 agent）。payload 有 agent_type（具名 agent 的名稱，未指定是 general）、description、
               prompt；matcher 比對 agent_type；只通知。
  subagent_stop
               子 agent 結束後（origin 是父 agent）。payload 有 agent_type、description、stop_reason、final_text；matcher 比對
               agent_type；只通知。要讓子 agent 續行用 on_stop。
  before_compact
               壓縮開始時（只有主 agent）。payload 有 trigger：手動 /compact 是 manual，門檻與溢位是 auto；matcher 比對 trigger。
               一次壓縮只跑一次（先清除再升級成摘要、換手後接著摘要都算一次）；只通知。
  after_compact
               壓縮做完時（只有主 agent）。payload 有 trigger、tokens_before、tokens_after；matcher 比對 trigger。
               「沒變短」與摘要失敗但對話保持原樣也會跑（tokens_after 等於 tokens_before）；被取消的壓縮不跑。只通知。

settings.json 的格式（結構與 Claude Code 相同，事件名稱只接受上面十三個；其他名稱記進 errors，不載入）：
  "hooks": {"before_tool": [{"matcher": "Bash|Edit", "hooks": [{"type": "command", "command": "...", "timeout": 60}]}]}

執行類型（EXECUTORS 登錄表）：
  command  shell 指令。stdin 收到 payload JSON；exit 0 時 stdout 若是 JSON 物件依欄位處理；exit 2 是擋下（stderr 是理由）；
           其他 exit code 或逾時是不擋下的錯誤。
  http     POST payload JSON；2xx 的本文照 command 的 stdout 規則解析，其他狀態碼是不擋下的錯誤。
  prompt   單次 LLM 判斷（不會多輪、不會呼叫工具、不會派生 agent），由 HookDispatcher.prompt_runner 執行。
  python   程式內部註冊的函式（add），例如任務提醒、編輯後檢查；不能從設定檔載入。
           回傳 HookOutcome 照欄位處理；回傳非空字串，before_tool 當作擋下的理由、on_stop 當作讓模型續行的提示，
           其他事件當作額外上下文；回傳 None 或空字串沒有效果。
每個 hook 都有逾時：command／http 最多 HOOK_TIMEOUT_CAP_S 秒，prompt 最多 HOOK_PROMPT_TIMEOUT_CAP_S 秒。
一個事件最多 MAX_HOOKS_PER_EVENT 個設定檔 hook（command／http／prompt）；程式內部註冊的 python hook 數量固定，不計入。
同一事件符合 matcher 的 hooks 並行執行，結果依註冊順序合併。
matcher 是正規表示式（完整比對），空字串或 "*" 代表全部；比對的欄位依事件而定（MATCH_FIELD）：工具事件是工具名稱，
subagent_start／subagent_stop 是 agent_type，before_compact／after_compact 是 trigger，session_start 是 source，
session_end 是 reason；on_stop 與 user_prompt_submit 不看 matcher。
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import itertools
import json
import re
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

import httpx

from penna.config.defaults import int_constant
from penna.config.primitives import ChildEnv
from penna.model.json_repair import repair_tool_json
from penna.model.structured import OutputSchema, call_stream, extract_structured_json
from penna.runtime.core.hook_origin import HookOrigin
from penna.runtime.limits import bounded_gather
from penna.sandbox.sandbox import SandboxPolicy, spawn_sandboxed_shell
from penna.trace.recorder import judge_scope, traced_when_in_judge_scope
from penna.utils import events as ev
from penna.utils.humanize import fmt_bytes
from penna.utils.json_text import loads_untrusted
from penna.utils.redact import scrub_error_text
from penna.utils.shell import collect, decode

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.trace.recorder import Trace


@runtime_checkable
class _TraceHolder(Protocol):
    @property
    def trace(self) -> Trace | None: ...


HookEvent = Literal["before_tool", "after_tool", "after_edit", "on_stop", "on_error", "on_permission_denied",
                    "session_start", "session_end", "user_prompt_submit", "subagent_start", "subagent_stop",
                    "before_compact", "after_compact"]
HOOK_EVENTS: tuple[HookEvent, ...] = ("before_tool", "after_tool", "after_edit", "on_stop", "on_error",
                                      "on_permission_denied", "session_start", "session_end", "user_prompt_submit",
                                      "subagent_start", "subagent_stop", "before_compact", "after_compact")
_EVENT_BY_NAME: dict[str, HookEvent] = {e: e for e in HOOK_EVENTS}
# Python hook 回傳純字串時，這些事件把它當作擋下的理由（等同 HookOutcome(block=True, reason=...)）；其餘事件是額外上下文
STRING_BLOCKS = frozenset({"before_tool", "on_stop", "user_prompt_submit"})
TOOL_EVENTS = frozenset({"before_tool", "after_tool", "after_edit", "on_error", "on_permission_denied"})
# matcher 比對的 payload 欄位；不在表裡的事件（on_stop、user_prompt_submit）不看 matcher，一律符合
MATCH_FIELD: dict[str, str] = {**{e: "tool_name" for e in TOOL_EVENTS}, "subagent_start": "agent_type",
                               "subagent_stop": "agent_type", "before_compact": "trigger", "after_compact": "trigger",
                               "session_start": "source", "session_end": "reason"}
REQUIRED_FIELD = {"command": "command", "prompt": "prompt", "http": "url"}
HOOK_TYPES = tuple(REQUIRED_FIELD)
MAX_HOOKS_PER_EVENT = 16
PLACEHOLDER_RX = re.compile(r"\$ARGUMENTS|\{\{\s*([A-Za-z_][\w.]*)\s*\}\}")
PROMPT_HOOK_SYSTEM = (
    "You evaluate one lifecycle event of a coding agent and decide whether it may proceed. "
    'Reply with a single JSON object only: {"ok": true} to allow, or {"ok": false, "reason": "..."} to block. '
    'To rewrite the tool input, add "updatedInput": {...} with the fields to replace.'
)
PROMPT_HOOK_OUTPUT_SCHEMA = OutputSchema(
    name="hook_decision",
    schema={
        "type": "object",
        "properties": {
            "ok": {"type": "boolean"},
            "reason": {"type": "string"},
            "updatedInput": {"type": "object"},
        },
        "required": ["ok"],
        "additionalProperties": False,
    },
    strict=False,
)


@dataclass
class HookOutcome:
    block: bool = False
    reason: str = ""
    additional_context: str = ""
    permission_decision: str | None = None
    stop: bool = False
    stop_reason: str = ""
    error: str = ""
    updated_input: dict[str, object] | None = None
    updated_output: str | None = None


HookResult = HookOutcome | str | None
Func = Callable[[dict[str, object]], "Awaitable[HookResult] | HookResult"]
PromptRunner = Callable[[str], Awaitable[str]]


@dataclass
class HookSpec:
    event: HookEvent
    matcher: str = ""
    command: str | None = None
    func: Func | None = None
    timeout: int = field(default_factory=lambda: int_constant("HOOK_DEFAULT_TIMEOUT_S"))
    name: str = ""
    source: str = ""
    kind: str = "command"
    config: dict[str, object] = field(default_factory=dict)

    def matches(self, target: str | None) -> bool:
        """target 是 MATCH_FIELD 指定的 payload 欄位值（工具事件是工具名稱）。"""
        if self.event not in MATCH_FIELD or self.matcher in ("", "*"):
            return True
        try:
            return target is not None and re.fullmatch(self.matcher, target) is not None
        except re.error:
            return target == self.matcher


@dataclass
class HookRun:
    spec: HookSpec
    outcome: HookOutcome
    exit_code: int | None
    duration_ms: int


@dataclass
class HookResults:
    runs: list[HookRun] = field(default_factory=list)

    @property
    def updated_input(self) -> dict[str, object] | None:
        merged: dict[str, object] | None = None
        for r in self.runs:
            if r.outcome.updated_input is not None:
                merged = {**(merged or {}), **r.outcome.updated_input}
        return merged

    @property
    def updated_output(self) -> str | None:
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
        return next((r.outcome.stop_reason for r in self.runs if r.outcome.stop), None)

    @property
    def permission_decision(self) -> tuple[str, str] | None:
        found = [(r.outcome.permission_decision, r.outcome.reason) for r in self.runs if r.outcome.permission_decision]
        for want in ("deny", "ask", "allow"):
            for d, why in found:
                if d == want:
                    return d, why
        return None

    def feedback(self) -> str:
        return "\n".join(x for r in self.runs
                         for x in (r.outcome.reason if r.outcome.block else "", r.outcome.additional_context) if x)


Verdict = Literal["allow", "deny", "ask"]


@dataclass(frozen=True)
class ToolGate:
    verdict: Verdict | None = None
    reason: str = ""
    blocked: bool = False
    updated_input: dict[str, object] | None = None
    context: str = ""
    stop_reason: str | None = None


@dataclass(frozen=True)
class CallFeedback:
    feedback: str = ""
    stop_reason: str | None = None
    updated_output: str | None = None


@dataclass(frozen=True)
class StopVerdict:
    kind: Literal["finish", "continue", "stop"] = "finish"
    reason: str = ""


@dataclass(frozen=True)
class PromptGate:
    blocked: bool = False
    reason: str = ""
    context: str = ""


def _loads_object(text: str) -> dict[str, object] | None:
    try:
        data = loads_untrusted(text)
    except ValueError:
        return None
    return {str(k): v for k, v in data.items()} if isinstance(data, dict) else None


def outcome_from_json(event: str, data: Mapping[str, object]) -> HookOutcome:
    out = HookOutcome()
    if data.get("continue") is False:
        out.stop, out.stop_reason = True, str(data.get("stopReason") or "")
    if data.get("decision") == "block":
        out.block, out.reason = True, str(data.get("reason") or "")
    elif data.get("decision") == "approve" and event == "before_tool":
        out.permission_decision, out.reason = "allow", str(data.get("reason") or "")
    raw_specific = data.get("hookSpecificOutput")
    specific: dict[str, object] = (
        {str(k): v for k, v in raw_specific.items()} if isinstance(raw_specific, dict) else {}
    )
    perm_decision = specific.get("permissionDecision")
    if isinstance(perm_decision, str) and perm_decision in ("allow", "deny", "ask"):
        out.permission_decision = perm_decision
        out.reason = str(specific.get("permissionDecisionReason") or out.reason)
    if specific.get("additionalContext"):
        out.additional_context = str(specific["additionalContext"])
    updates = [u for u in (data.get("updatedInput"), specific.get("updatedInput")) if isinstance(u, dict)]
    if updates:
        out.updated_input = {str(k): v for u in updates for k, v in u.items()}
    if event == "after_tool":
        replaced = [u for u in (data.get("updatedOutput"), specific.get("updatedOutput")) if u is not None]
        if replaced:
            last = replaced[-1]
            out.updated_output = last if isinstance(last, str) else json.dumps(last, ensure_ascii=False)
    return out


def parse_outcome(event: str, exit_code: int | None, stdout: str, stderr: str) -> HookOutcome:
    if exit_code == 2:
        return HookOutcome(block=True, reason=stderr.strip() or f"{event} hook 以 exit code 2 阻擋")
    if exit_code != 0:
        return HookOutcome(error=stderr.strip() or f"exit code {exit_code}")
    text = stdout.strip()
    data = _loads_object(text) if text.startswith("{") else None
    return outcome_from_json(event, data) if data is not None else HookOutcome()


def _extract_json_object(text: str) -> dict[str, object] | None:
    try:
        found: object = extract_structured_json(text)
    except ValueError:
        try:
            found = repair_tool_json(text)
        except ValueError:
            return None
    return {str(k): v for k, v in found.items()} if isinstance(found, dict) else None


def decision_outcome(event: str, reply: str) -> HookOutcome:
    data = _extract_json_object(reply)
    if data is None:
        return HookOutcome(error=f"hook 回覆不是 JSON 物件：{reply.strip()[:200]}")
    out = outcome_from_json(event, data)
    if data.get("ok") is False and not out.block:
        out.block, out.reason = True, str(data.get("reason") or f"{event} hook 判定不通過")
    return out


def render_template(template: str, payload: dict[str, object]) -> str:
    """$ARGUMENTS → 整個 payload 的 JSON；{{欄位}} 或 {{a.b}} → payload 的值（非字串轉成 JSON）。
    找不到的佔位符原樣保留；不用 str.format，所以範本裡的 JSON 大括號不受影響。"""
    def fill(m: re.Match[str]) -> str:
        if m.group(1) is None:
            return json.dumps(payload, ensure_ascii=False)
        cur: object = payload
        for part in m.group(1).split("."):
            if not isinstance(cur, dict) or part not in cur:
                return m.group(0)
            cur = cur[part]
        return cur if isinstance(cur, str) else json.dumps(cur, ensure_ascii=False)

    return PLACEHOLDER_RX.sub(fill, template)


def hook_prompt(template: str, payload: dict[str, object]) -> str:
    """prompt hook 實際送出的文字：套用範本；範本沒有 $ARGUMENTS 時把 payload JSON 附在最後。"""
    text = render_template(template, payload)
    if "$ARGUMENTS" in template:
        return text
    return f"{text}\n\n<hook-input>\n{json.dumps(payload, ensure_ascii=False)}\n</hook-input>"


def _coerce(event: str, result: object) -> HookOutcome:
    if result is None:
        return HookOutcome()
    if isinstance(result, HookOutcome):
        return result
    if isinstance(result, str):
        if result and event in STRING_BLOCKS:
            return HookOutcome(block=True, reason=result)
        return HookOutcome(additional_context=result)
    raise TypeError(f"Python hook 必須回傳 None、str 或 HookOutcome，收到 {type(result).__name__}")


def _ran_events(results: HookResults, event: str, agent_name: str) -> list[ev.HookRan]:
    return [ev.HookRan(event=event, name=r.spec.name, exit_code=r.exit_code, blocked=r.outcome.block,
                       reason=r.outcome.reason, error=r.outcome.error, additional_context=r.outcome.additional_context,
                       duration_ms=r.duration_ms, agent=agent_name)
            for r in results.runs]


def settings_event(name: str) -> HookEvent | None:
    return _EVENT_BY_NAME.get(name)


@dataclass
class HookDispatcher:
    workdir: Path
    specs: list[HookSpec] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    prompt_runner: PromptRunner | None = None
    prompt_hooks_enabled: bool | None = None
    http_transport: httpx.AsyncBaseTransport | None = None
    child_env: ChildEnv = field(default_factory=ChildEnv)
    sandbox_policy: SandboxPolicy | None = None
    activity_registry: ev.ActivityRegistry | None = field(default=None, repr=False)
    prompt_model_name: Callable[[], str] | None = field(default=None, repr=False)
    _output_warned: bool = field(default=False, repr=False)

    def _register(self, spec: HookSpec) -> HookSpec:
        configured = sum(1 for s in self.specs if s.event == spec.event and s.kind != "python")
        if spec.kind != "python" and configured >= MAX_HOOKS_PER_EVENT:
            raise ValueError(f"{spec.event} 最多 {MAX_HOOKS_PER_EVENT} 個設定檔 hook")
        self.specs.append(spec)
        return spec

    def add(self, event: HookEvent, func: Func, matcher: str = "", name: str = "",
            timeout: int | None = None) -> HookSpec:
        """註冊程式內部的 Python hook。func(payload) 回傳 None、字串或 HookOutcome。
        非空字串：before_tool 擋下（字串是理由）、on_stop 讓模型續行（字串是提示）、其他事件是額外上下文。"""
        if event not in HOOK_EVENTS:
            raise ValueError(f"unknown hook event {event!r}; choose from {', '.join(HOOK_EVENTS)}")
        return self._register(HookSpec(event, matcher, func=func, timeout=min(int_constant("HOOK_DEFAULT_TIMEOUT_S") if timeout is None else timeout,
                                                  int_constant("HOOK_TIMEOUT_CAP_S")),
                                       name=name or getattr(func, "__name__", "python"), source="python", kind="python"))

    def add_hook(self, event: str, config: dict[str, object], matcher: str = "", source: str = "") -> HookSpec:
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
        raw_timeout = config.get("timeout")
        if raw_timeout is None:
            timeout = int_constant("HOOK_DEFAULT_TIMEOUT_S")
        elif isinstance(raw_timeout, (int, float, str, bytes, bytearray)):
            timeout = int(raw_timeout)
        else:
            raise TypeError(f"timeout 必須是整數，收到 {type(raw_timeout).__name__}")
        if timeout <= 0:
            raise ValueError("timeout 必須是正整數")
        timeout = min(timeout, int_constant("HOOK_PROMPT_TIMEOUT_CAP_S" if kind == "prompt" else "HOOK_TIMEOUT_CAP_S"))
        if kind == "http" and not isinstance(config.get("headers") or {}, dict):
            raise ValueError("http hook 的 headers 必須是物件")
        if kind == "command":
            return self._register(HookSpec(name, matcher, command=str(config["command"]), timeout=timeout,
                                           name=str(config["command"]), source=source))
        label = str(config[need]).split("?")[0] if kind == "http" else " ".join(str(config[need]).split())
        return self._register(HookSpec(name, matcher, timeout=timeout, name=f"{kind}: {label[:60]}", source=source,
                                       kind=kind, config=dict(config)))

    def load_settings(self, blocks: Sequence[tuple[str, object]]) -> None:
        for source, hooks in blocks:
            if not isinstance(hooks, dict):
                self.errors.append(f"{source}: hooks 必須是物件")
                continue
            for event, groups in hooks.items():
                if not isinstance(event, str) or settings_event(event) is None:
                    self.errors.append(f"{source}: 不支援的 hook 事件 {event!r}（可用：{'、'.join(HOOK_EVENTS)}）")
                    continue
                if not isinstance(groups, list):
                    self.errors.append(f"{source}: {event} 的值必須是清單，收到 {type(groups).__name__}")
                    continue
                for group in groups:
                    if not isinstance(group, dict):
                        self.errors.append(f"{source}: {event} 的群組必須是物件，收到 {group!r}")
                        continue
                    matcher = str(group.get("matcher") or "")
                    raw_hooks = group.get("hooks")
                    if raw_hooks is None:
                        continue
                    if not isinstance(raw_hooks, list):
                        self.errors.append(f"{source}: {event} 的 hooks 欄位必須是清單，收到 {type(raw_hooks).__name__}")
                        continue
                    for h in raw_hooks:
                        try:
                            if not isinstance(h, dict):
                                raise ValueError("hook 條目必須是物件")
                            self.add_hook(event, {str(k): v for k, v in h.items()}, matcher, source)
                        except (ValueError, TypeError) as e:
                            self.errors.append(f"{source}: {event} 有無法使用的 hook 條目 {h!r}（{e}）")

    def count(self, event: str | None = None) -> int:
        return sum(1 for s in self.specs if event is None or s.event == event)

    async def before_tool(self, origin: HookOrigin, tool_name: str,
                          tool_input: dict[str, object]) -> tuple[ToolGate, list[ev.HookRan]]:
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

    async def after_call(self, origin: HookOrigin, *, tool_name: str, tool_input: dict[str, object], content: str,
                         is_error: bool, edited: bool, turn: int) -> tuple[CallFeedback, list[ev.HookRan]]:
        response = {"content": content, "is_error": is_error}
        base: dict[str, object] = {"tool_name": tool_name, "tool_input": tool_input, "turn": turn, "tool_response": response}
        stages: list[tuple[HookEvent, dict[str, object]]] = [("after_tool", base)]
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

    async def on_permission_denied(self, origin: HookOrigin, *, tool_name: str, tool_input: dict[str, object],
                                   reason: str) -> list[ev.HookRan]:
        _, events = await self._run(origin, "on_permission_denied",
                                    {"tool_name": tool_name, "tool_input": tool_input, "reason": reason})
        return events

    def warn_ignored_output(self, tool_name: str) -> str:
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

    async def session_start(self, origin: HookOrigin, *, source: str) -> tuple[str, list[ev.HookRan]]:
        """source：startup／resume／clear。回傳 (附加給模型的上下文, 事件)。"""
        results, events = await self._run(origin, "session_start", {"source": source})
        return results.additional_context, events

    async def session_end(self, origin: HookOrigin, *, reason: str) -> list[ev.HookRan]:
        """reason：exit／clear／other。只通知。"""
        _, events = await self._run(origin, "session_end", {"reason": reason})
        return events

    async def user_prompt_submit(self, origin: HookOrigin, *, prompt: str) -> tuple[PromptGate, list[ev.HookRan]]:
        """使用者訊息送給模型之前。exit 2／decision:block 擋下這則訊息；additionalContext 附在訊息後面。"""
        results, events = await self._run(origin, "user_prompt_submit", {"prompt": prompt})
        return PromptGate(blocked=results.blocked, reason=results.reason,
                          context=results.additional_context), events

    async def subagent_start(self, origin: HookOrigin, *, agent_type: str, description: str,
                             prompt: str) -> list[ev.HookRan]:
        """子 agent 開始前（origin 是父 agent）。agent_type 是具名 agent 名稱，未指定時是 "general-purpose"。只通知。"""
        _, events = await self._run(origin, "subagent_start",
                                    {"agent_type": agent_type, "description": description, "prompt": prompt})
        return events

    async def subagent_stop(self, origin: HookOrigin, *, agent_type: str, description: str, stop_reason: str,
                            final_text: str) -> list[ev.HookRan]:
        """子 agent 結束後（origin 是父 agent）。只通知；要讓子 agent 續行用 on_stop。"""
        _, events = await self._run(origin, "subagent_stop",
                                    {"agent_type": agent_type, "description": description,
                                     "stop_reason": stop_reason, "final_text": final_text})
        return events

    async def before_compact(self, origin: HookOrigin, *, trigger: str) -> list[ev.HookRan]:
        """trigger：manual（/compact）或 auto（門檻）。只通知。"""
        _, events = await self._run(origin, "before_compact", {"trigger": trigger})
        return events

    async def after_compact(self, origin: HookOrigin, *, trigger: str, tokens_before: int,
                            tokens_after: int) -> list[ev.HookRan]:
        """壓縮完成後。只通知。"""
        _, events = await self._run(origin, "after_compact", {"trigger": trigger, "tokens_before": tokens_before,
                                                               "tokens_after": tokens_after})
        return events

    async def on_model_error(self, origin: HookOrigin, error: str) -> list[ev.HookRan]:
        _, events = await self._run(origin, "on_error", {"source": "model", "tool_name": "", "error": error})
        return events

    async def _run(self, origin: HookOrigin, event: HookEvent,
                   payload: dict[str, object]) -> tuple[HookResults, list[ev.HookRan]]:
        field_name = MATCH_FIELD.get(event)
        target = payload.get(field_name) if field_name else None
        target_str = None if target is None else str(target)
        if event in ("subagent_start", "subagent_stop") and target_str == "General":
            specs = [s for s in self.specs if s.event == event
                     and (s.matches("General") or s.matches("general-purpose"))]
        else:
            specs = [s for s in self.specs if s.event == event and s.matches(target_str)]
        if not specs:
            return HookResults(), []
        full: dict[str, object] = {"session_id": getattr(origin.session, "id", ""),
                                   "transcript_path": str(getattr(origin.session, "path", "")),
                                   "cwd": str(self.workdir), "hook_event_name": event, "agent_name": origin.agent_name,
                                   "depth": origin.depth, **payload}
        trace_session = origin.session if isinstance(origin.session, _TraceHolder) else None
        with judge_scope(trace_session, origin.agent_name):
            runs = await bounded_gather(int_constant("IO_FANOUT"), [partial(self._run_one, s, full) for s in specs])
        results = HookResults(list(runs))
        return results, _ran_events(results, event, origin.agent_name)

    async def _run_one(self, spec: HookSpec, payload: dict[str, object]) -> HookRun:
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
        except Exception as e:  # noqa: BLE001 - isolate hook execution failure into HookOutcome
            outcome, code = HookOutcome(error=scrub_error_text(f"{type(e).__name__}: {e}")), None
        return HookRun(spec, outcome, code, int((time.monotonic() - t0) * 1000))

    async def _run_command(self, spec: HookSpec, payload: dict[str, object]) -> tuple[HookOutcome, int | None]:
        env = {**self.child_env.environ_without_secrets(), "PENNA_PROJECT_DIR": str(self.workdir)}
        try:
            proc, tree = await spawn_sandboxed_shell(spec.command or "", self.workdir, env=env,
                                                     policy=self.sandbox_policy, stdin_pipe=True,
                                                     separate_stderr=True)
        except OSError as e:
            return HookOutcome(error=f"無法執行：{e}"), None
        # 用 ASCII 跳脫：Windows 上的 hook 程式常以 cp950 讀 stdin，非 ASCII 字元會解碼失敗
        data = json.dumps(payload, ensure_ascii=True).encode("ascii")
        res = await collect(proc, tree, spec.timeout, data)
        if res.timed_out:
            return HookOutcome(error=f"逾時（{spec.timeout} 秒）"), None
        if res.output_truncated:
            return HookOutcome(error=f"輸出超過 {fmt_bytes(res.total_bytes)}，已中止"), None
        return parse_outcome(spec.event, res.returncode, decode(res.stdout), decode(res.stderr)), res.returncode


Executor = Callable[[HookDispatcher, HookSpec, dict[str, object]], Awaitable[tuple[HookOutcome, int | None]]]


def _with_code(outcome: HookOutcome) -> tuple[HookOutcome, int | None]:
    return outcome, (None if outcome.error else 0)


async def _call_in_daemon_thread(func: Callable[[dict[str, object]], object], payload: dict[str, object],
                                 timeout: float) -> object:
    """在 daemon 執行緒跑同步函式，最多等 timeout 秒。卡住的函式會被放棄：daemon 執行緒不會擋住行程結束
    （預設 executor 的執行緒會在 asyncio.run 結束時被 join）。"""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[object] = loop.create_future()
    context = contextvars.copy_context()

    def settle(value: object, error: BaseException | None) -> None:
        if fut.done():
            return
        if error is not None:
            fut.set_exception(error)
        else:
            fut.set_result(value)

    def target() -> None:
        value: object = None
        error: BaseException | None = None
        try:
            value = context.run(func, payload)
        except Exception as e:  # noqa: BLE001 - marshal daemon thread exception to asyncio Future
            error = e
        except BaseException as e:  # noqa: BLE001 - marshal daemon thread BaseException to asyncio Future
            error = RuntimeError(f"{type(e).__name__}: {e}")
        try:
            loop.call_soon_threadsafe(settle, value, error)
        except RuntimeError:
            pass

    threading.Thread(target=target, name=f"hook-{getattr(func, '__name__', 'python')}", daemon=True).start()
    return await asyncio.wait_for(fut, timeout)


async def _run_python(manager: HookDispatcher, spec: HookSpec,
                      payload: dict[str, object]) -> tuple[HookOutcome, int | None]:
    """Python hook 也有逾時：非同步函式用 wait_for；同步函式在 daemon 執行緒跑，
    因為卡在事件迴圈執行緒上的同步函式，wait_for 救不了。逾時由 _run_one 轉成錯誤。"""
    if spec.func is None:
        return HookOutcome(error="Python hook 沒有函式"), None
    deadline = time.monotonic() + spec.timeout
    res = spec.func(payload) if inspect.iscoroutinefunction(spec.func) else \
        await _call_in_daemon_thread(spec.func, payload, spec.timeout)
    if inspect.isawaitable(res):
        res = await asyncio.wait_for(res, max(0.0, deadline - time.monotonic()))
    return _coerce(spec.event, res), 0


async def ask_model(model: ModelClient, prompt: str, on_usage: Callable[[ev.Usage], None] | None = None) -> str:
    messages: list[dict[str, object]] = [
        {"role": "system", "content": PROMPT_HOOK_SYSTEM},
        {"role": "user", "content": prompt},
    ]
    stream = call_stream(
        traced_when_in_judge_scope(model, "hook_prompt"),
        messages,
        [],
        output_schema=PROMPT_HOOK_OUTPUT_SCHEMA,
    )
    return await ev.stream_text(stream, on_usage)


_FAIL_CLOSED_PROMPT_EVENTS = frozenset({"before_tool", "user_prompt_submit"})
_HOOK_ACTIVITY_IDS = itertools.count(1)


async def _run_prompt(manager: HookDispatcher, spec: HookSpec,
                      payload: dict[str, object]) -> tuple[HookOutcome, int | None]:
    if manager.prompt_hooks_enabled is False:
        msg = "prompt hook 已停用（預設關閉；請在使用者設定 ~/.penna/settings.json 開啟 llm_judges_enabled）"
        if spec.event in _FAIL_CLOSED_PROMPT_EVENTS:
            return HookOutcome(block=True, reason=msg, error=msg), None
        return HookOutcome(error=msg), None
    if manager.prompt_runner is None:
        msg = "prompt hook 沒有可用的模型，已依 fail-closed 原則阻擋" if spec.event in _FAIL_CLOSED_PROMPT_EVENTS else "prompt hook 沒有可用的模型，已略過"
        if spec.event in _FAIL_CLOSED_PROMPT_EVENTS:
            return HookOutcome(block=True, reason=msg, error=msg), None
        return HookOutcome(error=msg), None
    prompt = hook_prompt(str(spec.config["prompt"]), payload)
    act_reg = manager.activity_registry
    act_id = ""
    if act_reg is not None and hasattr(act_reg, "register_activity"):
        act_id = f"hook-{next(_HOOK_ACTIVITY_IDS)}"
        model_name = ""
        if callable(manager.prompt_model_name):
            try:
                model_name = str(manager.prompt_model_name() or "")
            except Exception:  # noqa: BLE001 - best-effort activity label lookup
                model_name = ""
        cur_task = asyncio.current_task()

        def _cancel_hook(t: asyncio.Task[object] | None = cur_task) -> None:
            if t is not None and not t.done():
                t.cancel()

        act_reg.register_activity(
            act_id,
            kind="hook",
            model=model_name,
            summary=f"{spec.event} ({spec.name[:30]})",
            cancel_fn=_cancel_hook,
        )
    done = False
    try:
        reply = await asyncio.wait_for(manager.prompt_runner(prompt), spec.timeout)
        done = True
    finally:
        if not done and act_reg is not None and act_id:
            exc = sys.exc_info()[1]
            if isinstance(exc, asyncio.CancelledError):
                act_reg.finish_activity(act_id, status="stopped", summary="已取消")
            elif exc is not None:
                act_reg.finish_activity(act_id, status="failed", summary=f"{type(exc).__name__}: {exc}"[:80])
    outcome = decision_outcome(spec.event, reply)
    if act_reg is not None and act_id:
        if outcome.error:
            act_reg.finish_activity(act_id, status="failed", summary=outcome.error[:80])
        else:
            act_reg.finish_activity(act_id, status="done", summary="阻擋" if outcome.block else "通過")
    return _with_code(outcome)


async def _run_http(manager: HookDispatcher, spec: HookSpec,
                    payload: dict[str, object]) -> tuple[HookOutcome, int | None]:
    raw_headers = spec.config.get("headers")
    headers = {str(k): str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, dict) else {}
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
