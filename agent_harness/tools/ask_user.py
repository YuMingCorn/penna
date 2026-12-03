"""AskUser：模型向使用者提一個只有使用者能決定的問題，等答案再繼續。

問題以 UserQuestion 事件送出（進對話存檔、trace、stream-json 與網頁），答案由 AgentContext.ask_user 回呼取得：
終端機與網頁各自提供；沒有回呼（-p 單次執行、評審與背景子 agent）時立刻回傳「沒有使用者可以回答」，不會卡住。
問使用者不需要權限（deny 規則仍有效）；不是唯讀工具，所以執行器不會在串流中提早平行啟動它。
"""

from __future__ import annotations

from ..runtime import events as ev
from .base import Tool, ToolContext, ToolOutput, obj

MAX_OPTIONS = 4
NO_USER = ("沒有使用者可以回答這個問題（non-interactive run: no user is available to answer). "
           "Continue with your best judgment and state the assumption you made in your final reply.")
NO_ANSWER = ("The user did not answer (cancelled, skipped, or no response). "
             "Continue with your best judgment and state the assumption you made in your final reply.")


def _options(raw) -> list[str] | str:
    """驗證 options：回傳選項清單，或錯誤訊息（字串）。"""
    if raw is None:
        return []
    if not isinstance(raw, list):
        return "options must be a list of strings"
    options = [o.strip() for o in raw if isinstance(o, str) and o.strip()]
    if len(options) != len(raw):
        return "every option must be a non-empty string"
    if len(options) > MAX_OPTIONS:
        return f"at most {MAX_OPTIONS} options are allowed (got {len(options)})"
    return options


async def _run(args: dict, ctx: ToolContext) -> ToolOutput:
    question = str(args.get("question") or "").strip()
    if not question:
        return ToolOutput("Error: question is required", True)
    options = _options(args.get("options"))
    if isinstance(options, str):
        return ToolOutput(f"Error: {options}", True)
    event = ev.UserQuestion(tool_call_id=ctx.tool_call_id, question=question, options=options)
    ctx.send(event)
    ask = getattr(ctx.agent, "ask_user", None)
    if ask is None:
        return ToolOutput(NO_USER)
    answer = await ask(event)
    if answer is None or not answer.strip():
        return ToolOutput(NO_ANSWER)
    return ToolOutput(answer)


def ask_user_tools() -> list[Tool]:
    return [Tool(
        "AskUser",
        "Ask the user a question and wait for the answer. Use it only when a decision is genuinely the user's "
        "(a preference, or a fact only they know) and the files cannot settle it; never use it to ask permission "
        "for a tool call, which is handled separately.",
        obj({
            "question": {"type": "string", "description": "One clear question for the user"},
            "options": {"type": "array", "items": {"type": "string"},
                        "description": f"Optional, up to {MAX_OPTIONS} short choices; the user can also type "
                                       "their own answer"},
        }, ["question"]),
        _run, kind="other", read_only=False, auto_allow=True)]
