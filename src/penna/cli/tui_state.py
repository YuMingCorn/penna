from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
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


@dataclass(frozen=True)
class Approval:
    tool_call_id: str
    agent: str
    tool: str
    reason: str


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
    approval: Approval | None = None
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


def unseen(value: bool) -> Callable[[AppState], AppState]:
    return lambda state: replace(state, unseen_output=value)


def idle(state: AppState) -> AppState:
    return replace(state, activity=None, request_started=None, tools=(), approval=None)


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
