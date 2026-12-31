"""Property and regression tests for Round 2 Slice A compaction architecture and forge fixes."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import ParamSpec, TypeVar

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from penna.context import compact_clearing, compact_headers, compact_truncation
from penna.context.compact import (
    KEPT_INTRO,
    OVERSIZED_TOOL_INPUT_CHARS,
    CompactionConfig,
    KeptItem,
    RehydratedFile,
    RehydrationResult,
    estimate_text,
    estimate_tokens,
    externalize_tool_call_inputs,
    kept_context,
    progressive_hard_truncate,
    strip_tail_noise,
)
from penna.context.compact_truncation import drop_dangling_stripped_assistants
from penna.runtime.core import compaction_summary
from penna.runtime.core.compaction import Env, LLMSummarizer, Pass, Tokens
from penna.runtime.core.compaction_summary import build_shortened_compacted
from penna.utils import events as ev
from tests.agent_factory import make_agent

_P = ParamSpec("_P")
_R = TypeVar("_R")


def _wrap_counter(fn: Callable[_P, _R]) -> tuple[Callable[_P, _R], list[int]]:
    count = [0]

    def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _R:
        count[0] += 1
        return fn(*args, **kwargs)

    return wrapped, count


class _StubSummaryModel:
    """Minimal streaming model returning fixed summary text for real-pipeline compaction tests."""

    def __init__(self, reply: str, *, window_tokens: int = 32_000) -> None:
        self.name = "stub-compact"
        self.reply = reply
        self.window = type("Win", (), {"tokens": window_tokens})()
        self.base_url = "http://stub.local"
        self.timeout_s = 30.0
        self.sampling = None
        self.calls = 0

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
        **_kwargs: object,
    ) -> AsyncIterator[ev.Event]:
        del messages, tools
        self.calls += 1
        yield ev.TextDelta(text=self.reply)
        yield ev.Usage(prompt_tokens=100, completion_tokens=20, total_tokens=120)
        yield ev.StreamDone(finish_reason="stop")


# ---------------------------------------------------------------------------
# Reference implementations for equivalence property tests
# ---------------------------------------------------------------------------


def _ref_drop_dangling_stripped_assistants(
    blocks: Sequence[tuple[list[dict[str, object]], bool]],
) -> list[dict[str, object]]:
    """Original O(N^2) right-to-left loop from git HEAD used as ground-truth oracle."""
    items = list(blocks)
    while True:
        removed = False
        for idx in range(len(items) - 1, -1, -1):
            _, is_stripped = items[idx]
            if not is_stripped:
                continue
            prev_role = items[idx - 1][0][-1].get("role") if idx > 0 else None
            next_role = items[idx + 1][0][0].get("role") if idx + 1 < len(items) else None
            if next_role is None or prev_role == "assistant" or next_role == "assistant":
                del items[idx]
                removed = True
                break
        if not removed:
            break
    return [m for block, _ in items for m in block]


def _ref_kept_context(
    items: Sequence[KeptItem],
    budget: int,
    path_for: Callable[[str], str] | None = None,
    sources: str = "",
) -> str:
    """Original O(N^2) pop(0) implementation used as ground-truth oracle."""
    if not items:
        return ""
    blocks = [compact_headers._render_kept(i) for i in items]
    costs = [estimate_text(b) for b in blocks]
    keep = [n for n, cost in enumerate(costs) if cost <= budget]
    while keep and sum(costs[n] for n in keep) > budget:
        keep.pop(0)
    parts = ["<kept-context>", *([KEPT_INTRO, *(blocks[n] for n in keep)] if keep else [])]
    dropped = [item for n, item in enumerate(items) if n not in keep]
    if dropped:
        paths = [path_for(i.call_id) if path_for is not None and i.call_id else "" for i in dropped]
        shown = [
            f"{compact_headers._label(i)} (full text: {p})" if p else compact_headers._label(i)
            for i, p in zip(dropped, paths)
        ]
        where = " The rest are in the original record named below." if sources and not all(paths) else ""
        parts.append(
            f"[{len(dropped)} item(s) did not fit the budget and were left out: "
            f"{'; '.join(shown)}.{where}]"
        )
    parts.append("</kept-context>")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Hypothesis Strategies
# ---------------------------------------------------------------------------


@st.composite
def _tail_noise_messages(draw: st.DrawFn) -> list[dict[str, object]]:
    n = draw(st.integers(min_value=0, max_value=14))
    msgs: list[dict[str, object]] = []
    call_seq = 0
    pending_ids: list[str] = []
    for _ in range(n):
        kind = draw(st.sampled_from(["user", "assistant_text", "assistant_tc", "tool"]))
        if kind == "user":
            msgs.append({"role": "user", "content": draw(st.text(min_size=1, max_size=40))})
        elif kind == "assistant_text":
            msgs.append({"role": "assistant", "content": draw(st.text(min_size=0, max_size=40))})
        elif kind == "assistant_tc":
            k = draw(st.integers(min_value=1, max_value=3))
            tcs = []
            for _ in range(k):
                call_seq += 1
                cid = f"c{call_seq}"
                pending_ids.append(cid)
                tcs.append(
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": "Read", "arguments": '{"file_path":"a.py"}'},
                    }
                )
            msg: dict[str, object] = {"role": "assistant", "tool_calls": tcs}
            if draw(st.booleans()):
                msg["content"] = draw(st.text(min_size=0, max_size=30))
            msgs.append(msg)
        else:
            cid = pending_ids.pop(0) if pending_ids else f"orphan_{call_seq}"
            content = draw(
                st.sampled_from(
                    [
                        "[already in context: a.py lines 1-10]",
                        "Permission denied: Read is blocked",
                        "Error: command failed",
                        "1\tdef ok():\n2\t    return 1",
                    ]
                )
            )
            msgs.append({"role": "tool", "tool_call_id": cid, "content": content})
    return msgs


@st.composite
def _paired_conversation(draw: st.DrawFn) -> list[dict[str, object]]:
    msgs: list[dict[str, object]] = [
        {"role": "user", "content": "goal: " + ("x" * draw(st.integers(min_value=20, max_value=300)))}
    ]
    rounds = draw(st.integers(min_value=1, max_value=6))
    cid_counter = 0
    for _ in range(rounds):
        turn_type = draw(st.sampled_from(["tool_round", "chat_round"]))
        if turn_type == "tool_round":
            k = draw(st.integers(min_value=1, max_value=2))
            tcs = []
            cids = []
            for _ in range(k):
                cid_counter += 1
                cid = f"call_{cid_counter}"
                cids.append(cid)
                tcs.append(
                    {
                        "id": cid,
                        "type": "function",
                        "function": {
                            "name": draw(st.sampled_from(["Read", "Bash", "Write"])),
                            "arguments": json.dumps(
                                {"content": "y" * draw(st.integers(min_value=10, max_value=600))}
                            ),
                        },
                    }
                )
            msgs.append({"role": "assistant", "content": "calling tools", "tool_calls": tcs})
            for cid in cids:
                size = draw(st.integers(min_value=40, max_value=2_400))
                msgs.append({"role": "tool", "tool_call_id": cid, "content": f"out_{cid}:" + ("z" * size)})
            msgs.append(
                {"role": "assistant", "content": "done " + ("w" * draw(st.integers(min_value=10, max_value=400)))}
            )
        else:
            msgs.append(
                {"role": "user", "content": "follow " + ("u" * draw(st.integers(min_value=20, max_value=400)))}
            )
            msgs.append(
                {"role": "assistant", "content": "reply " + ("r" * draw(st.integers(min_value=20, max_value=400)))}
            )
    return msgs


# ---------------------------------------------------------------------------
# Property Tests (Hypothesis: derandomize=True, deadline=None)
# ---------------------------------------------------------------------------


@settings(derandomize=True, deadline=None, max_examples=60)
@given(msgs=_tail_noise_messages())
def test_strip_tail_noise_idempotent(msgs: list[dict[str, object]]) -> None:
    once = strip_tail_noise(msgs)
    twice = strip_tail_noise(once)
    assert twice == once


@settings(derandomize=True, deadline=None, max_examples=120)
@given(
    kinds=st.lists(
        st.sampled_from(["user", "assistant", "stripped_assistant", "assistant_tool", "tool"]),
        min_size=0,
        max_size=18,
    )
)
def test_drop_dangling_stripped_assistants_matches_quadratic_reference(
    kinds: list[str],
) -> None:
    blocks: list[tuple[list[dict[str, object]], bool]] = []
    for idx, kind in enumerate(kinds):
        if kind == "user":
            blocks.append(([{"role": "user", "content": f"u{idx}"}], False))
        elif kind == "assistant":
            blocks.append(([{"role": "assistant", "content": f"a{idx}"}], False))
        elif kind == "stripped_assistant":
            blocks.append(([{"role": "assistant", "content": f"s{idx}"}], True))
        elif kind == "assistant_tool":
            blocks.append(
                (
                    [
                        {
                            "role": "assistant",
                            "content": f"at{idx}",
                            "tool_calls": [
                                {"id": f"c{idx}", "type": "function", "function": {"name": "Read", "arguments": "{}"}}
                            ],
                        },
                        {"role": "tool", "tool_call_id": f"c{idx}", "content": f"r{idx}"},
                    ],
                    False,
                )
            )
        else:
            blocks.append(([{"role": "tool", "tool_call_id": f"o{idx}", "content": f"t{idx}"}], False))
    got = drop_dangling_stripped_assistants(blocks)
    expected = _ref_drop_dangling_stripped_assistants(blocks)
    assert got == expected


@settings(derandomize=True, deadline=None, max_examples=60)
@given(
    items=st.lists(
        st.builds(
            KeptItem,
            kind=st.sampled_from(["skill", "ask"]),
            key=st.text(alphabet="abcdef_", min_size=1, max_size=8),
            text=st.text(alphabet="abcdef012345 \n", min_size=1, max_size=120),
            question=st.text(alphabet="abcdef ?", min_size=0, max_size=40),
            call_id=st.sampled_from(["", "c1", "c2", "c3"]),
        ),
        min_size=0,
        max_size=10,
    ),
    budget=st.integers(min_value=0, max_value=300),
)
def test_kept_context_matches_pop0_reference(items: list[KeptItem], budget: int) -> None:
    def path_for(cid: str) -> str:
        return f"trace/{cid}.txt" if cid else ""

    got = kept_context(items, budget, path_for, "archive")
    expected = _ref_kept_context(items, budget, path_for, "archive")
    assert got == expected


@settings(derandomize=True, deadline=None, max_examples=40)
@given(
    msgs=_paired_conversation(),
    budget=st.integers(min_value=150, max_value=3_000),
)
def test_progressive_hard_truncate_idempotent_and_preserves_pairing(
    msgs: list[dict[str, object]],
    budget: int,
) -> None:
    first, _ = progressive_hard_truncate(msgs, budget)
    second, second_count = progressive_hard_truncate(first, budget)
    assert second_count == 0
    assert second == first

    assistant_ids: set[str] = set()
    tool_ids: set[str] = set()
    for m in first:
        if m.get("role") == "assistant":
            tcs = m.get("tool_calls")
            if isinstance(tcs, list):
                for tc in tcs:
                    if isinstance(tc, Mapping) and tc.get("id"):
                        assistant_ids.add(str(tc["id"]))
        elif m.get("role") == "tool" and m.get("tool_call_id"):
            tool_ids.add(str(m["tool_call_id"]))
    assert tool_ids == assistant_ids


# ---------------------------------------------------------------------------
# Forge Fix Regression Tests
# ---------------------------------------------------------------------------


def test_llm_summarizer_preserves_frozen_system_prompt_on_inflated_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forge Fix 3: LLMSummarizer.run must NOT mutate the frozen system prompt when compaction aborts."""
    inflated_reply = "Verbose inflated summary " + ("detail " * 800)
    model = _StubSummaryModel(inflated_reply)
    cfg = CompactionConfig(clear_at=100, summarize_at=200, keep_recent_turns=0, keep_tool_results=0)
    agent = make_agent(tmp_path, model, compaction=cfg)
    agent.scope.session.messages[:] = [
        {"role": "user", "content": "Short question one."},
        {"role": "assistant", "content": "Short answer one."},
        {"role": "user", "content": "Short question two."},
        {"role": "assistant", "content": "Short answer two."},
    ]
    before_msgs_copy = [dict(m) for m in agent.scope.session.messages]

    refresh_calls = 0
    real_refresh = agent.refresh_system_prompt

    def spy_refresh() -> str:
        nonlocal refresh_calls
        refresh_calls += 1
        return real_refresh()

    monkeypatch.setattr(agent, "refresh_system_prompt", spy_refresh)
    tokens = Tokens()
    system = agent.system_prompt()
    before = tokens.current(system, agent.scope.session.model_messages())
    p = Pass(
        before=before,
        cfg=cfg,
        system=system,
        reason="manual",
        forced=True,
        cooldown=0,
        shown_before=before,
    )

    async def _run() -> list[ev.Event]:
        return [e async for e in LLMSummarizer().run(p, Env(agent, tokens, "Short question two."))]

    events = asyncio.run(_run())
    done_events = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert len(done_events) == 1
    assert done_events[0].tokens_after == done_events[0].tokens_before
    assert refresh_calls == 0
    assert agent.scope.session.messages == before_msgs_copy


