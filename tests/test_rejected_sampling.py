"""模型回 400 說不接受某個取樣參數（例如 /settings 設了 temperature，模型卻不收）：拿掉重送，之後不再送，並通知一次。

通知放在模型的待送通知裡，由 loop 在下一輪開始時從模型池取走（ModelPool.drain_notices）：
壓縮、記憶挑選、分類器這些輔助呼叫只收文字，第一次碰到拒收的若是它們，通知也不會不見。
"""

from __future__ import annotations

import httpx
import pytest

from penna.model.client import ModelHTTPError, OpenAIModel
from penna.model.sampling import Sampling
from penna.runtime import events as ev
from tests.fake import chunk, sse_transport
from penna.config.defaults import int_constant

DEFAULT_CONTEXT_TOKENS = int_constant("DEFAULT_CONTEXT_WINDOW")


DEPRECATED = "`temperature` is deprecated for this model."
OPENAI = "Unsupported parameter: 'top_p' is not supported with this model."


def rejected(message: str) -> httpx.Response:
    return httpx.Response(400, json={"type": "error", "error": {"type": "invalid_request_error", "message": message}})


def model(*replies, sent: list, temperature: float = 0.6, **kw) -> OpenAIModel:
    return OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="k", model="claude-x", temperature=temperature,
                       transport=sse_transport(*replies, requests=sent), **kw)


async def ask(m: OpenAIModel) -> str:
    """像 loop 一樣讀完整個串流，回傳文字（拒收的通知不在串流裡）。"""
    events = [e async for e in m.stream([{"role": "user", "content": "hi"}], [])]
    assert not any(isinstance(e, ev.Notice) for e in events)
    return "".join(e.text for e in events if isinstance(e, ev.TextDelta))


def notices(m: OpenAIModel) -> list[str]:
    return [n.text for n in m.drain_notices()]


@pytest.mark.asyncio
async def test_a_deprecated_temperature_is_dropped_the_reply_still_arrives_and_the_user_is_told_once():
    sent: list = []
    m = model(rejected(DEPRECATED), [chunk("ok")], sent=sent)
    assert await ask(m) == "ok"
    assert sent[0]["temperature"] == 0.6 and "temperature" not in sent[1]
    told = notices(m)
    assert len(told) == 1 and "temperature" in told[0] and "claude-x" in told[0]
    assert await ask(m) == "ok"                             # 之後的請求一開始就不帶，也不再通知
    assert "temperature" not in sent[2] and len(sent) == 3
    assert notices(m) == []
    assert m.temperature == 0.6                             # 設定值沒有被改掉


@pytest.mark.asyncio
async def test_each_rejected_parameter_is_dropped_in_turn():
    sent: list = []
    m = model(rejected(DEPRECATED), rejected(OPENAI), [chunk("ok")], sent=sent, sampling=Sampling(top_p=0.9))
    assert await ask(m) == "ok"
    assert [("temperature" in b, "top_p" in b) for b in sent] == [(True, True), (False, True), (False, False)]
    assert len(notices(m)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("message", "dropped"), [
    ("`temperature` and `top_p` cannot both be specified for this model. Please use only one.", "top_p"),
    ("`temperature` may only be set to 1 when thinking is enabled.", "temperature"),
    ("Unsupported value: 'temperature' does not support 0.6 with this model. Only the default (1) value is supported.",
     "temperature"),
    ("1 validation error for ChatCompletionRequest\ntop_p\n  Extra inputs are not permitted", "top_p"),
])
async def test_other_ways_servers_say_a_parameter_is_not_accepted(message, dropped):
    sent: list = []
    m = model(rejected(message), [chunk("ok")], sent=sent, sampling=Sampling(top_p=0.9))
    assert await ask(m) == "ok"
    assert dropped in sent[0] and dropped not in sent[1] and m.rejected_params == {dropped}


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [
    "temperature: Input should be less than or equal to 2",                   # 數值超出範圍，不是「不接受這個參數」
    "temperature may only be set between 0 and 1",
    "messages: at least one message is required",                             # 跟取樣參數無關
    "messages.0.content: Unknown content type; the temperature field is fine",  # 「不接受」說的是別的子句
    "Unsupported parameter: 'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead.",
])
async def test_other_400s_are_raised_as_before(message):
    sent: list = []
    m = model(rejected(message), [chunk("ok")], sent=sent, sampling=Sampling(max_tokens=100))
    with pytest.raises(ModelHTTPError, match="400"):
        await ask(m)
    assert len(sent) == 1 and m.rejected_params == set() and notices(m) == []


@pytest.mark.asyncio
async def test_a_helper_call_that_reads_only_text_still_leaves_the_notice_for_the_loop():
    """壓縮、記憶挑選與分類器用 stream_text，只收文字：第一次拒收發生在那裡，通知還是留給 loop 送。"""
    sent: list = []
    m = model(rejected(DEPRECATED), [chunk("summary")], sent=sent)
    assert await ev.stream_text(m.stream([{"role": "user", "content": "compact"}], [])) == "summary"
    assert len(notices(m)) == 1


@pytest.mark.asyncio
async def test_the_notice_survives_when_the_retry_fails_for_another_reason():
    sent: list = []
    m = model(rejected(DEPRECATED), rejected("prompt is too long: 300000 tokens > 200000 maximum"), sent=sent)
    with pytest.raises(ModelHTTPError, match="too long"):
        await ask(m)
    assert m.rejected_params == {"temperature"} and len(notices(m)) == 1


@pytest.mark.asyncio
async def test_the_user_sees_the_notice_through_the_agent_loop_once(tmp_path, monkeypatch):
    """從頭到尾：loop 在下一輪開始時從模型池取走通知送出；只送一次，請求本身照常完成。"""
    from penna.context.compact import CompactionConfig
    from penna.model.pool import ModelPool
    from penna.runtime.loop import query

    from .agent_factory import make_agent

    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))
    sent: list = []
    m = model(rejected(DEPRECATED), [chunk("ok")], sent=sent)
    pool = ModelPool.single(m)
    agent = make_agent(tmp_path, pool.for_role("lead"), model_pool=pool, memory_select=False,
                       compaction=CompactionConfig.for_window(DEFAULT_CONTEXT_TOKENS, 64_000, 100_000))

    def told(events) -> list[str]:
        return [e.text for e in events if isinstance(e, ev.Notice) and "temperature" in e.text]

    first = [e async for e in query("hi", agent)]
    second = [e async for e in query("again", agent)]
    third = [e async for e in query("once more", agent)]
    assert any(isinstance(e, ev.TextDelta) and e.text == "ok" for e in first)
    assert len(told(first) + told(second)) == 1 and told(third) == []
    assert all("temperature" not in b for b in sent[1:])


@pytest.mark.asyncio
async def test_switching_to_another_model_sends_the_parameter_again():
    sent: list = []
    m = model(rejected(DEPRECATED), [chunk("ok")], sent=sent)
    await ask(m)
    m.name = "local-qwen"
    await ask(m)
    assert sent[-1]["model"] == "local-qwen" and sent[-1]["temperature"] == 0.6


@pytest.mark.asyncio
async def test_moving_to_another_server_sends_the_parameter_again():
    sent: list = []
    m = model(rejected(DEPRECATED), [chunk("ok")], sent=sent)
    await ask(m)
    m.reconfigure(base_url="http://127.0.0.1:9090/v1")
    assert m.rejected_params == set()
