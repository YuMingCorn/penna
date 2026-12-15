"""壓縮的摘要請求沿用主對話最後一次請求的前綴（本機伺服器的前綴快取才吃得到）。

只看模型實際收到的請求：摘要請求的 messages 和 tools，要等於最後一次主請求加上它的回覆與之後新增的訊息，
只在尾端多一段摘要指示。放不進視窗、模型回了工具呼叫或空白、請求失敗、溢位時，退回原本的冷請求（不帶工具）。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.context.compact import CompactionConfig, SUMMARY_PROMPT, estimate_text, estimate_tokens
from penna.context.session import Session
from penna.model.dialect import WindowFact
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.runtime.compaction import compact_context, Tokens, compact_now

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from .helpers.frozen_system_prompt import (NEW_LINE, OLD_LINE, _agent, _no_index_sync, _save_memory,  # noqa: F401
                                        _systems, _tree)   # _no_index_sync 是 autouse 的 fixture：要在這個模組的命名空間裡才生效
from penna.config.defaults import int_constant

SUMMARY_OUTPUT_BUDGET = int_constant("COMPACT_SUMMARY_OUTPUT_BUDGET")


WINDOW = 200_000


class WindowedModel(FakeModel):
    """有視窗的假模型：正式的模型一定帶 WindowFact，沒有視窗的模型一律走原本的冷請求。"""

    def __init__(self, *turns, window: int = WINDOW):
        super().__init__(*turns)
        self.window = WindowFact(window, "setting", None, window)


class FailsOnce(WindowedModel):
    """第 fail_at 個請求（從 0 算）丟錯，其他照腳本。"""

    def __init__(self, *turns, fail_at: int, error: Exception):
        super().__init__(*turns)
        self.fail_at, self.error = fail_at, error

    async def stream(self, messages, tools):
        if len(self.requests) == self.fail_at:
            self.requests.append(messages)
            self.tools.append(tools)
            raise self.error
        async for e in super().stream(messages, tools):
            yield e


def make(tmp_path: Path, model, **cfg):
    ctx = make_agent(tmp_path, model, compaction=CompactionConfig(**cfg), session=Session.create(tmp_path))
    return ctx, ctx.scope.session


async def collect(gen):
    return [e async for e in gen]


def contents(messages: list[dict]) -> str:
    return "\n".join(str(m.get("content") or "") for m in messages)


@pytest.mark.asyncio
async def test_a_threshold_summary_request_is_the_last_main_request_plus_its_reply_and_the_new_tool_results(tmp_path):
    (tmp_path / "big.txt").write_text("z" * 20_000, encoding="utf-8")
    (tmp_path / "small.txt").write_text("s" * 1200, encoding="utf-8")
    model = WindowedModel(call("Read", {"file_path": "big.txt"}, "c1"),
                          call("Read", {"file_path": "small.txt"}, "c2"),
                          text("摘要：使用者要讀 big.txt，已讀完。"),
                          text("繼續完成"))
    ctx, s = make(tmp_path, model, clear_at=10**9, summarize_at=10**9)
    base = estimate_tokens([{"role": "system", "content": ctx.system_prompt()}])
    ctx.reconfigure(compaction=CompactionConfig(clear_at=base + 5400, summarize_at=base + 5400))

    events = await collect(query("讀 big.txt", ctx))

    last_main, summary = model.requests[1], model.requests[2]
    assert summary[:len(last_main)] == last_main                       # 最後一次主請求逐字在前面
    assert [m["role"] for m in summary[len(last_main):]] == ["assistant", "tool", "user"]   # 它的回覆、新的工具結果、摘要指示
    assert summary[len(last_main)]["tool_calls"][0]["function"]["name"] == "Read"
    assert "z" * 100 not in contents(summary[len(last_main):-1])        # 新增的結果是小檔，大檔的原文就在前綴裡
    assert SUMMARY_PROMPT.splitlines()[0] in summary[-1]["content"]
    assert model.tools[2] == model.tools[1] and model.tools[2]          # 同一份工具清單，伺服器的模板才不會從頭變
    assert any(isinstance(e, ev.CompactionDone) and e.kind == "summary" for e in events)
    assert "摘要：使用者要讀 big.txt" in s.messages[0]["content"] and events[-1].final_text == "繼續完成"


@pytest.mark.asyncio
async def test_a_manual_summary_request_is_the_last_main_request_plus_its_reply(tmp_path):
    answer = "好的，" + "x" * 8000
    model = WindowedModel(text(answer), text("手動摘要"))
    ctx, s = make(tmp_path, model)
    await collect(query("hello", ctx))

    events = await collect(compact_now(ctx, extra="保留檔名"))

    last_main, summary = model.requests
    assert summary[:len(last_main)] == last_main
    assert summary[len(last_main)] == {"role": "assistant", "content": answer}
    assert [m["role"] for m in summary[len(last_main):]] == ["assistant", "user"]
    assert "保留檔名" in summary[-1]["content"]                          # /compact 後面的額外指示照樣帶上
    assert model.tools[1] == model.tools[0] and model.tools[1]
    assert any(isinstance(e, ev.CompactionDone) for e in events) and "手動摘要" in s.messages[0]["content"]


@pytest.mark.asyncio
async def test_a_summary_request_that_ends_on_an_unsent_user_message_merges_the_instruction_into_it(tmp_path):
    model = WindowedModel(text("摘要"))
    ctx, s = make(tmp_path, model)
    s.append({"role": "user", "content": "請整理 " + "x" * 8000})

    await collect(compact_now(ctx))

    (summary,) = model.requests
    assert [m["role"] for m in summary] == ["system", "user"]          # 不會出現兩則連續的 user 訊息
    assert summary[1]["content"].startswith("請整理 xxxx") and SUMMARY_PROMPT.splitlines()[0] in summary[1]["content"]
    assert model.tools[0]


@pytest.mark.asyncio
async def test_the_instruction_says_which_newest_messages_stay_word_for_word(tmp_path):
    model = WindowedModel(text("摘要"))
    ctx, s = make(tmp_path, model)
    for m in [{"role": "user", "content": "第一個問題 " + "x" * 8000}, {"role": "assistant", "content": "第一個答案 " + "y" * 8000},
              {"role": "user", "content": "第二個問題 要保留"}, {"role": "assistant", "content": "第二個答案"},
              {"role": "user", "content": "最後一個問題"}, {"role": "assistant", "content": "最後一個答案"}]:
        s.append(m)

    await collect(compact_now(ctx))

    instruction = model.requests[0][-1]["content"]
    assert "第二個問題 要保留" in instruction and "第一個問題" not in instruction   # 從哪一則開始逐字保留，指示裡引出開頭
    kept = contents(s.messages)
    assert "第二個問題 要保留" in kept and "最後一個答案" in kept and "第一個答案" not in kept   # 尾段照舊留著，更早的被摘要取代


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [call("Read", {"file_path": "big.txt"}, "x1"), text("   ")], ids=["tool-call", "blank"])
async def test_a_tool_call_or_blank_reply_falls_back_to_the_cold_request(tmp_path, reply):
    (tmp_path / "big.txt").write_text("z" * 100, encoding="utf-8")
    model = WindowedModel(text("好的，" + "x" * 8000), reply, text("冷請求的摘要"))
    ctx, s = make(tmp_path, model)
    await collect(query("hello", ctx))

    await collect(compact_now(ctx))

    assert len(model.requests) == 3
    assert model.tools[1] and model.tools[2] == []                      # 第二次才是原本的冷請求：不帶工具
    assert "冷請求的摘要" in s.messages[0]["content"]


@pytest.mark.asyncio
async def test_a_failed_cache_safe_request_falls_back_to_the_cold_request(tmp_path):
    model = FailsOnce(text("好的，" + "x" * 8000), text("冷請求的摘要"), fail_at=1, error=RuntimeError("boom"))
    ctx, s = make(tmp_path, model)
    await collect(query("hello", ctx))

    events = await collect(compact_now(ctx))

    assert model.tools[1] and model.tools[2] == []
    assert "冷請求的摘要" in s.messages[0]["content"]
    assert not any("摘要失敗" in getattr(e, "detail", "") for e in events)


@pytest.mark.asyncio
async def test_a_request_that_does_not_fit_the_window_stays_cold(tmp_path):
    model = WindowedModel(text("好的，" + "x" * 8000), text("摘要"), window=1_000)
    ctx, s = make(tmp_path, model)
    await collect(query("hello", ctx))

    await collect(compact_now(ctx))

    assert model.tools[1] == []                                          # 對話本身就超過 1,000 token 的視窗：不送整段


@pytest.mark.asyncio
async def test_a_model_without_a_known_window_stays_cold(tmp_path):
    model = FakeModel(text("好的，" + "x" * 8000), text("摘要"))
    ctx, s = make(tmp_path, model)
    await collect(query("hello", ctx))

    await collect(compact_now(ctx))

    assert model.tools[1] == []


@pytest.mark.asyncio
async def test_the_overflow_summary_request_stays_cold(tmp_path):
    model = WindowedModel(text("好的，" + "x" * 8000), text("摘要"))
    ctx, s = make(tmp_path, model)
    await collect(query("hello", ctx))

    await collect(compact_context(ctx, Tokens(), "接著做", force_reason="overflow"))

    assert model.tools[1] == []                                          # 溢位時原本的內容放不進視窗，維持截短的做法


@pytest.mark.asyncio
async def test_the_cache_safe_summary_request_keeps_the_pre_compaction_system_prompt(tmp_path):
    """壓縮前先寫了一則新記憶：摘要請求的系統提示仍是主對話用的那份（伺服器快取的就是它），壓縮之後的第一個請求才換新的。"""
    home, repo, index = _tree(tmp_path)
    model = WindowedModel(text("嗨"), text("手動摘要"), text("摘要之後的回答"))
    agent = _agent(repo, home, model)
    await collect(query("hello " + "x" * 8000, agent))
    _save_memory(index)

    await collect(compact_now(agent))
    await collect(query("接著做", agent))

    first, summary_request, after = _systems(model)
    assert model.tools[1] and NEW_LINE not in first and summary_request == first
    assert NEW_LINE in after and OLD_LINE in after


@pytest.mark.asyncio
async def test_a_request_whose_rough_estimate_barely_fits_stays_cold(tmp_path):
    """手動壓縮沒有伺服器回報的 token 數，只有字元估計，而字元估計比伺服器實際算的少（實測約少兩成）。
    估計剛好塞得進視窗的對話，真的送出去會溢位，所以要留餘量、走冷請求。"""
    probe = WindowedModel(text("好的，" + "x" * 120_000))
    ctx, s = make(tmp_path, probe)
    await collect(query("hello", ctx))
    messages, schemas = ctx.main_request()
    used = estimate_tokens(messages)
    fits_unpadded = (used + estimate_text(json.dumps(schemas, ensure_ascii=False)) + estimate_text(SUMMARY_PROMPT)
                     + SUMMARY_OUTPUT_BUDGET + used * 12 // 100)   # 不加餘量時剛好放得下（多留的 12% 給指示裡的尾段說明）
    model = WindowedModel(text("好的，" + "x" * 120_000), text("摘要"), window=fits_unpadded)
    (tmp_path / "run").mkdir()
    ctx, s = make(tmp_path / "run", model)
    await collect(query("hello", ctx))

    await collect(compact_now(ctx))

    assert model.tools[1] == []


def _two_node_pool(compact_node: str, main: WindowedModel, edge: WindowedModel):
    nodes = {"main": ModelNodeConfig("main", "http://127.0.0.1:8080/v1", model="qwen-32b"),
             "edge": ModelNodeConfig("edge", "http://192.168.1.50:11434/v1", model="qwen-7b")}
    return ModelPool(nodes, RoleRouting(lead="main", compact=compact_node), instances={"main": main, "edge": edge})


@pytest.mark.asyncio
async def test_a_compact_role_on_another_server_stays_cold(tmp_path):
    """壓縮角色接的是另一台伺服器：那台沒有主對話的前綴快取，整段送過去只是白算，維持冷請求。"""
    main, edge = WindowedModel(text("好的，" + "x" * 8000)), WindowedModel(text("另一台的摘要"))
    pool = _two_node_pool("edge", main, edge)
    ctx = make_agent(tmp_path, main, model_pool=pool, session=Session.create(tmp_path))
    await collect(query("hello", ctx))

    await collect(compact_now(ctx))

    assert len(main.requests) == 1 and edge.tools == [[]]
    assert "另一台的摘要" in ctx.scope.session.messages[0]["content"]


@pytest.mark.asyncio
async def test_a_compact_role_on_the_main_server_reuses_the_main_prefix(tmp_path):
    main, edge = WindowedModel(text("好的，" + "x" * 8000), text("同一台的摘要")), WindowedModel()
    pool = _two_node_pool("main", main, edge)
    ctx = make_agent(tmp_path, main, model_pool=pool, session=Session.create(tmp_path))
    await collect(query("hello", ctx))

    await collect(compact_now(ctx))

    assert main.tools[1] and main.requests[1][:len(main.requests[0])] == main.requests[0]
    assert edge.requests == []


@pytest.mark.asyncio
async def test_a_threshold_summary_at_the_local_window_reuses_the_main_prefix(tmp_path):
    """本機伺服器的視窗 64,448、摘要門檻約 80%：伺服器回報的 prompt tokens 剛過門檻時，摘要請求仍要沿用主對話的前綴。
    餘量只加在字元估計的部分；伺服器回報的數字是準的，再加 25% 就永遠超過視窗，門檻壓縮全部變成冷請求。"""
    window = 64_448
    model = WindowedModel(text("門檻摘要"), window=window)
    cfg = CompactionConfig.for_window(window, 0, 0)
    ctx, s = make(tmp_path, model, clear_at=cfg.clear_at, summarize_at=cfg.summarize_at)
    for m in [{"role": "user", "content": "第一個問題 " + "x" * 4000}, {"role": "assistant", "content": "第一個答案"},
              {"role": "user", "content": "第二個問題"}, {"role": "assistant", "content": "第二個答案"}]:
        s.append(m)
    tokens = Tokens()
    tokens.report(cfg.summarize_at + 50, len(s.messages))      # 上一次主請求伺服器回報的 prompt tokens，剛過摘要門檻

    await collect(compact_context(ctx, tokens, "接著做"))

    assert model.tools[0]                                       # 帶著主對話的工具清單：沿用前綴，不是冷請求
