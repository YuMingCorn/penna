from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    import asyncio


@dataclass(frozen=True)
class Activity:
    label: str


@dataclass(frozen=True)
class RunningTool:
    id: str
    name: str
    agent: str
    progress: str = ""


CardState = Literal["running", "success", "error", "canceled"]
MAX_CARDS = 200


@dataclass(frozen=True)
class ToolCard:
    id: str
    name: str
    agent: str
    args_summary: str
    state: CardState = "running"
    content: str = ""
    is_diff: bool = False
    progress: str = ""


@dataclass(frozen=True)
class ThinkingCard:
    id: str
    chars: int = 0
    text: str = ""
    done: bool = False


Card = ToolCard | ThinkingCard


@dataclass(frozen=True)
class AppState:
    activity: Activity | None = None
    request_started: float | None = None
    tools: tuple[RunningTool, ...] = ()
    unseen_output: bool = False
    cards: tuple[Card, ...] = ()
    expanded: frozenset[str] = frozenset()


def put_card(card: Card) -> Callable[[AppState], AppState]:
    def update(state: AppState) -> AppState:
        cards = state.cards
        at = next((i for i in range(len(cards) - 1, -1, -1) if cards[i].id == card.id), None)
        if at is not None:
            return replace(state, cards=(*cards[:at], card, *cards[at + 1:]))
        cards = (*cards, card)[-MAX_CARDS:]
        keep = {c.id for c in cards}
        expanded = state.expanded if state.expanded <= keep else state.expanded & keep
        return replace(state, cards=cards, expanded=expanded)
    return update


def toggle_expanded(card_id: str) -> Callable[[AppState], AppState]:
    return lambda state: replace(state, expanded=state.expanded ^ {card_id})


def cancel_running(state: AppState) -> AppState:
    def running(c: Card) -> bool:
        return isinstance(c, ToolCard) and c.state == "running"

    if not any(running(c) for c in state.cards):
        return state
    return replace(state, cards=tuple(replace(c, state="canceled") if running(c) else c for c in state.cards))


class Focus(Enum):
    """誰收按鍵。由上到下優先：上層存在時下層看不到按鍵。"""
    MODAL = "modal"                 # 面板（/model、/resume 等）
    SEARCH = "search"               # Ctrl-R 歷史搜尋
    APPROVAL = "approval"           # 權限確認、選單或文字提問
    AUTOCOMPLETE = "autocomplete"   # 補全選單開著
    RUNNING = "running"             # 請求執行中，輸入框可打字排隊
    COMPOSER = "composer"           # 閒置的輸入框


def focus_of(*, panel: bool, searching: bool, asking: bool, completing: bool, running: bool) -> Focus:
    if panel:
        return Focus.MODAL
    if searching:
        return Focus.SEARCH
    if asking:
        return Focus.APPROVAL
    if completing:
        return Focus.AUTOCOMPLETE
    return Focus.RUNNING if running else Focus.COMPOSER


def unseen(value: bool) -> Callable[[AppState], AppState]:
    return lambda state: replace(state, unseen_output=value)


def idle(state: AppState) -> AppState:
    return replace(state, activity=None, request_started=None, tools=())


class AppStateStore:
    def __init__(self, initial: AppState | None = None) -> None:
        self._state = initial if initial is not None else AppState()
        self._listener: Callable[[], None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread_id: int | None = None

    def get(self) -> AppState:
        return self._state

    def listen(self, fn: Callable[[], None] | None) -> None:
        self._listener = fn

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        self._thread_id = threading.get_ident()

    def update(self, fn: Callable[[AppState], AppState]) -> AppState:
        if self._loop is not None and threading.get_ident() != self._thread_id:
            try:
                self._loop.call_soon_threadsafe(self.update, fn)
            except RuntimeError:   # 事件迴圈已經關了
                pass
            return self._state
        prev = self._state
        nxt = fn(prev)
        if nxt is prev or nxt == prev:
            return prev
        self._state = nxt
        if self._listener is not None:
            self._listener()
        return nxt
