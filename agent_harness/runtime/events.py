"""Agent 迴圈對外輸出的事件。

每個事件都帶 `agent`（發出者名字），讓多個 agent 的事件可以匯流到同一個畫面。
`to_dict()` 給對話存檔用；串流增量（*Delta）不寫入存檔。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, ClassVar


@dataclass(kw_only=True)
class Event:
    agent: str = "lead"
    type: ClassVar[str] = "event"
    is_delta: ClassVar[bool] = False

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, **asdict(self)}


# ---- 模型輸出 ----------------------------------------------------------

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
    """伺服器回報的 token 用量（之後壓縮門檻以它為準）。"""
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    type: ClassVar[str] = "usage"


# ---- 工具與權限 --------------------------------------------------------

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
    suggestion: list[str] = field(default_factory=list)  # 選「一律允許」會新增的規則；空 = 不提供
    persist: bool = False      # 一律允許是否寫進 .agent/settings.local.json
    type: ClassVar[str] = "permission_request"


@dataclass(kw_only=True)
class PermissionDecision(Event):
    tool_call_id: str
    tool: str
    verdict: str          # allow | deny
    reason: str = ""
    source: str = ""      # rule | mode | user | hard_deny | non_interactive
    type: ClassVar[str] = "permission_decision"


@dataclass(kw_only=True)
class ToolResult(Event):
    tool_call_id: str
    name: str
    content: str
    is_error: bool = False
    type: ClassVar[str] = "tool_result"


# ---- 過程事件 ----------------------------------------------------------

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


# ---- 回合 --------------------------------------------------------------

@dataclass(kw_only=True)
class TurnStart(Event):
    turn: int
    type: ClassVar[str] = "turn_start"


@dataclass(kw_only=True)
class TurnEnd(Event):
    turn: int
    stop_reason: str      # tool_use | end_turn
    # 這一輪的 token 增量與耗時（伺服器沒回報時為 0，渲染會省略）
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
class Done(Event):
    """一次請求結束。stop_reason: end_turn | max_turns | token_budget | blocked | hook_stop | error | interrupted"""
    final_text: str
    stop_reason: str
    turns: int
    usage: dict = field(default_factory=dict)
    duration_s: float = 0.0     # 整次請求的耗時（給結束摘要）
    type: ClassVar[str] = "done"