def test_llm_summarizer_preserves_frozen_system_prompt_on_post_shortened_inflation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forge Fix 3 edge case: abort after build_shortened_compacted must not mutate the frozen system prompt."""
    model = _StubSummaryModel("Brief summary.")
    cfg = CompactionConfig(clear_at=100, summarize_at=200, keep_recent_turns=1, keep_tool_results=1)
    agent = make_agent(tmp_path, model, compaction=cfg)
    agent.scope.session.messages[:] = [
        {"role": "user", "content": "Question one " + ("alpha " * 120)},
        {"role": "assistant", "content": "Answer one " + ("beta " * 120)},
        {"role": "user", "content": "Question two."},
    ]
    before_msgs_copy = [dict(m) for m in agent.scope.session.messages]

    refresh_calls = 0
    real_refresh = agent.refresh_system_prompt

    def spy_refresh() -> str:
        nonlocal refresh_calls
        refresh_calls += 1
        return real_refresh()

    monkeypatch.setattr(agent, "refresh_system_prompt", spy_refresh)
    tokens = Tokens()
    system = agent.system_prompt()
    sys_only = estimate_tokens([{"role": "system", "content": system}])
    before = sys_only + 50
    p = Pass(
        before=before,
        cfg=cfg,
        system=system,
        reason="manual",
        forced=True,
        cooldown=0,
        shown_before=before,
    )

    async def _run() -> list[ev.Event]:
        return [e async for e in LLMSummarizer().run(p, Env(agent, tokens, "Question two."))]

    events = asyncio.run(_run())
    done_events = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert len(done_events) == 1
    assert done_events[0].tokens_after == done_events[0].tokens_before
    assert refresh_calls == 0
    assert agent.scope.session.messages == before_msgs_copy


def test_llm_summarizer_refreshes_system_prompt_only_on_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forge Fix 3 happy path: refresh_system_prompt is called once when compaction commits."""
    model = _StubSummaryModel("Concise summary of the earlier edits.")
    cfg = CompactionConfig(clear_at=100, summarize_at=200, keep_recent_turns=1, keep_tool_results=1)
    agent = make_agent(tmp_path, model, compaction=cfg)
    agent.scope.session.messages[:] = [
        {"role": "user", "content": "First large request " + ("alpha " * 400)},
        {"role": "assistant", "content": "First large response " + ("beta " * 400)},
        {"role": "user", "content": "Second large request " + ("gamma " * 400)},
        {"role": "assistant", "content": "Second large response " + ("delta " * 400)},
        {"role": "user", "content": "Final question."},
    ]

    refresh_calls = 0
    real_refresh = agent.refresh_system_prompt

    def spy_refresh() -> str:
        nonlocal refresh_calls
        refresh_calls += 1
        return real_refresh()

    monkeypatch.setattr(agent, "refresh_system_prompt", spy_refresh)
    tokens = Tokens()
    system = agent.system_prompt()
    before = tokens.current(system, agent.scope.session.model_messages())
    p = Pass(
        before=before,
        cfg=cfg,
        system=system,
        reason="manual",
        forced=True,
        cooldown=0,
        shown_before=before,
    )

    async def _run() -> list[ev.Event]:
        return [e async for e in LLMSummarizer().run(p, Env(agent, tokens, "Final question."))]

    events = asyncio.run(_run())
    done_events = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert len(done_events) == 1
    assert done_events[0].tokens_after < done_events[0].tokens_before
    assert refresh_calls == 1


