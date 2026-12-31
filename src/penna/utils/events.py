"""Typed runtime event dataclasses, activity registry protocol, and stream helpers."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict, dataclass, field
from typing import ClassVar, Literal, Protocol, overload

Channel = Literal["thinking", "text", "tool_args"]
CHANNELS: tuple[Channel, ...] = ("thinking", "text", "tool_args")


class EventDict(dict[str, object]):
    """Event payload dictionary with typed pop('type', ...) for downstream callers."""

    @overload
    def pop(self, key: Literal["type"], default: str = ..., /) -> str: ...
    @overload
    def pop(self, key: str, default: object = ..., /) -> object: ...

    def pop(self, key: str, *args: object) -> object:
        return super().pop(key, *args)


class ActivityRegistry(Protocol):
    def register_activity(
        self,
        activity_id: str,
        *,
        kind: str,
        model: str = ...,
        summary: str = ...,
        cancel_fn: Callable[[], None] | None = ...,
    ) -> str: ...

    def finish_activity(
        self,
        activity_id: str,
        *,
        status: str = ...,
        summary: str = ...,
    ) -> None: ...


@dataclass(slots=True)
class RepetitionAlert:
    channel: Channel
    pattern: str
    repeat_count: int
    reason: str



class _EventBase:
    """Non-slotted-rebuilt base so zero-arg super() in __init_subclass__ works on Python 3.11/3.12."""

    __slots__ = ()
    type: ClassVar[str] = "event"

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        cls.type = re.sub(r"(?<!^)(?=[A-Z])", "_", cls.__name__).lower()


@dataclass(kw_only=True, slots=True)
class Event(_EventBase):
    agent: str = "lead"
    is_delta: ClassVar[bool] = False

    def to_dict(self) -> EventDict:
        return EventDict({"type": self.type, **asdict(self)})


@dataclass(kw_only=True, slots=True)
class ThinkingDelta(Event):
    text: str
    omitted: bool = False
    is_delta: ClassVar[bool] = True


@dataclass(kw_only=True, slots=True)
class TextDelta(Event):
    text: str
    is_delta: ClassVar[bool] = True


@dataclass(kw_only=True, slots=True)
class ToolCallStart(Event):
    index: int
    id: str
    name: str
    extra_content: dict[str, object] | None = None
    is_delta: ClassVar[bool] = True


@dataclass(kw_only=True, slots=True)
class ToolCallArgsDelta(Event):
    index: int
    text: str
    is_delta: ClassVar[bool] = True


@dataclass(kw_only=True, slots=True)
class Usage(Event):
    """伺服器回報的 token 用量（之後壓縮門檻以它為準）。
    cached_tokens：prompt_tokens 裡從伺服器 KV cache 讀到的部分（OpenAI／vLLM 的 prompt_tokens_details.cached_tokens、
    llama.cpp 的 timings.cache_n）；伺服器沒回報就是 0。"""
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_tokens: int = 0


@dataclass(kw_only=True, slots=True)
class ToolCall(Event):
    id: str
    name: str
    args: dict[str, object]


@dataclass(kw_only=True, slots=True)
class PermissionRequest(Event):
    """需要使用者確認的工具呼叫。消費端接著會被 can_use_tool 回呼詢問。"""
    tool_call_id: str
    tool: str
    args: dict[str, object]
    reason: str
    suggestion: list[str] = field(default_factory=list)
    persist: bool = False
    source: str = ""          # 這個「要確認」的判定從哪來（Decision.source），例如 "memory"


@dataclass(kw_only=True, slots=True)
class PermissionDecision(Event):
    tool_call_id: str
    tool: str
    verdict: str
    reason: str = ""
    source: str = ""
    remember: bool = False
    rules: list[str] = field(default_factory=list)


@dataclass(kw_only=True, slots=True)
class QuestionOption:
    """AskUser 一個選項：label 是短標籤（回答時回傳的就是它），description 是一行說明（可以留空）。"""
    label: str
    description: str = ""


@dataclass(kw_only=True, slots=True)
class Question:
    """AskUser 的一個問題。header 是最多 12 個字的短標題（畫面上的分頁標籤，也是回答的名字）；
    options 是 0 到 4 個選項（沒有選項就是純文字題）；multi_select 表示可以勾選多個。使用者隨時也能自己打字回答。"""
    header: str
    question: str
    options: list[QuestionOption] = field(default_factory=list)
    multi_select: bool = False


@dataclass(kw_only=True, slots=True)
class QuestionAnswer:
    """一個問題的回答：selected 是選了哪些選項的 label，text 是使用者自己打的字（沒有就是 None），
    skipped 表示使用者略過了這一題（這時 selected 是空的、text 是 None）。"""
    header: str
    question: str
    selected: list[str] = field(default_factory=list)
    text: str | None = None
    skipped: bool = False


@dataclass(kw_only=True, slots=True)
class UserQuestion(Event):
    """模型用 AskUser 工具問使用者的問題（一次 1 到 4 題）。消費端（終端機或網頁）接著會被 agent.scope.ask_user 回呼取得答案：
    每題一個 QuestionAnswer。"""
    tool_call_id: str
    questions: list[Question]


@dataclass(kw_only=True, slots=True)
class ToolResult(Event):
    tool_call_id: str
    name: str
    content: str
    is_error: bool = False
    exit_code: int | None = None
    duration_s: float = 0.0
    output_path: str = ""


@dataclass(kw_only=True, slots=True)
class BackgroundJobDone(Event):
    job_id: str
    command: str
    exit_code: int | None


@dataclass(kw_only=True, slots=True)
class MonitorEvent(Event):
    """One notice from a Monitor tool job: new stdout lines, or (final) why the monitor ended."""
    job_id: str
    description: str
    lines: list[str]
    final: bool = False


@dataclass(kw_only=True, slots=True)
class Notice(Event):
    text: str


@dataclass(kw_only=True, slots=True)
class SteeringInjected(Event):
    text: str
    turn: int


@dataclass(kw_only=True, slots=True)
class InboxUpdated(Event):
    pending_count: int
    action: Literal["enqueued", "claimed", "acked", "released", "cancelled", "recovered"]
    seq: int = 0
    item_id: str = ""
    target_agent: str = "lead"
    is_delta: ClassVar[bool] = True


@dataclass(kw_only=True, slots=True)
class SubagentIdle(Event):
    name: str
    reason: Literal["turn_complete", "question", "waiting"] = "turn_complete"
    turns: int = 0
    wake_count: int = 0
    worktree_id: str = ""
    summary: str = ""


@dataclass(kw_only=True, slots=True)
class SubagentQuestion(Event):
    name: str
    question: str
    question_id: str = ""
    task_id: str = ""


@dataclass(kw_only=True, slots=True)
class BarrierRegistered(Event):
    barrier_id: str
    targets: tuple[str, ...]
    pending: tuple[str, ...] = ()


@dataclass(kw_only=True, slots=True)
class BarrierResolved(Event):
    barrier_id: str
    targets: tuple[str, ...]
    summary: str = ""
    cancelled: bool = False


@dataclass(kw_only=True, slots=True)
class CompactionStarted(Event):
    kind: Literal["clear", "summary", "swap"]
    reason: str
    tokens_before: int


@dataclass(kw_only=True, slots=True)
class CompactionDone(Event):
    kind: Literal["clear", "summary", "swap"]
    tokens_before: int
    tokens_after: int
    detail: str = ""


@dataclass(kw_only=True, slots=True)
class SidecarStarted(Event):
    """precompute 策略：背景開始寫摘要。snapshot = 摘要涵蓋的訊息數。"""
    snapshot: int
    tokens_before: int


@dataclass(kw_only=True, slots=True)
class SidecarReady(Event):
    snapshot: int
    seconds: float


@dataclass(kw_only=True, slots=True)
class SidecarFailed(Event):
    error: str


@dataclass(kw_only=True, slots=True)
class SidecarWaiting(Event):
    """到了換手點背景摘要還沒寫完：等它寫完再換。"""
    tokens_before: int


@dataclass(kw_only=True, slots=True)
class HookRan(Event):
    event: str
    name: str
    exit_code: int | None = 0
    blocked: bool = False
    reason: str = ""
    error: str = ""
    additional_context: str = ""
    duration_ms: int = 0


@dataclass(kw_only=True, slots=True)
class TaskChanged(Event):
    task_id: str
    subject: str
    status: str
    owner: str = ""
    action: Literal["created", "updated", "deleted"] = "updated"


@dataclass(kw_only=True, slots=True)
class SubagentSpawned(Event):
    name: str
    description: str
    model: str = ""             # 子 agent 用的模型名（逐字稿區塊標題用）
    background: bool = False
    label: str = ""             # 不含「(background task_N)」的乾淨描述；空字串時用 description
    title: str = ""             # 畫面上的名字（agent 類型，例如 general-purpose）；空字串時用 name
    tool_call_id: str = ""      # 對應的 Agent(action="spawn") tool_call_id（供就地合併卡片）


@dataclass(kw_only=True, slots=True)
class SubagentBackgrounded(Event):
    """將既有子 agent 卡片改標為背景執行的保留事件（供渲染器與 SDK 相容；ADR 0003 已移除 F4 / Ctrl+B 互動升級熱鍵）。"""
    name: str
    tool_call_id: str = ""


@dataclass(kw_only=True, slots=True)
class SubagentFinished(Event):
    name: str
    stop_reason: str
    turns: int
    result_preview: str = ""
    title: str = ""             # 畫面上的名字（agent 類型）；空字串時用 name
    description: str = ""
    tool_calls: int = 0
    duration_s: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    cost_usd: float | None = None
    model: str = ""
    background: bool = False
    stopped_jobs: list[str] = field(default_factory=list)   # 結束時被它停掉的背景 shell 任務 id


@dataclass(kw_only=True, slots=True)
class WorktreeCreated(Event):
    task_id: str
    path: str
    branch: str


@dataclass(kw_only=True, slots=True)
class WorktreeRemoved(Event):
    task_id: str
    path: str
    branch: str
    merged: bool = False


@dataclass(kw_only=True, slots=True)
class TurnStart(Event):
    turn: int


@dataclass(kw_only=True, slots=True)
class TurnEnd(Event):
    turn: int
    stop_reason: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tool_calls: int = 0
    duration_s: float = 0.0


@dataclass(kw_only=True, slots=True)
class Error(Event):
    message: str


@dataclass(kw_only=True, slots=True)
class ToolProgress(Event):
    """工具執行中的進度回報（ToolContext.report_progress 送出）；percent 是 0–100 或 None。不寫入存檔。"""
    tool_call_id: str
    name: str
    message: str
    percent: float | None = None
    is_delta: ClassVar[bool] = True


@dataclass(kw_only=True, slots=True)
class RepetitionWarning(Event):
    channel: str
    pattern: str
    repeat_count: int
    reason: str


@dataclass(kw_only=True, slots=True)
class MemorySelected(Event):
    """這次請求挑進上下文的記憶（至少一則才送）。memories 的每一項是 {scope, slug, name, path}：
    scope 是 project（這個 repo 的記憶）或 user（所有專案共用的記憶），
    slug 是相對那一層記憶資料夾的路徑（例如 feedback_testing.md）；
    candidates 是當時掃到的記憶總數；method 是怎麼挑的：model（模型挑，含模型明確回空清單）、
    keyword（沒有模型，或模型出錯、回覆無效時改用關鍵字評分）。"""
    memories: list[dict[str, str]]
    candidates: int
    method: Literal["model", "keyword"]


@dataclass(kw_only=True, slots=True)
class MemoryExtracted(Event):
    """Completed background or pre-compact memory extraction pass with mutated project topic paths."""
    created: tuple[str, ...] = ()
    updated: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    boundary: str = ""
    skipped_reason: str | None = None
    model: str = ""


@dataclass(kw_only=True, slots=True)
class MemoryConsolidated(Event):
    """Completed memory consolidation pass with mutated project topic paths."""
    updated: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    trigger: Literal["auto", "manual"] = "auto"
    model: str = ""


@dataclass(kw_only=True, slots=True)
class SkillLoaded(Event):
    """一次 Skill 載入。via：tool（模型呼叫 Skill 工具）或 slash（使用者打 /<skill 名稱>，
    這個事件在請求開始前寫進存檔，所以排在那次 request 紀錄之前）。source 是 Skill 所在那層（personal / project）。"""
    name: str
    source: str
    path: str
    via: Literal["tool", "slash"]


@dataclass(kw_only=True, slots=True)
class SettingChanged(Event):
    """使用者在 agent 迴圈之外改了會影響這次執行的東西：設定鍵、權限模式或權限規則清單。
    scope：user / project / local（寫進哪一層設定檔）、session（只有本次對話有效）；
    key：設定鍵、permission_mode，或 permissions.allow / permissions.deny（本次對話的規則清單）；
    old / new：改前改後的值（秘密欄位與網址密碼已遮掉）；source：誰改的（/mode、/config set、settings_panel、shift_tab …）。"""
    scope: str
    key: str
    old: object = None
    new: object = None
    source: str = ""


@dataclass(kw_only=True, slots=True)
class WorkspaceRewound(Event):
    checkpoint_id: int
    label: str
    tree_sha: str
    turn: int


@dataclass(kw_only=True, slots=True)
class ArtifactWritten(Event):
    """Emitted when the lead agent creates or updates a versioned session Artifact."""

    artifact_id: str
    title: str
    kind: str
    format: str
    version: int
    summary: str = ""
    size_bytes: int = 0
    review_state: str = "none"
    created: bool = True
    path: str = ""


@dataclass(kw_only=True, slots=True)
class ArtifactUpdated(Event):
    """Emitted when an Artifact's review state, deletion, or export metadata changes."""

    artifact_id: str
    title: str = ""
    kind: str = ""
    format: str = ""
    version: int = 1
    action: str = ""
    review_state: str = "none"
    review_note: str = ""
    export_path: str = ""


