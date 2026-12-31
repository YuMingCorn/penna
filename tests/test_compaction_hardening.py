"""Behavior tests for compaction hardening against real trace pathologies:

1. sub44: 231KB malformed Bash tool-call args externalized to valid JSON stub + <context-pointer>,
   old Write/Edit/Bash inputs externalized on Layer-1 clear, and low-yield / >=75% clears escalate
   immediately to summary in the same compaction cycle instead of thrashing.
2. hgk_v5: single user turn with 100 tiny <context-pointer> tool-call rounds splits cleanly keeping
   <= 6 recent rounds (never 179 messages) with intact pairing; redundant [already in context:]
   and repeated identical permission-denial pairs are stripped cleanly.
3. Summary tag sanitization: model-emitted </conversation-summary> and <end-of-recovery-header/>
   produce zero nested/duplicate tags in summary_message() and recovery_header().
4. Post-summary reduction check: inflated summaries (after >= before) are rejected and trip the
   3-failure auto-compaction health breaker.
5. Precompute sidecar: Lead under precompute has clear_at < summarize_at, manual /compact without
   extra instructions swaps a ready sidecar with zero LLM calls, and /clear, /rewind, or manual
   /compact with extra instructions immediately cancel in-flight sidecar tasks.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from penna.context.compact import (
    MAX_TAIL_TOOL_ROUNDS,
    OVERSIZED_TOOL_INPUT_CHARS,
    RECOVERY_HEADER_END,
    CompactionConfig,
    clear_old_tool_outputs,
    context_pointer,
    estimate_tokens,
    externalize_tool_call_inputs,
    fit_tool_results,
    recovery_header,
    sanitize_summary_tags,
    select_recent_tail,
    strip_tail_noise,
    summary_message,
)
from penna.context.precompute import Sidecar, SidecarState, prefix_hash, text_hash
from penna.context.session import Session
from penna.model.dialect import WindowFact
from penna.runtime.core.compaction import (
    MAX_CONSECUTIVE_SUMMARY_FAILURES,
    Tokens,
    compact_context,
    compact_now,
)
from penna.utils import events as ev

from .agent_factory import make_agent


def _assert_pairing_and_roles(messages: list[dict[str, Any]]) -> None:
    pending: list[str] = []
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "assistant":
            assert not pending, f"Unanswered tool calls {pending} before assistant at {i}"
            pending = [str(tc["id"]) for tc in (m.get("tool_calls") or ())]
        elif role == "tool":
            cid = str(m.get("tool_call_id") or "")
            assert pending and cid == pending[0], f"Broken pairing at {i}: got {cid!r}, expected {pending!r}"
            pending.pop(0)
        else:
            assert not pending, f"Unanswered tool calls {pending} before {role} at {i}"
    assert not pending, f"Trailing unanswered tool calls: {pending}"
    roles = [m.get("role") for m in messages if m.get("role") != "system"]
    for a, b in zip(roles, roles[1:]):
        assert not (a == "user" and b == "user"), f"Adjacent user messages break strict chat templates: {roles}"


def _tool_round(
    call_id: str,
    name: str,
    raw_args: str | dict[str, Any],
    result: str,
    *,
    assistant_text: str = "",
) -> list[dict[str, Any]]:
    args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
    return [
        {
            "role": "assistant",
            "content": assistant_text,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": args_str},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": result},
    ]


class _FakeModel:
    name = "fake-compact"

    def __init__(self, replies: list[str], *, window_tokens: int = 64_000) -> None:
        self._replies = list(replies)
        self.calls = 0
        self.requests: list[list[dict[str, Any]]] = []
        self.window = (
            WindowFact(tokens=window_tokens, source="setting", engine_tokens=None, setting_tokens=window_tokens)
            if window_tokens > 0
            else None
        )

    async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
        self.calls += 1
        self.requests.append(messages)
        text = self._replies.pop(0) if self._replies else "Concise summary."
        yield ev.TextDelta(text=text)
        yield ev.StreamDone(finish_reason="stop")


# --------------------------------------------------------------------------------------------------
# 1. sub44: 231KB malformed Bash tool-call args & low-yield / >=75% immediate escalation
# --------------------------------------------------------------------------------------------------


def test_sub44_malformed_231kb_bash_args_externalized_with_spill_and_valid_json(tmp_path: Path) -> None:
    malformed_231kb = '{"command": "python -c \\"' + ("A" * 231_000)  # truncated, broken JSON
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Run the build check."},
        *_tool_round(
            "call_sub44",
            "Bash",
            malformed_231kb,
            "Error: invalid arguments for Bash: Unterminated string. Call the tool again with a valid JSON object.",
        ),
    ]
    spill_dir = tmp_path / "work" / "traces" / "tool_inputs"
    new_msgs, changed = externalize_tool_call_inputs(
        messages,
        spill_dir=spill_dir,
        workdir=tmp_path / "work",
    )

    assert changed == 1
    _assert_pairing_and_roles(new_msgs)
    rewritten_args = new_msgs[1]["tool_calls"][0]["function"]["arguments"]
    assert len(rewritten_args) < 1_500
    parsed = json.loads(rewritten_args)
    assert parsed["_externalized"] is True
    assert parsed["tool"] == "Bash"
    assert parsed["original_chars"] == len(malformed_231kb)
    assert "<context-pointer " in parsed["context_pointer"]
    assert 'kind="tool_input"' in parsed["context_pointer"]
    assert "traces/tool_inputs/" in parsed["context_pointer"]

    spilled_files = list(spill_dir.glob("tool_input-Bash-call_sub44-*.txt"))
    assert len(spilled_files) == 1
    assert spilled_files[0].read_text(encoding="utf-8") == malformed_231kb

    # Idempotent: second pass changes nothing
    again, changed_again = externalize_tool_call_inputs(new_msgs, spill_dir=spill_dir, workdir=tmp_path / "work")
    assert changed_again == 0
    assert again == new_msgs


def test_stage1_clear_externalizes_old_write_edit_bash_inputs_and_protects_recent_tail(tmp_path: Path) -> None:
    big_content = "x" * (OVERSIZED_TOOL_INPUT_CHARS + 2_000)
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "Write files and run script."},
        *_tool_round("c1", "Write", {"file_path": "old.py", "content": big_content}, "Wrote old.py"),
        *_tool_round("c2", "Edit", {"file_path": "old.py", "old_string": "a", "new_string": big_content}, "Edited old.py"),
        *_tool_round("c3", "Bash", {"command": "echo " + big_content}, "ok"),
        # Recent protected tail (keep=1): valid Write must stay intact
        *_tool_round("c4", "Write", {"file_path": "recent.py", "content": big_content}, "Wrote recent.py"),
    ]
    working = [dict(m) for m in messages]
    cleared = clear_old_tool_outputs(working, keep=1, spill_dir=tmp_path / "spill", workdir=tmp_path)

    assert set(cleared) >= {"c1", "c2", "c3"}
    assert "c4" not in cleared
    _assert_pairing_and_roles(working)
    for idx, expected_file in ((1, "old.py"), (3, "old.py"), (5, None)):
        stub = json.loads(working[idx]["tool_calls"][0]["function"]["arguments"])
        assert stub["_externalized"] is True
        assert "<context-pointer " in stub["context_pointer"]
        if expected_file:
            assert stub["file_path"] == expected_file
    # Protected recent Write stays verbatim
    recent_args = json.loads(working[7]["tool_calls"][0]["function"]["arguments"])
    assert recent_args["content"] == big_content


def test_sub44_broken_231kb_call_never_survives_fit_summary_or_swap(tmp_path: Path) -> None:
    malformed_231kb = '{"command": "' + ("B" * 231_000)
    error_res = "Error: invalid arguments for Bash: Unterminated string."
    # 1. fit_tool_results sanitizes unread broken call immediately
    msgs_fit: list[dict[str, Any]] = [
        {"role": "user", "content": "Do work"},
        *_tool_round("bad1", "Bash", malformed_231kb, error_res),
    ]
    shortened = fit_tool_results(msgs_fit, max_tokens=2_000, spill_dir=tmp_path / "fit_spill", workdir=tmp_path)
    assert "bad1" in shortened
    parsed_fit = json.loads(msgs_fit[1]["tool_calls"][0]["function"]["arguments"])
    assert parsed_fit["_externalized"] is True
    assert "<context-pointer " in parsed_fit["context_pointer"]

    # 2. _swap (precompute sidecar swap) sanitizes broken 231KB call sitting in the post-snapshot tail
    async def _run_swap() -> list[dict[str, Any]]:
        model = _FakeModel([], window_tokens=64_000)
        cfg = CompactionConfig.for_window(64_000, strategy="precompute")
        agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
        pre_messages: list[dict[str, Any]] = [
            {"role": "user", "content": "Initial task " + ("word " * 800)},
            {"role": "assistant", "content": "Done step 1. " + ("detail " * 800)},
        ]
        post_tail = _tool_round("bad_tail", "Bash", malformed_231kb, error_res)
        agent.scope.session.messages = [*pre_messages, *post_tail]
        view = agent.scope.session.model_messages()
        sc = Sidecar(
            snapshot=len(pre_messages),
            prefix_hash=prefix_hash(view, len(pre_messages)),
            system_hash=text_hash(agent.system_prompt_without_mode()),
        )
        sc.ready("## 1. Primary Request and Intent\nInitial task\n\n## 6. All user messages\n<all-user-messages>\n<user-message>\nInitial task\n</user-message>\n</all-user-messages>")
        agent.sidecar = sc
        events = [e async for e in compact_context(agent, Tokens(), "Initial task", force_reason="manual")]
        assert any(isinstance(e, ev.CompactionDone) and e.kind == "swap" for e in events)
        assert model.calls == 0
        return list(agent.scope.session.messages)

    swapped = asyncio.run(_run_swap())
    _assert_pairing_and_roles(swapped)
    serialized = json.dumps(swapped, ensure_ascii=False)
    assert "B" * 500 not in serialized
    assert "<context-pointer " in serialized

    # 3. LLMSummarizer path also sanitizes 231KB malformed call in kept tail
    async def _run_summary() -> list[dict[str, Any]]:
        model = _FakeModel(["Concise summary after broken call."], window_tokens=64_000)
        cfg = CompactionConfig.for_window(64_000, strategy="sync")
        agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent.scope.session.messages = [
            {"role": "user", "content": "Build project " + ("info " * 500)},
            {"role": "assistant", "content": "Checked deps " + ("info " * 500)},
            *_tool_round("bad_sum", "Bash", malformed_231kb, error_res),
        ]
        events = [e async for e in compact_context(agent, Tokens(), "Build project", force_reason="manual")]
        assert any(isinstance(e, ev.CompactionDone) and e.kind == "summary" and e.tokens_after < e.tokens_before for e in events)
        return list(agent.scope.session.messages)

    summarized = asyncio.run(_run_summary())
    _assert_pairing_and_roles(summarized)
    sum_serialized = json.dumps(summarized, ensure_ascii=False)
    assert "B" * 500 not in sum_serialized
    assert "<context-pointer " in sum_serialized


def test_tool_output_clearer_persists_externalized_assistant_args_across_wal_reload(tmp_path: Path) -> None:
    """When Layer-1 clear externalizes oversized old/failed assistant.tool_calls args, WAL reload preserves the stub."""
    window = 64_000
    cfg = CompactionConfig.for_window(window, strategy="sync")
    model = _FakeModel([], window_tokens=window)
    session = Session.create(tmp_path, persist=True)
    try:
        agent = make_agent(tmp_path, model, compaction=cfg, session=session)
        huge_write = "line = 1\n" * 6_000  # ~54,000 chars (~13,500 tokens > clear_at_least=6,400)
        for m in [
            {"role": "user", "content": "Generate large module."},
            *_tool_round("w_old", "Write", {"file_path": "gen.py", "content": huge_write}, "Wrote gen.py"),
            {"role": "assistant", "content": "Notes " + ("analysis " * 9_000)},
            *_tool_round("r1", "Read", {"file_path": "a.py"}, "1\ta = 1\n"),
            *_tool_round("r2", "Read", {"file_path": "b.py"}, "1\tb = 2\n"),
            *_tool_round("r3", "Read", {"file_path": "c.py"}, "1\tc = 3\n"),
            {"role": "assistant", "content": "Done."},
        ]:
            session.append(m)

        tokens = Tokens()
        before = tokens.current(agent.system_prompt(), session.messages)
        assert cfg.clear_at <= before < cfg.summarize_at, f"Expected before in clear band, got {before}"

        async def _run() -> list[ev.Event]:
            return [e async for e in compact_context(agent, tokens, "Generate large module.")]

        events = asyncio.run(_run())
        done = [e for e in events if isinstance(e, ev.CompactionDone)]
        assert len(done) == 1 and done[0].kind == "clear"
        assert done[0].tokens_after < done[0].tokens_before
        sid = session.id
    finally:
        session.close()

    reloaded = Session.load(tmp_path, sid)
    _assert_pairing_and_roles(reloaded.messages)
    stub = json.loads(reloaded.messages[1]["tool_calls"][0]["function"]["arguments"])
    assert stub["_externalized"] is True
    assert stub["file_path"] == "gen.py"
    assert "<context-pointer " in stub["context_pointer"]


def test_sub44_low_yield_or_above_75pct_clear_escalates_immediately_to_summary(tmp_path: Path) -> None:
    """When clear_outputs would save < min_reclaim (or leave >= 75% of window), skip clearing (no KV thrash)
    and escalate to LLMSummarizer in the SAME compaction cycle."""
    window = 64_000
    # usable=56_000 -> clear_at=30_800 (0.55), summarize_at=47_600 (0.85),
    # clear_at_least=min(max(16_000, 6_400), 30_800 // 3)=10_266, 75% window=48_000
    cfg = CompactionConfig.for_window(window, strategy="sync")
    assert cfg.clear_at < cfg.summarize_at
    assert cfg.clear_at_least == min(max(16_000, window // 10), max(1, cfg.clear_at // 3))

    # Case A: Low-yield clear (< min_reclaim=6_400). One tiny clearable old tool output (~300 tokens)
    # while bulk of 42_000 tokens is in assistant narrative (not clearable by Layer-1).
    async def _run_low_yield() -> tuple[list[ev.Event], int]:
        model = _FakeModel(["Compact summary of the session."], window_tokens=window)
        agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent.scope.session.messages = [
            {"role": "user", "content": "Analyze the codebase deeply."},
            *_tool_round("old1", "Bash", {"command": "echo small"}, "log line " * 140),
            {"role": "assistant", "content": "Detailed analysis " + ("alpha beta gamma delta " * 7_500)},
            *_tool_round("recent1", "Read", {"file_path": "a.py"}, "1\tprint(1)\n"),
            *_tool_round("recent2", "Read", {"file_path": "b.py"}, "1\tprint(2)\n"),
            *_tool_round("recent3", "Read", {"file_path": "c.py"}, "1\tprint(3)\n"),
            {"role": "assistant", "content": "Ready for next step."},
        ]
        tokens = Tokens()
        assert agent.window_tokens() == window
        before = tokens.current(agent.system_prompt(), agent.scope.session.messages)
        assert cfg.clear_at <= before < cfg.summarize_at, f"Expected before in clear band, got {before}"
        events = [e async for e in compact_context(agent, tokens, "Analyze the codebase deeply.")]
        return events, model.calls

    events_a, calls_a = asyncio.run(_run_low_yield())
    started_kinds_a = [e.kind for e in events_a if isinstance(e, ev.CompactionStarted)]
    done_kinds_a = [e.kind for e in events_a if isinstance(e, ev.CompactionDone)]
    assert "clear" not in started_kinds_a, f"Low-yield clear must not bust KV cache: {started_kinds_a}"
    assert done_kinds_a == ["summary"], f"Must escalate immediately to summary in same cycle: {done_kinds_a}"
    assert calls_a == 1

    # Case B: Post-clear tokens stay >= 75% of window even when reclaimed >= min_reclaim.
    # Window=128_000 -> usable=120_000 -> default clear_at=66_000 (0.55), summarize_at=102_000 (0.85),
    # clear_at_least=16_000, 75% window = 96_000.
    # With summary_ratio=0.95 -> summarize_at=114_000.
    # Build before ~ 112_700 with ~16_250 clearable old tool output -> est_post_clear ~ 96_450 >= 96_000 (75% window)!
    async def _run_above_75() -> tuple[list[ev.Event], int]:
        w_b = 128_000
        cfg_b = CompactionConfig.for_window(w_b, summary_ratio=0.95, strategy="sync")
        model = _FakeModel(["Compact summary under 75pct rule."], window_tokens=w_b)
        agent = make_agent(tmp_path, model, compaction=cfg_b, session=Session.create(tmp_path, persist=False))
        agent.scope.session.messages = [
            {"role": "user", "content": "Run full verification."},
            *_tool_round("old_big", "Bash", {"command": "pytest"}, "output token " * 5_000),  # ~16,250 tokens (>= 16,000)
            {"role": "assistant", "content": "Huge reasoning " + ("omega theta sigma kappa " * 15_950)},  # ~95,700 tokens
            *_tool_round("recent2", "Read", {"file_path": "b.py"}, "1\tx = 1\n"),
            *_tool_round("recent3", "Read", {"file_path": "c.py"}, "1\ty = 2\n"),
            *_tool_round("recent4", "Read", {"file_path": "d.py"}, "1\tz = 3\n"),
            {"role": "assistant", "content": "Continuing."},
        ]
        tokens = Tokens()
        assert agent.window_tokens() == w_b
        before = tokens.current(agent.system_prompt(), agent.scope.session.messages)
        assert cfg_b.clear_at <= before < cfg_b.summarize_at, f"Expected before in clear band, got {before}"
        events = [e async for e in compact_context(agent, tokens, "Run full verification.")]
        return events, model.calls

    events_b, calls_b = asyncio.run(_run_above_75())
    done_kinds_b = [e.kind for e in events_b if isinstance(e, ev.CompactionDone)]
    assert "clear" not in [e.kind for e in events_b if isinstance(e, ev.CompactionStarted)]
    assert done_kinds_b == ["summary"]
    assert calls_b == 1


# --------------------------------------------------------------------------------------------------
# 2. hgk_v5: 100-round single user turn tail cap (<= 6 rounds) & noise stripping
# --------------------------------------------------------------------------------------------------


def test_hgk_v5_single_user_turn_100_pointer_rounds_keeps_at_most_6_rounds(tmp_path: Path) -> None:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "Audit all 100 modules in the repository."}]
    for i in range(100):
        ptr = context_pointer(f"src/mod_{i:03d}.py", kind="file_read", lines="1-50", bytes_count=1200)
        messages.extend(_tool_round(f"call_{i}", "Read", {"file_path": f"src/mod_{i:03d}.py"}, ptr))

    # Even with a huge token budget that could easily fit all 201 messages, max_tail_rounds caps at 6!
    tail = select_recent_tail(messages, keep_turns=2, max_tokens=100_000)
    tool_rounds = sum(1 for m in tail if m.get("role") == "assistant" and m.get("tool_calls"))
    assert tool_rounds == MAX_TAIL_TOOL_ROUNDS == 6
    assert len(tail) == 12
    assert tail[0]["tool_calls"][0]["id"] == "call_94"
    assert tail[-1]["tool_call_id"] == "call_99"
    _assert_pairing_and_roles(tail)

    # End-to-end compaction keeps <= 6 rounds, summarizes the earlier 94 rounds, preserves pairing
    async def _run() -> list[dict[str, Any]]:
        model = _FakeModel(["Audited modules 000-093; continuing with 094-099."], window_tokens=64_000)
        cfg = CompactionConfig.for_window(64_000, strategy="sync")
        agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent.scope.session.messages = [dict(m) for m in messages]
        events = [e async for e in compact_context(agent, Tokens(), messages[0]["content"], force_reason="manual")]
        done = [e for e in events if isinstance(e, ev.CompactionDone)]
        assert len(done) == 1 and done[0].tokens_after < done[0].tokens_before
        return list(agent.scope.session.messages)

    compacted = asyncio.run(_run())
    _assert_pairing_and_roles(compacted)
    kept_rounds = sum(1 for m in compacted if m.get("role") == "assistant" and m.get("tool_calls"))
    assert kept_rounds <= 6
    assert len(compacted) <= 13  # 1 summary header + <= 6 rounds (12 msgs)
    assert "Audit all 100 modules" in compacted[0]["content"]


def test_strip_tail_noise_removes_dedup_stubs_and_repeated_permission_denials_safely() -> None:
    tail: list[dict[str, Any]] = [
        # Useful round
        *_tool_round("u1", "Read", {"file_path": "a.py"}, "1\tdef a(): pass"),
        # Pure dedup-stub round -> dropped cleanly
        *_tool_round("d1", "Read", {"file_path": "a.py"}, "[already in context: a.py lines 1-1 was read earlier]"),
        # First permission denial -> KEPT
        *_tool_round("p1", "Bash", {"command": "rm -rf /tmp/x"}, "Permission denied (user): unsafe command"),
        # Second & third identical permission denials -> STRIPPED
        *_tool_round("p2", "Bash", {"command": "rm -rf /tmp/x"}, "Permission denied (user): unsafe command"),
        *_tool_round("p3", "Bash", {"command": "rm -rf /tmp/x"}, "Permission denied (user): unsafe command"),
        # Mixed multi-call round: one useful call + one dedup stub -> keeps only useful pair
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "m_keep", "type": "function", "function": {"name": "Read", "arguments": '{"file_path": "b.py"}'}},
                {"id": "m_drop", "type": "function", "function": {"name": "Read", "arguments": '{"file_path": "a.py"}'}},
            ],
        },
        {"role": "tool", "tool_call_id": "m_keep", "content": "1\tdef b(): pass"},
        {"role": "tool", "tool_call_id": "m_drop", "content": "[already in context: a.py]"},
        # Pure dedup-stub round sandwiched between two user messages -> must NOT create adjacent users
        {"role": "user", "content": "Step A"},
        *_tool_round("bridge", "Read", {"file_path": "a.py"}, "[already in context: a.py]"),
        {"role": "user", "content": "Step B"},
    ]

    cleaned = strip_tail_noise(tail)
    _assert_pairing_and_roles(cleaned)
    all_tool_ids = [m["tool_call_id"] for m in cleaned if m.get("role") == "tool"]
    assert "u1" in all_tool_ids
    assert "d1" not in all_tool_ids
    assert "p1" in all_tool_ids
    assert "p2" not in all_tool_ids
    assert "p3" not in all_tool_ids
    assert "m_keep" in all_tool_ids
    assert "m_drop" not in all_tool_ids
    assert "bridge" in all_tool_ids  # preserved to prevent adjacent user messages


# --------------------------------------------------------------------------------------------------
# 3. Summary tag sanitization: zero nested or duplicate boundary tags
# --------------------------------------------------------------------------------------------------


def test_summary_tag_sanitization_prevents_nested_or_duplicate_tags() -> None:
    poisoned = (
        "<conversation-summary>\n"
        "## 1. Goal\nFix parser.\n"
        "</conversation-summary>\n"
        f"{RECOVERY_HEADER_END}\n"
        "<end-of-recovery-header>\n"
        "Extra trailing section.\n"
        "</CONVERSATION-SUMMARY>"
    )

    assert "<conversation-summary>" not in sanitize_summary_tags(poisoned)
    assert "</conversation-summary>" not in sanitize_summary_tags(poisoned)
    assert RECOVERY_HEADER_END not in sanitize_summary_tags(poisoned)
    assert "<end-of-recovery-header>" not in sanitize_summary_tags(poisoned)

    sync_msg = summary_message(poisoned, "Keep working")
    sync_content = sync_msg["content"]
    assert sync_content.count("<conversation-summary>") == 1
    assert sync_content.count("</conversation-summary>") == 1
    assert RECOVERY_HEADER_END not in sync_content
    assert "<end-of-recovery-header>" not in sync_content
    assert "Fix parser." in sync_content
    assert "Extra trailing section." in sync_content

    pre_msg = recovery_header(poisoned, "Keep working", tools_used=("Read",))
    pre_content = pre_msg["content"]
    assert pre_content.count("<conversation-summary>") == 1
    assert pre_content.count("</conversation-summary>") == 1
    assert pre_content.count(RECOVERY_HEADER_END) == 1
    assert pre_content.endswith(RECOVERY_HEADER_END)
    assert "<end-of-recovery-header>" not in pre_content


# --------------------------------------------------------------------------------------------------
# 4. Inflated summary (after >= before) trips 3-failure compaction health breaker
# --------------------------------------------------------------------------------------------------


def test_inflated_summary_trips_compaction_health_breaker_after_three_failures(tmp_path: Path) -> None:
    # Model returns an absurdly verbose summary larger than the entire original conversation.
    inflated = "VERBOSE SUMMARY BLOAT " * 2_500
    model = _FakeModel([inflated, inflated, inflated, "Should never be called"], window_tokens=32_000)
    cfg = CompactionConfig(clear_at=100, summarize_at=200, keep_recent_turns=0, strategy="sync")
    agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
    original_msgs = [
        {"role": "user", "content": "Fix bug " + ("context " * 300)},
        {"role": "assistant", "content": "Investigating " + ("notes " * 300)},
    ]
    agent.scope.session.messages = [dict(m) for m in original_msgs]
    tokens = Tokens()

    async def _run() -> list[list[ev.Event]]:
        runs: list[list[ev.Event]] = []
        for attempt in range(4):
            # Clear cooldown between threshold attempts to simulate continued conversation growth
            tokens.next_compact_at = 0
            events = [e async for e in compact_context(agent, tokens, "Fix bug")]
            runs.append(events)
            # Inflated summary must NEVER be swapped into the conversation
            assert all(
                inflated not in str(m.get("content") or "")
                for m in agent.scope.session.messages
            ), f"Inflated summary accepted on attempt {attempt + 1}"
            assert all(
                "VERBOSE SUMMARY BLOAT" not in str(m.get("content") or "")
                for m in agent.scope.session.messages
            ), f"Inflated summary text leaked on attempt {attempt + 1}"
        return runs

    runs = asyncio.run(_run())
    assert MAX_CONSECUTIVE_SUMMARY_FAILURES == 3
    assert tokens.summary_failures == 3
    assert tokens.auto_compact_disabled is True
    assert model.calls == 3, f"4th attempt must be skipped by disabled auto-compact, got {model.calls}"
    # 1st attempt falls back to truncation + Context Pointers rather than accepting bloated summary
    done_run1 = [e for e in runs[0] if isinstance(e, ev.CompactionDone)]
    assert len(done_run1) == 1
    assert done_run1[0].tokens_after < done_run1[0].tokens_before
    assert "Context Pointer" in done_run1[0].detail
    # 3rd attempt emits the disablement Notice
    notices_run3 = [e.text for e in runs[2] if isinstance(e, ev.Notice)]
    assert any("連續失敗 3 次" in n and "暫停自動壓縮" in n for n in notices_run3), notices_run3
    # 4th attempt yields nothing at all
    assert runs[3] == []


# --------------------------------------------------------------------------------------------------
# 5. Precompute sidecar fixes: clear_at < summarize_at, manual /compact reuse, and cancellation
# --------------------------------------------------------------------------------------------------


def test_precompute_config_has_clear_at_below_summarize_at() -> None:
    sync_cfg = CompactionConfig.for_window(128_000, strategy="sync")
    pre_cfg = CompactionConfig.for_window(128_000, strategy="precompute")
    assert pre_cfg.clear_at < pre_cfg.summarize_at
    assert pre_cfg.clear_at == sync_cfg.clear_at
    assert pre_cfg.summarize_at == sync_cfg.summarize_at
    assert pre_cfg.clear_at_least == max(16_000, 128_000 // 10)

    # Also holds when swap_cap lowers summarize_at below the uncapped clear_at
    capped = CompactionConfig.for_window(128_000, strategy="precompute", swap_cap=40_000)
    assert capped.summarize_at == 40_000
    assert 0 < capped.clear_at < capped.summarize_at


def test_precompute_lead_runs_cheap_clear_outputs_before_summarization(tmp_path: Path) -> None:
    window = 64_000
    cfg = CompactionConfig.for_window(window, strategy="precompute")
    model = _FakeModel(["Should not summarize"], window_tokens=window)
    agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
    # Build ~44,000 tokens (between clear_at=40,320 and summarize_at=47,600) with ~15,000 clearable old tool output
    agent.scope.session.messages = [
        {"role": "user", "content": "Inspect build logs."},
        *_tool_round("old_log", "Bash", {"command": "cat big.log"}, "log entry line " * 4_500),  # ~16,000 tokens
        {"role": "assistant", "content": "Notes: " + ("word " * 19_000)},  # ~25,000 tokens
        *_tool_round("recent1", "Read", {"file_path": "ok1.py"}, "1\tok = True\n"),
        *_tool_round("recent2", "Read", {"file_path": "ok2.py"}, "1\tok = True\n"),
        *_tool_round("recent3", "Read", {"file_path": "ok3.py"}, "1\tok = True\n"),
        {"role": "assistant", "content": "Done reading ok.py."},
    ]
    tokens = Tokens()
    before = tokens.current(agent.system_prompt(), agent.scope.session.messages)
    assert cfg.clear_at <= before < cfg.summarize_at, f"Expected before in clear band, got {before}"

    async def _run() -> list[ev.Event]:
        return [e async for e in compact_context(agent, tokens, "Inspect build logs.")]

    events = asyncio.run(_run())
    done = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert len(done) == 1
    assert done[0].kind == "clear"
    assert done[0].tokens_after < done[0].tokens_before
    assert model.calls == 0


def test_manual_compact_without_extra_reuses_ready_sidecar_with_zero_llm_calls(tmp_path: Path) -> None:
    model = _FakeModel(["SHOULD_NOT_CALL_LLM"], window_tokens=64_000)
    cfg = CompactionConfig.for_window(64_000, strategy="precompute")
    agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
    agent.scope.session.messages = [
        {"role": "user", "content": "Refactor module " + ("details " * 600)},
        {"role": "assistant", "content": "Completed initial pass " + ("output " * 600)},
        {"role": "user", "content": "Now run tests."},
    ]
    view = agent.scope.session.model_messages()
    snapshot = 2
    sc = Sidecar(
        snapshot=snapshot,
        prefix_hash=prefix_hash(view, snapshot),
        system_hash=text_hash(agent.system_prompt_without_mode()),
    )
    sc.ready(
        "## 1. Primary Request and Intent\nRefactor module\n\n"
        "## 6. All user messages\n<all-user-messages>\n<user-message>\nRefactor module\n</user-message>\n</all-user-messages>"
    )
    agent.sidecar = sc

    async def _run() -> list[ev.Event]:
        return [e async for e in compact_now(agent, extra="")]

    events = asyncio.run(_run())
    done = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert len(done) == 1
    assert done[0].kind == "swap"
    assert done[0].tokens_after < done[0].tokens_before
    assert model.calls == 0, f"Expected zero LLM calls when reusing ready sidecar, got {model.calls}"


def test_clear_rewind_and_manual_compact_with_extra_cancel_inflight_sidecar(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = CompactionConfig.for_window(64_000, strategy="precompute")

        # 1. Manual /compact WITH extra instructions cancels in-flight sidecar task immediately
        cancelled_extra = asyncio.Event()
        started_extra = asyncio.Event()

        async def _slow_work_extra() -> str:
            started_extra.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled_extra.set()
                raise
            return "never"

        model = _FakeModel(["## 1. Primary Request and Intent\nFocused summary.\n\n## 6. All user messages\n<all-user-messages>\n<user-message>\nwork\n</user-message>\n</all-user-messages>"], window_tokens=64_000)
        agent = make_agent(tmp_path, model, compaction=cfg, session=Session.create(tmp_path, persist=False))
        agent.scope.session.messages = [
            {"role": "user", "content": "work " + ("abc " * 600)},
            {"role": "assistant", "content": "reply " + ("xyz " * 600)},
        ]
        view = agent.scope.session.model_messages()
        sc1 = Sidecar(snapshot=2, prefix_hash=prefix_hash(view, 2), system_hash=text_hash(agent.system_prompt_without_mode()))
        agent.sidecar = sc1
        sc1.start(_slow_work_extra)
        await started_extra.wait()

        events = [e async for e in compact_now(agent, extra="Focus only on API changes")]
        await asyncio.wait_for(cancelled_extra.wait(), timeout=2.0)
        assert sc1.state is SidecarState.DISCARDED
        assert sc1.task is not None and sc1.task.cancelled()
        assert any(isinstance(e, ev.CompactionDone) and e.kind == "summary" for e in events)
        assert model.calls == 1

        # 2. /clear (discard_sidecar) cancels in-flight sidecar immediately
        cancelled_clear = asyncio.Event()
        started_clear = asyncio.Event()

        async def _slow_work_clear() -> str:
            started_clear.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled_clear.set()
                raise
            return "never"

        sc2 = Sidecar(snapshot=2, prefix_hash=prefix_hash(view, 2), system_hash=text_hash(agent.system_prompt_without_mode()))
        agent.sidecar = sc2
        sc2.start(_slow_work_clear)
        await started_clear.wait()
        agent.discard_sidecar("/clear")
        await asyncio.wait_for(cancelled_clear.wait(), timeout=2.0)
        assert sc2.state is SidecarState.DISCARDED
        assert agent.sidecar is None

        # 3. Conversation mutation / rewind invalidates and cancels in-flight sidecar on next compaction check
        cancelled_rewind = asyncio.Event()
        started_rewind = asyncio.Event()

        async def _slow_work_rewind() -> str:
            started_rewind.set()
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled_rewind.set()
                raise
            return "never"

        agent.scope.session.messages = [
            {"role": "user", "content": "first"},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": "second"},
        ]
        view3 = agent.scope.session.model_messages()
        sc3 = Sidecar(snapshot=2, prefix_hash=prefix_hash(view3, 2), system_hash=text_hash(agent.system_prompt_without_mode()))
        agent.sidecar = sc3
        sc3.start(_slow_work_rewind)
        await started_rewind.wait()
        # Simulate rewind truncating messages below snapshot
        agent.scope.session.rewind(1)
        _ = [e async for e in compact_context(agent, Tokens(), "first")]
        await asyncio.wait_for(cancelled_rewind.wait(), timeout=2.0)
        assert sc3.state is SidecarState.DISCARDED
        assert agent.sidecar is None

    asyncio.run(_run())
