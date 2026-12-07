"""壓縮一完成（CompactionDone 送出的當下），context_estimate 與狀態列就反映壓縮後的用量，不等下一輪。"""

from __future__ import annotations

import asyncio
import json

import pytest
from rich.console import Console

from penna.cli.render import status_line
from penna.cli.views import context_estimate
from penna.context.compact import CompactionConfig
from penna.model.dialect import WindowFact
from penna.runtime import events as ev
from penna.runtime.loop import _compact, _Tokens, compact_now

from .agent_factory import make_agent
from .fake import FakeModel

STALE = 900_000   # 壓縮前那次請求伺服器回報的 prompt 數


class SummaryModel(FakeModel):
    """摘要請求回報一個很大的 prompt 數（壓縮前的整段對話），再回短摘要。"""

    def __init__(self, window: int):
        super().__init__()
        self.window = WindowFact(window, "setting", None, window) if window else None

    async def stream(self, messages, tools):
        self.requests.append(messages)
        yield ev.TextDelta(text="短摘要")
        yield ev.Usage(prompt_tokens=STALE + 1, completion_tokens=5, total_tokens=STALE + 6)


def _agent(tmp_path, window: int, cfg: CompactionConfig):
    agent = make_agent(tmp_path, SummaryModel(window), mode="default", compaction=cfg)
    s = agent.scope.session
    s.append({"role": "user", "content": "go"})
    for n in range(6):
        cid = f"c{n}"
        s.append({"role": "assistant", "content": "", "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": "Bash", "arguments": json.dumps({"command": "ls"})}}]})
        s.append({"role": "tool", "tool_call_id": cid, "content": "z" * 40_000})
    agent.scope.usage.last_prompt_tokens = STALE
    return agent


def _bar(agent, window: int) -> str:
    return status_line(Console(width=200), task_bits=None, usage={}, ctx_tokens=context_estimate(agent),
                       window=window or 1_000_000).plain


def _at_done(agent, it, window: int) -> list[tuple[ev.CompactionDone, int, str]]:
    async def run():
        out = []
        async for e in it:
            if isinstance(e, ev.CompactionDone):
                out.append((e, context_estimate(agent), _bar(agent, window)))
        return out
    return asyncio.run(run())


def test_clear_layer_lowers_the_bar_at_once(tmp_path):
    agent = _agent(tmp_path, 1_000_000, CompactionConfig(clear_at=10_000, summarize_at=500_000))
    stale_bar = _bar(agent, 1_000_000)
    [(done, est, bar)] = _at_done(agent, _compact(agent, _Tokens(), "go"), 1_000_000)
    assert done.kind == "clear" and est < STALE and est == agent.scope.usage.last_prompt_tokens == done.tokens_after
    assert bar != stale_bar


@pytest.mark.parametrize("window", [200_000, 0], ids=["main-prefix", "cold-fallback"])
def test_summary_layer_lowers_the_bar_at_once(tmp_path, window):
    agent = _agent(tmp_path, window, CompactionConfig(clear_at=10_000, summarize_at=20_000, keep_recent_turns=0))
    stale_bar = _bar(agent, window)
    found = _at_done(agent, _compact(agent, _Tokens(), "go"), window)
    done, est, bar = found[-1]
    assert done.kind == "summary" and done.tokens_after < done.tokens_before
    assert est < 20_000 and agent.scope.usage.last_prompt_tokens == done.tokens_after
    assert bar != stale_bar
    assert agent.scope.usage.totals()["prompt_tokens"] >= STALE   # 花費照記


def test_manual_compact_lowers_the_bar_at_once(tmp_path):
    agent = _agent(tmp_path, 200_000, CompactionConfig(clear_at=500_000, summarize_at=600_000, keep_recent_turns=0))
    found = _at_done(agent, compact_now(agent), 200_000)
    done, est, _ = found[-1]
    assert done.kind == "summary" and est < STALE and est == done.tokens_after
