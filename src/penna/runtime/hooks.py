"""Hooks：在 Agent 迴圈的特定時點執行外部動作，可觀察或改變該時點的行為。

settings.json 的格式與 Claude Code 相容：
  "hooks": {"PreToolUse": [{"matcher": "Bash|Edit", "hooks": [{"type": "command", "command": "...", "timeout": 60}]}]}

四種 settings.json 執行類型（EXECUTORS 登錄表；新增類型時在 EXECUTORS 與 REQUIRED_FIELD 各加一筆）：
  1. command：shell 指令。
     - stdin 收到一個 JSON（session_id、transcript_path、cwd、hook_event_name，加上各事件的欄位）
     - exit 0：成功。stdout 若是 JSON 物件就依欄位處理（見 outcome_from_json）；否則 UserPromptSubmit / SessionStart
       的 stdout 會當成額外上下文
     - exit 2：阻擋。stderr 是理由（PreToolUse 擋下工具並告訴模型；Stop 讓模型繼續；UserPromptSubmit 擋下這次輸入）
     - 其他 exit code 或逾時：不阻擋的錯誤，只顯示給使用者
  2. prompt：{"type": "prompt", "prompt": "..."}，單次 LLM 判斷。由 HookManager.prompt_runner(prompt, payload) 執行；
     沒有 runner 時改用 HookManager.model 串流一次。
  3. agent：{"type": "agent", "prompt": "...", "max_turns": 50}，多輪 agent 判斷，由
     HookManager.agent_runner(prompt, payload, max_turns) 執行，所以本模組不依賴 task 或迴圈。
  4. http：{"type": "http", "url": "...", "headers": {...}}，以 POST 送出 payload JSON；2xx 的回應本文照
     command 的 stdout 規則解析，其他狀態碼是不阻擋的錯誤。
另有 Python 函式：HookManager.add(event, func, matcher=...)；func(payload) 可回傳 None、字串（額外上下文）
或 HookOutcome。

prompt / agent 的 prompt 範本：$ARGUMENTS 換成整個 payload 的 JSON，{{欄位}} 或 {{tool_input.command}}
換成 payload 的值；範本沒有 $ARGUMENTS 時，payload JSON 會附在最後。回覆要是 JSON 物件（可包在 ``` 或說明文字裡），
除了 command 的欄位外也接受簡式 {"ok": false, "reason": "..."}。沒有 runner、回覆不是 JSON、逾時或例外
都是不阻擋的錯誤（HookOutcome.error）。

任何類型都可以回傳 updatedInput（頂層或 hookSpecificOutput 裡）改寫工具輸入；多個 hook 依註冊順序合併。

同一事件符合 matcher 的 hooks 會並行執行，結果依註冊順序合併。
matcher 是正規表示式（完整比對），空字串或 "*" 代表全部；工具相關事件比對工具名稱，
PreCompact / PostCompact 比對 trigger（manual / auto），SessionStart 比對 source（startup / resume / compact），
SessionEnd 比對 reason；其他事件忽略 matcher。
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from . import events as ev
from .trace import traced_judge
from ..context.config import child_env
from ..tools.shell import collect, decode, spawn

EVENTS = (
    "PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest", "UserPromptSubmit", "Notification",
    "Stop", "SubagentStart", "SubagentStop", "PreCompact", "PostCompact", "SessionStart", "SessionEnd",
    "TaskCreated", "TaskCompleted", "TaskFailed", "TeammateIdle", "ConfigChange", "WorktreeCreate",
    "WorktreeRemove", "InstructionsLoaded", "MemoryLoaded", "ModelRequest", "ModelResponse",
    "RepetitionDetected", "ToolProgress", "TurnEnd",
)
MATCH_FIELD = {"PreToolUse": "tool_name", "PostToolUse": "tool_name", "PostToolUseFailure": "tool_name",
               "PermissionRequest": "tool_name", "ToolProgress": "tool_name", "PreCompact": "trigger",
               "PostCompact": "trigger", "SessionStart": "source", "SessionEnd": "reason"}
REQUIRED_FIELD = {"command": "command", "prompt": "prompt", "agent": "prompt", "http": "url"}
HOOK_TYPES = tuple(REQUIRED_FIELD)
TEXT_CONTEXT_EVENTS = ("UserPromptSubmit", "SessionStart")
DEFAULT_TIMEOUT = 60
DEFAULT_AGENT_TURNS = 50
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


Func = Callable[[dict], "Awaitable[HookOutcome | str | None] | HookOutcome | str | None"]
# runner 可以是同步或非同步函式；結果可以是回覆字串、已解析的 dict、HookOutcome 或 None
PromptRunner = Callable[[str, dict], Any]
AgentRunner = Callable[[str, dict, int], Any]


@dataclass
class HookSpec:
    event: str
    matcher: str = ""
    command: str | None = None
    func: Func | None = None
    timeout: int = DEFAULT_TIMEOUT
    name: str = ""
    source: str = ""
    kind: str = "command"
    config: dict[str, Any] = field(default_factory=dict)

    def matches(self, value: str | None) -> bool:
        if self.event not in MATCH_FIELD or self.matcher in ("", "*"):
            return True
        try:
            return value is not None and re.fullmatch(self.matcher, value) is not None
        except re.error:
            return value == self.matcher


@dataclass
class HookRun:
    spec: HookSpec
    outcome: HookOutcome
    exit_code: int | None
    duration_ms: int


@dataclass
class HookResults:
    """同一事件所有 hooks 的合併結果。

    updated_input：依註冊順序合併各 hook 的 updatedInput（同一個鍵以後面的為準）；都沒有時是 None。
    沒有明確傳入時在建立時由 runs 算出。
    """
    runs: list[HookRun] = field(default_factory=list)
    updated_input: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.updated_input is None:
            merged: dict[str, Any] | None = None
            for r in self.runs:
                if r.outcome.updated_input is not None:
                    merged = {**(merged or {}), **r.outcome.updated_input}
            self.updated_input = merged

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
    def stop(self) -> HookOutcome | None:
        return next((r.outcome for r in self.runs if r.outcome.stop), None)

    @property
    def permission_decision(self) -> tuple[str, str] | None:
        """多個 hook 給出不同決定時：deny > ask > allow。"""
        found = [(r.outcome.permission_decision, r.outcome.reason) for r in self.runs if r.outcome.permission_decision]
        for want in ("deny", "ask", "allow"):
            for d, why in found:
                if d == want:
                    return d, why
        return None


def _loads_object(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def outcome_from_json(event: str, data: dict[str, Any]) -> HookOutcome:
    """hook 回傳的 JSON 物件 → HookOutcome（command 的 stdout、http 回應本文、prompt / agent 的回覆共用）。"""
    out = HookOutcome()
    if data.get("continue") is False:
        out.stop, out.stop_reason = True, str(data.get("stopReason") or "")
    if data.get("decision") == "block":
        out.block, out.reason = True, str(data.get("reason") or "")
    elif data.get("decision") == "approve" and event == "PreToolUse":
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
    return out


def parse_outcome(event: str, exit_code: int | None, stdout: str, stderr: str) -> HookOutcome:
    """把 shell hook 的 exit code 與輸出轉成 HookOutcome（Claude Code 相容）。"""
    if exit_code == 2:
        return HookOutcome(block=True, reason=stderr.strip() or f"{event} hook 以 exit code 2 阻擋")
    if exit_code != 0:
        return HookOutcome(error=stderr.strip() or f"exit code {exit_code}")
    text = stdout.strip()
    data = _loads_object(text) if text.startswith("{") else None
    if data is None:
        return HookOutcome(additional_context=text if event in TEXT_CONTEXT_EVENTS else "")
    return outcome_from_json(event, data)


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


def decision_outcome(event: str, reply: Any) -> HookOutcome:
    """prompt / agent hook 的回覆 → HookOutcome。回覆可以是 HookOutcome、dict、JSON 字串或 None。"""
    if reply is None:
        return HookOutcome()
    if isinstance(reply, HookOutcome):
        return reply
    data = reply if isinstance(reply, dict) else _extract_json_object(reply) if isinstance(reply, str) else None
    if data is None:
        shown = reply.strip()[:200] if isinstance(reply, str) else type(reply).__name__
        return HookOutcome(error=f"hook 回覆不是 JSON 物件：{shown}")
    out = outcome_from_json(event, data)
    if data.get("ok") is False and not out.block:
        out.block, out.reason = True, str(data.get("reason") or f"{event} hook 判定不通過")
    return out


def render_template(template: str, payload: dict[str, Any]) -> str:
    """$ARGUMENTS → 整個 payload 的 JSON；{{欄位}} 或 {{a.b}} → payload 的值（非字串轉成 JSON）。
    找不到的佔位符原樣保留；不用 str.format，所以範本裡的 JSON 大括號不受影響。"""
    def fill(m: re.Match) -> str:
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
    """prompt / agent hook 實際送出的文字：套用範本；範本沒有 $ARGUMENTS 時把 payload JSON 附在最後。"""
    text = render_template(template, payload)
    if "$ARGUMENTS" in template:
        return text
    return f"{text}\n\n<hook-input>\n{json.dumps(payload, ensure_ascii=False)}\n</hook-input>"


def _max_turns(config: dict[str, Any]) -> int:
    raw = config.get("max_turns", config.get("maxTurns"))
    turns = DEFAULT_AGENT_TURNS if raw is None else int(raw)
    if turns <= 0:
        raise ValueError("agent hook 的 max_turns 必須是正整數")
    return turns


def _coerce(result: Any) -> HookOutcome:
    if result is None:
        return HookOutcome()
    if isinstance(result, HookOutcome):
        return result
    if isinstance(result, str):
        return HookOutcome(additional_context=result)
    raise TypeError(f"Python hook 必須回傳 None、str 或 HookOutcome，收到 {type(result).__name__}")


@dataclass
class HookManager:
    specs: list[HookSpec] = field(default_factory=list)
    workdir: Path | None = None
    errors: list[str] = field(default_factory=list)
    prompt_runner: PromptRunner | None = None
    agent_runner: AgentRunner | None = None
    model: Any = None
    http_transport: httpx.AsyncBaseTransport | None = None

    @property
    def project_dir(self) -> Path:
        return self.workdir or Path.cwd()

    def add(self, event: str, func: Func, matcher: str = "", name: str = "",
            timeout: int = DEFAULT_TIMEOUT) -> HookSpec:
        if event not in EVENTS:
            raise ValueError(f"unknown hook event {event!r}; choose from {', '.join(EVENTS)}")
        spec = HookSpec(event, matcher, func=func, timeout=timeout, name=name or getattr(func, "__name__", "python"),
                        source="python", kind="python")
        self.specs.append(spec)
        return spec

    def add_command(self, event: str, command: str, matcher: str = "", timeout: int = DEFAULT_TIMEOUT,
                    source: str = "") -> HookSpec:
        if event not in EVENTS:
            raise ValueError(f"unknown hook event {event!r}")
        spec = HookSpec(event, matcher, command=command, timeout=timeout, name=command, source=source)
        self.specs.append(spec)
        return spec

    def add_hook(self, event: str, config: dict[str, Any], matcher: str = "", source: str = "") -> HookSpec:
        """加入一個 settings.json 格式的 hook 條目（type 為 command / prompt / agent / http，預設 command）。
        類型不明、必填欄位缺漏或格式不對時丟 ValueError。"""
        if event not in EVENTS:
            raise ValueError(f"unknown hook event {event!r}")
        kind = str(config.get("type") or "command")
        need = REQUIRED_FIELD.get(kind)
        if need is None:
            raise ValueError(f"unknown hook type {kind!r}; choose from {', '.join(HOOK_TYPES)}")
        if not config.get(need):
            raise ValueError(f"{kind} hook 需要 {need!r} 欄位")
        timeout = int(config.get("timeout") or DEFAULT_TIMEOUT)
        if kind == "command":
            return self.add_command(event, str(config["command"]), matcher, timeout, source)
        if kind == "agent":
            _max_turns(config)
        if kind == "http" and not isinstance(config.get("headers") or {}, dict):
            raise ValueError("http hook 的 headers 必須是物件")
        label = str(config[need]).split("?")[0] if kind == "http" else " ".join(str(config[need]).split())
        spec = HookSpec(event, matcher, timeout=timeout, name=f"{kind}: {label[:60]}", source=source,
                        kind=kind, config=dict(config))
        self.specs.append(spec)
        return spec

    def load_settings(self, blocks: list[tuple[str, dict]]) -> None:
        """blocks：[(來源路徑, settings.json 的 "hooks" 物件), ...]，依讀取順序全部加入。"""
        for source, hooks in blocks:
            if not isinstance(hooks, dict):
                self.errors.append(f"{source}: hooks 必須是物件")
                continue
            for event, groups in hooks.items():
                if event not in EVENTS:
                    self.errors.append(f"{source}: 不支援的 hook 事件 {event!r}")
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

    async def run(self, event: str, payload: dict) -> HookResults:
        value = payload.get(MATCH_FIELD.get(event, ""))
        specs = [s for s in self.specs if s.event == event and s.matches(value)]
        if not specs:
            return HookResults()
        full = {"cwd": str(self.project_dir), "hook_event_name": event, **payload}
        runs = await asyncio.gather(*(self._run_one(s, full) for s in specs))
        return HookResults(list(runs))

    async def _run_one(self, spec: HookSpec, payload: dict) -> HookRun:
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
            outcome, code = HookOutcome(error=f"{type(e).__name__}: {e}"), None
        return HookRun(spec, outcome, code, int((time.monotonic() - t0) * 1000))

    async def _run_command(self, spec: HookSpec, payload: dict) -> tuple[HookOutcome, int | None]:
        env = {**child_env(), "PENNA_PROJECT_DIR": str(self.project_dir), "AGENT_PROJECT_DIR": str(self.project_dir)}
        try:
            proc, tree = await spawn(spec.command, self.project_dir, stdin_pipe=True, separate_stderr=True, env=env)
        except OSError as e:
            return HookOutcome(error=f"無法執行：{e}"), None
        # 用 ASCII 跳脫：Windows 上的 hook 程式常以 cp950 讀 stdin，非 ASCII 字元會解碼失敗
        data = json.dumps(payload, ensure_ascii=True).encode("ascii")
        res = await collect(proc, tree, spec.timeout, data)   # 結束時一律收掉整棵行程樹
        if res.timed_out:
            return HookOutcome(error=f"逾時（{spec.timeout} 秒）"), None
        return parse_outcome(spec.event, res.returncode, decode(res.stdout), decode(res.stderr)), res.returncode


# ---- 執行類型登錄表 -----------------------------------------------------------
# 每個執行器回傳 (HookOutcome, exit_code)；非 command 類型成功是 0、錯誤是 None（與 Python hook 相同）。

Executor = Callable[[HookManager, HookSpec, dict], Awaitable[tuple[HookOutcome, int | None]]]


def _with_code(outcome: HookOutcome) -> tuple[HookOutcome, int | None]:
    return outcome, (None if outcome.error else 0)


async def _await_runner(result: Any, timeout: int) -> Any:
    return await asyncio.wait_for(result, timeout) if inspect.isawaitable(result) else result


async def _call_in_daemon_thread(func: Callable[[dict], Any], payload: dict, timeout: float) -> Any:
    """在 daemon 執行緒跑同步函式，最多等 timeout 秒。卡住的函式會被放棄：daemon 執行緒不會擋住行程結束
    （預設 executor 的執行緒會在 asyncio.run 結束時被 join）。"""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    context = contextvars.copy_context()

    def settle(value: Any, error: BaseException | None) -> None:
        if not fut.done():
            fut.set_exception(error) if error is not None else fut.set_result(value)

    def target() -> None:
        try:
            value, error = context.run(func, payload), None
        except Exception as e:  # noqa: BLE001  錯誤照常交給呼叫端
            value, error = None, e
        except BaseException as e:  # noqa: BLE001  SystemExit 這類不能放進 Future
            value, error = None, RuntimeError(f"{type(e).__name__}: {e}")
        try:
            loop.call_soon_threadsafe(settle, value, error)
        except RuntimeError:
            pass   # 事件迴圈已經關閉：沒有人在等這個結果

    threading.Thread(target=target, name=f"hook-{getattr(func, '__name__', 'python')}", daemon=True).start()
    return await asyncio.wait_for(fut, timeout)


async def _run_python(manager: HookManager, spec: HookSpec, payload: dict) -> tuple[HookOutcome, int | None]:
    """Python hook 也有逾時（spec.timeout）：非同步函式用 wait_for；同步函式在 daemon 執行緒跑，
    因為卡在事件迴圈執行緒上的同步函式，wait_for 救不了。逾時由 _run_one 轉成錯誤。"""
    if spec.func is None:
        return HookOutcome(error="Python hook 沒有函式"), None
    deadline = time.monotonic() + spec.timeout
    if inspect.iscoroutinefunction(spec.func):
        res = spec.func(payload)
    else:
        res = await _call_in_daemon_thread(spec.func, payload, spec.timeout)
    if inspect.isawaitable(res):
        res = await asyncio.wait_for(res, max(0.0, deadline - time.monotonic()))
    return _coerce(res), 0


async def ask_model(model: Any, prompt: str, on_usage: Callable[[ev.Usage], None] | None = None) -> str:
    """用小模型串流一次 prompt hook 的判斷；on_usage 給呼叫端記帳。"""
    messages = [{"role": "system", "content": PROMPT_HOOK_SYSTEM}, {"role": "user", "content": prompt}]
    parts: list[str] = []
    async for e in traced_judge(model, "hook_prompt").stream(messages, []):
        if isinstance(e, ev.TextDelta):
            parts.append(e.text)
        elif on_usage is not None and isinstance(e, ev.Usage):
            on_usage(e)
    return "".join(parts)


async def _run_prompt(manager: HookManager, spec: HookSpec, payload: dict) -> tuple[HookOutcome, int | None]:
    prompt = hook_prompt(str(spec.config["prompt"]), payload)
    if manager.prompt_runner is not None:
        reply = await _await_runner(manager.prompt_runner(prompt, payload), spec.timeout)
    elif manager.model is not None:
        reply = await asyncio.wait_for(ask_model(manager.model, prompt), spec.timeout)
    else:
        return HookOutcome(error="prompt hook 沒有可用的 prompt_runner 或 model，已略過"), None
    return _with_code(decision_outcome(spec.event, reply))


async def _run_agent(manager: HookManager, spec: HookSpec, payload: dict) -> tuple[HookOutcome, int | None]:
    if manager.agent_runner is None:
        return HookOutcome(error="agent hook 沒有設定 agent_runner，已略過"), None
    prompt = hook_prompt(str(spec.config["prompt"]), payload)
    reply = await _await_runner(manager.agent_runner(prompt, payload, _max_turns(spec.config)), spec.timeout)
    return _with_code(decision_outcome(spec.event, reply))


async def _run_http(manager: HookManager, spec: HookSpec, payload: dict) -> tuple[HookOutcome, int | None]:
    headers = {str(k): str(v) for k, v in (spec.config.get("headers") or {}).items()}
    try:
        async with httpx.AsyncClient(timeout=spec.timeout, transport=manager.http_transport) as client:
            resp = await client.post(str(spec.config["url"]), json=payload, headers=headers)
    except httpx.TimeoutException:
        return HookOutcome(error=f"逾時（{spec.timeout} 秒）"), None
    except httpx.HTTPError as e:
        return HookOutcome(error=f"HTTP 請求失敗：{type(e).__name__}: {e}"), None
    if not resp.is_success:
        return HookOutcome(error=f"HTTP {resp.status_code}：{resp.text.strip()[:200]}"), None
    return _with_code(parse_outcome(spec.event, 0, resp.text, ""))


EXECUTORS: dict[str, Executor] = {
    "python": _run_python,
    "command": HookManager._run_command,
    "prompt": _run_prompt,
    "agent": _run_agent,
    "http": _run_http,
}