@dataclass(kw_only=True, slots=True)
class ModelRetry(Event):
    """模型連線或串流重試中的即時進度通知（attempt 是第幾次重試，delay_s 是等待秒數）。"""
    attempt: int
    max_attempts: int | None = None
    delay_s: float = 0.0
    reason: str = ""
    node: str = ""
    role: str = ""


@dataclass(kw_only=True, slots=True)
class StreamRestart(Event):
    """模型串流中途斷線，模型池要重新送出同一個請求（attempt 是第幾次重試，node 是接手的節點）：
    之前收到的這次回覆（文字、思考、工具呼叫）全部作廢，消費端要丟掉已經累積的部分。"""
    attempt: int
    node: str
    reason: str


@dataclass(kw_only=True, slots=True)
class StreamDone(Event):
    finish_reason: str = "stop"
    alert: RepetitionAlert | None = None
    is_delta: ClassVar[bool] = True


@dataclass(frozen=True, kw_only=True, slots=True)
class TerminalCompleted:
    kind: Literal["completed"] = "completed"
    stop_reason: Literal["end_turn"] = "end_turn"


@dataclass(frozen=True, kw_only=True, slots=True)
class TerminalInterrupted:
    kind: Literal["interrupted"] = "interrupted"
    stop_reason: Literal["interrupted"] = "interrupted"


