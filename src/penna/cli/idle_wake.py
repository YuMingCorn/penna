"""Idle REPL wakeup coordinator for background notices without overwriting drafts."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from penna.task.runner import NoticePriority

MAX_AUTO_WAKES = 5       # turns started by P3 notices alone, in a row, before the REPL waits for the user again
POLL_S = 0.25
_LineT = TypeVar("_LineT")


@dataclass
class IdleWake:
    """While the REPL waits for input, notices for the lead agent (background jobs, monitors, background subagents)
    start a turn by themselves. The turn's user message is only those notices. The wake waits while the user has
    typed text, and stops after MAX_AUTO_WAKES consecutive P3 wakes so a monitor and the model cannot feed each other
    forever. P2 SubagentQuestion / escalation wakes bypass the P3 auto-wake cap."""
    has_notices: Callable[[], bool]
    has_draft: Callable[[], bool]
    notify: Callable[[str], None]
    is_blocked: Callable[[], bool] | None = None
    notice_priority: Callable[[], NoticePriority | None] | None = None
    limit: int = MAX_AUTO_WAKES
    poll_s: float = POLL_S
    streak: int = 0
    capped: bool = False

    def _current_priority(self) -> NoticePriority | None:
        if self.notice_priority is not None:
            prio = self.notice_priority()
            if prio is not None:
                return prio
        if self.has_notices():
            return NoticePriority.P3_COMPLETION
        return None

    def ready(self) -> bool:
        prio = self._current_priority()
        if prio is None or self.has_draft():
            return False
        if self.is_blocked is not None and self.is_blocked():
            return False
        if prio <= NoticePriority.P2_QUESTION:
            return True
        if self.streak >= self.limit:
            if not self.capped:   # tell the user once; they keep the notices until they type something
                self.capped = True
                self.notify(f"· 已連續自動處理 {self.limit} 次背景通知，先不再自動開始：輸入任何訊息就會一併送給模型")
            return False
        return True

    async def next_line(self, next_prompt: Callable[[], Awaitable[_LineT]]) -> _LineT | None:
        """The user's next line, or None when notices woke the REPL first (P3 wakes count in `streak`). Input that is
        already queued wins over a wake."""
        task = asyncio.ensure_future(next_prompt())
        try:
            while True:
                await asyncio.wait({task}, timeout=self.poll_s)
                if task.done():
                    break
                if self.ready():
                    prio = self._current_priority()
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    if task.cancelled():
                        if prio is None or prio > NoticePriority.P2_QUESTION:
                            self.streak += 1
                        return None
                    break                  # a line arrived while cancelling: it wins
        finally:
            if not task.done():
                task.cancel()
        line = task.result()
        has_content = bool(line.strip()) if isinstance(line, str) else bool(getattr(line, "text", "").strip() or getattr(line, "attachments", ()))
        if has_content:                    # a real message: the next notices may wake the REPL again
            self.streak, self.capped = 0, False
        return line
