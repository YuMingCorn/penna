"""cached_tokens：伺服器說「這次請求有幾個 prompt token 是從 KV cache 讀的」。

OpenAI、vLLM 放在 usage.prompt_tokens_details.cached_tokens；llama.cpp 放在 timings.cache_n。
沒有回報就是 0。每次串流只送出一個 Usage 事件（迴圈會把每個 Usage 加進累計，送兩個就重複計算）。
"""

from __future__ import annotations

import json

import pytest

from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.permission.engine import PermissionEngine
from penna.runtime import events as ev
from penna.runtime.loop import AgentContext, query
from penna.runtime.usage import UsageLedger

from .fake import FakeModel, chunk, sse_transport, text


async def _usages(*chunks: dict) -> list[ev.Usage]:
    model = OpenAIModel(base_url="http://127.0.0.1:1/v1", api_key="local", model="m",
                        transport=sse_transport(list(chunks)))
    out = [e async for e in model.stream([{"role": "user", "content": "hi"}], []) if isinstance(e, ev.Usage)]
    await model.http.aclose()
    return out


@pytest.mark.asyncio
async def test_openai_shape_reads_prompt_tokens_details():
    usage = {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105,
             "prompt_tokens_details": {"cached_tokens": 80}}
    got = await _usages(chunk("ok", finish="stop"), {"choices": [], "usage": usage})
    assert [(u.prompt_tokens, u.completion_tokens, u.cached_tokens) for u in got] == [(100, 5, 80)]


@pytest.mark.asyncio
async def test_llama_cpp_shape_reads_timings_cache_n_from_the_usage_chunk():
    usage = {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105}
    got = await _usages(chunk("ok", finish="stop"),
                        {"choices": [], "usage": usage, "timings": {"cache_n": 64, "prompt_n": 36}})
    assert [u.cached_tokens for u in got] == [64]


@pytest.mark.asyncio
@pytest.mark.parametrize("timings_first", [True, False])
async def test_llama_cpp_timings_on_another_chunk_still_gives_one_usage_event(timings_first):
    """timings 在 finish_reason 那個 chunk、usage 在後面（或相反）：還是只有一個 Usage，帶著 cache_n。"""
    finish = chunk("ok", finish="stop")
    finish["timings"] = {"cache_n": 48, "prompt_n": 12}
    usage_chunk = {"choices": [], "usage": {"prompt_tokens": 60, "completion_tokens": 3, "total_tokens": 63}}
    stream = [finish, usage_chunk] if timings_first else [usage_chunk, {"choices": [], "timings": {"cache_n": 48}}]
    got = await _usages(*stream)
    assert [(u.prompt_tokens, u.cached_tokens) for u in got] == [(60, 48)]


@pytest.mark.asyncio
async def test_openai_details_win_when_both_servers_shapes_appear():
    usage = {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11,
             "prompt_tokens_details": {"cached_tokens": 7}}
    got = await _usages({"choices": [], "usage": usage, "timings": {"cache_n": 3}})
    assert [u.cached_tokens for u in got] == [7]


@pytest.mark.asyncio
async def test_no_cache_info_means_zero():
    usage = {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11}
    got = await _usages(chunk("ok", finish="stop"), {"choices": [], "usage": usage})
    assert [(u.prompt_tokens, u.cached_tokens) for u in got] == [(10, 0)]
    assert await _usages(chunk("ok", finish="stop")) == []          # 沒有 usage 就沒有事件


def test_ledger_counts_cached_tokens_per_agent_and_in_totals():
    ledger = UsageLedger()
    ledger.call("lead", 100, 5, 80)
    ledger.call("lead", 50, 2)
    ledger.call("helper", 10, 1, cached_tokens=4)
    assert ledger.agent("lead").cached_tokens == 80 and ledger.agent("helper").cached_tokens == 4
    assert ledger.totals()["cached_tokens"] == 84 and ledger.snapshot()["cached_tokens"] == 84


def _ctx(tmp_path, model) -> AgentContext:
    return AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path))


@pytest.mark.asyncio
async def test_loop_carries_cached_tokens_into_the_ledger_and_the_trace(tmp_path):
    model = FakeModel([*text("done"), ev.Usage(prompt_tokens=100, completion_tokens=5, total_tokens=105,
                                               cached_tokens=30)])
    ctx, session = _ctx(tmp_path, model), Session.create(tmp_path)
    async for _ in query("go", ctx=ctx, session=session):
        pass
    assert ctx.usage.totals()["cached_tokens"] == 30 and ctx.usage.totals()["prompt_tokens"] == 100
    rows = [json.loads(x) for x in (session.trace.root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    call = next(r for r in rows if r["type"] == "model_call")
    assert call["usage"] == {"prompt_tokens": 100, "completion_tokens": 5, "cached_tokens": 30}
    assert next(r for r in rows if r["type"] == "usage")["cached_tokens"] == 30


def test_track_state_records_cached_tokens():
    from penna.cli.app import track_state
    from penna.context.state import STATE, reset_state

    reset_state()
    track_state(ev.Usage(prompt_tokens=100, completion_tokens=5, total_tokens=105, cached_tokens=30))
    assert (STATE.input_tokens, STATE.output_tokens, STATE.cached_tokens) == (100, 5, 30)
    reset_state()


@pytest.mark.asyncio
async def test_stream_text_joins_the_text_and_hands_every_usage_event_to_the_caller():
    async def stream():
        yield ev.TextDelta(text="he")
        yield ev.TextDelta(text="llo")
        yield ev.Usage(prompt_tokens=10, completion_tokens=2, total_tokens=12, cached_tokens=7)

    seen: list[ev.Usage] = []
    assert await ev.stream_text(stream(), seen.append) == "hello"
    assert [(u.prompt_tokens, u.completion_tokens, u.cached_tokens) for u in seen] == [(10, 2, 7)]
    assert await ev.stream_text(stream()) == "hello"
