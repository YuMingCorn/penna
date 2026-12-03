"""P0-3：壓縮後不失憶。

- 只有一則 user 訊息、後面接很多輪工具呼叫時，尾段以「輪」（一則 assistant 與它的工具結果）切段，仍保留最近幾輪。
- 上下文溢位時，先截短要摘要的內容再摘要；尾段照樣保留。摘要失敗時，最近幾輪仍在。
- 摘要標頭寫出對話存檔與 trace 的路徑，模型可以自己讀回原始紀錄。
- 任何切法都不拆散 tool_calls 與工具結果的配對。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_harness.context import compact
from agent_harness.context.compact import CompactionConfig, estimate_tokens, select_recent_tail
from agent_harness.context.session import Session
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime.loop import AgentContext, _compact, _Tokens, compact_now

from .fake import FakeModel, text

ROUNDS = 30


def history(rounds: int = ROUNDS, size: int = 300, said: int = 0) -> list[dict]:
    """一則 user 請求，後面接 rounds 輪工具呼叫。size：每個工具結果的長度；said：每則 assistant 文字的長度。"""
    msgs: list[dict] = [{"role": "user", "content": "請重構整個模組"}]
    for i in range(rounds):
        msgs.append({"role": "assistant", "content": f"第 {i} 步" + "y" * said,
                     "tool_calls": [{"id": f"c{i}", "type": "function",
                                     "function": {"name": "Read", "arguments": "{}"}}]})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"result {i} " + "x" * size})
    return msgs


def assert_pairs_intact(messages: list[dict]) -> None:
    """每則工具結果前面都有發出它的 assistant；每個 tool_call 後面都有結果。"""
    pending: set[str] = set()
    for m in messages:
        if m.get("role") == "assistant":
            assert not pending, f"tool_calls 沒有結果：{pending}"
            pending = {c["id"] for c in m.get("tool_calls") or []}
        elif m.get("role") == "tool":
            assert m["tool_call_id"] in pending, f"孤兒工具結果 {m['tool_call_id']}"
            pending.discard(m["tool_call_id"])
        else:
            assert not pending, f"tool_calls 沒有結果：{pending}"
    assert not pending


def call_ids(messages: list[dict]) -> set[str]:
    return {m["tool_call_id"] for m in messages if m.get("role") == "tool"}


def make(tmp_path: Path, model, **cfg) -> tuple[AgentContext, Session]:
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path),
                       compaction=CompactionConfig(**cfg))
    session = Session.create(tmp_path)
    for m in history():
        session.append(m)
    return ctx, session


async def drain(gen):
    return [e async for e in gen]


class FailingSummary(FakeModel):
    async def stream(self, messages, tools):
        self.requests.append(messages)
        raise RuntimeError("summary failed")
        yield  # pragma: no cover


# ---- select_recent_tail ----------------------------------------------------------------

def test_tail_keeps_recent_rounds_when_there_is_one_user_message():
    msgs = history()
    tail = select_recent_tail(msgs, keep_turns=2, max_tokens=100_000)
    assert tail, "一則 user 加 30 輪工具呼叫，尾段不能是空的"
    assert len(tail) < len(msgs)
    assert {"c28", "c29"} <= call_ids(tail)
    assert tail[0]["role"] != "tool"
    assert_pairs_intact(tail)


def test_tail_respects_token_budget_but_keeps_the_last_round():
    msgs = history()
    one_round = estimate_tokens(msgs[-2:])
    tail = select_recent_tail(msgs, keep_turns=2, max_tokens=one_round * 3)
    assert "c29" in call_ids(tail)
    assert estimate_tokens(tail) <= one_round * 3
    assert_pairs_intact(tail)


def test_tail_still_prefers_whole_user_turns():
    msgs = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "A"},
            {"role": "user", "content": "b"}, {"role": "assistant", "content": "B"},
            {"role": "user", "content": "c"}, {"role": "assistant", "content": "C"}]
    assert select_recent_tail(msgs, keep_turns=2) == msgs[2:]


# ---- shrink_for_summary ----------------------------------------------------------------

def test_shrink_for_summary_fits_budget_and_keeps_pairs():
    msgs = history(rounds=40, size=20_000, said=20_000)
    budget = 20_000
    small = compact.shrink_for_summary(msgs, budget)
    assert estimate_tokens(small) <= budget
    assert small[0]["role"] == "user"
    tool_msgs = [m for m in small if m.get("role") in ("assistant", "tool")]
    assert_pairs_intact(tool_msgs)


def test_shrink_for_summary_leaves_small_input_alone():
    msgs = history(rounds=2, size=10)
    assert compact.shrink_for_summary(msgs, 100_000) == msgs


# ---- 經過 _compact 的整段流程 ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_threshold_compaction_keeps_recent_rounds(tmp_path):
    ctx, s = make(tmp_path, FakeModel(text("摘要")))
    await drain(compact_now(ctx, s))
    assert {"c28", "c29"} <= call_ids(s.messages), "壓縮後最近幾輪不見了"
    assert "摘要" in s.messages[0]["content"]
    assert s.messages[0]["role"] == "user"
    assert_pairs_intact(s.messages)


@pytest.mark.asyncio
async def test_overflow_with_failed_summary_keeps_recent_rounds(tmp_path):
    ctx, s = make(tmp_path, FailingSummary())
    events = await drain(_compact(ctx, s, _Tokens(), "請重構整個模組", force_reason="overflow"))
    assert "c29" in call_ids(s.messages), "溢位又摘要失敗時，最近幾輪不見了"
    assert "請重構整個模組" in s.messages[0]["content"]
    assert_pairs_intact(s.messages)
    assert any("摘要失敗" in getattr(e, "detail", "") for e in events)


@pytest.mark.asyncio
async def test_overflow_summary_input_is_shrunk(tmp_path):
    model = FakeModel(text("摘要"))
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine(tmp_path),
                       compaction=CompactionConfig(clear_at=20_000, summarize_at=40_000))
    s = Session.create(tmp_path)
    for m in history(rounds=40, size=20_000, said=20_000):   # 工具結果溢位時會被清掉，assistant 文字不會
        s.append(m)
    await drain(_compact(ctx, s, _Tokens(), "請重構整個模組", force_reason="overflow"))
    assert estimate_tokens(model.requests[0]) < ctx.compaction.summarize_at, "溢位時沒有先截短就送去摘要"
    assert "c39" in call_ids(s.messages)
    assert_pairs_intact(s.messages)


@pytest.mark.asyncio
async def test_summary_header_names_session_file_and_trace(tmp_path):
    ctx, s = make(tmp_path, FakeModel(text("摘要")))
    await drain(compact_now(ctx, s))
    header = s.messages[0]["content"]
    assert s.path.name in header, "摘要標頭沒有寫出對話存檔的路徑"
    assert s.trace is not None and s.trace.root.name in header, "摘要標頭沒有寫出 trace 的路徑"