def test_llm_summarizer_calls_externalize_tool_inputs_at_most_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forge Fix 1: LLMSummarizer.run must externalize tool inputs at most once per compaction."""
    model = _StubSummaryModel("Compact summary after failed write.")
    cfg = CompactionConfig(clear_at=100, summarize_at=200, keep_recent_turns=1, keep_tool_results=1)
    agent = make_agent(tmp_path, model, compaction=cfg)
    huge_payload = json.dumps({"file_path": "big.py", "content": "A" * (OVERSIZED_TOOL_INPUT_CHARS + 1000)})
    agent.scope.session.messages[:] = [
        {"role": "user", "content": "Long history " + ("word " * 600)},
        {"role": "assistant", "content": "Long analysis " + ("word " * 600)},
        {
            "role": "assistant",
            "content": "Trying write",
            "tool_calls": [
                {"id": "w1", "type": "function", "function": {"name": "Write", "arguments": huge_payload}}
            ],
        },
        {"role": "tool", "tool_call_id": "w1", "content": "Error: disk full"},
        {"role": "assistant", "content": "Write failed."},
        {"role": "user", "content": "Continue please."},
    ]

    spy_ext, ext_calls = _wrap_counter(compact_clearing.externalize_tool_call_inputs)

    monkeypatch.setattr(compact_clearing, "externalize_tool_call_inputs", spy_ext)
    monkeypatch.setattr(compact_truncation, "externalize_tool_call_inputs", spy_ext)
    monkeypatch.setattr(compaction_summary, "externalize_tool_call_inputs", spy_ext)

    tokens = Tokens()
    system = agent.system_prompt()
    before = tokens.current(system, agent.scope.session.model_messages())
    p = Pass(
        before=before,
        cfg=cfg,
        system=system,
        reason="manual",
        forced=True,
        cooldown=0,
        shown_before=before,
    )

    async def _run() -> list[ev.Event]:
        return [e async for e in LLMSummarizer().run(p, Env(agent, tokens, "Continue please."))]

    events = asyncio.run(_run())
    done_events = [e for e in events if isinstance(e, ev.CompactionDone)]
    assert len(done_events) == 1
    assert done_events[0].tokens_after < done_events[0].tokens_before
    assert ext_calls[0] <= 1


def test_build_shortened_compacted_builds_static_header_once_across_rehydration_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forge Fix 2: build_shortened_compacted computes static header sections once across F rehydration slices."""
    model = _StubSummaryModel("Brief summary.")
    cfg = CompactionConfig(clear_at=100, summarize_at=500, keep_recent_turns=1, keep_tool_results=1)
    agent = make_agent(tmp_path, model, compaction=cfg)
    agent.scope.session.messages[:] = [
        {"role": "user", "content": "Work on files " + ("alpha " * 900)},
        {"role": "assistant", "content": "Edited files " + ("beta " * 900)},
        {"role": "user", "content": "Next step."},
    ]
    originals = agent.scope.session.model_messages()
    tail = [{"role": "user", "content": "Next step."}]

    # Five rehydrated files sized (~450 tokens each) so 5/4/3 exceed reduction target (~2300) and keep_n=2 fits cleanly.
    files = tuple(
        RehydratedFile(
            path=f"src/file_{i}.py",
            mode="full",
            line_count=61,
            content=f"# file {i}\n" + ("val = 123456\n" * 60),
            tokens=450,
        )
        for i in range(5)
    )
    rehydration = RehydrationResult(files=files, total_tokens=sum(f.tokens for f in files), skipped=())

    spy_extract, extract_calls = _wrap_counter(compaction_summary.extract_structured_state)
    monkeypatch.setattr(compaction_summary, "extract_structured_state", spy_extract)

    candidate, note = build_shortened_compacted(
        agent,
        "Brief summary.",
        originals,
        tail,
        len(originals) - 1,
        "Next step.",
        cfg,
        overflow=False,
        nine=True,
        rehydration=rehydration,
        tail_sanitized=True,
    )
    assert extract_calls[0] == 1
    assert candidate is not None
    assert note == ""
    assert estimate_tokens(candidate) < estimate_tokens(agent.scope.session.messages)
    header_text = str(candidate[0]["content"])
    assert "src/file_0.py" in header_text
    assert "src/file_4.py" not in header_text

    # Also verify non-user first tail message path keeps exact token count parity.
    extract_calls[0] = 0
    assistant_tail: list[dict[str, object]] = [{"role": "assistant", "content": "Acknowledged."}]
    candidate2, _ = build_shortened_compacted(
        agent,
        "Brief summary.",
        originals,
        assistant_tail,
        len(originals) - 1,
        "Next step.",
        cfg,
        overflow=False,
        nine=False,
        rehydration=rehydration,
        tail_sanitized=True,
    )
    assert extract_calls[0] == 1
    assert candidate2 is not None
    assert len(candidate2) == 2
    assert estimate_tokens(candidate2) < estimate_tokens(agent.scope.session.messages)


