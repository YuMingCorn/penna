"""極簡的反應式 UI store：Zustand 風格的不可變 UI 狀態，set_state 換掉整個值。

會話本身的資料不放在這裡：設定在 agent.config、服務在 agent.services、每個 agent 自己的狀態與用量在 agent.scope。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Generic, TypeVar

T = TypeVar("T")


class ReactiveStore(Generic[T]):
    """Zustand 風格的最小 store：get_state / set_state，值沒變就回傳原物件。"""

    def __init__(self, initial: T):
        self._state = initial

    def get_state(self) -> T:
        return self._state

    def set_state(self, updater: T | Callable[[T], T]) -> T:
        prev = self._state
        nxt = updater(prev) if callable(updater) else updater
        if nxt is prev or nxt == prev:
            return prev
        self._state = nxt
        return nxt


@dataclass(frozen=True)
class UIState:
    """終端機 UI 的不可變快照；更新時用 dataclasses.replace 產生新值。"""
    messages: tuple[dict[str, Any], ...] = ()
    input_mode: str = "normal"
    pending_approval: dict[str, Any] | None = None
    progress: dict[str, str] = field(default_factory=dict)
    status_text: str = ""
    is_streaming: bool = False
    active_tools: tuple[str, ...] = ()


def create_ui_store(initial: UIState | None = None) -> ReactiveStore[UIState]:
    return ReactiveStore(initial if initial is not None else UIState())


def update_ui(store: ReactiveStore[UIState], **changes: Any) -> UIState:
    """便利函式：store.set_state(lambda s: replace(s, **changes))。"""
    return store.set_state(lambda s: replace(s, **changes))
