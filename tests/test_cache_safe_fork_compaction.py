"""Tests for Cache-Safe Fork compaction, raw tool-call markup guards, and 1-slot auto fork policy (#68)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from penna.context.compact import (
    CompactionConfig,
    contains_raw_tool_call_markup,
    summarize,
    summarize_on_main_prefix,
)
from penna.model.client import WindowFact
from penna.model.dialect import DIALECTS
from penna.model.endpoint import Endpoint
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.model.sampling import Sampling
from penna.runtime.core.compaction import Tokens, _summary_on_main_prefix, compact_context
from penna.utils import events as ev
from tests.agent_factory import make_agent
from tests.fake import FakeModel, text


@pytest.mark.parametrize(
    ("sample", "expected"),
    [
        ('<tool_call>\n{"name":"Read","arguments":{}}\n</tool_call>', True),
        ("Let me check.\n<tool_call><function=Read><parameter=file_path>a.py</parameter></function></tool_call>", True),
        ("<tool_call><function=Read>", True),
        ("<|tool_call|>call:Read{}", True),
        ('[TOOL_CALLS] [{"name": "Read"}]', True),
        ("The parser rejects `<tool_call>` tags cleanly.", False),
        ("We checked `<|tool_call|>` and `[TOOL_CALLS]` handling.", False),
        ("Clean summary with no markup.", False),
    ],
)
def test_contains_raw_tool_call_markup(sample: str, expected: bool) -> None:
    assert contains_raw_tool_call_markup(sample) is expected


class _RecordingForkModel(FakeModel):
    def __init__(self, turns: list[list[ev.Event]], *, window_tokens: int = 32_768, limit: int = 1) -> None:
        super().__init__(*turns)
        self.window = WindowFact(window_tokens, "engine", window_tokens, None)
        self.dialect = DIALECTS["llamacpp"]
        self.endpoint = Endpoint()
        self.endpoint.detected_dialect = "llamacpp"
        self.endpoint.semaphore.set_limit(limit)
        self.endpoint.subagent_semaphore.set_limit(limit)
        self.sampling = Sampling(effort="medium")
        self.seen_sampling: list[object] = []
        self.seen_schemas: list[object] = []

    def derived_concurrency(self) -> int:
        return self.endpoint.semaphore.limit

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        *,
        sampling: object = None,
        output_schema: object = None,
    ) -> AsyncIterator[ev.Event]:
        self.seen_sampling.append(sampling)
        self.seen_schemas.append(output_schema)
        async for item in super().stream(messages, tools):
            yield item


@pytest.mark.asyncio
async def test_summarize_rejects_raw_tool_call_markup() -> None:
    model = FakeModel(text('<tool_call>\n{"name":"Read","arguments":{}}\n</tool_call>'))
    with pytest.raises(RuntimeError, match="工具呼叫"):
        await summarize(model, "sys", [{"role": "user", "content": "hi"}])


@pytest.mark.asyncio
async def test_summarize_on_main_prefix_retry_on_tool_call_and_no_retry_on_cut() -> None:
    # Retry succeeds once on identical messages and tools.
    ok_model = FakeModel(
        text("<tool_call><function=Read></tool_call>"),
        text("Clean summary text."),
    )
    main_msgs: list[dict[str, object]] = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "u1"},
    ]
    tools: list[dict[str, object]] = [{"type": "function", "function": {"name": "Read", "parameters": {}}}]
    res = await summarize_on_main_prefix(ok_model, main_msgs, tools, "Summarize.", retry_on_tool_call=True)
    assert res == "Clean summary text."
    assert len(ok_model.requests) == 2
    assert ok_model.tools[0] == tools
    assert ok_model.tools[1] == tools
    assert ok_model.requests[0][0] == ok_model.requests[1][0]

    # Repeated tool-call markup returns None after 1 retry.
    fail_model = FakeModel(
        text("<tool_call><function=Read></tool_call>"),
        text("[TOOL_CALLS] []"),
    )
    res2 = await summarize_on_main_prefix(fail_model, main_msgs, tools, "Summarize.", retry_on_tool_call=True)
    assert res2 is None
    assert len(fail_model.requests) == 2

    # Cut reply NEVER retries.
    cut_model = FakeModel([ev.TextDelta(text="partial"), ev.StreamDone(finish_reason="length")])
    res3 = await summarize_on_main_prefix(cut_model, main_msgs, tools, "Summarize.", retry_on_tool_call=True)
    assert res3 is None
    assert len(cut_model.requests) == 1


@pytest.mark.asyncio
async def test_summary_on_main_prefix_preserves_lead_sampling_and_no_response_format(tmp_path: Path) -> None:
    model = _RecordingForkModel([text("Fork summary ok.")], window_tokens=32_768)
    agent = make_agent(tmp_path, model)
    agent.scope.session.messages = [{"role": "user", "content": "hello"}]
    main_msgs, main_tools = agent.main_request()
    res = await _summary_on_main_prefix(
        agent,
        model,
        agent.system_prompt(),
        used=200,
        extra="",
        first_kept=None,
        kept=0,
        shares_for_prefix=True,
        window=32_768,
    )
    assert res == "Fork summary ok."
    assert model.seen_sampling == [None]
    assert model.seen_schemas == [None]
    req_msgs = model.requests[0]
    req_tools = model.tools[0]
    assert req_tools == main_tools
    assert req_msgs[0] == main_msgs[0]


@pytest.mark.asyncio
async def test_single_slot_auto_threshold_uses_fork_only_and_never_cold_falls_back(tmp_path: Path) -> None:
    # 1. Valid fork succeeds on 1-slot auto threshold with 1 prefix-shared request.
    long_summary = "Summary: alpha reviewed and beta noted."
    fake_ok = _RecordingForkModel([text(long_summary)], window_tokens=32_768, limit=1)
    pool_ok = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:18200/v1", model="m1", engine="llamacpp", max_concurrency=1)},
        RoleRouting(lead="lead"),
        instances={"lead": fake_ok},  # type: ignore[dict-item]
    )
    cfg = CompactionConfig(clear_at=100, precompute_at=200, summarize_at=300, keep_recent_turns=1, strategy="precompute")
    agent_ok = make_agent(tmp_path, pool_ok.for_role("lead"), model_pool=pool_ok, compaction=cfg)
    agent_ok.scope.session.messages = [
        {"role": "user", "content": "Analyze " + ("alpha " * 300)},
        {"role": "assistant", "content": "Findings " + ("beta " * 300)},
        {"role": "user", "content": "Continue"},
    ]
    orig_tools = agent_ok.main_request()[1]
    events_ok = [e async for e in compact_context(agent_ok, Tokens(), "Continue")]
    assert len(fake_ok.requests) == 1
    assert fake_ok.tools[0] == orig_tools
    assert fake_ok.seen_sampling == [None]
    done_ok = [e for e in events_ok if isinstance(e, ev.CompactionDone)]
    assert len(done_ok) == 1
    assert done_ok[0].tokens_after < done_ok[0].tokens_before

    # 2. When fork cannot fit window, 1-slot auto threshold emits 0 LLM calls and preserves messages unchanged.
    fake_tight = _RecordingForkModel([text("unused")], window_tokens=512, limit=1)
    pool_tight = ModelPool(
        {"lead": ModelNodeConfig(name="lead", base_url="http://127.0.0.1:18201/v1", model="m1", engine="llamacpp", max_concurrency=1)},
        RoleRouting(lead="lead"),
        instances={"lead": fake_tight},  # type: ignore[dict-item]
    )
    agent_tight = make_agent(tmp_path, pool_tight.for_role("lead"), model_pool=pool_tight, compaction=cfg)
    agent_tight.scope.session.messages = [
        {"role": "user", "content": "Analyze " + ("alpha " * 300)},
        {"role": "assistant", "content": "Findings " + ("beta " * 300)},
        {"role": "user", "content": "Continue"},
    ]
    orig_msgs = list(agent_tight.scope.session.messages)
    events_tight = [e async for e in compact_context(agent_tight, Tokens(), "Continue")]
    assert fake_tight.requests == []
    assert agent_tight.scope.session.messages == orig_msgs
    done_tight = [e for e in events_tight if isinstance(e, ev.CompactionDone)]
    assert len(done_tight) == 1
    assert "Cache-Safe Fork" in done_tight[0].detail
