"""Agent 迴圈對外輸出的事件。

每個事件都帶 `agent`（發出者名字），讓多個 agent 的事件可以匯流到同一個畫面。
`to_dict()` 給對話存檔用；串流增量（*Delta）不寫入存檔。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any, Callable, ClassVar, Literal


@dataclass(kw_only=True)
class Event:
    agent: str = "lead"
    type: ClassVar[str] = "event"
    is_delta: ClassVar[bool] = False

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, **asdict(self)}


@dataclass(kw_only=True)
class ThinkingDelta(Event):
    """模型的思考內容（reasoning_content 或 <think> 區塊）。"""
    text: str
    type: ClassVar[str] = "thinking_delta"
    is_delta: ClassVar[bool] = True


@dataclass(kw_only=True)
class TextDelta(Event):
    text: str
    type: ClassVar[str] = "text_delta"
    is_delta: ClassVar[bool] = True


@dataclass(kw_only=True)
class ToolCallStart(Event):
    index: int
    id: str
    name: str
    extra_content: dict | None = None
    type: ClassVar[str] = "tool_call_start"
    is_delta: ClassVar[bool] = True


@dataclass(kw_only=True)
class ToolCallArgsDelta(Event):
    index: int
    text: str
    type: ClassVar[str] = "tool_call_args_delta"
    is_delta: ClassVar[bool] = True


@dataclass(kw_only=True)
class Usage(Event):
    """伺服器回報的 token 用量（之後壓縮門檻以它為準）。
    cached_tokens：prompt_tokens 裡從伺服器 KV cache 讀到的部分（OpenAI／vLLM 的 prompt_tokens_details.cached_tokens、
    llama.cpp 的 timings.cache_n）；伺服器沒回報就是 0。"""
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cached_tokens: int = 0
    type: ClassVar[str] = "usage"


@dataclass(kw_only=True)
class ToolCall(Event):
    """一個參數已完整解析的工具呼叫。"""
    id: str
    name: str
    args: dict
    type: ClassVar[str] = "tool_call"


@dataclass(kw_only=True)
class PermissionRequest(Event):
    """需要使用者確認的工具呼叫。消費端接著會被 can_use_tool 回呼詢問。"""
    tool_call_id: str
    tool: str
    args: dict
    reason: str
    suggestion: list[str] = field(default_factory=list)
    persist: bool = False
    type: ClassVar[str] = "permission_request"


@dataclass(kw_only=True)
class PermissionDecision(Event):
    """一次權限判定的結果。remember：使用者選了「一律允許」；rules：這次真正寫進引擎（與設定檔）的規則，
    引擎拒絕記住（受保護的檔案、管理員只允許自己的規則）時是空清單，所以 remember=True 而 rules=[] 就是「想記但沒記」。"""
    tool_call_id: str
    tool: str
    verdict: str
    reason: str = ""
    source: str = ""
    remember: bool = False
    rules: list[str] = field(default_factory=list)
    type: ClassVar[str] = "permission_decision"


@dataclass(kw_only=True)
class QuestionOption:
    """AskUser 一個選項：label 是短標籤（回答時回傳的就是它），description 是一行說明（可以留空）。"""
    label: str
    description: str = ""


@dataclass(kw_only=True)
class Question:
    """AskUser 的一個問題。header 是最多 12 個字的短標題（畫面上的分頁標籤，也是回答的名字）；
    options 是 0 到 4 個選項（沒有選項就是純文字題）；multi_select 表示可以勾選多個。使用者隨時也能自己打字回答。"""
    header: str
    question: str
    options: list[QuestionOption] = field(default_factory=list)
    multi_select: bool = False


@dataclass(kw_only=True)
class QuestionAnswer:
    """一個問題的回答：selected 是選了哪些選項的 label，text 是使用者自己打的字（沒有就是 None），
    skipped 表示使用者略過了這一題（這時 selected 是空的、text 是 None）。"""
    header: str
    question: str
    selected: list[str] = field(default_factory=list)
    text: str | None = None
    skipped: bool = False


@dataclass(kw_only=True)
class UserQuestion(Event):
    """模型用 AskUser 工具問使用者的問題（一次 1 到 4 題）。消費端（終端機或網頁）接著會被 ctx.ask_user 回呼取得答案：
    每題一個 QuestionAnswer。"""
    tool_call_id: str
    questions: list[Question]
    type: ClassVar[str] = "user_question"


@dataclass(kw_only=True)
class ToolResult(Event):
    tool_call_id: str
    name: str
    content: str                    # 模型看到的內容（可能已保留頭尾截短）
    is_error: bool = False
    exit_code: int | None = None
    duration_s: float = 0.0
    output_path: str = ""           # 完整原始輸出的 trace 檔案；沒有 trace 時為空
    type: ClassVar[str] = "tool_result"


@dataclass(kw_only=True)
class BackgroundJobDone(Event):
    job_id: str
    command: str
    exit_code: int | None
    type: ClassVar[str] = "background_job_done"


@dataclass(kw_only=True)
class Notice(Event):
    """其他 harness 過程訊息（例如格式錯誤的工具呼叫、達到輪數上限）。"""
    text: str
    type: ClassVar[str] = "notice"


@dataclass(kw_only=True)
class SteeringInjected(Event):
    """使用者在模型還在跑時打的字，在這一輪開始時注入成一句使用者訊息（turn = 注入後要跑的那一輪）。"""
    text: str
    turn: int
    type: ClassVar[str] = "steering_injected"


@dataclass(kw_only=True)
class CompactionStarted(Event):
    """開始壓縮上下文。kind: clear（清舊工具輸出）| summary（摘要）；reason: threshold | overflow"""
    kind: str
    reason: str
    tokens_before: int
    type: ClassVar[str] = "compaction_started"


@dataclass(kw_only=True)
class CompactionDone(Event):
    kind: str
    tokens_before: int
    tokens_after: int
    detail: str = ""
    type: ClassVar[str] = "compaction_done"


@dataclass(kw_only=True)
class HookRan(Event):
    """一個 hook 執行完畢。name 是指令或 Python 函式名稱。"""
    event: str
    name: str
    exit_code: int | None = 0
    blocked: bool = False
    reason: str = ""
    error: str = ""
    additional_context: str = ""
    duration_ms: int = 0
    type: ClassVar[str] = "hook_ran"


@dataclass(kw_only=True)
class TaskChanged(Event):
    """任務新增或改變。action: created | updated"""
    task_id: str
    subject: str
    status: str
    owner: str = ""
    action: str = "updated"
    type: ClassVar[str] = "task_changed"


@dataclass(kw_only=True)
class SubagentSpawned(Event):
    """agent 欄位是父 agent；name 是子 agent 的名字。"""
    name: str
    description: str
    type: ClassVar[str] = "subagent_spawned"


@dataclass(kw_only=True)
class SubagentFinished(Event):
    name: str
    stop_reason: str
    turns: int
    result_preview: str = ""
    type: ClassVar[str] = "subagent_finished"


@dataclass(kw_only=True)
class TeammateSpawned(Event):
    """agent 欄位是建立者（lead）；name 是新成員。"""
    name: str
    role: str
    plan_mode: bool = False
    type: ClassVar[str] = "teammate_spawned"


@dataclass(kw_only=True)
class MailDelivered(Event):
    """一封信放進收件者信箱（agent = 寄件者）。"""
    sender: str
    recipient: str
    kind: str = "message"
    preview: str = ""
    type: ClassVar[str] = "mail_delivered"


@dataclass(kw_only=True)
class MailReceived(Event):
    """收件者在回合開始時讀到信（agent = 收件者）。"""
    sender: str
    kind: str = "message"
    preview: str = ""
    type: ClassVar[str] = "mail_received"


@dataclass(kw_only=True)
class TeammateStopped(Event):
    name: str
    reason: str = ""
    type: ClassVar[str] = "teammate_stopped"


@dataclass(kw_only=True)
class WorktreeCreated(Event):
    task_id: str
    path: str
    branch: str
    type: ClassVar[str] = "worktree_created"


@dataclass(kw_only=True)
class WorktreeRemoved(Event):
    task_id: str
    path: str
    branch: str
    merged: bool = False
    type: ClassVar[str] = "worktree_removed"


@dataclass(kw_only=True)
class TurnStart(Event):
    turn: int
    type: ClassVar[str] = "turn_start"


@dataclass(kw_only=True)
class TurnEnd(Event):
    turn: int
    stop_reason: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    tool_calls: int = 0
    duration_s: float = 0.0
    type: ClassVar[str] = "turn_end"


@dataclass(kw_only=True)
class Error(Event):
    message: str
    type: ClassVar[str] = "error"


@dataclass(kw_only=True)
class ToolProgress(Event):
    """工具執行中的進度回報（ToolContext.report_progress 送出）；percent 是 0–100 或 None。不寫入存檔。"""
    tool_call_id: str
    name: str
    message: str
    percent: float | None = None
    type: ClassVar[str] = "tool_progress"
    is_delta: ClassVar[bool] = True


@dataclass(kw_only=True)
class RepetitionWarning(Event):
    """模型串流因重複迴圈或輸出過長被中止；欄位對應 model.repetition.RepetitionAlert。"""
    channel: str
    pattern: str
    repeat_count: int
    reason: str
    type: ClassVar[str] = "repetition_warning"


@dataclass(kw_only=True)
class MemorySelected(Event):
    """這次請求挑進上下文的記憶（至少一則才送）。memories 的每一項是 {scope, slug, name, path}，與 MemoryLoaded hook 相同；
    candidates 是當時掃到的記憶總數；method 是最後一步怎麼挑的：model（模型挑，含模型明確回空清單）、
    keyword（沒有模型，或模型出錯、回覆無效時改用關鍵字評分）、always_load（名額全被 always_load 佔滿，沒有評分這一步）。"""
    memories: list[dict[str, str]]
    candidates: int
    method: Literal["model", "keyword", "always_load"]
    type: ClassVar[str] = "memory_selected"


@dataclass(kw_only=True)
class SkillLoaded(Event):
    """一次 Skill 載入。via：tool（模型呼叫 Skill 工具）或 slash（使用者打 /<skill 名稱>，
    這個事件在請求開始前寫進存檔，所以排在那次 request 紀錄之前）。source 是 Skill 所在那層（personal / project）。"""
    name: str
    source: str
    path: str
    via: Literal["tool", "slash"]
    type: ClassVar[str] = "skill_loaded"


@dataclass(kw_only=True)
class SettingChanged(Event):
    """使用者在 agent 迴圈之外改了會影響這次執行的東西：設定鍵、權限模式或權限規則清單。
    scope：user / project / local（寫進哪一層設定檔）、session（只有本次對話有效）；
    key：設定鍵、permission_mode，或 permissions.allow / permissions.deny（本次對話的規則清單）；
    old / new：改前改後的值（秘密欄位與網址密碼已遮掉）；source：誰改的（/mode、/config set、settings_panel、shift_tab …）。"""
    scope: str
    key: str
    old: Any = None
    new: Any = None
    source: str = ""
    type: ClassVar[str] = "setting_changed"


@dataclass(kw_only=True)
class WorkspaceRewound(Event):
    """/rewind 把工作區檔案還原到某個檢查點（不動 git 歷史）。tree_sha 是快照的 git tree，turn 是拍快照時的輪次。"""
    checkpoint_id: int
    label: str
    tree_sha: str
    turn: int
    type: ClassVar[str] = "workspace_rewound"


@dataclass(kw_only=True)
class StreamDone(Event):
    """模型串流的結束標記。finish_reason=repetition_abort 時 alert 是 RepetitionAlert（可能為 None）。"""
    finish_reason: str = "stop"
    alert: Any = None
    type: ClassVar[str] = "stream_done"
    is_delta: ClassVar[bool] = True


# ---- 請求結束狀態（Terminal 判別聯集） --------------------------------------------

@dataclass(frozen=True, kw_only=True)
class TerminalCompleted:
    kind: Literal["completed"] = "completed"
    stop_reason: Literal["end_turn"] = "end_turn"


@dataclass(frozen=True, kw_only=True)
class TerminalInterrupted:
    kind: Literal["interrupted"] = "interrupted"
    stop_reason: Literal["interrupted"] = "interrupted"


@dataclass(frozen=True, kw_only=True)
class TerminalTokenBudget:
    kind: Literal["token_budget"] = "token_budget"
    stop_reason: Literal["token_budget"] = "token_budget"
    used_tokens: int = 0
    budget_tokens: int = 0


@dataclass(frozen=True, kw_only=True)
class TerminalHookStop:
    kind: Literal["hook_stop"] = "hook_stop"
    stop_reason: Literal["hook_stop"] = "hook_stop"
    reason: str = ""


@dataclass(frozen=True, kw_only=True)
class TerminalMaxTurns:
    kind: Literal["max_turns"] = "max_turns"
    stop_reason: Literal["max_turns"] = "max_turns"
    max_turns: int = 0


@dataclass(frozen=True, kw_only=True)
class TerminalBlocked:
    kind: Literal["blocked"] = "blocked"
    stop_reason: Literal["blocked"] = "blocked"
    reason: str = ""


@dataclass(frozen=True, kw_only=True)
class TerminalStopBlocked:
    """Stop hook（完成檢查）擋到 max_stop_continuations 次仍不放行：模型說完成了，但檢查沒過。"""
    kind: Literal["stop_blocked"] = "stop_blocked"
    stop_reason: Literal["stop_blocked"] = "stop_blocked"
    reason: str = ""


@dataclass(frozen=True, kw_only=True)
class TerminalError:
    kind: Literal["error"] = "error"
    stop_reason: Literal["error"] = "error"
    message: str = ""


Terminal = (TerminalCompleted | TerminalInterrupted | TerminalTokenBudget | TerminalHookStop
            | TerminalMaxTurns | TerminalBlocked | TerminalStopBlocked | TerminalError)

_TERMINALS: dict[str, type] = {
    "end_turn": TerminalCompleted, "completed": TerminalCompleted,
    "interrupted": TerminalInterrupted,
    "token_budget": TerminalTokenBudget,
    "hook_stop": TerminalHookStop,
    "max_turns": TerminalMaxTurns,
    "blocked": TerminalBlocked,
    "stop_blocked": TerminalStopBlocked,
    "error": TerminalError,
}


def make_terminal(stop_reason: str, **kwargs: Any) -> Terminal:
    """依 stop_reason 建立對應的 Terminal；變體沒有的欄位會被忽略。
    不認得的 stop_reason 一律變成 TerminalError，message 註明原本的值。"""
    cls = _TERMINALS.get(stop_reason)
    if cls is None:
        detail = kwargs.get("message") or kwargs.get("reason") or ""
        return TerminalError(message=f"unknown stop_reason {stop_reason!r}" + (f": {detail}" if detail else ""))
    allowed = {f.name for f in fields(cls)} - {"kind", "stop_reason"}
    return cls(**{k: v for k, v in kwargs.items() if k in allowed})


@dataclass(kw_only=True)
class Done(Event):
    """一次請求結束。stop_reason: end_turn | max_turns | token_budget | blocked | hook_stop | stop_blocked | error
    | interrupted
    terminal：對應的 Terminal 變體；沒給時依 stop_reason 自動建立（舊呼叫端不用改）。"""
    final_text: str
    stop_reason: str
    turns: int
    usage: dict = field(default_factory=dict)
    duration_s: float = 0.0
    terminal: Terminal | None = None
    type: ClassVar[str] = "done"

    def __post_init__(self) -> None:
        if self.terminal is None:
            self.terminal = make_terminal(self.stop_reason)


async def stream_text(stream: Any, on_usage: Callable[[Usage], None] | None = None) -> str:
    """把模型串流收成純文字；每個 Usage 事件交給 on_usage（含 cached_tokens），給呼叫端記帳。"""
    parts: list[str] = []
    async for e in stream:
        if isinstance(e, TextDelta):
            parts.append(e.text)
        elif isinstance(e, Usage) and on_usage is not None:
            on_usage(e)
    return "".join(parts)
