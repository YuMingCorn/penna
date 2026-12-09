"""Read → 壓縮 → 重讀 → 再壓縮 的無限迴圈，在 64k / 128k / 256k 視窗（本機與 frontier 兩種上限）都不會發生。

Read 一頁依視窗縮放、永遠放得進壓縮尾段；清掉的 Read 輸出留檔名與行號、不叫模型重讀；
沒變的重讀直接回指標或被截短；壓縮沒有進展時不會每輪重來。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from penna.context.compact import (SUMMARY_PROMPT, CompactionConfig, clear_old_tool_outputs, estimate_text,
                                   estimate_tokens)
from penna.model.dialect import WindowFact
from penna.runtime import events as ev
from penna.runtime.loop import query
from penna.runtime.compaction import compact_context, Tokens
from penna.tools.base import ToolContext
from penna.tools.files import _read, read_token_budget

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from penna.config.defaults import int_constant

LOOP_BREAK_CHARS = int_constant("READ_REPEAT_BREAK_CHARS")


WINDOWS = (65_536, 131_072, 256_000)
PROFILES = {"local": (64_000, 100_000), "frontier": (0, 0)}


class Windowed(FakeModel):
    def __init__(self, *turns, window: int):
        super().__init__(*turns)
        self.window = WindowFact(window, "setting", None, window)


def _files(work: Path) -> None:
    (work / "ascii.py").write_text("\n".join(f"def f{i}(x): return x * {i}  # padding text here" for i in range(4000)),
                                   encoding="utf-8")
    (work / "cjk.md").write_text("\n".join("這是一行很長的中文說明文字，用來模擬大型中文文件的內容。" * 3 for _ in range(3000)),
                                 encoding="utf-8")


def _cfg(window: int, profile: str) -> CompactionConfig:
    clear_cap, summary_cap = PROFILES[profile]
    return CompactionConfig.for_window(window, clear_cap, summary_cap)


def _agent(tmp_path: Path, model, cfg: CompactionConfig):
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    _files(work)
    return make_agent(work, model, mode="default", compaction=cfg)


def _ctx(agent) -> ToolContext:
    return ToolContext(agent.scope.workdir, "lead", None, agent=agent, session=agent.scope.session)


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("window", WINDOWS)
@pytest.mark.parametrize("name", ["ascii.py", "cjk.md"])
def test_one_read_page_always_fits_the_compaction_tail(tmp_path, window, profile, name):
    cfg = _cfg(window, profile)
    agent = _agent(tmp_path, Windowed(window=window), cfg)
    out = _read({"file_path": name}, _ctx(agent))
    tail_budget = max(4_000, cfg.summarize_at // 4)
    assert estimate_text(out) <= read_token_budget(window) + 200 <= tail_budget
    assert "more lines; continue with offset=" in out and ", limit=" in out


def test_unchanged_reread_is_deduplicated_then_bounded_after_compactions(tmp_path):
    agent = _agent(tmp_path, Windowed(window=65_536), _cfg(65_536, "local"))
    s, ctx = agent.scope.session, _ctx(agent)
    args = {"file_path": "ascii.py"}

    def show(body: str, cid: str) -> None:
        s.messages += [{"role": "assistant", "content": "", "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": "Read", "arguments": json.dumps(args)}}]},
            {"role": "tool", "tool_call_id": cid, "content": body}]

    first = _read(args, ctx)
    show(first, "c1")
    assert _read(args, ctx).startswith("[already in context: ascii.py lines 1-")
    for _ in range(2):   # 被壓縮清掉後又整檔重讀
        clear_old_tool_outputs(s.messages, 0)
        again = _read(args, ctx)
        show(again, "c2")
    assert again.startswith("[loop breaker:") and len(again) <= LOOP_BREAK_CHARS + 300
    (tmp_path / "work" / "ascii.py").write_text("changed\n", encoding="utf-8")
    assert _read(args, ctx).strip().endswith("changed")


class ReadLoopModel(Windowed):
    """不斷想整檔重讀大檔的模型：摘要請求回短摘要，其他時候讀檔，讀滿 reads 次後收尾。"""

    def __init__(self, window: int, reads: int):
        super().__init__(window=window)
        self.reads = reads

    async def stream(self, messages, tools):
        self.requests.append(messages)
        last = str(messages[-1].get("content") or "")
        if SUMMARY_PROMPT[:40] in last:
            yield ev.TextDelta(text="摘要：已讀過 ascii.py 與 cjk.md，重點已記下。")
            return
        n = sum(1 for m in messages if m.get("role") == "tool")
        if self.reads > 0:
            self.reads -= 1
            for e in call("Read", {"file_path": ("ascii.py", "cjk.md")[self.reads % 2]}, f"r{self.reads}"):
                yield e
            return
        yield ev.TextDelta(text=f"完成（看到 {n} 筆工具結果）")


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize("window", WINDOWS)
def test_repeated_big_reads_finish_without_a_compaction_storm(tmp_path, window, profile):
    reads = 12
    model = ReadLoopModel(window, reads)
    agent = _agent(tmp_path, model, _cfg(window, profile))
    events = asyncio.run(_collect(query("讀這兩個檔", agent)))
    assert isinstance(events[-1], ev.Done)
    done = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert len(done) < reads
    outs = [str(m.get("content") or "") for m in agent.scope.session.messages if m.get("role") == "tool"]
    assert all(estimate_text(o) <= read_token_budget(window) + 300 for o in outs)


async def _collect(it) -> list[ev.Event]:
    return [e async for e in it]


ROUND = st.tuples(st.sampled_from(["Read", "Bash", "Grep"]), st.integers(0, 3_000), st.booleans())


def _rounds(spec) -> list[dict]:
    msgs: list[dict] = [{"role": "user", "content": "go"}]
    for n, (name, size, cjk) in enumerate(spec):
        cid = f"call_{n % 3}"
        msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": cid, "type": "function", "function": {
            "name": name, "arguments": json.dumps({"file_path": f"f{n}.py", "offset": 1, "limit": 50})}}]})
        line = "中文內容" if cjk else "ascii text"
        body = "\n".join(f"{i:>6}\t{line} {i}" for i in range(1, size // 10 + 2))
        msgs.append({"role": "tool", "tool_call_id": cid, "content": body})
    return msgs


@settings(max_examples=60, deadline=None)
@given(st.lists(ROUND, max_size=12), st.integers(0, 4))
def test_clearing_is_monotone_idempotent_and_never_points_read_at_the_trace(spec, keep):
    msgs = _rounds(spec)
    before = estimate_tokens(msgs)
    clear_old_tool_outputs(msgs, keep, lambda cid: f".penna/traces/{cid}.txt")
    assert estimate_tokens(msgs) <= before
    assert clear_old_tool_outputs(msgs, keep, lambda cid: f".penna/traces/{cid}.txt") == []
    for i, m in enumerate(msgs):
        if m.get("role") == "tool" and msgs[i - 1]["tool_calls"][0]["function"]["name"] == "Read":
            assert "traces/" not in m["content"] and "需要時用 Read 讀取" not in m["content"]


@settings(max_examples=15, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(st.integers(16_384, 512_000), st.sampled_from(list(PROFILES)))
def test_a_summary_that_does_not_shrink_never_retriggers_without_growth(tmp_path_factory, window, profile):
    cfg = _cfg(window, profile)
    model = Windowed(window=window)
    agent = make_agent(tmp_path_factory.mktemp("w"), model, mode="default", compaction=cfg)
    s = agent.scope.session
    s.append({"role": "user", "content": "go"})
    s.append({"role": "assistant", "content": "x" * (cfg.summarize_at * 4 + 400)})
    model.turns = [text("y" * (cfg.summarize_at * 8))] * 3   # 摘要比原文還長：不會變短
    tokens = Tokens()
    first = asyncio.run(_collect(compact_context(agent, tokens, "go")))
    assert any(isinstance(e, ev.CompactionDone) for e in first)
    for _ in range(3):   # 沒有成長：之後的門檻檢查一律不再壓縮
        assert asyncio.run(_collect(compact_context(agent, tokens, "go"))) == []
    forced = asyncio.run(_collect(compact_context(agent, tokens, "go", force_reason="manual")))
    assert any(isinstance(e, ev.CompactionStarted) for e in forced)
