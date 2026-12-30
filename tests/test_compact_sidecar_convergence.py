"""Behavior tests for Issue 01: Compaction Sidecar Convergence (Axis A / 5A).

Covers:
1. Stage ordering: clear (0.55) < precompute (~0.70) < swap (0.85), COMPACT_CLEAR_MIN_TOKENS (16_000),
   no clearing underneath a non-stale active/ready Sidecar, and no premature sync escalation in clear band.
2. Incremental Sidecar: Anchor + Masked Delta capped at 36k input tokens with tools=[] (replacing 3-way
   output section sharding), keeping single-call Cache-Safe Forking only for small first-pass deltas.
3. Per-attempt dynamic timeout budgets: clamp(base + input_tokens / rate * 2.5, 60, 240), attempt isolation.
4. Sidecar circuit breaker: 2 consecutive failures trip a 5-turn cooldown per prefix span and fall back
   to sync incremental compaction.
5. Single-slot endpoint skip: skip concurrent background Sidecar when free_slots_for_bg(shared_with_lead=True) == 0.
6. Sync inflation guard: abort swap when new_tokens >= original_tokens and fall back to truncation + Context Pointers.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from penna.config.defaults import CONSTANTS, float_constant, int_constant
from penna.context.compact import CompactionConfig, estimate_tokens
from penna.context.compact_incremental import SIDECAR_COLD_SYSTEM_PROMPT
from penna.context.precompute import (
    SIDECAR_BREAKER_COOLDOWN_TURNS,
    SIDECAR_BREAKER_FAILURE_THRESHOLD,
    SIDECAR_INCREMENTAL_INPUT_CAP_TOKENS,
    ShardFailed,
    Sidecar,
    SidecarCircuitBreaker,
    SidecarState,
    WindowTooSmallError,
    _build_incremental_sidecar_request,
    _single,
    dynamic_sidecar_timeout_s,
    prefix_hash,
    prefix_span_key,
    run_shards,
    text_hash,
)
from penna.context.session import Session
from penna.model.client import ModelHTTPError
from penna.model.dialect import WindowFact
from penna.model.endpoint import Endpoint
from penna.runtime.core.compaction import (
    Tokens,
    compact_context,
)
from penna.runtime.core.compaction_sidecar import (
    can_run_concurrent_sidecar,
    has_bg_slot,
)
from penna.utils import events as ev
from tests.agent_factory import make_agent

_NINE_SECTION_REPLY = (
    "## 1. Primary Request and Intent\nFix the compaction pipeline.\n\n"
    "## 2. Key Technical Concepts\nIncremental Sidecar.\n\n"
    "## 3. Files and Code Sections\nsrc/penna/context/precompute.py\n\n"
    "## 4. Errors and Fixes\nRemoved 3-way sharding.\n\n"
    "## 5. Problem Solving\nMasked delta cap at 36k tokens.\n\n"
    "## 6. All user messages\n<all-user-messages>\n<user-message>\nFix compaction\n</user-message>\n</all-user-messages>\n\n"
    "## 7. Pending Tasks\nRun verification.\n\n"
    "## 8. Current Work\nWriting tests.\n\n"
    "## 9. Optional Next Step\nReport completion."
)


def _tool_round(call_id: str, name: str, args: dict[str, str], result: str) -> list[dict[str, object]]:
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": result},
    ]


class _ScriptedModel:
    name = "fake-sidecar"

    def __init__(
        self,
        replies: list[str | BaseException | list[ev.Event]],
        *,
        window_tokens: int = 128_000,
        delays: list[float] | None = None,
    ) -> None:
        self._replies = list(replies)
        self._delays = list(delays or [])
        self.calls = 0
        self.requests: list[tuple[list[dict[str, object]], list[dict[str, object]]]] = []
        self.window = (
            WindowFact(tokens=window_tokens, source="setting", engine_tokens=None, setting_tokens=window_tokens)
            if window_tokens > 0
            else None
        )
        self.endpoint: Endpoint | None = None

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> AsyncIterator[ev.Event]:
        idx = self.calls
        self.calls += 1
        self.requests.append(([dict(m) for m in messages], [dict(t) for t in tools]))
        if idx < len(self._delays) and self._delays[idx] > 0:
            await asyncio.sleep(self._delays[idx])
        item = self._replies[idx] if idx < len(self._replies) else _NINE_SECTION_REPLY
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, list):
            for event in item:
                yield event
            return
        yield ev.TextDelta(text=item)
        yield ev.StreamDone(finish_reason="stop")


class _LeadSlotMember:
    def __init__(self, endpoint: Endpoint, limit: int) -> None:
        self.endpoint = endpoint
        self.concurrency_setting: int | None = limit
        self.global_concurrency: int | None = None

    def derived_concurrency(self) -> int:
        return 1


def _make_endpoint(limit: int) -> Endpoint:
    ep = Endpoint()
    ep.members.append(_LeadSlotMember(ep, limit))
    ep.refresh()
    return ep


# --------------------------------------------------------------------------------------------------
# 1. Stage ordering: clear (0.55) < precompute (~0.70) < swap (0.85), COMPACT_CLEAR_MIN_TOKENS
# --------------------------------------------------------------------------------------------------


def test_stage_ordering_clear_below_precompute_below_swap_and_min_tokens() -> None:
    assert float_constant("COMPACT_SOFT_RATIO") == pytest.approx(0.55)
    assert float_constant("COMPACT_PRECOMPUTE_RATIO") == pytest.approx(0.82)
    assert float_constant("COMPACT_HARD_RATIO") == pytest.approx(0.85)
    assert int_constant("COMPACT_CLEAR_MIN_TOKENS") == 16_000
    assert "COMPACT_CLEAR_MIN_TOKENS" in CONSTANTS

    cfg = CompactionConfig.for_window(128_000, strategy="precompute")
    # usable = 120_000 -> clear_at = 66_000 (0.55), precompute_at = 83_640 (0.697), summarize_at = 102_000 (0.85)
    assert 0 < cfg.clear_at < cfg.precompute_at < cfg.summarize_at
    assert cfg.clear_at == 66_000
    assert cfg.summarize_at == 102_000
    assert cfg.precompute_at == int(cfg.summarize_at * 0.82)
    assert cfg.clear_at_least == 16_000

    capped = CompactionConfig.for_window(128_000, strategy="precompute", swap_cap=40_000)
    assert 0 < capped.clear_at < capped.precompute_at < capped.summarize_at == 40_000


def test_clear_skips_active_sidecar_and_does_not_escalate_early(tmp_path: Path) -> None:
    window = 128_000
    cfg = CompactionConfig.for_window(window, strategy="precompute")

    async def _run() -> None:
        # Case 1: valid PENDING sidecar exists -> ToolOutputClearer must NOT clear underneath it
        model = _ScriptedModel([_NINE_SECTION_REPLY], window_tokens=window)
        agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent.scope.session.messages = [
            {"role": "user", "content": "Inspect big output."},
            *_tool_round("old1", "Bash", {"command": "cat big.log"}, "log data line " * 6_000),  # ~21k tokens
            {"role": "assistant", "content": "Analysis " + ("alpha beta gamma delta " * 8_500)},  # ~51k tokens
            *_tool_round("r1", "Read", {"file_path": "a.py"}, "1\tx=1\n"),
            *_tool_round("r2", "Read", {"file_path": "b.py"}, "1\tx=2\n"),
            *_tool_round("r3", "Read", {"file_path": "c.py"}, "1\tx=3\n"),
            {"role": "assistant", "content": "Ready."},
        ]
        view = agent.scope.session.model_messages()
        sc = Sidecar(
            snapshot=len(view) - 1,
            prefix_hash=prefix_hash(view, len(view) - 1),
            system_hash=text_hash(agent.system_prompt_without_mode()),
            prefix_epoch=agent.scope.session.prefix_epoch,
            prefix_refs=tuple(view[:-1]),
        )
        agent.sidecar = sc
        tokens = Tokens()
        before = tokens.current(agent.system_prompt(), view)
        assert cfg.clear_at <= before < cfg.precompute_at
        events = [e async for e in compact_context(agent, tokens, "Inspect big output.")]
        assert not any(isinstance(e, ev.CompactionStarted) and e.kind == "clear" for e in events)
        assert agent.sidecar is sc
        assert sc.state is SidecarState.PENDING
        assert model.calls == 0

        # Case 2: low-yield clear (< 16_000) in [clear_at, precompute_at) -> no clear, no sync escalation
        agent2 = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent2.scope.session.messages = [
            {"role": "user", "content": "Review narrative."},
            *_tool_round("tiny", "Bash", {"command": "echo hi"}, "small output " * 200),  # ~650 tokens (< 16k)
            {"role": "assistant", "content": "Long narrative " + ("alpha beta gamma delta " * 12_000)},
            *_tool_round("r1", "Read", {"file_path": "a.py"}, "1\tx=1\n"),
            *_tool_round("r2", "Read", {"file_path": "b.py"}, "1\tx=2\n"),
            *_tool_round("r3", "Read", {"file_path": "c.py"}, "1\tx=3\n"),
            {"role": "assistant", "content": "Done."},
        ]
        tokens2 = Tokens()
        before2 = tokens2.current(agent2.system_prompt(), agent2.scope.session.model_messages())
        assert cfg.clear_at <= before2 < cfg.precompute_at
        events2 = [e async for e in compact_context(agent2, tokens2, "Review narrative.")]
        assert not any(isinstance(e, ev.CompactionStarted) for e in events2)
        assert agent2.sidecar is None
        assert model.calls == 0

        # Case 3: high-yield clear (>= 16_000) in [clear_at, precompute_at) -> clears cleanly without starting Sidecar
        agent3 = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent3.scope.session.messages = [
            {"role": "user", "content": "Inspect big output."},
            *_tool_round("old_huge", "Bash", {"command": "cat big.log"}, "log data line " * 6_000),  # ~21k tokens
            {"role": "assistant", "content": "Analysis " + ("alpha beta gamma delta " * 8_500)},  # ~51k tokens
            *_tool_round("r1", "Read", {"file_path": "a.py"}, "1\tx=1\n"),
            *_tool_round("r2", "Read", {"file_path": "b.py"}, "1\tx=2\n"),
            *_tool_round("r3", "Read", {"file_path": "c.py"}, "1\tx=3\n"),
            {"role": "assistant", "content": "Ready."},
        ]
        tokens3 = Tokens()
        before3 = tokens3.current(agent3.system_prompt(), agent3.scope.session.model_messages())
        assert cfg.clear_at <= before3 < cfg.precompute_at
        events3 = [e async for e in compact_context(agent3, tokens3, "Inspect big output.")]
        done3 = [e for e in events3 if isinstance(e, ev.CompactionDone)]
        assert len(done3) == 1 and done3[0].kind == "clear"
        assert done3[0].tokens_after < cfg.precompute_at
        assert agent3.sidecar is None
        assert model.calls == 0

    asyncio.run(_run())


# --------------------------------------------------------------------------------------------------
# 2. Incremental Sidecar: Anchor + Masked Delta capped at 36k, Cache-Safe Forking for small pass 1
# --------------------------------------------------------------------------------------------------


def test_run_shards_anchored_and_large_first_pass_use_masked_delta_cap_and_no_tools() -> None:
    cfg = CompactionConfig.for_window(128_000, strategy="precompute")
    sample_tools: list[dict[str, object]] = [
        {"type": "function", "function": {"name": "Read", "description": "Read a file", "parameters": {"type": "object"}}}
    ]

    async def _run() -> None:
        # A. Anchored pass with large tool output (> 36k total): single call, tools=[], <prior-summary>, <= 36k
        anchored_main: list[dict[str, object]] = [
            {"role": "system", "content": "You are Penna."},
            {
                "role": "user",
                "content": "<conversation-summary>\n1. Prior fact: keep parser fast.\n</conversation-summary>",
            },
            *_tool_round("t1", "Bash", {"command": "pytest"}, "verbose output line " * 10_000),  # ~50k tokens
            {"role": "assistant", "content": "Continuing " + ("detail " * 5_000)},
            {"role": "user", "content": "Summarize delta."},
        ]
        m_inc = _ScriptedModel([_NINE_SECTION_REPLY], window_tokens=128_000)
        await run_shards(
            m_inc,
            anchored_main,
            sample_tools,
            snapshot=len(anchored_main) - 1,
            cfg=cfg,
            shares_server=True,
            window=128_000,
            cold_budget=100_000,
        )
        assert m_inc.calls == 1
        req_msgs, req_tools = m_inc.requests[0]
        assert req_tools == []
        assert estimate_tokens(req_msgs) <= SIDECAR_INCREMENTAL_INPUT_CAP_TOKENS + 50
        joined = "\n".join(str(m.get("content") or "") for m in req_msgs)
        assert "<prior-summary>" in joined
        assert "Prior fact: keep parser fast." in joined

        # B. Large first-pass (> 36k, no prior summary): single call (NO 3-way sharding), tools=[], <= 36k
        large_first: list[dict[str, object]] = [
            {"role": "system", "content": "You are Penna."},
            {"role": "user", "content": "Audit large trace."},
            *_tool_round("t1", "Bash", {"command": "cat huge.log"}, "trace entry payload " * 10_000),
            {"role": "assistant", "content": "Huge notes " + ("reasoning " * 8_000)},
            {"role": "user", "content": "Keep going."},
        ]
        m_big = _ScriptedModel([_NINE_SECTION_REPLY], window_tokens=128_000)
        await run_shards(
            m_big,
            large_first,
            sample_tools,
            snapshot=len(large_first) - 1,
            cfg=cfg,
            shares_server=True,
            window=128_000,
            cold_budget=100_000,
        )
        assert m_big.calls == 1, "Must not fan out into 3-way section shards"
        big_msgs, big_tools = m_big.requests[0]
        assert big_tools == []
        assert estimate_tokens(big_msgs) <= SIDECAR_INCREMENTAL_INPUT_CAP_TOKENS + 50

        # C. Small first-pass (<= 36k, no prior summary, same server/window): Cache-Safe Forking keeps tools
        small_first: list[dict[str, object]] = [
            {"role": "system", "content": "You are Penna."},
            {"role": "user", "content": "Fix typo."},
            {"role": "assistant", "content": "Fixed typo in README.md."},
            {"role": "user", "content": "What next?"},
        ]
        m_small = _ScriptedModel([_NINE_SECTION_REPLY], window_tokens=128_000)
        await run_shards(
            m_small,
            small_first,
            sample_tools,
            snapshot=3,
            cfg=cfg,
            shares_server=True,
            window=128_000,
            cold_budget=100_000,
        )
        assert m_small.calls == 1
        _small_msgs, small_tools = m_small.requests[0]
        assert small_tools == sample_tools

        # D. Tiny separate worker window where even an indivisible unit overflows raises WindowTooSmallError
        tiny_worker_main: list[dict[str, object]] = [
            {"role": "system", "content": "You are Penna."},
            {"role": "user", "content": "Start."},
            *_tool_round("indivisible", "Bash", {"command": "echo x"}, "data " * 2_000),
            {"role": "user", "content": "Next."},
        ]
        m_tiny = _ScriptedModel([_NINE_SECTION_REPLY], window_tokens=512)
        with pytest.raises(WindowTooSmallError):
            await run_shards(
                m_tiny,
                tiny_worker_main,
                sample_tools,
                snapshot=len(tiny_worker_main) - 1,
                cfg=cfg,
                shares_server=False,
                window=512,
                cold_budget=512,
                window_matches_lead=False,
            )

    asyncio.run(_run())


# --------------------------------------------------------------------------------------------------
# 3. Per-attempt dynamic timeout budgets
# --------------------------------------------------------------------------------------------------


def test_dynamic_sidecar_timeout_budget_and_per_attempt_isolation() -> None:
    assert dynamic_sidecar_timeout_s(0) == 60.0
    assert dynamic_sidecar_timeout_s(10_000) == pytest.approx(80.0)
    assert dynamic_sidecar_timeout_s(36_000) == pytest.approx(210.0)
    assert dynamic_sidecar_timeout_s(100_000) == 240.0

    cfg = CompactionConfig.for_window(128_000, strategy="precompute")
    main_msgs: list[dict[str, object]] = [
        {"role": "system", "content": "Sys."},
        {"role": "user", "content": "Hello."},
        {"role": "assistant", "content": "Hi."},
    ]

    async def _run() -> None:
        # TimeoutError fails fast in 1 attempt without a blind 2x retry; timeout_for_tokens receives input tokens
        seen_tokens: list[int] = []

        def _timeout(input_tokens: int) -> float:
            seen_tokens.append(input_tokens)
            return 0.15

        m_fail = _ScriptedModel(["late1", _NINE_SECTION_REPLY], window_tokens=128_000, delays=[0.4, 0.0])
        with pytest.raises(TimeoutError, match="timed out"):
            await run_shards(
                m_fail,
                main_msgs,
                [],
                snapshot=2,
                cfg=cfg,
                shares_server=True,
                window=128_000,
                cold_budget=64_000,
                timeout_for_tokens=_timeout,
            )
        assert m_fail.calls == 1
        assert len(seen_tokens) == 1 and seen_tokens[0] > 0

    asyncio.run(_run())


# --------------------------------------------------------------------------------------------------
# 4. Sidecar circuit breaker (2 consecutive failures -> 5-turn cooldown per prefix span)
# --------------------------------------------------------------------------------------------------


def test_sidecar_circuit_breaker_state_and_prefix_span_key() -> None:
    breaker = SidecarCircuitBreaker()
    assert breaker.failure_threshold == SIDECAR_BREAKER_FAILURE_THRESHOLD == 2
    assert breaker.cooldown_turns == SIDECAR_BREAKER_COOLDOWN_TURNS == 5

    k1 = prefix_span_key([{"role": "user", "content": "anchor A"}], "sys-1")
    k1_appended = prefix_span_key(
        [{"role": "user", "content": "anchor A"}, {"role": "assistant", "content": "reply"}],
        "sys-1",
    )
    k2_anchor = prefix_span_key([{"role": "user", "content": "anchor B"}], "sys-1")
    k3_sys = prefix_span_key([{"role": "user", "content": "anchor A"}], "sys-2")
    assert k1 == k1_appended
    assert k1 != k2_anchor
    assert k1 != k3_sys

    assert breaker.allow(k1) is True
    assert breaker.record_failure(k1, "err1") is False
    assert breaker.is_open is False
    assert breaker.allow(k1) is True

    assert breaker.record_failure(k1, "err2") is True
    assert breaker.is_open is True
    assert breaker.cooldown_remaining == 5

    for expected_left in (4, 3, 2, 1, 0):
        assert breaker.allow(k1) is False
        breaker.advance_turn(k1)
        assert breaker.cooldown_remaining == expected_left
    assert breaker.allow(k1) is True
    assert breaker.consecutive_failures == 0

    # Changing prefix span resets span state immediately (2 failures < session_failure_threshold=3)
    breaker = SidecarCircuitBreaker()
    assert breaker.record_failure(k1, "e1") is False
    assert breaker.record_failure(k1, "e2") is True
    assert breaker.allow(k2_anchor) is True
    assert breaker.is_open is False
    assert breaker.consecutive_failures == 0

    # Success resets immediately
    breaker = SidecarCircuitBreaker()
    assert breaker.record_failure(k2_anchor, "e1") is False
    breaker.record_success(k2_anchor)
    assert breaker.consecutive_failures == 0
    assert breaker.cooldown_remaining == 0


def test_sidecar_circuit_breaker_trips_and_falls_back_to_sync(tmp_path: Path) -> None:
    cfg = CompactionConfig(
        clear_at=100,
        precompute_at=200,
        summarize_at=5_000,
        keep_recent_turns=0,
        strategy="precompute",
    )

    async def _run() -> None:
        model = _ScriptedModel(
            [
                RuntimeError("boom-1a"),
                RuntimeError("boom-1b"),
                RuntimeError("boom-2a"),
                RuntimeError("boom-2b"),
                "## 1. Primary Request and Intent\nSync fallback summary.\n\n"
                "## 6. All user messages\n<all-user-messages>\n<user-message>\nwork\n</user-message>\n</all-user-messages>",
            ],
            window_tokens=64_000,
        )
        agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent.services.model_pool = None
        agent.scope.session.messages = [
            {"role": "user", "content": "work " + ("alpha " * 200)},
            {"role": "assistant", "content": "progress " + ("beta " * 200)},
        ]
        tokens = Tokens()
        before = tokens.current(agent.system_prompt(), agent.scope.session.model_messages())
        assert cfg.precompute_at <= before < cfg.summarize_at

        # Attempt 1: Sidecar starts and fails (consecutive_failures -> 1 on next pass)
        events1 = [e async for e in compact_context(agent, tokens, "work")]
        assert any(isinstance(e, ev.SidecarStarted) for e in events1)
        assert agent.sidecar is not None and agent.sidecar.task is not None
        await agent.sidecar.task

        # Attempt 2: Reports failure 1, restarts Sidecar which fails (consecutive_failures -> 2)
        events2 = [e async for e in compact_context(agent, tokens, "work")]
        assert any(isinstance(e, ev.SidecarFailed) for e in events2)
        assert tokens.sidecar_breaker.consecutive_failures == 1
        assert tokens.sidecar_breaker.is_open is False
        assert agent.sidecar is not None and agent.sidecar.task is not None
        await agent.sidecar.task

        # Attempt 3: Reports failure 2, trips breaker (Notice emitted), skips launching (cooldown 5 -> 4)
        events3 = [e async for e in compact_context(agent, tokens, "work")]
        assert any(isinstance(e, ev.SidecarFailed) for e in events3)
        assert any(isinstance(e, ev.Notice) and "暫停 5 回合" in e.text for e in events3)
        assert not any(isinstance(e, ev.SidecarStarted) for e in events3)
        assert tokens.sidecar_breaker.is_open is True
        assert tokens.sidecar_breaker.cooldown_remaining == 4

        # Next 4 turns continue skipping (3, 2, 1, 0) -> total 5 skipped turns
        for expected in (3, 2, 1, 0):
            ev_skip = [e async for e in compact_context(agent, tokens, "work")]
            assert not any(isinstance(e, ev.SidecarStarted) for e in ev_skip)
            assert tokens.sidecar_breaker.cooldown_remaining == expected

        # Verify sync fallback works cleanly when reaching summarize_at while breaker is open
        tokens.sidecar_breaker.record_failure(tokens.sidecar_breaker.prefix_span_key, "re-trip")
        tokens.sidecar_breaker.record_failure(tokens.sidecar_breaker.prefix_span_key, "re-trip-2")
        assert tokens.sidecar_breaker.is_open is True
        agent.scope.session.messages.append({"role": "user", "content": "more " + ("gamma " * 1_600)})
        agent.scope.session.messages.append({"role": "assistant", "content": "more reply " + ("delta " * 1_600)})
        tokens.reset()
        sync_events = [e async for e in compact_context(agent, tokens, "work")]
        done = [e for e in sync_events if isinstance(e, ev.CompactionDone)]
        assert any(d.kind == "summary" and d.tokens_after < d.tokens_before for d in done)

    asyncio.run(_run())


# --------------------------------------------------------------------------------------------------
# 5. Single-slot endpoint skip
# --------------------------------------------------------------------------------------------------


def test_single_slot_endpoint_skips_concurrent_sidecar_and_releases_reservation(tmp_path: Path) -> None:
    async def _run() -> None:
        # limit=1 shared with lead -> always skip (with or without own reservation)
        ep1 = _make_endpoint(1)
        assert has_bg_slot(ep1, has_own_reservation=False) is False
        res1 = ep1.reserve()
        assert ep1.reserved == 1
        assert has_bg_slot(ep1, has_own_reservation=True) is False
        res1.release()
        assert ep1.reserved == 0

        # limit=2 shared with lead: idle -> allow (even accounting for own reservation)
        ep2 = _make_endpoint(2)
        assert has_bg_slot(ep2, has_own_reservation=False) is True
        res2 = ep2.reserve()
        assert has_bg_slot(ep2, has_own_reservation=True) is True

        # limit=2 shared with lead while lead holds 1 active slot -> skip
        await ep2.semaphore.acquire()
        try:
            assert has_bg_slot(ep2, has_own_reservation=True) is False
        finally:
            ep2.semaphore.release()

        # limit=2 with fresh live /slots saying server_free=1 -> skip even with own reservation
        ep2.slots_cache.server_free = 1
        ep2.slots_cache.fetched_at = time.monotonic()
        assert has_bg_slot(ep2, has_own_reservation=True) is False
        res2.release()

        # Standalone lead model with limit=1 endpoint skips concurrent Sidecar
        model = _ScriptedModel([_NINE_SECTION_REPLY], window_tokens=64_000)
        model.endpoint = ep1
        cfg = CompactionConfig(
            clear_at=100,
            precompute_at=200,
            summarize_at=50_000,
            keep_recent_turns=0,
            strategy="precompute",
        )
        agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
        orig_pool = agent.services.model_pool
        agent.services.model_pool = None
        agent.scope.session.messages = [
            {"role": "user", "content": "work " + ("alpha " * 200)},
            {"role": "assistant", "content": "reply " + ("beta " * 200)},
        ]
        events = [e async for e in compact_context(agent, Tokens(), "work")]
        assert not any(isinstance(e, ev.SidecarStarted) for e in events)
        assert agent.sidecar is None
        assert model.calls == 0

        # Pool-backed separate compact endpoint returns True even when lead endpoint has limit=1
        from penna.runtime.core.compaction import _SummaryDispatch

        agent.services.model_pool = orig_pool
        dispatched_separate = _SummaryDispatch(
            model=model,
            reservation=None,
            shares_for_prefix=False,
            worker_window=64_000,
            overflowed=False,
            shared_with_lead_ep=False,
        )
        assert can_run_concurrent_sidecar(agent, dispatched_separate) is True
        dispatched_shared_1 = _SummaryDispatch(
            model=model,
            reservation=ep1.reserve(),
            shares_for_prefix=True,
            worker_window=64_000,
            overflowed=False,
            shared_with_lead_ep=True,
        )
        try:
            assert can_run_concurrent_sidecar(agent, dispatched_shared_1) is False
        finally:
            assert dispatched_shared_1.reservation is not None
            dispatched_shared_1.reservation.release()
        assert ep1.reserved == 0

    asyncio.run(_run())


# --------------------------------------------------------------------------------------------------
# 6. Sync inflation guard: abort swap and fall back to truncation + Context Pointers
# --------------------------------------------------------------------------------------------------


def test_sync_inflation_guard_aborts_swap_and_falls_back_to_pointers(tmp_path: Path) -> None:
    inflated = "MASSIVE INFLATED SUMMARY " * 2_000
    model = _ScriptedModel([inflated], window_tokens=64_000)
    cfg = CompactionConfig(clear_at=100, summarize_at=200, keep_recent_turns=1, strategy="sync")
    agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
    tail_marker = "UNIQUE_RECENT_TAIL_MARKER"
    agent.scope.session.messages = [
        {"role": "user", "content": "Analyze report " + ("detail " * 600)},
        {"role": "assistant", "content": "Findings " + ("notes " * 600)},
        {"role": "user", "content": f"Final question {tail_marker}"},
    ]
    tokens = Tokens()

    async def _run() -> list[ev.Event]:
        return [e async for e in compact_context(agent, tokens, "Analyze report")]

    events = asyncio.run(_run())
    done = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert len(done) == 1
    assert done[0].tokens_after < done[0].tokens_before
    assert "摘要膨脹" in done[0].detail
    assert "Context Pointer" in done[0].detail

    joined = "\n".join(str(m.get("content") or "") for m in agent.scope.session.messages)
    assert "MASSIVE INFLATED SUMMARY" not in joined
    assert tail_marker in joined
    assert tokens.summary_failures == 1


# --------------------------------------------------------------------------------------------------
# 7. Cold-path conditioning, deterministic no-retry, and cross-span session circuit breaker
# --------------------------------------------------------------------------------------------------


def test_cold_path_conditioning_uses_cold_system_prompt_and_flattens_tools_while_hot_path_unchanged() -> None:
    cfg = CompactionConfig.for_window(128_000, strategy="precompute")
    lead_system = "LEAD_SYSTEM_PROMPT_WITH_TOOLS"
    sample_tools: list[dict[str, object]] = [
        {"type": "function", "function": {"name": "Bash", "description": "Run shell", "parameters": {"type": "object"}}}
    ]
    anchored_main: list[dict[str, object]] = [
        {"role": "system", "content": lead_system},
        {
            "role": "user",
            "content": "<conversation-summary>\n1. Prior verified note.\n</conversation-summary>",
        },
        {"role": "user", "content": "Run the test suite."},
        {
            "role": "assistant",
            "content": "Running pytest now.",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "Bash", "arguments": '{"command":"pytest -q"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "5 passed in 0.2s"},
        {"role": "user", "content": "Next task."},
    ]
    snapshot_before = json.dumps(anchored_main, sort_keys=True)

    async def _run() -> None:
        m_cold = _ScriptedModel([_NINE_SECTION_REPLY], window_tokens=128_000)
        await run_shards(
            m_cold,
            anchored_main,
            sample_tools,
            snapshot=len(anchored_main) - 1,
            cfg=cfg,
            shares_server=True,
            window=128_000,
            cold_budget=100_000,
        )
        assert m_cold.calls == 1
        req_msgs, req_tools = m_cold.requests[0]
        assert req_tools == []
        assert len(req_msgs) == 2
        assert req_msgs[0] == {"role": "system", "content": SIDECAR_COLD_SYSTEM_PROMPT}
        assert lead_system not in str(req_msgs[0]["content"])
        assert req_msgs[1]["role"] == "user"
        assert all(m.get("role") != "tool" for m in req_msgs)
        assert all("tool_calls" not in m for m in req_msgs)
        user_body = str(req_msgs[1]["content"])
        assert "<conversation-transcript>" in user_body
        assert "</conversation-transcript>" in user_body
        assert "[User]\nRun the test suite." in user_body
        assert "[Assistant]\nRunning pytest now." in user_body
        assert '[Tool Call: Bash({"command":"pytest -q"})]' in user_body
        assert "[Tool Output]\n5 passed in 0.2s" in user_body
        assert "<prior-summary>" in user_body
        assert json.dumps(anchored_main, sort_keys=True) == snapshot_before

        # Empty delta body passes [system_msg, {"role": "user", "content": instruction}] cleanly
        empty_body_main: list[dict[str, object]] = [
            {"role": "system", "content": lead_system},
            {
                "role": "user",
                "content": "<conversation-summary>\n1. Prior only.\n</conversation-summary>",
            },
            {"role": "assistant", "content": "Pending"},
        ]
        empty_req, _tok = _build_incremental_sidecar_request(
            empty_body_main,
            snapshot=1,
            cfg=cfg,
            fits=True,
            window=128_000,
            cold_budget=64_000,
            local=False,
            carries_previous=True,
            extra="",
            input_cap_tokens=36_000,
        )
        assert len(empty_req) == 2
        assert empty_req[0] == {"role": "system", "content": SIDECAR_COLD_SYSTEM_PROMPT}
        assert "<conversation-transcript>" not in str(empty_req[1]["content"])

        # Hot-path small first-pass keeps original main_messages[0] and tools
        small_first: list[dict[str, object]] = [
            {"role": "system", "content": lead_system},
            {"role": "user", "content": "Fix typo."},
            {"role": "assistant", "content": "Done."},
            {"role": "user", "content": "Check."},
        ]
        m_hot = _ScriptedModel([_NINE_SECTION_REPLY], window_tokens=128_000)
        await run_shards(
            m_hot,
            small_first,
            sample_tools,
            snapshot=3,
            cfg=cfg,
            shares_server=True,
            window=128_000,
            cold_budget=100_000,
        )
        assert m_hot.calls == 1
        hot_msgs, hot_tools = m_hot.requests[0]
        assert hot_msgs[0]["content"] == lead_system
        assert hot_tools == sample_tools

    asyncio.run(_run())


def test_single_skips_retry_on_tool_call_and_timeout_but_retries_transient_errors() -> None:
    req: list[dict[str, object]] = [
        {"role": "system", "content": SIDECAR_COLD_SYSTEM_PROMPT},
        {"role": "user", "content": "Summarize."},
    ]

    async def _run() -> None:
        # ToolCallStart ("the model called a tool") is deterministic -> 1 attempt only
        m_tool = _ScriptedModel(
            [
                [ev.ToolCallStart(index=0, id="tc1", name="Read"), ev.StreamDone(finish_reason="tool_calls")],
                _NINE_SECTION_REPLY,
            ],
            window_tokens=64_000,
        )
        with pytest.raises(ShardFailed, match="the model called a tool"):
            await _single(m_tool, req, [], None)
        assert m_tool.calls == 1

        # TimeoutError fails fast -> 1 attempt only
        m_timeout = _ScriptedModel([_NINE_SECTION_REPLY, _NINE_SECTION_REPLY], window_tokens=64_000, delays=[0.3, 0.0])
        with pytest.raises(TimeoutError, match="timed out"):
            await _single(m_timeout, req, [], None, timeout_for_tokens=lambda _n: 0.05)
        assert m_timeout.calls == 1

        # Transient empty reply still gets 1 retry
        m_empty = _ScriptedModel(["", _NINE_SECTION_REPLY], window_tokens=64_000)
        out_empty = await _single(m_empty, req, [], None)
        assert out_empty == _NINE_SECTION_REPLY
        assert m_empty.calls == 2

        # Transient 5xx error still gets 1 retry
        m_5xx = _ScriptedModel([ModelHTTPError(503, "unavailable"), _NINE_SECTION_REPLY], window_tokens=64_000)
        out_5xx = await _single(m_5xx, req, [], None)
        assert out_5xx == _NINE_SECTION_REPLY
        assert m_5xx.calls == 2

    asyncio.run(_run())


def test_cross_span_session_circuit_breaker_backoff_and_reset() -> None:
    breaker = SidecarCircuitBreaker()
    k1 = prefix_span_key([{"role": "user", "content": "span 1"}], "sys")
    k2 = prefix_span_key([{"role": "user", "content": "span 2"}], "sys")
    k3 = prefix_span_key([{"role": "user", "content": "span 3"}], "sys")

    # 2 failures on k1, then span changes to k2 -> 3rd failure trips session breaker (5 turns)
    assert breaker.record_failure(k1, "err1") is False
    assert breaker.record_failure(k1, "err2") is True
    assert breaker.allow(k2) is True  # span changed, session_failure_threshold (3) not yet hit
    assert breaker.record_failure(k2, "err3") is True
    assert breaker.session_consecutive_failures == 3
    assert breaker.session_cooldown_remaining == 5
    assert breaker.active_cooldown_remaining == 5
    assert breaker.is_open is True

    # Stays open across further span changes
    assert breaker.allow(k3) is False
    assert breaker.is_open is True

    # Exponential backoff across subsequent failures: 10 -> 20 -> 40 (capped)
    assert breaker.record_failure(k3, "err4") is True
    assert breaker.session_cooldown_remaining == 10
    assert breaker.record_failure(k3, "err5") is True
    assert breaker.session_cooldown_remaining == 20
    assert breaker.record_failure(k3, "err6") is True
    assert breaker.session_cooldown_remaining == 40
    assert breaker.record_failure(k3, "err7") is True
    assert breaker.session_cooldown_remaining == 40

    # advance_turn(new_span) ticks down session_cooldown_remaining without clearing session_consecutive_failures
    breaker.advance_turn(k1)
    assert breaker.session_cooldown_remaining == 39
    assert breaker.session_consecutive_failures == 7

    # Healthy completion clears both span and session counters
    breaker.record_success(k1)
    assert breaker.is_open is False
    assert breaker.consecutive_failures == 0
    assert breaker.cooldown_remaining == 0
    assert breaker.session_consecutive_failures == 0
    assert breaker.session_cooldown_remaining == 0
    assert breaker.active_cooldown_remaining == 0

    # Full reset() also clears session state
    breaker.record_failure(k1, "e1")
    breaker.record_failure(k1, "e2")
    breaker.record_failure(k2, "e3")
    assert breaker.is_open is True
    breaker.reset()
    assert breaker.is_open is False
    assert breaker.session_consecutive_failures == 0
    assert breaker.session_cooldown_remaining == 0
