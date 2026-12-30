"""Streaming repetition and runaway generation detector across output channels."""

from __future__ import annotations

from dataclasses import dataclass, replace

from penna.utils.events import CHANNELS, Channel, RepetitionAlert
from penna.utils.stream_flags import NO_RUNAWAY_CAP

DEFAULT_MAX_CHANNEL_CHARS = 32_000
DEFAULT_THINKING_EFFORT_MAX_CHARS = 96_000
THINKING_EFFORT_MAX_CHARS: dict[str, int] = {
    "none": 32_000,
    "minimal": 32_000,
    "low": 48_000,
    "medium": 96_000,
    "high": 160_000,
    "xhigh": 256_000,
    "max": 256_000,
}

_MIN_DISTINCT_CHARS = 5
_MIN_LINE_CHARS = 8
_MIN_UNIT_CHARS = 8
_RUNAWAY_SAMPLE_CHARS = 80
_CHANNELS_EXEMPT_FROM_RUNAWAY_CAP: tuple[Channel, ...] = ("tool_args",)


@dataclass
class RepetitionConfig:
    enabled: bool = True
    window_chars: int = 240
    min_pattern_chars: int = 24
    max_repeats: int = 4
    max_line_repeats: int = 6
    max_channel_chars: int = DEFAULT_MAX_CHANNEL_CHARS
    thinking_max_chars: int | None = None

    def limit_for_channel(self, channel: str) -> int:
        if channel == "thinking" and self.thinking_max_chars is not None:
            return self.thinking_max_chars
        return self.max_channel_chars

    def for_request(
        self,
        *,
        effort: str | None = None,
        max_tokens: int | None = None,
        window_tokens: int | None = None,
    ) -> RepetitionConfig:
        """Return a per-request config with thinking runaway cap scaled by reasoning effort."""
        if (
            self.max_channel_chars <= 0
            or self.thinking_max_chars is not None
            or self.max_channel_chars != DEFAULT_MAX_CHANNEL_CHARS
        ):
            return self
        key = (effort or "").strip().lower()
        cap = THINKING_EFFORT_MAX_CHARS.get(key, DEFAULT_THINKING_EFFORT_MAX_CHARS)
        if max_tokens is not None and max_tokens > 0:
            cap = min(cap, max(self.max_channel_chars, max_tokens * 4))
        if window_tokens is not None and window_tokens > 0:
            cap = min(cap, max(self.max_channel_chars, window_tokens * 4))
        return replace(self, thinking_max_chars=cap)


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
        self._tail_trim_at = self._tail_cap * 2
        self._min_phrase_len = self._min_pattern * self._max_repeats
        self._states: dict[str, _ChannelState] = {ch: _ChannelState() for ch in CHANNELS}
        self._no_runaway_cap = NO_RUNAWAY_CAP.get()

    def feed(self, channel: Channel, delta: str) -> RepetitionAlert | None:
        if not self.config.enabled or not delta:
            return None
        state = self._states.get(channel)
        if state is None:
            raise ValueError(f"unknown repetition channel: {channel!r}")
        state.total_chars += len(delta)
        state.tail += delta
        tail_len = len(state.tail)
        if tail_len > self._tail_trim_at:
            state.tail = state.tail[-self._tail_cap:]
            tail_len = self._tail_cap

        if channel != "tool_args" and "\n" not in delta:
            state.partial_line += delta
            if len(state.partial_line) > self._tail_trim_at:
                state.partial_line = state.partial_line[-self._tail_cap:]
            if tail_len >= self._min_phrase_len:
                alert = self._check_phrase(channel, state)
                if alert is not None:
                    return alert
            return self._check_runaway(channel, state)

        return (self._check_lines(channel, state, delta)
                or self._check_phrase(channel, state)
                or self._check_runaway(channel, state))

    def _check_runaway(self, channel: Channel, state: _ChannelState) -> RepetitionAlert | None:
        limit = self.config.limit_for_channel(channel)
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
        if channel != "tool_args":
            if "\n" not in delta:
                partial = state.partial_line + delta
                if len(partial) > self._tail_trim_at:
                    partial = partial[-self._tail_cap:]
                state.partial_line = partial
                return None
            norm = delta
        else:
            norm = self._normalize_lines(channel, state, delta)
            if "\n" not in norm:
                partial = state.partial_line + norm
                if len(partial) > self._tail_trim_at:
                    partial = partial[-self._tail_cap:]
                state.partial_line = partial
                return None
        text = state.partial_line + norm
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
        m = self._min_pattern
        max_p = min(self._window, n // self._max_repeats)
        if max_p < m:
            return None
        needle = buf[n - m:]
        start = n - m - max_p
        search_end = n - m
        while (pos := buf.rfind(needle, start, search_end)) != -1:
            p = n - m - pos
            search_end = pos + m - 1
            last = buf[-p:]
            if buf[-2 * p:-p] != last:
                continue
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
