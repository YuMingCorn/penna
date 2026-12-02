"""agent_harness：仿 Claude Code 的本地 coding agent。

核心是 `query()`：一個 async generator，把一次使用者請求跑成一條事件流。
公開名稱用到才匯入：`giga --version` 這類指令不必載入整個 agent 迴圈。
"""

__version__ = "0.10.0"

__all__ = ["__version__", "AgentContext", "Event", "PermissionResult", "query"]

_LAZY = {"Event": "runtime.events", "AgentContext": "runtime.loop", "PermissionResult": "runtime.loop",
         "query": "runtime.loop"}


def __getattr__(name: str):
    if name not in _LAZY:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    return getattr(import_module(f".{_LAZY[name]}", __name__), name)
