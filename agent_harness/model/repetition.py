"""邊緣／本機模型的重複輸出防護。

小模型常在串流中陷入迴圈：同一句話一直重複、同一行一直印、或思考內容無止盡變長。
`RepetitionDetector` 依頻道（thinking / text / tool_args）各自保留一段尾端緩衝，
每收到一段增量就檢查三種狀況：

a) 片語迴圈：尾端出現長度 >= min_pattern_chars 的片段連續重複 max_repeats 次
   （片段含換行時視為多行區塊，改用 max(max_repeats, max_line_repeats) 次，才不會比規則 b 更早觸發）。
b) 行迴圈：連續 max_line_repeats 行完全相同（去頭尾空白後長度 >= 8 且含英數字）。
c) 失控長度：thinking 或 text 頻道累積超過 max_channel_chars 字元。tool_args 不套用：
   一次寫入大檔（Write 的 content）本來就長，長度不代表失控；工具參數裡的真正迴圈仍由規則 a、b 抓。

只含空白或少數符號的片段（縮排、表格分隔線、`=====`）不算迴圈；最小重複單位短於 8 字元的
（`None, None, …`、`0x00, 0x00, …` 這類字面值清單）也不算片語迴圈，只由規則 c 兜底。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Channel = Literal["thinking", "text", "tool_args"]
CHANNELS: tuple[Channel, ...] = ("thinking", "text", "tool_args")

# 片段至少要有這麼多種非空白字元才算「有內容」的迴圈（排除 `----`、`0, 0, 0`、縮排）
_MIN_DISTINCT_CHARS = 5
# 行迴圈：去頭尾空白後至少這麼長才算非瑣碎行
_MIN_LINE_CHARS = 8
# 片語迴圈：最小重複單位至少這麼長才算片語，否則視為短 token 的字面值清單
_MIN_UNIT_CHARS = 8
# 失控長度警示時附帶的尾端片段長度（只供診斷）
_RUNAWAY_SAMPLE_CHARS = 80


@dataclass
class RepetitionConfig:
    enabled: bool = True
    window_chars: int = 240
    min_pattern_chars: int = 24
    max_repeats: int = 4
    max_line_repeats: int = 6
    max_channel_chars: int = 32000


@dataclass
class RepetitionAlert:
    channel: Channel
    pattern: str
    repeat_count: int
    reason: str


@dataclass
class _ChannelState:
    tail: str = ""
    total_chars: int = 0
    partial_line: str = ""
    last_line: str | None = None
    line_repeats: int = 0
    pending_escape: bool = False


def _is_meaningful(pattern: str) -> bool:
    return len({c for c in pattern if not c.isspace()}) >= _MIN_DISTINCT_CHARS


def _primitive_unit(s: str) -> str:
    """回傳 s 的最小重複單位（s 為 u*k 時回傳 u）。"""
    return s[:(s + s).find(s, 1)]


class RepetitionDetector:
    """有狀態的串流重複偵測器；每次 `OpenAIModel.stream()` 用一個新的實例。"""

    def __init__(self, config: RepetitionConfig | None = None) -> None:
        self.config = config or RepetitionConfig()
        cfg = self.config
        self._min_pattern = max(2, cfg.min_pattern_chars)
        self._window = max(self._min_pattern, cfg.window_chars)
        self._max_repeats = max(2, cfg.max_repeats)
        self._max_line_repeats = max(2, cfg.max_line_repeats)
        self._block_repeats = max(self._max_repeats, self._max_line_repeats)
        self._tail_cap = self._window * self._block_repeats
        self._states: dict[str, _ChannelState] = {}
        self.last_alert: RepetitionAlert | None = None
        self.reset()

    def reset(self) -> None:
        self._states = {ch: _ChannelState() for ch in CHANNELS}
        self.last_alert = None

    def feed(self, channel: Channel, delta: str) -> RepetitionAlert | None:
        """餵入一段增量；偵測到迴圈時回傳 `RepetitionAlert`，否則回傳 None。"""
        if not self.config.enabled or not delta:
            return None
        state = self._states.get(channel)
        if state is None:
            raise ValueError(f"unknown repetition channel: {channel!r}")
        state.total_chars += len(delta)
        state.tail = (state.tail + delta)[-self._tail_cap:]

        alert = (self._check_lines(channel, state, delta)
                 or self._check_phrase(channel, state)
                 or self._check_runaway(channel, state))
        if alert is not None:
            self.last_alert = alert
        return alert

    def _check_runaway(self, channel: Channel, state: _ChannelState) -> RepetitionAlert | None:
        limit = self.config.max_channel_chars
        if channel != "tool_args" and limit > 0 and state.total_chars > limit:
            return RepetitionAlert(channel=channel, pattern=state.tail[-_RUNAWAY_SAMPLE_CHARS:],
                                   repeat_count=0,
                                   reason=f"runaway: {state.total_chars} chars > {limit}")
        return None

    def _normalize_lines(self, channel: Channel, state: _ChannelState, delta: str) -> str:
        """tool_args 是 JSON 字串，換行是跳脫的 `\\n`；轉回真正的換行再切行。"""
        if channel != "tool_args":
            return delta
        if state.pending_escape:
            delta = "\\" + delta
            state.pending_escape = False
        trailing = len(delta) - len(delta.rstrip("\\"))
        if trailing % 2 == 1:
            state.pending_escape = True
            delta = delta[:-1]
        return delta.replace("\\\\", "\x00").replace("\\n", "\n").replace("\x00", "\\\\")

    def _check_lines(self, channel: Channel, state: _ChannelState, delta: str) -> RepetitionAlert | None:
        text = state.partial_line + self._normalize_lines(channel, state, delta)
        *complete, state.partial_line = text.split("\n")
        if len(state.partial_line) > self._tail_cap:
            state.partial_line = state.partial_line[-self._tail_cap:]
        for raw in complete:
            line = raw.strip()
            if not line:
                continue  # 空白行不打斷也不累計
            if len(line) < _MIN_LINE_CHARS or not any(c.isalnum() for c in line):
                state.last_line, state.line_repeats = None, 0
                continue
            if line == state.last_line:
                state.line_repeats += 1
            else:
                state.last_line, state.line_repeats = line, 1
            if state.line_repeats >= self._max_line_repeats:
                return RepetitionAlert(channel=channel, pattern=line, repeat_count=state.line_repeats,
                                       reason="line_loop")
        return None

    def _check_phrase(self, channel: Channel, state: _ChannelState) -> RepetitionAlert | None:
        buf = state.tail
        n = len(buf)
        for p in range(self._min_pattern, self._window + 1):
            if n < p * self._max_repeats:
                break
            if buf[-1] != buf[-1 - p] or buf[-2 * p:-p] != buf[-p:]:
                continue
            last = buf[-p:]
            unit = _primitive_unit(last)
            if len(unit) < _MIN_UNIT_CHARS or not _is_meaningful(unit):
                continue
            # last + last 涵蓋所有旋轉，避免 tool_args 的 `\n` 剛好被切在片段頭尾
            multi_line = "\n" in last or (channel == "tool_args" and "\\n" in last + last)
            need = self._block_repeats if multi_line else self._max_repeats
            if n < p * need or buf[-p * need:] != last * need:
                continue
            q = len(unit)
            count = 0
            while n >= q * (count + 1) and buf[n - q * (count + 1):n - q * count] == unit:
                count += 1
            return RepetitionAlert(channel=channel, pattern=unit, repeat_count=count,
                                   reason="block_loop" if multi_line else "phrase_loop")
        return None