def test_spill_tool_input_atomic_and_idempotent(tmp_path: Path) -> None:
    """Forge Fix 5: _spill_tool_input writes atomically with no temp residue and converges on repeat calls."""
    spill_dir = tmp_path / "tool_inputs"
    payload = json.dumps({"file_path": "demo.py", "content": "X" * (OVERSIZED_TOOL_INPUT_CHARS + 512)})
    msgs = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "call_atomic", "type": "function", "function": {"name": "Write", "arguments": payload}}
            ],
        },
        {"role": "tool", "tool_call_id": "call_atomic", "content": "Error: failed"},
    ]

    first, ext1 = externalize_tool_call_inputs(msgs, failed_only=True, spill_dir=spill_dir, workdir=tmp_path)
    second, ext2 = externalize_tool_call_inputs(msgs, failed_only=True, spill_dir=spill_dir, workdir=tmp_path)

    assert ext1 == 1
    assert ext2 == 1
    assert first == second

    spill_files = list(spill_dir.iterdir())
    assert len(spill_files) == 1
    assert spill_files[0].suffix == ".txt"
    assert not any(p.name.endswith(".tmp") for p in spill_files)
    assert spill_files[0].read_text(encoding="utf-8") == payload


def test_pair_tool_calls_fifo_with_duplicate_call_ids(tmp_path: Path) -> None:
    """Forge Fix 4: deque.popleft() preserves exact FIFO pairing when tool_call_id repeats."""
    big_first = json.dumps({"file_path": "first.py", "content": "A" * (OVERSIZED_TOOL_INPUT_CHARS + 200)})
    big_second = json.dumps({"file_path": "second.py", "content": "B" * (OVERSIZED_TOOL_INPUT_CHARS + 200)})
    msgs: list[dict[str, object]] = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "dup", "type": "function", "function": {"name": "Write", "arguments": big_first}},
                {"id": "dup", "type": "function", "function": {"name": "Write", "arguments": big_second}},
            ],
        },
        {"role": "tool", "tool_call_id": "dup", "content": "Error: permission denied"},
        {"role": "tool", "tool_call_id": "dup", "content": "Wrote second.py"},
    ]
    out, count = externalize_tool_call_inputs(
        msgs, failed_only=True, spill_dir=tmp_path / "spills", workdir=tmp_path
    )
    assert count == 1
    tcs = out[0]["tool_calls"]
    assert isinstance(tcs, list)
    first_args = tcs[0]["function"]["arguments"]
    second_args = tcs[1]["function"]["arguments"]
    assert "externalized" in first_args
    assert second_args == big_second
