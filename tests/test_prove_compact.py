from __future__ import annotations

import asyncio
import itertools
import tempfile
from pathlib import Path

import pytest

from penna.context.compact import (CompactionConfig, clear_old_tool_outputs, estimate_tokens, select_recent_tail,
                                   shrink_for_summary)
from penna.context.session import Session
from penna.runtime import events as ev
from penna.runtime.compaction import compact_context, Tokens

from .agent_factory import make_agent

TINY, LARGE, HUGE = 20, 3000, 9000
STEP_KINDS = ("text", "call", "two_calls")
SIZES = (TINY, LARGE)
COMPACTION_SIZES = (TINY, HUGE)
TAIL_BUDGET_TOKENS = 4000
MAX_STEPS_ONE_TURN = 3
MAX_STEPS_TWO_TURNS = 1
KEEP_TURNS = (0, 1, 2, 3)
TAIL_BUDGETS = (0, 300, 1500, 6000)
SHRINK_BUDGETS = (2_000, 6_000, 20_000)
COMPACT_KEEP_TURNS = (1, 2)
COMPACT_REASONS = (None, "manual", "overflow")
OVERHEAD_MULTIPLE = 2


def turn(index: int, steps: tuple[tuple[str, int], ...], first_call: int) -> tuple[list[dict], int]:
    messages = [{"role": "user", "content": f"user {index} " + "q" * TINY}]
    next_call = first_call
    for kind, size in steps:
        calls = {"text": 0, "call": 1, "two_calls": 2}[kind]
        ids = [f"call_{next_call + i}" for i in range(calls)]
        next_call += calls
        assistant = {"role": "assistant", "content": "a" * size}
        if ids:
            assistant["tool_calls"] = [{"id": i, "type": "function", "function": {"name": "Read", "arguments": "{}"}}
                                       for i in ids]
        messages.append(assistant)
        messages += [{"role": "tool", "tool_call_id": i, "content": "r" * size} for i in ids]
    return messages, next_call


def step_sequences(max_steps: int, kinds=STEP_KINDS, sizes=SIZES):
    options = list(itertools.product(kinds, sizes))
    for length in range(1, max_steps + 1):
        yield from itertools.product(options, repeat=length)


def conversations(kinds=STEP_KINDS, max_steps_one=MAX_STEPS_ONE_TURN, max_steps_two=MAX_STEPS_TWO_TURNS, sizes=SIZES):
    for steps in step_sequences(max_steps_one, kinds, sizes):
        yield turn(0, steps, 0)[0]
    for first, second in itertools.product(step_sequences(max_steps_two, kinds, sizes), repeat=2):
        head, next_call = turn(0, first, 0)
        yield head + turn(1, second, next_call)[0]


def pairs_intact(messages: list[dict]) -> bool:
    pending: set[str] = set()
    for m in messages:
        if m["role"] == "assistant":
            if pending:
                return False
            pending = {c["id"] for c in m.get("tool_calls") or []}
        elif m["role"] == "tool":
            if m.get("tool_call_id") not in pending:
                return False
            pending.discard(m["tool_call_id"])
        elif pending:
            return False
    return not pending


def starts_at_unread_round(messages: list[dict], tail: list[dict]) -> bool:
    """尾段正是從模型還沒讀的那一輪（最後一則 assistant 加它的工具結果）開始：這一輪自己放不進預算時照留，不算超出預算。"""
    last_assistant = max(i for i, m in enumerate(messages) if m["role"] == "assistant")
    return messages[-1]["role"] == "tool" and len(messages) - len(tail) == last_assistant


def has_adjacent_users(messages: list[dict]) -> bool:
    return any(a["role"] == "user" and b["role"] == "user" for a, b in zip(messages, messages[1:]))


def test_every_enumerated_conversation_starts_valid():
    assert all(pairs_intact(c) and c[0]["role"] == "user" for c in conversations())


def test_recent_tail_is_a_proper_suffix_that_keeps_every_call_with_its_results_and_fits_the_budget():
    violations = []
    for messages in conversations():
        for keep, budget in itertools.product(KEEP_TURNS, TAIL_BUDGETS):
            tail = select_recent_tail(messages, keep, max_tokens=budget)
            if keep <= 0:
                ok = tail == []
            elif not tail:
                ok = True
            else:
                ok = (tail == messages[len(messages) - len(tail):] and len(tail) < len(messages)
                      and tail[0]["role"] != "tool" and pairs_intact(tail)
                      and (budget <= 0 or estimate_tokens(tail) <= budget or starts_at_unread_round(messages, tail)))
            if not ok:
                violations.append((len(messages), keep, budget))
    assert violations == []


