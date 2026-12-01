"""agent_harness：仿 Claude Code 的本地 coding agent。

核心是 `query()`：一個 async generator，把一次使用者請求跑成一條事件流。
設計見 docs/design.md，詞彙見 CONTEXT.md。
"""

__version__ = "0.8.0"

from .runtime.events import Event
from .runtime.loop import AgentContext, PermissionResult, query

__all__ = ["__version__", "AgentContext", "Event", "PermissionResult", "query"]