@dataclass(frozen=True, kw_only=True, slots=True)
class TerminalTokenBudget:
    kind: Literal["token_budget"] = "token_budget"
    stop_reason: Literal["token_budget"] = "token_budget"
    used_tokens: int = 0
    budget_tokens: int = 0


@dataclass(frozen=True, kw_only=True, slots=True)
class TerminalHookStop:
    kind: Literal["hook_stop"] = "hook_stop"
    stop_reason: Literal["hook_stop"] = "hook_stop"
    reason: str = ""


@dataclass(frozen=True, kw_only=True, slots=True)
class TerminalMaxTurns:
    kind: Literal["max_turns"] = "max_turns"
    stop_reason: Literal["max_turns"] = "max_turns"
    max_turns: int = 0


@dataclass(frozen=True, kw_only=True, slots=True)
class TerminalStopBlocked:
    kind: Literal["stop_blocked"] = "stop_blocked"
    stop_reason: Literal["stop_blocked"] = "stop_blocked"
    reason: str = ""


@dataclass(frozen=True, kw_only=True, slots=True)
class TerminalError:
    kind: Literal["error"] = "error"
    stop_reason: Literal["error"] = "error"
    message: str = ""


Terminal = (TerminalCompleted | TerminalInterrupted | TerminalTokenBudget | TerminalHookStop
            | TerminalMaxTurns | TerminalStopBlocked | TerminalError)