def test_summary_input_stays_valid_and_fits_the_budget_or_is_returned_untouched():
    violations = []
    for messages in conversations():
        for budget in SHRINK_BUDGETS:
            small = shrink_for_summary(messages, budget)
            fits = small is messages or estimate_tokens(small) <= budget
            if not (small[0]["role"] == "user" and pairs_intact(small) and not has_adjacent_users(small) and fits):
                violations.append((len(messages), budget))
    assert violations == []


def test_clearing_old_tool_outputs_never_grows_the_context_and_spares_the_newest_results():
    violations = []
    for messages in conversations():
        for keep in KEEP_TURNS:
            working = [dict(m) for m in messages]
            cleared = clear_old_tool_outputs(working, keep)
            result_positions = [i for i, m in enumerate(working) if m["role"] == "tool"]
            newest = result_positions[-keep:] if keep > 0 else []
            ok = (estimate_tokens(working) <= estimate_tokens(messages)
                  and all(working[i] == messages[i] for i in newest)
                  and len(cleared) == sum(1 for a, b in zip(working, messages) if a != b)
                  and pairs_intact(working)
                  and clear_old_tool_outputs(working, keep) == [])
            if not ok:
                violations.append((len(messages), keep))
    assert violations == []


class SummaryModel:
    name = "fake"

    def __init__(self) -> None:
        self.requests: list[list[dict]] = []

    async def stream(self, messages, tools):
        self.requests.append(messages)
        yield ev.TextDelta(text="SUMMARY")


def compaction_conversations(sizes=SIZES):
    return conversations(kinds=("text", "call"), max_steps_one=2, max_steps_two=1, sizes=sizes)


async def compact_once(agent, messages: list[dict], reason: str | None) -> list[dict]:
    session = agent.scope.session
    session.messages = [dict(m) for m in messages]
    prompt = [m for m in messages if m["role"] == "user"][-1]["content"]
    [e async for e in compact_context(agent, Tokens(), prompt, force_reason=reason)]
    return session.messages


def new_agent(workdir: Path, keep: int):
    config = CompactionConfig(clear_at=1, summarize_at=2, keep_recent_turns=keep)
    return make_agent(workdir, SummaryModel(), compaction=config, session=Session.create(workdir, persist=False))


def test_compaction_always_yields_a_valid_conversation_that_keeps_the_current_request():
    violations = []

    async def main(workdir: Path) -> None:
        for keep, reason in itertools.product(COMPACT_KEEP_TURNS, COMPACT_REASONS):
            agent = new_agent(workdir, keep)
            for messages in compaction_conversations():
                out = await compact_once(agent, messages, reason)
                prompt = [m for m in messages if m["role"] == "user"][-1]["content"]
                twice = await compact_once(agent, out, reason)
                ok = (out[0]["role"] == "user" and pairs_intact(out) and not has_adjacent_users(out)
                      and any(prompt in (m.get("content") or "") for m in out)
                      and twice[0]["role"] == "user" and pairs_intact(twice) and not has_adjacent_users(twice))
                if not ok:
                    violations.append((len(messages), keep, reason))
                for request in agent.scope.model.requests:
                    if not pairs_intact([m for m in request if m["role"] != "system"]):
                        violations.append(("summary request", len(messages), keep, reason))
                agent.scope.model.requests.clear()

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(main(Path(d)))
    assert violations == []


def growth_cases(sizes) -> list[tuple]:
    growth = []

    async def main(workdir: Path) -> None:
        for keep, reason in itertools.product(COMPACT_KEEP_TURNS[1:3], COMPACT_REASONS):
            agent = new_agent(workdir, keep)
            overhead = estimate_tokens(await compact_once(agent, [{"role": "user", "content": "x"}], reason))
            for messages in compaction_conversations(sizes):
                before = estimate_tokens(messages)
                after = estimate_tokens(await compact_once(agent, messages, reason))
                if after > before:
                    growth.append((before, after, overhead, len(messages), keep, reason))

    with tempfile.TemporaryDirectory() as d:
        asyncio.run(main(Path(d)))
    return growth


def test_compaction_never_grows_a_conversation_that_is_larger_than_the_tail_budget_plus_the_fixed_overhead():
    assert [g for g in growth_cases(COMPACTION_SIZES) if g[0] > TAIL_BUDGET_TOKENS + g[2]] == []


def test_compaction_never_grows_any_conversation():
    assert growth_cases(SIZES) == []


def test_compaction_that_cannot_shrink_the_conversation_keeps_it_and_reports_no_change(tmp_path):
    messages = [{"role": "user", "content": "x"}]

    async def main() -> list[ev.Event]:
        agent = new_agent(tmp_path, 2)
        agent.scope.session.messages = [dict(m) for m in messages]
        events = [e async for e in compact_context(agent, Tokens(), "x", force_reason="manual")]
        assert agent.scope.session.messages == messages
        return events

    done = [e for e in asyncio.run(main()) if isinstance(e, ev.CompactionDone)]
    assert len(done) == 1 and done[0].tokens_after == done[0].tokens_before
