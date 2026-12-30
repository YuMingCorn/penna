"""Tests for effort-scaled thinking runaway limits in RepetitionConfig and stream wiring."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx
import pytest

from penna.model.client import REPETITION_ABORT, OpenAIModel
from penna.model.providers.base import ProviderModel
from penna.model.repetition import (
    DEFAULT_MAX_CHANNEL_CHARS,
    DEFAULT_THINKING_EFFORT_MAX_CHARS,
    THINKING_EFFORT_MAX_CHARS,
    RepetitionConfig,
    RepetitionDetector,
)
from penna.model.sampling import Sampling
from penna.utils.events import Event, Notice, StreamDone, TextDelta, ThinkingDelta


def _unique_text(total_chars: int, *, single_line: bool = False) -> str:
    """Generate deterministic non-repeating text of exact length."""
    parts: list[str] = []
    written = 0
    idx = 0
    sep = " " if single_line else "\n"
    while written < total_chars:
        token = f"step-{idx:06x}-{(idx * 2654435761) & 0xFFFFFFFF:08x}{sep}"
        parts.append(token)
        written += len(token)
        idx += 1
    return "".join(parts)[:total_chars]


def _feed_chunks(detector: RepetitionDetector, channel: str, text: str, chunk_size: int = 4096) -> object:
    ch = channel
    assert ch in ("thinking", "text", "tool_args")
    for i in range(0, len(text), chunk_size):
        alert = detector.feed(ch, text[i:i + chunk_size])
        if alert is not None:
            return alert
    return None


@pytest.mark.parametrize(
    ("effort", "expected"),
    [
        ("none", 32_000),
        ("minimal", 32_000),
        ("low", 48_000),
        ("medium", 96_000),
        (None, DEFAULT_THINKING_EFFORT_MAX_CHARS),
        ("high", 160_000),
        ("xhigh", 256_000),
        ("max", 256_000),
        (" HIGH ", 160_000),
        ("unknown-level", DEFAULT_THINKING_EFFORT_MAX_CHARS),
    ],
)
def test_for_request_scales_thinking_cap_by_effort(effort: str | None, expected: int) -> None:
    base = RepetitionConfig()
    scaled = base.for_request(effort=effort)
    assert scaled.limit_for_channel("thinking") == expected
    assert scaled.limit_for_channel("text") == DEFAULT_MAX_CHANNEL_CHARS
    assert scaled.limit_for_channel("tool_args") == DEFAULT_MAX_CHANNEL_CHARS
    assert THINKING_EFFORT_MAX_CHARS.get("medium") == DEFAULT_THINKING_EFFORT_MAX_CHARS


def test_text_stays_at_32k_and_tool_args_exempt_while_thinking_scales() -> None:
    cfg = RepetitionConfig().for_request(effort="high")
    assert cfg.limit_for_channel("thinking") == 160_000
    assert cfg.limit_for_channel("text") == 32_000

    # 40k non-repeating chars passes on thinking under high effort.
    det_thinking = RepetitionDetector(cfg)
    assert _feed_chunks(det_thinking, "thinking", _unique_text(40_000)) is None

    # Exceeding 160k triggers runaway on thinking with the scaled limit in reason.
    det_thinking_over = RepetitionDetector(cfg)
    alert_thinking = _feed_chunks(det_thinking_over, "thinking", _unique_text(160_500))
    assert alert_thinking is not None
    assert "runaway:" in alert_thinking.reason
    assert "> 160000" in alert_thinking.reason

    # Single-line (no newline) path also respects scaled limit on thinking.
    det_single_line = RepetitionDetector(cfg)
    assert _feed_chunks(det_single_line, "thinking", _unique_text(40_000, single_line=True)) is None

    # text channel remains capped at 32k even under high effort.
    det_text = RepetitionDetector(cfg)
    alert_text = _feed_chunks(det_text, "text", _unique_text(33_000))
    assert alert_text is not None
    assert "runaway:" in alert_text.reason
    assert "> 32000" in alert_text.reason

    # tool_args remains exempt from the runaway char cap.
    det_args = RepetitionDetector(cfg)
    assert _feed_chunks(det_args, "tool_args", _unique_text(40_000, single_line=True)) is None


def test_for_request_preserves_custom_and_disabled_overrides() -> None:
    custom = RepetitionConfig(max_channel_chars=50_000)
    assert custom.for_request(effort="high") is custom
    assert custom.limit_for_channel("thinking") == 50_000

    disabled = RepetitionConfig(max_channel_chars=0)
    assert disabled.for_request(effort="high") is disabled
    assert disabled.limit_for_channel("thinking") == 0

    explicit_thinking = RepetitionConfig(thinking_max_chars=40_000)
    assert explicit_thinking.for_request(effort="xhigh") is explicit_thinking
    assert explicit_thinking.limit_for_channel("thinking") == 40_000


def test_for_request_clamps_to_max_tokens_and_window_with_32k_floor() -> None:
    base = RepetitionConfig()

    # max_tokens * 4 clamps high (160k) -> 60k
    clamped_max = base.for_request(effort="high", max_tokens=15_000)
    assert clamped_max.limit_for_channel("thinking") == 60_000

    # window_tokens * 4 clamps medium (96k) -> 40k
    clamped_win = base.for_request(effort="medium", window_tokens=10_000)
    assert clamped_win.limit_for_channel("thinking") == 40_000

    # Tighter of max_tokens and window_tokens wins
    clamped_both = base.for_request(effort="xhigh", max_tokens=20_000, window_tokens=12_000)
    assert clamped_both.limit_for_channel("thinking") == 48_000

    # Never drops below 32k base
    floor_max = base.for_request(effort="high", max_tokens=1_000, window_tokens=2_000)
    assert floor_max.limit_for_channel("thinking") == 32_000

    # Non-positive max_tokens / window_tokens are ignored
    ignored = base.for_request(effort="high", max_tokens=0, window_tokens=-1)
    assert ignored.limit_for_channel("thinking") == 160_000


def test_line_and_block_loops_still_fire_on_thinking_below_cap() -> None:
    cfg = RepetitionConfig().for_request(effort="xhigh")
    assert cfg.limit_for_channel("thinking") == 256_000

    det_line = RepetitionDetector(cfg)
    line = "Checking the exact boundary invariant for step 42.\n"
    alert_line = None
    for _ in range(10):
        alert_line = det_line.feed("thinking", line)
        if alert_line is not None:
            break
    assert alert_line is not None
    assert alert_line.reason == "line_loop"

    det_block = RepetitionDetector(cfg)
    block = "First unique line in block alpha.\nSecond unique line in block beta.\n"
    alert_block = None
    for _ in range(8):
        alert_block = det_block.feed("thinking", block)
        if alert_block is not None:
            break
    assert alert_block is not None
    assert alert_block.reason == "block_loop"


def _sse_bytes(chunks: list[dict[str, object] | str]) -> bytes:
    lines: list[str] = []
    for item in chunks:
        payload = item if isinstance(item, str) else json.dumps(item)
        lines.append(f"data: {payload}\n\n")
    return "".join(lines).encode("utf-8")


@pytest.mark.asyncio
async def test_openai_model_stream_scales_thinking_cap_and_caps_text() -> None:
    thinking_text = _unique_text(40_000)
    thinking_chunks: list[dict[str, object] | str] = [
        {"choices": [{"delta": {"reasoning_content": thinking_text[i:i + 4000]}}]}
        for i in range(0, len(thinking_text), 4000)
    ]
    thinking_chunks.extend([
        {"choices": [{"delta": {"content": "done"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        "[DONE]",
    ])

    text_body = _unique_text(40_000)
    text_chunks: list[dict[str, object] | str] = [
        {"choices": [{"delta": {"content": text_body[i:i + 4000]}}]}
        for i in range(0, len(text_body), 4000)
    ]
    text_chunks.extend([
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        "[DONE]",
    ])

    call_idx = 0
    payloads = [_sse_bytes(thinking_chunks), _sse_bytes(text_chunks)]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        body = payloads[call_idx]
        call_idx += 1
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    model = OpenAIModel(
        base_url="http://model.test/v1",
        api_key="sk-test",
        model="m",
        inline_tool_calls=False,
        transport=httpx.MockTransport(handler),
    )
    try:
        ev_thinking = [
            e async for e in model.stream(
                [{"role": "user", "content": "hi"}],
                [],
                sampling=Sampling(effort="high"),
            )
        ]
        assert any(isinstance(e, ThinkingDelta) for e in ev_thinking)
        assert not any(isinstance(e, StreamDone) and e.finish_reason == REPETITION_ABORT for e in ev_thinking)
        assert any(isinstance(e, StreamDone) and e.finish_reason == "stop" for e in ev_thinking)

        ev_text = [
            e async for e in model.stream(
                [{"role": "user", "content": "hi"}],
                [],
                sampling=Sampling(effort="high"),
            )
        ]
        dones = [e for e in ev_text if isinstance(e, StreamDone)]
        notices = [e for e in ev_text if isinstance(e, Notice)]
        assert len(dones) == 1
        assert dones[0].finish_reason == REPETITION_ABORT
        assert dones[0].alert is not None
        assert dones[0].alert.channel == "text"
        assert "runaway:" in dones[0].alert.reason
        assert len(notices) == 1
    finally:
        await model.http.aclose()


class _StubProviderModel(ProviderModel):
    provider = "stub"
    default_base_url = "http://provider.test/v1"
    default_model = "stub-1"

    def __init__(self, stream_events: list[list[Event]], **kwargs: object) -> None:
        super().__init__(**kwargs)
        self._stream_events = stream_events
        self._idx = 0

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer test"}

    def request_path(self) -> str:
        return "messages"

    def build_body(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        sampling: Sampling,
    ) -> dict[str, object]:
        return {"model": self.name}

    async def parse_stream(self, resp: httpx.Response) -> AsyncIterator[Event]:
        events = self._stream_events[self._idx]
        self._idx += 1
        for event in events:
            yield event


@pytest.mark.asyncio
async def test_provider_model_stream_and_guarded_wiring() -> None:
    thinking_text = _unique_text(40_000)
    thinking_events: list[Event] = [
        ThinkingDelta(text=thinking_text[i:i + 4000])
        for i in range(0, len(thinking_text), 4000)
    ] + [TextDelta(text="ok"), StreamDone(finish_reason="stop")]

    text_body = _unique_text(40_000)
    text_events: list[Event] = [
        TextDelta(text=text_body[i:i + 4000])
        for i in range(0, len(text_body), 4000)
    ] + [StreamDone(finish_reason="stop")]

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=b"")
    )
    model = _StubProviderModel([thinking_events, text_events], api_key="sk-test", transport=transport)
    try:
        ev_thinking = [
            e async for e in model.stream(
                [{"role": "user", "content": "hi"}],
                [],
                sampling=Sampling(effort="high"),
            )
        ]
        assert any(isinstance(e, StreamDone) and e.finish_reason == "stop" for e in ev_thinking)

        ev_text = [
            e async for e in model.stream(
                [{"role": "user", "content": "hi"}],
                [],
                sampling=Sampling(effort="high"),
            )
        ]
        dones = [e for e in ev_text if isinstance(e, StreamDone)]
        assert len(dones) == 1
        assert dones[0].finish_reason == REPETITION_ABORT
        assert dones[0].alert is not None
        assert dones[0].alert.channel == "text"
        assert "runaway:" in dones[0].alert.reason

        # Direct _guarded(events) call remains backward compatible with no extra kwargs.
        async def _raw() -> AsyncIterator[Event]:
            yield TextDelta(text="hello")
            yield StreamDone(finish_reason="stop")

        direct = [e async for e in model._guarded(_raw())]
        assert len(direct) == 2
        assert isinstance(direct[-1], StreamDone) and direct[-1].finish_reason == "stop"
    finally:
        await model.http.aclose()
