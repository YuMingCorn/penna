"""邊緣模型重複輸出防護：RepetitionDetector 的三種偵測、誤判防護，以及 OpenAIModel.stream() 的中止流程。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from penna.context.session import Session
from penna.model import RepetitionAlert, RepetitionConfig, RepetitionDetector
from penna.model.client import REPETITION_ABORT, OpenAIModel, StreamDone
from penna.runtime import events as ev
from penna.runtime.loop import query
from .agent_factory import make_agent

PKG = Path(__file__).resolve().parents[1] / "src" / "penna"
CHANNELS = ("thinking", "text", "tool_args")
NO_RUNAWAY = RepetitionConfig(max_channel_chars=0)


def _feed_all(detector: RepetitionDetector, channel: str, text: str, step: int) -> RepetitionAlert | None:
    for i in range(0, len(text), step):
        alert = detector.feed(channel, text[i:i + step])
        if alert is not None:
            return alert
    return None


def _as_channel_payload(channel: str, text: str) -> str:
    """tool_args 頻道收到的是 JSON 字串（換行與引號都被跳脫），其他頻道是原文。"""
    return json.dumps({"content": text}) if channel == "tool_args" else text


# ── 偵測：片語迴圈、行迴圈、多行區塊迴圈 ───────────────────────────────────────

PHRASE = "Let me re-read the file to be sure of it. "


def test_phrase_loop_fires_exactly_at_max_repeats():
    d = RepetitionDetector()
    for _ in range(3):
        assert d.feed("text", PHRASE) is None
    alert = d.feed("text", PHRASE)
    assert alert is not None
    assert (alert.channel, alert.reason, alert.pattern, alert.repeat_count) == ("text", "phrase_loop", PHRASE, 4)


@pytest.mark.parametrize("unit", [
    "I need to check. ",            # 17 字元：單位比 min_pattern_chars 短，靠 2 個單位組成的片段偵測
    "Wait, let me re-check. ",
    PHRASE,
    "我需要再檢查一次這個檔案。",
])
@pytest.mark.parametrize("channel", ["thinking", "text"])
@pytest.mark.parametrize("step", [1, 4, 17, 10_000])
def test_phrase_loop_detected_regardless_of_chunking(unit, channel, step):
    alert = _feed_all(RepetitionDetector(NO_RUNAWAY), channel, unit * 40, step)
    assert alert is not None
    assert alert.channel == channel and alert.reason == "phrase_loop"
    assert alert.repeat_count >= 4
    assert len(alert.pattern) == len(unit) and alert.pattern in unit * 2


def test_line_loop_fires_at_max_line_repeats():
    d = RepetitionDetector(NO_RUNAWAY)
    # 每行尾端空白不同：原文不是週期字串（片語規則不會觸發），去頭尾空白後才相同
    lines = [f"I will now call the Read tool.{' ' * i}\n" for i in range(10)]
    for line in lines[:5]:
        assert d.feed("text", line) is None
    alert = d.feed("text", lines[5])
    assert alert is not None
    assert (alert.reason, alert.pattern, alert.repeat_count) == ("line_loop", "I will now call the Read tool.", 6)


def test_line_loop_ignores_blank_lines_between_repeats():
    text = "".join(f"Checking the config again.{' ' * i}\n\n" for i in range(6))
    alert = _feed_all(RepetitionDetector(NO_RUNAWAY), "thinking", text, 3)
    assert alert is not None and alert.reason == "line_loop"


def test_short_or_symbol_lines_break_the_line_run():
    text = "".join(f"Checking the config again.{' ' * i}\n---\n" for i in range(10))
    assert _feed_all(RepetitionDetector(NO_RUNAWAY), "text", text, 5) is None


def test_multi_line_block_loop_uses_line_threshold():
    unit = "First I will open the config file.\n---\n"  # `---` 讓行規則一直重設，只剩區塊規則
    d = RepetitionDetector(NO_RUNAWAY)
    for _ in range(5):
        assert d.feed("thinking", unit) is None
    alert = d.feed("thinking", unit)
    assert alert is not None
    assert (alert.reason, alert.pattern, alert.repeat_count) == ("block_loop", unit, 6)


def test_tool_args_line_loop_with_escaped_newline_split_across_deltas():
    d = RepetitionDetector(NO_RUNAWAY)
    assert d.feed("tool_args", '{"content": "# header\\n') is None
    alert = None
    for i in range(10):
        # JSON 裡的換行是 `\` + `n` 兩個字元，這裡故意把它們拆到兩段增量
        alert = d.feed("tool_args", f"x = compute_value(a, b){' ' * i}\\") or d.feed("tool_args", "n")
        if alert is not None:
            break
    assert alert is not None
    assert (alert.channel, alert.reason, alert.pattern) == ("tool_args", "line_loop", "x = compute_value(a, b)")
    assert i == 5


@pytest.mark.parametrize("step", [1, 4, 17])
def test_tool_args_loops_detected_inside_json_payload(step):
    for text, reasons in (
        ("Let me re-read the file to be sure of it. " * 30, {"phrase_loop"}),
        ("    result = await fetch_page(url)\n" * 30, {"line_loop", "block_loop"}),
    ):
        alert = _feed_all(RepetitionDetector(NO_RUNAWAY), "tool_args", _as_channel_payload("tool_args", text), step)
        assert alert is not None and alert.channel == "tool_args" and alert.reason in reasons


def test_channels_are_independent():
    d = RepetitionDetector(NO_RUNAWAY)
    for _ in range(3):
        assert d.feed("text", PHRASE) is None
        assert d.feed("thinking", PHRASE) is None
    alert = d.feed("thinking", PHRASE)
    assert alert is not None and alert.channel == "thinking"


# ── 失控長度 ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("channel", ["thinking", "text"])
def test_runaway_output_aborts_each_channel(channel):
    d = RepetitionDetector(RepetitionConfig(max_channel_chars=500))
    total = 0
    alert = None
    for i in range(200):
        line = f"step {i}: value {i * i}\n"   # 每行都不同，不會觸發迴圈規則
        total += len(line)
        alert = d.feed(channel, line)
        if alert is not None:
            break
    assert alert is not None
    assert alert.channel == channel and alert.repeat_count == 0
    assert alert.reason.startswith("runaway") and "500" in alert.reason
    assert total > 500 and total - len(line) <= 500


def test_large_tool_arguments_are_not_a_runaway():
    """一次 Write 50k 字的檔案：長度不代表失控，不能中止請求。"""
    d = RepetitionDetector(RepetitionConfig())
    body = "".join(f"line {i}: {i * 7919 % 104729}\\n" for i in range(4000))   # JSON 字串裡的換行是 \\n
    assert len(body) > 50_000
    chunks = [body[k:k + 97] for k in range(0, len(body), 97)]
    assert all(d.feed("tool_args", c) is None for c in chunks)


def test_tool_argument_line_loop_still_aborts():
    d = RepetitionDetector(RepetitionConfig())
    alerts = [d.feed("tool_args", "    print('the same line again')\\n") for _ in range(20)]
    assert any(a is not None and a.channel == "tool_args" for a in alerts)


def test_runaway_limit_zero_disables_length_check():
    d = RepetitionDetector(NO_RUNAWAY)
    assert all(d.feed("text", f"step {i}: value {i * i}\n") is None for i in range(5000))


# ── 不可誤判：程式碼、JSON、markdown 表格、縮排、短 token ────────────────────────

PY_CODE = '''
class Renderer:
    def __init__(self, console) -> None:
        self.console = console
        self._kind = None

    def render(self, rows: list[dict]) -> str:
        out = []
        for row in rows:
            if row.get("hidden"):
                continue
            for key, value in row.items():
                if value is None:
                    out.append(f"{key}: -")
                else:
                    out.append(f"{key}: {value}")
        return "\\n".join(out)


def test_render():
    assert Renderer(None).render([]) == ""
    assert Renderer(None).render([{"a": 1}]) == "a: 1"
    assert Renderer(None).render([{"a": None}]) == "a: -"
    assert Renderer(None).render([{"a": 1, "b": 2}]) == "a: 1\\nb: 2"
    assert Renderer(None).render([{"hidden": True}]) == ""
'''

NESTED = "".join("    " * i + "{\n" for i in range(12)) + "".join("    " * i + "}\n" for i in reversed(range(12)))

MD_TABLE = ("| 模組 | 職責 | 狀態 |\n|---|---|---|\n"
            + "".join(f"| mod_{i} | handles case {i} | ok |\n" for i in range(40))
            + "| --- | --- | --- |\n" * 8
            + "\n" + "=" * 80 + "\n" + "-" * 80 + "\n" + ("    \n" * 20))

LITERALS = "\n".join([
    "a = [" + ", ".join(["None"] * 60) + "]",
    "b = [" + ", ".join(["True"] * 60) + "]",
    "c = [" + ", ".join(["false"] * 60) + "]",
    "d = [" + ", ".join(["null"] * 60) + "]",
    "e = bytes([" + ", ".join(["0x00"] * 64) + "])",
    "f = [" + ", ".join(["0"] * 120) + "]",
    "g = '" + "ab" * 200 + "'",
])

FIVE_SAME_LINES = "def f(items):\n    result = []\n" + "    result.append(item)\n" * 5 + "    return result\n"

SYNTHETIC = {
    "python": PY_CODE * 3,
    "nested_braces": NESTED,
    "markdown_table": MD_TABLE,
    "short_token_literals": LITERALS,
    "five_identical_lines": FIVE_SAME_LINES,
    "json_indented": json.dumps({"rows": [{"id": i, "name": f"n{i}", "ok": i % 2 == 0} for i in range(60)]}, indent=2),
    "json_compact": json.dumps([{"id": i, "tags": ["a", "b"], "score": i / 7} for i in range(60)]),
}


@pytest.mark.parametrize("name", sorted(SYNTHETIC))
@pytest.mark.parametrize("channel", CHANNELS)
def test_no_false_positive_on_normal_content(name, channel):
    payload = _as_channel_payload(channel, SYNTHETIC[name])
    for step in (1, 4, 10**9):
        alert = _feed_all(RepetitionDetector(NO_RUNAWAY), channel, payload, step)
        assert alert is None, f"{name}/{channel}/step={step}: {alert}"


@pytest.mark.parametrize("rel", ["model/client.py", "runtime/events.py", "cli/render.py"])
@pytest.mark.parametrize("channel", CHANNELS)
def test_no_false_positive_on_repo_source(rel, channel):
    payload = _as_channel_payload(channel, (PKG / rel).read_text(encoding="utf-8"))
    for step in (3, 64, 10**9):
        alert = _feed_all(RepetitionDetector(NO_RUNAWAY), channel, payload, step)
        assert alert is None, f"{rel}/{channel}/step={step}: {alert}"


def test_default_limit_allows_normal_length_output():
    assert _feed_all(RepetitionDetector(), "text", PY_CODE * 10, 16) is None


# ── 設定、重設與匯出 ─────────────────────────────────────────────────────────

def test_disabled_config_never_alerts():
    d = RepetitionDetector(RepetitionConfig(enabled=False, max_channel_chars=100))
    for channel in CHANNELS:
        assert _feed_all(d, channel, PHRASE * 200 + "Same line again here.\n" * 50, 7) is None


def test_empty_delta_and_unknown_channel():
    d = RepetitionDetector()
    assert d.feed("text", "") is None
    with pytest.raises(ValueError):
        d.feed("audio", "hello")  # 不在 Channel 型別內，確認執行期也會拒絕


def test_config_defaults_and_package_exports():
    import penna.model as model_pkg

    cfg = RepetitionConfig()
    assert (cfg.enabled, cfg.window_chars, cfg.min_pattern_chars, cfg.max_repeats,
            cfg.max_line_repeats, cfg.max_channel_chars) == (True, 240, 24, 4, 6, 32000)
    assert {"RepetitionConfig", "RepetitionAlert", "RepetitionDetector"} <= set(model_pkg.__all__)


# ── OpenAIModel.stream() 中止流程 ─────────────────────────────────────────────

class _FakeStream(httpx.AsyncByteStream):
    """假的 SSE 回應主體：每拉一次送一個 chunk，記錄拉了幾次、有沒有被關閉；limit=None 時無止盡。"""

    def __init__(self, make_chunk, limit: int | None = None, close_error: Exception | None = None):
        self.make_chunk = make_chunk
        self.limit = limit
        self.close_error = close_error
        self.pulls = 0
        self.closed = False

    async def __aiter__(self):
        # 防呆上限：防護失效時讓測試失敗，而不是卡死
        while self.pulls < (self.limit if self.limit is not None else 5000):
            chunk = self.make_chunk(self.pulls)
            self.pulls += 1
            yield f"data: {json.dumps(chunk)}\n\n".encode()
        yield b"data: [DONE]\n\n"

    async def aclose(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


def _chunk(*, content=None, reasoning=None, tool_args=None):
    delta: dict = {"content": content}
    if reasoning:
        delta["reasoning_content"] = reasoning
    if tool_args is not None:
        delta["tool_calls"] = [{"index": 0, "id": "call_1", "function": {"name": "Write", "arguments": tool_args}}]
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}


def _model(streams: list, config: RepetitionConfig | None = None) -> OpenAIModel:
    def handler(request: httpx.Request) -> httpx.Response:
        nxt = streams.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=nxt)

    return OpenAIModel(base_url="http://127.0.0.1:9/v1", api_key="local", model="edge", repetition_config=config,
                       transport=httpx.MockTransport(handler))


async def _collect(m: OpenAIModel) -> list[ev.Event]:
    return [e async for e in m.stream([{"role": "user", "content": "hi"}], [])]


def _assert_clean_abort(events: list[ev.Event], resp: _FakeStream, m: OpenAIModel, channel: str) -> None:
    assert resp.closed and resp.pulls < 50
    assert isinstance(events[-1], StreamDone) and events[-1].finish_reason == REPETITION_ABORT == "repetition_abort"
    assert isinstance(events[-2], ev.Notice) and channel in events[-2].text
    assert sum(isinstance(e, StreamDone) for e in events) == 1
    assert events[-1].alert is not None and events[-1].alert.channel == channel


def test_openai_model_default_and_custom_config():
    assert _model([]).repetition_config == RepetitionConfig()
    custom = RepetitionConfig(max_repeats=8)
    m = _model([], custom)
    assert m.repetition_config is custom


@pytest.mark.asyncio
async def test_stream_aborts_text_loop_without_yielding_trigger_delta():
    resp = _FakeStream(lambda i: _chunk(content="I keep saying the same thing here. "))
    m = _model([resp])
    events = await _collect(m)
    _assert_clean_abort(events, resp, m, "text")
    text_deltas = [e for e in events if isinstance(e, ev.TextDelta)]
    assert len(text_deltas) == resp.pulls - 1  # 觸發中止的那段增量不往外送
    assert events[-1].alert.reason == "phrase_loop"
    assert "重複迴圈" in events[-2].text


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [
    lambda i: _chunk(reasoning="Hmm, I should double check this step. "),
    lambda i: _chunk(content=("<think>" if i == 0 else "") + "Hmm, I should double check this step. "),
])
async def test_stream_aborts_thinking_loop(make):
    resp = _FakeStream(make)
    m = _model([resp])
    events = await _collect(m)
    _assert_clean_abort(events, resp, m, "thinking")
    assert not any(isinstance(e, ev.TextDelta) for e in events)


@pytest.mark.asyncio
async def test_stream_aborts_tool_args_loop():
    resp = _FakeStream(lambda i: _chunk(tool_args='{"content": "' if i == 0 else "print('same line here')\\n"))
    m = _model([resp])
    events = await _collect(m)
    _assert_clean_abort(events, resp, m, "tool_args")
    assert sum(isinstance(e, ev.ToolCallStart) for e in events) == 1


@pytest.mark.asyncio
async def test_stream_abort_skips_inline_tool_call_extraction():
    block = '<tool_call>{"name": "Read", "arguments": {"file_path": "x.py"}}</tool_call>\n'
    resp = _FakeStream(lambda i: _chunk(content=block), limit=30)
    m = _model([resp])
    events = await _collect(m)
    _assert_clean_abort(events, resp, m, "text")
    assert not any(isinstance(e, ev.ToolCallStart) for e in events)


@pytest.mark.asyncio
async def test_stream_abort_survives_close_error():
    resp = _FakeStream(lambda i: _chunk(content=PHRASE), close_error=httpx.ReadError("connection reset"))
    m = _model([resp])
    events = await _collect(m)
    _assert_clean_abort(events, resp, m, "text")


@pytest.mark.asyncio
async def test_stream_aborts_runaway_length_with_length_notice():
    resp = _FakeStream(lambda i: _chunk(content=f"step {i}: value {i * i}\n"))  # 每段都不同，只有長度會觸發
    m = _model([resp], RepetitionConfig(max_channel_chars=300))
    events = await _collect(m)
    _assert_clean_abort(events, resp, m, "text")
    assert events[-1].alert.reason.startswith("runaway")
    assert "長度超過上限" in events[-2].text and "重複迴圈" not in events[-2].text
    assert sum(len(e.text) for e in events if isinstance(e, ev.TextDelta)) <= 300


@pytest.mark.asyncio
async def test_next_stream_resets_alert():
    loop = _FakeStream(lambda i: _chunk(content=PHRASE))
    clean = _FakeStream(lambda i: _chunk(content=f"answer part {i}. "), limit=5)
    m = _model([loop, clean])
    first = await _collect(m)
    assert isinstance(first[-1], StreamDone) and first[-1].alert is not None
    events = await _collect(m)
    assert "".join(e.text for e in events if isinstance(e, ev.TextDelta)) == "".join(
        f"answer part {i}. " for i in range(5))
    assert not any(isinstance(e, (StreamDone, ev.Notice)) for e in events)
    assert clean.pulls == 5 and clean.closed


@pytest.mark.asyncio
async def test_disabled_config_passes_loop_through():
    resp = _FakeStream(lambda i: _chunk(content=PHRASE), limit=30)
    m = _model([resp], RepetitionConfig(enabled=False))
    events = await _collect(m)
    assert sum(isinstance(e, ev.TextDelta) for e in events) == 30
    assert not any(isinstance(e, (StreamDone, ev.Notice)) for e in events)
    assert resp.pulls == 30


@pytest.mark.asyncio
async def test_query_loop_finishes_after_repetition_abort(tmp_path):
    resp = _FakeStream(lambda i: _chunk(content=PHRASE))
    m = _model([resp])
    ctx = make_agent(tmp_path, m, session=Session.create(tmp_path))
    events = [e async for e in query("hi", ctx)]
    assert any(isinstance(e, StreamDone) for e in events)
    assert isinstance(events[-1], ev.Done)
    assert resp.pulls < 50 and resp.closed


def test_summary_stream_has_no_runaway_char_cap():
    from penna.utils.stream_flags import without_runaway_cap
    with without_runaway_cap():
        d = RepetitionDetector(RepetitionConfig(max_channel_chars=500))
    capped = RepetitionDetector(RepetitionConfig(max_channel_chars=500))
    for i in range(200):
        line = f"step {i}: value {i * i}\n"
        assert d.feed("text", line) is None
    assert any(capped.feed("text", f"step {i}: value {i * i}\n") for i in range(200))
    assert RepetitionDetector(RepetitionConfig(max_channel_chars=500))._no_runaway_cap is False   # the flag does not leak


@pytest.mark.asyncio
async def test_read_stream_for_a_summary_lifts_the_runaway_cap():
    from penna.context.compact import _read_stream

    async def stream():
        d = RepetitionDetector(RepetitionConfig(max_channel_chars=500))   # built inside the read, as a model does
        for i in range(200):
            assert d.feed("text", f"step {i}: value {i * i}\n") is None
            yield ev.TextDelta(text="x")
    reply = await _read_stream(stream())
    assert len(reply.text) == 200