def _int_kwarg(kwargs: dict[str, object], key: str) -> int:
    val = kwargs.get(key, 0)
    return val if isinstance(val, int) and not isinstance(val, bool) else 0


def _str_kwarg(kwargs: dict[str, object], key: str) -> str:
    val = kwargs.get(key, "")
    return str(val) if val is not None else ""


def make_terminal(stop_reason: str, **kwargs: object) -> Terminal:
    """依 stop_reason 建立對應的 Terminal；變體沒有的欄位會被忽略。
    不認得的 stop_reason 一律變成 TerminalError，message 註明原本的值。"""
    if stop_reason in ("end_turn", "completed"):
        return TerminalCompleted()
    if stop_reason == "interrupted":
        return TerminalInterrupted()
    if stop_reason == "token_budget":
        return TerminalTokenBudget(
            used_tokens=_int_kwarg(kwargs, "used_tokens"),
            budget_tokens=_int_kwarg(kwargs, "budget_tokens"),
        )
    if stop_reason == "hook_stop":
        return TerminalHookStop(reason=_str_kwarg(kwargs, "reason"))
    if stop_reason == "max_turns":
        return TerminalMaxTurns(max_turns=_int_kwarg(kwargs, "max_turns"))
    if stop_reason == "stop_blocked":
        return TerminalStopBlocked(reason=_str_kwarg(kwargs, "reason"))
    if stop_reason == "error":
        return TerminalError(message=_str_kwarg(kwargs, "message"))
    detail = kwargs.get("message") or kwargs.get("reason") or ""
    return TerminalError(message=f"unknown stop_reason {stop_reason!r}" + (f": {detail}" if detail else ""))


@dataclass(kw_only=True, slots=True)
class Done(Event):
    final_text: str
    stop_reason: str
    turns: int
    usage: dict[str, int] = field(default_factory=dict)
    duration_s: float = 0.0
    terminal: Terminal | None = None

    def __post_init__(self) -> None:
        if self.terminal is None:
            self.terminal = make_terminal(self.stop_reason)


async def stream_text(stream: AsyncIterator[Event], on_usage: Callable[[Usage], None] | None = None) -> str:
    parts: list[str] = []
    async for e in stream:
        if isinstance(e, TextDelta):
            parts.append(e.text)
        elif isinstance(e, StreamRestart):
            parts.clear()
        elif isinstance(e, Usage) and on_usage is not None:
            on_usage(e)
    return "".join(parts)
