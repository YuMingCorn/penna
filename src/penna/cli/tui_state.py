"""Immutable TUI state models, focus ordering, card reducers, and state store."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    import asyncio


@dataclass(frozen=True, slots=True)
class Activity:
    label: str
    retry_until: float | None = None
    thinking_chars: int = 0
    thinking_started: float | None = None
    thinking_omitted: bool = False


@dataclass(frozen=True, slots=True)
class RunningTool:
    id: str
    name: str
    agent: str
    progress: str = ""
    started: float | None = None    # 這個工具呼叫開始的時間（與 request_started 同一個時鐘）


CardState = Literal["running", "success", "error", "canceled"]
MAX_CARDS = 200


@dataclass(frozen=True, slots=True)
class ToolMeta:
    output_mode: str = ""
    file_path: str = ""
    offset: int | None = None
    limit: int | None = None


@dataclass(frozen=True, slots=True)
class ToolCard:
    id: str
    name: str
    agent: str
    args_summary: str
    state: CardState = "running"
    content: str = ""
    is_diff: bool = False
    progress: str = ""
    duration_s: float | None = None   # 工具執行花的秒數；完成後才有
    spill_path: str = ""
    meta: ToolMeta | None = None
    coalesced: tuple[ToolCard, ...] = ()
    total_chars: int = 0
    total_lines: int = 0
    summary: str = ""
    coalesced_total: int = 0


@dataclass(frozen=True, slots=True)
class ThinkingCard:
    id: str
    chars: int = 0
    text: str = ""
    done: bool = False
    duration_s: float = 0.0
    omitted: bool = False


AgentState = Literal["running", "done", "failed", "stopped"]


@dataclass(frozen=True, slots=True)
class AgentCard:
    """逐字稿裡一個子 agent 的區塊：兩行標題＋狀態；它的工具卡收在 children，Ctrl+O 才展開。"""
    id: str
    name: str
    description: str = ""
    model: str = ""
    background: bool = False
    title: str = ""                  # 畫面上的名字（agent 類型）；空字串時用 name
    status: AgentState = "running"
    activity: str = ""               # 例如「執行 Read」「等待確認 Bash」
    summary: str = ""                # 結束後的「完成（12 次工具 · 34.5k tokens · 1m 3s）」括號內文字
    label: str = ""                  # 結束狀態的字（完成、已中斷…）
    result: str = ""                 # 結束時的完整報告文字，展開才看得到
    children: tuple[ToolCard, ...] = ()
    compaction_note: str = ""        # 折疊在卡片狀態列裡的子代理壓縮狀態
    meta_note: str = ""              # 附加資訊（[note: ...] / worktree=... 等）
    spill_path: str = ""             # 完整報告超過展開上限時的暫存檔路徑（供 /pager 檢視）
    result_total_chars: int = 0
    result_total_lines: int = 0


@dataclass(frozen=True, slots=True)
class ArtifactCard:
    """Inline Transcript Card emitted when a session Artifact is created or updated."""

    id: str
    artifact_id: str
    title: str
    kind: str
    format: str
    version: int
    summary: str = ""
    size_bytes: int = 0
    review_state: str = "none"
    created: bool = True
    expanded: bool = False


Card = ToolCard | ThinkingCard | AgentCard | ArtifactCard


@dataclass(frozen=True, slots=True)
class AppState:
    activity: Activity | None = None
    request_started: float | None = None
    tools: tuple[RunningTool, ...] = ()
    unseen_output: bool = False
    cards: tuple[Card, ...] = ()
    expand_all: bool = False        # Ctrl+O：全部可展開的卡片一起展開（之後的新卡片也是），再按一次全部收合
    pending_approvals: int = 0      # 背景子代理等待核准的請求數（輸入框有草稿時暫不搶焦點）


def put_card(card: Card) -> Callable[[AppState], AppState]:
    def update(state: AppState) -> AppState:
        cards = state.cards
        at = next((i for i in range(len(cards) - 1, -1, -1) if cards[i].id == card.id), None)
        if at is not None:
            return replace(state, cards=(*cards[:at], card, *cards[at + 1:]))
        return replace(state, cards=(*cards, card)[-MAX_CARDS:])
    return update


def toggle_expand_all(state: AppState) -> AppState:
    return replace(state, expand_all=not state.expand_all)


def cancel_running(state: AppState) -> AppState:
    def running(c: Card) -> bool:
        return isinstance(c, ToolCard) and c.state == "running"

    def orphan(c: Card) -> bool:
        return isinstance(c, AgentCard) and c.status == "running" and not c.background

    def fix(c: Card) -> Card:
        if isinstance(c, AgentCard) and orphan(c):     # 前景子 agent 被中斷：不會再有結束事件
            kids = tuple(replace(k, state="canceled") if running(k) else k for k in c.children)
            return replace(c, status="stopped", activity="", label="已中斷", children=kids)
        if isinstance(c, ToolCard) and running(c):
            subs = tuple(replace(s, state="canceled") if running(s) else s for s in c.coalesced) if c.coalesced else ()
            return replace(c, state="canceled", coalesced=subs)
        return c

    if not any(running(c) or orphan(c) for c in state.cards):
        return state
    return replace(state, cards=tuple(fix(c) for c in state.cards))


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


def set_pending_approvals(count: int) -> Callable[[AppState], AppState]:
    clamped = max(0, int(count))
    return lambda state: replace(state, pending_approvals=clamped)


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


@dataclass(slots=True)
class Choice:
    key: str
    label: str
    description: str = ""
    value: str | None = None

    def resolved_value(self) -> str:
        return self.key if self.value is None else self.value
