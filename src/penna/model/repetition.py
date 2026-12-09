from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Iterator, Literal

Channel = Literal["thinking", "text", "tool_args"]
CHANNELS: tuple[Channel, ...] = ("thinking", "text", "tool_args")

_MIN_DISTINCT_CHARS = 5
_MIN_LINE_CHARS = 8
_MIN_UNIT_CHARS = 8
_RUNAWAY_SAMPLE_CHARS = 80
_CHANNELS_EXEMPT_FROM_RUNAWAY_CAP: tuple[Channel, ...] = ("tool_args",)

# A summary request has no runaway char cap: a long, honest summary is cut only by max_tokens. Set by
# `without_runaway_cap()`; a detector reads it when its stream starts, so the flag follows the task that reads the stream.
_NO_RUNAWAY_CAP: ContextVar[bool] = ContextVar("penna_no_runaway_cap", default=False)


@contextmanager
def without_runaway_cap() -> Iterator[None]:
    token = _NO_RUNAWAY_CAP.set(True)
    try:
        yield
    finally:
        _NO_RUNAWAY_CAP.reset(token)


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
        self._states: dict[str, _ChannelState] = {ch: _ChannelState() for ch in CHANNELS}
        self._no_runaway_cap = _NO_RUNAWAY_CAP.get()

    def feed(self, channel: Channel, delta: str) -> RepetitionAlert | None:
        if not self.config.enabled or not delta:
            return None
        state = self._states.get(channel)
        if state is None:
            raise ValueError(f"unknown repetition channel: {channel!r}")
        state.total_chars += len(delta)
        state.tail = (state.tail + delta)[-self._tail_cap:]

        return (self._check_lines(channel, state, delta)
                or self._check_phrase(channel, state)
                or self._check_runaway(channel, state))

    def _check_runaway(self, channel: Channel, state: _ChannelState) -> RepetitionAlert | None:
        limit = self.config.max_channel_chars
        if (not self._no_runaway_cap and channel not in _CHANNELS_EXEMPT_FROM_RUNAWAY_CAP and limit > 0 and state.total_chars > limit):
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
                continue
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
            unit = last[:(last + last).find(last, 1)]       # 最短的重複單位
            if (len(unit) < _MIN_UNIT_CHARS
                    or len({c for c in unit if not c.isspace()}) < _MIN_DISTINCT_CHARS):
                continue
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
