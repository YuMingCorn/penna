"""Tests for cost-aware ToolOutputClearer, adaptive clear-at-ingest, and compaction cold-prefill metrics (#69/#75A)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from penna.context.compact import CompactionConfig, estimate_tokens
from penna.model.client import WindowFact
from penna.model.dialect import DIALECTS
from penna.model.endpoint import Endpoint
from penna.runtime.core.compaction import Env, Pass, Tokens, ToolOutputClearer
from penna.runtime.core.compaction_fork import (
    adaptive_tool_output_limit,
    evaluate_clear_cost,
)
from penna.runtime.core.executor import StreamingToolExecutor
from penna.tools.base import Tool, ToolContext, ToolOutput, ToolRegistry
from penna.trace.diagnostics import analyze_cache, load_trace_run
from penna.trace.recorder import Trace
from penna.utils import events as ev
from tests.agent_factory import make_agent
from tests.fake import FakeModel, text


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:12]


class _LocalModel(FakeModel):
    def __init__(self, *, engine: str, window_tokens: int, limit: int = 2) -> None:
        super().__init__(text("ok"))
        self.dialect = DIALECTS[engine]
        self.endpoint = Endpoint()
        self.endpoint.detected_dialect = engine
        self.endpoint.semaphore.set_limit(limit)
        self.endpoint.subagent_semaphore.set_limit(limit)
        self.window = WindowFact(window_tokens, "engine", window_tokens, None)

    def derived_concurrency(self) -> int:
        return self.endpoint.semaphore.limit


def test_evaluate_clear_cost_decisions() -> None:
    prefix = [{"role": "user", "content": "start " * 200}]
    mid_tool = {"role": "tool", "tool_call_id": "t1", "content": "a" * 8_000}
    tail = [{"role": "assistant", "content": "tail " * 2_000} for _ in range(5)]
    originals = [*prefix, mid_tool, *tail]

    # Small clear early in a huge tail: invalidates far more than it reclaims on shared KV.
    small_cand = [*prefix, {"role": "tool", "tool_call_id": "t1", "content": "a" * 6_000}, *tail]
    dec_skip = evaluate_clear_cost(
        originals, small_cand, min_reclaim=100, kv_isolated=False, reason="threshold",
    )
    assert dec_skip.allow is False
    assert dec_skip.reason == "cost_aware_skip"
    assert dec_skip.first_changed_idx == 1

    # Same clear on kv_isolated=True passes above min_reclaim.
    dec_iso = evaluate_clear_cost(
        originals, small_cand, min_reclaim=100, kv_isolated=True, reason="threshold",
    )
    assert dec_iso.allow is True
    assert dec_iso.reason == "ok"

    # High-yield clear passes on shared KV too.
    big_orig = [{"role": "tool", "tool_call_id": "t1", "content": "x" * 20_000}]
    big_cand = [{"role": "tool", "tool_call_id": "t1", "content": "[cleared]"}]
    dec_hi = evaluate_clear_cost(
        big_orig, big_cand, min_reclaim=100, kv_isolated=False, reason="threshold",
    )
    assert dec_hi.allow is True
    assert dec_hi.reason == "ok"

    # Overflow always bypasses cost-aware skipping.
    dec_ov = evaluate_clear_cost(
        originals, small_cand, min_reclaim=999_999, kv_isolated=False, reason="overflow",
    )
    assert dec_ov.allow is True
    assert dec_ov.reason == "overflow_bypass"


@pytest.mark.asyncio
async def test_tool_output_clearer_records_clear_skipped_cost_aware_event(tmp_path: Path) -> None:
    model = _LocalModel(engine="llamacpp", window_tokens=64_000)
    agent = make_agent(tmp_path, model)
    trace = Trace(tmp_path / "traces")
    trace.root.mkdir(parents=True, exist_ok=True)
    agent.scope.session._trace = trace
    try:
        session = agent.scope.session
        session.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "old-1", "type": "function", "function": {"name": "Bash", "arguments": '{"command":"echo 1"}'}}],
        })
        session.append({"role": "tool", "tool_call_id": "old-1", "content": "z" * 6_000})
        session.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "new-2", "type": "function", "function": {"name": "Bash", "arguments": '{"command":"echo 2"}'}}],
        })
        session.append({"role": "tool", "tool_call_id": "new-2", "content": "ok"})
        for i in range(6):
            session.append({"role": "user", "content": f"turn {i} " + ("w" * 8_000)})
            session.append({"role": "assistant", "content": f"reply {i} " + ("q" * 8_000)})

        before = estimate_tokens(session.model_messages())
        cfg = CompactionConfig(clear_at=1_000, summarize_at=100_000, keep_tool_results=1, strategy="sync")
        p = Pass(
            before=before, cfg=cfg, system=agent.system_prompt(), reason="threshold",
            forced=False, cooldown=0, shown_before=before, effective_window=64_000,
        )
        env = Env(agent=agent, tokens=Tokens(), prompt="continue")
        events = [e async for e in ToolOutputClearer().run(p, env)]
        assert not any(isinstance(e, ev.CompactionDone) for e in events)
        assert p.escalate is True
    finally:
        trace.close()

    run = load_trace_run(trace.root)
    assert any(e.event_type == "clear_skipped_cost_aware" for e in run.compaction_events)


def test_adaptive_tool_output_limit_balanced_policy() -> None:
    base = 30_000
    # kv_isolated keeps base_limit regardless of pressure.
    assert adaptive_tool_output_limit(base, context_tokens=60_000, window_tokens=64_000, kv_isolated=True) == base
    # Shared KV below 50% occupancy with window > 32k keeps base_limit.
    assert adaptive_tool_output_limit(base, context_tokens=20_000, window_tokens=64_000, kv_isolated=False) == base
    # Shared KV at >= 50% occupancy tightens to min(base, max(4000, int(window*4*0.04))).
    assert adaptive_tool_output_limit(base, context_tokens=32_000, window_tokens=64_000, kv_isolated=False) == 10_240
    # Shared KV with window <= 32k tightens immediately even below 50% occupancy.
    assert adaptive_tool_output_limit(base, context_tokens=1_000, window_tokens=32_768, kv_isolated=False) == 5_242
    # Floor is 4,000 chars.
    assert adaptive_tool_output_limit(base, context_tokens=1_000, window_tokens=8_192, kv_isolated=False) == 4_000


@pytest.mark.asyncio
async def test_executor_spills_with_adaptive_limit_on_high_pressure_shared_kv(tmp_path: Path) -> None:
    big_output = "L" * 12_000

    async def _run_big(args: dict[str, object], ctx: ToolContext) -> ToolOutput:
        _ = (args, ctx)
        return ToolOutput(big_output, False)

    reg = ToolRegistry()
    reg.add(Tool(name="BigTool", description="big", parameters={"type": "object"}, run=_run_big, read_only=True))
    model = _LocalModel(engine="llamacpp", window_tokens=16_384)
    agent = make_agent(tmp_path, model)
    agent.scope.usage.set_context_tokens(10_000)

    executor = StreamingToolExecutor(reg, agent, None, turn=1)  # type: ignore[arg-type]
    out = await executor._run_tool(reg.get("BigTool"), {}, executor._call_ctx("c1", "BigTool"))  # type: ignore[arg-type]
    assert len(out.content) < len(big_output)
    assert out.output_path
    assert '<context-pointer path=' in out.content
    assert 'kind="tool_output"' in out.content


def test_analyze_cache_reports_compaction_cold_prefills_and_tokens(tmp_path: Path) -> None:
    run_dir = tmp_path / "trace_cmp"
    for sub in ("prompts", "messages", "tools", "outputs"):
        (run_dir / sub).mkdir(parents=True, exist_ok=True)
    p1 = _sha("sys-1")
    t1 = _sha("tools-1")
    m1, m2, m3 = _sha("m1"), _sha("m2"), _sha("m3")
    rows = [
        {
            "seq": 1, "ts": 1.0, "type": "model_call", "agent": "lead", "role": "turn",
            "model": "m", "base_url": "http://127.0.0.1:8080/v1",
            "prompt_sha": p1, "tools_sha": t1, "message_shas": [m1, m2], "duration_s": 1.0,
            "usage": {"prompt_tokens": 1000, "cached_tokens": 0},
        },
        {"seq": 2, "ts": 2.0, "type": "compaction_done", "agent": "lead", "kind": "summary", "tokens_before": 1000, "tokens_after": 400},
        {
            "seq": 3, "ts": 3.0, "type": "model_call", "agent": "lead", "role": "turn",
            "model": "m", "base_url": "http://127.0.0.1:8080/v1",
            "prompt_sha": p1, "tools_sha": t1, "message_shas": [m3], "duration_s": 1.0,
            "usage": {"prompt_tokens": 450, "cached_tokens": 100},
        },
        {
            "seq": 4, "ts": 4.0, "type": "clear_skipped_cost_aware", "agent": "lead",
            "first_changed_idx": 0, "prefix_tokens_before": 0, "invalidated_tokens": 500,
            "reclaimed_tokens": 50, "total_tokens": 500,
        },
    ]
    (run_dir / "manifest.json").write_text(json.dumps({"schema": 2, "run_id": "cmp"}), encoding="utf-8")
    (run_dir / "events.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    report = analyze_cache(run_dir)
    assert report.compaction_cold_prefills == 1
    assert report.compaction_reprefilled_tokens == 350

    run = load_trace_run(run_dir)
    assert any(e.event_type == "clear_skipped_cost_aware" for e in run.compaction_events)
