"""Permission mode constants and normalization (zero internal dependencies)."""

from __future__ import annotations

MODES = ("default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto")
MODE_ALIASES = {"bypass": "bypassPermissions"}
# 不經詢問就動手的模式。dontAsk 不在裡面：它把要問的一律拒絕，比會詢問的 default 更嚴，專案不能靠它放寬任何事
UNPROMPTED_MODES = ("bypassPermissions", "auto", "acceptEdits")


def never_asks(mode: str, deny_asks: bool = False) -> bool:
    """這個 agent 從不向使用者詢問：dontAsk，或上層是 dontAsk 而自己用了別的模式（plan 子 agent）。要問的一律拒絕。"""
    return deny_asks or mode == "dontAsk"


def normalize_mode(mode: str) -> str:
    mode = MODE_ALIASES.get(mode, mode)
    if mode not in MODES:
        raise ValueError(f"unknown permission mode {mode!r}; choose from {', '.join(MODES)}")
    return mode
