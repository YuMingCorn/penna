"""測試建立 agent 的唯一入口：生產程式的建構 API 改了，只改這裡。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, AsyncIterator, Iterable

from penna.context.session import Session
from penna.permission.engine import PermissionEngine
from penna.runtime import events as ev
from penna.runtime.hooks import outcome_from_json
from penna.runtime.loop import AgentContext, query
from penna.tools.base import Tool

# 測試裡的生命週期名稱 → 目前 hooks.py 的事件名稱
_EVENT_NAMES = {"after_tool": "PostToolUse", "before_tool": "PreToolUse", "on_stop": "Stop",
                "user_prompt_submit": "UserPromptSubmit"}


def make_agent(workdir: Path, model: Any, *, tools: Iterable[Tool] = (), mode: str = "default",
               max_turns: int | None = None, token_budget: int | None = None) -> AgentContext:
    ctx = AgentContext(workdir=workdir, model=model, permissions=PermissionEngine(workdir, mode=mode))
    ctx.tools.add(*tools)
    if max_turns is not None:
        ctx.max_turns = max_turns
    if token_budget is not None:
        ctx.compaction.max_query_tokens = token_budget
    return ctx


def add_hook(agent: AgentContext, event: str, reply: dict) -> None:
    """掛一個固定回覆（Claude Code hook JSON）的 Python hook。"""
    name = _EVENT_NAMES[event]
    agent.hooks.add(name, lambda payload: outcome_from_json(name, reply))


def run_query(prompt: str, agent: AgentContext, session: Session) -> AsyncIterator[ev.Event]:
    return query(prompt, ctx=agent, session=session)
