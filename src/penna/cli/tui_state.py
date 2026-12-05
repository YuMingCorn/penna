"""全螢幕介面的狀態：一份型別明確、不可變的 `AppState`，放在 `AppStateStore` 裡。

Renderer 依事件更新它，畫面（cli/screen.py）訂閱它：狀態真的變了才通知，所以相等的更新不會多畫一幀。
只有標準函式庫，任何啟動階段都能匯入。會話本身的資料不放在這裡：設定在 agent.config、服務在 agent.services、
每個 agent 自己的狀態與用量在 agent.scope。

只存事實，不存由時鐘算出來的值（已經過幾秒由畫的時候從 `request_started` 算），沒變的狀態才會和上一份相等。
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    import asyncio


@dataclass(frozen=True)
class Activity:
    """lead agent 現在在做什麼。計時不在這裡：已經過的秒數是整個請求的，換標籤不歸零（AppState.request_started）。"""
    label: str


@dataclass(frozen=True)
class RunningTool:
    id: str
    name: str
    agent: str
    progress: str = ""


@dataclass(frozen=True)
class Approval:
    """等使用者確認的工具呼叫。"""
    tool_call_id: str
    agent: str
    tool: str
    reason: str


CardState = Literal["running", "success", "error", "canceled"]
MAX_CARDS = 200   # 留在狀態裡的卡片數；再舊的畫面上還看得到，但不能再展開


@dataclass(frozen=True)
class ToolCard:
    """對話紀錄裡的一張工具卡片（一次工具呼叫）。id 是卡片自己的編號（畫面上那一塊的鍵），不是模型給的 tool_call_id：
    模型給的 id 不保證不重複。content 是要顯示的輸出全文（AskUser 是一行摘要）；is_diff 在結果到的時候就定好。"""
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
    """對話紀錄裡的一段思考。串流中只有字數（text 空、done=False）；結束時才帶全文，不在每個 delta 都複製整段字串。"""
    id: str
    chars: int = 0
    text: str = ""
    done: bool = False


Card = ToolCard | ThinkingCard


@dataclass(frozen=True)
class AppState:
    activity: Activity | None = None
    request_started: float | None = None   # 這次請求開始的時刻（time.monotonic()），請求結束清掉；活動列的已經過秒數從它算
    tools: tuple[RunningTool, ...] = ()
    approval: Approval | None = None
    unseen_output: bool = False   # 畫面捲在上面時有新輸出寫進來，還沒看到；由畫面寫入（捲回底部清掉），不屬於請求，idle 不動它
    cards: tuple[Card, ...] = ()  # 工具卡片與思考，依出現順序，最新的在最後，最多 MAX_CARDS 張；卡片是對話的一部分，idle 不動它們
    expanded: frozenset[str] = frozenset()   # 展開中的卡片 id


def put_card(card: Card) -> Callable[[AppState], AppState]:
    """新增或更新一張卡片（依 id）。新卡片接在最後；超過 MAX_CARDS 就丟掉最舊的，連同它的展開記號。"""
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
    """請求結束了還在執行中的工具卡片：結果不會再來（被中斷或出錯），標成已中斷。"""
    def running(c: Card) -> bool:
        return isinstance(c, ToolCard) and c.state == "running"

    if not any(running(c) for c in state.cards):
        return state
    return replace(state, cards=tuple(replace(c, state="canceled") if running(c) else c for c in state.cards))


def unseen(value: bool) -> Callable[[AppState], AppState]:
    """把 unseen_output 設成 value 的更新函式；值沒變時 store 不通知。"""
    return lambda state: replace(state, unseen_output=value)


def idle(state: AppState) -> AppState:
    """一次請求結束後：沒有在做的事、沒有請求計時、沒有執行中的工具、沒有等著的確認。對話裡的卡片留著。"""
    return replace(state, activity=None, request_started=None, tools=(), approval=None)


class AppStateStore:
    """放一份 AppState。`update` 算出的新狀態和現在的 `is` 或 `==` 就什麼都不做、不通知；否則存起來，通知唯一的 listener 一次。

    綁定事件迴圈之後，其他執行緒呼叫 `update` 會整個轉回迴圈執行緒執行，所以只有迴圈執行緒寫狀態，不需要鎖。"""

    def __init__(self, initial: AppState | None = None) -> None:
        self._state = initial if initial is not None else AppState()
        self._listener: Callable[[], None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread_id: int | None = None

    def get(self) -> AppState:
        return self._state

    def listen(self, fn: Callable[[], None] | None) -> None:
        """設定唯一的 listener（畫面的合併重繪要求，不要直接 invalidate）；傳 None 取消。"""
        self._listener = fn

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        """記住事件迴圈。要在迴圈所在的執行緒呼叫。"""
        self._loop = loop
        self._thread_id = threading.get_ident()

    def update(self, fn: Callable[[AppState], AppState]) -> AppState:
        """套用 `fn`，回傳套用後的狀態。從別的執行緒呼叫時是轉給迴圈執行緒排程，還沒套用，回傳的是現在的狀態。"""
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
