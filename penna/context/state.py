"""兩層狀態：會話層基礎設施單例 STATE，與極簡的反應式 UI store。

第一層 SessionState：整個行程共用、可直接改的會話資料（模型、端點、token、遙測計數）。
第二層 ReactiveStore：Zustand 風格的不可變 UI 狀態，set_state 換掉整個值並通知訂閱者。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Generic, TypeVar

T = TypeVar("T")

_COUNTER_FIELDS = ("turns", "tool_calls", "compactions", "hook_runs", "repetition_aborts")


@dataclass
class SessionState:
    """會話層基礎設施：可變、整個行程只有一份（見 STATE）。"""
    session_id: str = ""
    workdir: Path | None = None
    started_at: float = 0.0
    model: str = ""
    base_url: str = ""
    permission_mode: str = "default"
    language: str = ""
    show_thinking: bool = True
    temperature: float = 0.0
    max_turns: int = 0
    max_query_tokens: int = 0
    context_tokens: int = 0
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    turns: int = 0
    tool_calls: int = 0
    compactions: int = 0
    hook_runs: int = 0
    repetition_aborts: int = 0
    telemetry: dict[str, int] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

    def configure_from_config(self, cfg: Any, session_id: str = "") -> SessionState:
        """從 Config（或任何有同名屬性的物件）複製會話設定。"""
        if session_id:
            self.session_id = session_id
        if not self.started_at:
            self.started_at = time.time()
        workdir = getattr(cfg, "workdir", None)
        if workdir is not None:
            self.workdir = Path(workdir)
        self.permission_mode = str(getattr(cfg, "mode", self.permission_mode) or self.permission_mode)
        for name in ("model", "base_url", "language", "show_thinking", "temperature",
                     "max_turns", "max_query_tokens", "context_tokens"):
            if hasattr(cfg, name):
                setattr(self, name, getattr(cfg, name))
        return self

    def record_usage(self, input_tokens: int, output_tokens: int, cached_tokens: int = 0,
                     cost_usd: float = 0.0) -> None:
        self.input_tokens += max(0, int(input_tokens or 0))
        self.output_tokens += max(0, int(output_tokens or 0))
        self.cached_tokens += max(0, int(cached_tokens or 0))
        self.cost_usd += max(0.0, float(cost_usd or 0.0))

    def inc_telemetry(self, key: str, delta: int = 1) -> int:
        """累加遙測計數；key 是內建計數欄位（turns、tool_calls…）時一併更新該欄位。"""
        self.telemetry[key] = self.telemetry.get(key, 0) + delta
        if key in _COUNTER_FIELDS:
            setattr(self, key, getattr(self, key) + delta)
        return self.telemetry[key]

    def snapshot(self) -> dict[str, Any]:
        data = asdict(self)
        data["workdir"] = str(self.workdir) if self.workdir is not None else ""
        return data


STATE = SessionState()


def get_state() -> SessionState:
    return STATE


def reset_state() -> SessionState:
    """把單例就地恢復成預設值（保留物件身分，已拿到參照的模組不會失效）。"""
    fresh = SessionState()
    for f in fields(SessionState):
        setattr(STATE, f.name, getattr(fresh, f.name))
    return STATE


class ReactiveStore(Generic[T]):
    """Zustand 風格的最小 store：get_state / set_state / subscribe，值沒變就不通知。"""

    def __init__(self, initial: T):
        self._state = initial
        self._listeners: list[Callable[[T, T], None]] = []

    def get_state(self) -> T:
        return self._state

    def set_state(self, updater: T | Callable[[T], T]) -> T:
        prev = self._state
        nxt = updater(prev) if callable(updater) else updater
        if nxt is prev or nxt == prev:
            return prev
        self._state = nxt
        for listener in list(self._listeners):
            listener(nxt, prev)
        return nxt

    def subscribe(self, listener: Callable[[T, T], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)
        return unsubscribe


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
