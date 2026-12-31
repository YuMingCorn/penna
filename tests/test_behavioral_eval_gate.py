"""Phase 1 Behavioral Eval Gate: replays real trace failure modes end-to-end to prove core convergence.

Scenarios:
1. Long file reading across multiple compactions (hgk_v5 105932 replay): zero LoopGuard false blocks.
2. Stubborn failing Bash loop (hgk_v5 095923 64-turn replay): bounded termination <= 6 turns with exact pairing.
3. Plan mode zero write schema exposure (hgk_v5 153144 21-turn Write denial replay): mutating tools masked at source.
4. Context Pointer recovery after compaction: model reads persisted artifact via Read(file_path=...) from <context-pointer>.
5. Read-only data-analysis workflow across repeated compactions: zero mutation-bias false aborts.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from penna.context.compact import CompactionConfig, is_cleared
from penna.context.session import Session
from penna.runtime.core.loop import query
from penna.tools.base import Tool, ToolOutput, obj
from penna.utils import events as ev
from tests.agent_factory import make_agent
from tests.fake import FakeModel, call, text


def _assert_pairing(messages: list[dict]) -> None:
    for i, m in enumerate(messages):
        if m.get("role") == "assistant" and m.get("tool_calls"):
            ids = [tc["id"] for tc in m["tool_calls"]]
            following = messages[i + 1 : i + 1 + len(ids)]
            assert [x.get("role") for x in following] == ["tool"] * len(ids)
            assert [x.get("tool_call_id") for x in following] == ids


@pytest.mark.asyncio
async def test_eval_gate_1_long_reads_across_compactions_complete_cleanly(tmp_path: Path):
    roc = tmp_path / "roc.py"
    roc.write_text(
        "\n".join(f"def metric_{i}(x): return x + {i}  # evaluation logic padding text" for i in range(1, 220)),
        encoding="utf-8",
    )
    model = FakeModel(
        call("Read", {"file_path": str(roc)}, "r1"),
        call("Glob", {"pattern": "*.py"}, "g1"),
        call("Read", {"file_path": str(roc)}, "r2"),
        call("Glob", {"pattern": "*.py"}, "g2"),
        call("Read", {"file_path": str(roc)}, "r3"),
        call("Glob", {"pattern": "*.py"}, "g3"),
        call("Read", {"file_path": str(roc)}, "r4"),
        text("Analysis complete based on roc.py."),
    )
    agent = make_agent(
        tmp_path,
        model,
        mode="default",
        compaction=CompactionConfig(clear_at=200, summarize_at=500_000, keep_tool_results=0),
    )
    events = [e async for e in query("Inspect roc.py thoroughly", agent)]
    reads = [e for e in events if isinstance(e, ev.ToolResult) and e.name == "Read"]
    assert len(reads) == 4
    assert all(not r.is_error and "[loop_guard]" not in r.content and "[loop breaker:" not in r.content for r in reads)
    assert isinstance(events[-1], ev.Done) and events[-1].stop_reason == "end_turn"
    _assert_pairing(agent.scope.session.messages)


@pytest.mark.asyncio
async def test_eval_gate_2_stubborn_failing_bash_halts_boundedly_not_64_turns(tmp_path: Path):
    runs = 0

    async def failing_pytest(args, ctx):
        nonlocal runs
        runs += 1
        return ToolOutput("[exit code 1]\nFAILED tests/test_style.py", True, exit_code=1)

    model = FakeModel(*[call("Bash", {"command": "pytest tests/test_style.py"}, f"b{i}") for i in range(30)], text("never"))
    agent = make_agent(
        tmp_path,
        model,
        mode="bypassPermissions",
        tools=[Tool("Bash", "bash", obj({"command": {"type": "string"}}, ["command"]), failing_pytest,
                    kind="bash", read_only=False, auto_allow=True)],
    )
    events = [e async for e in query("fix style test", agent)]
    done = events[-1]
    assert isinstance(done, ev.Done) and isinstance(done.terminal, ev.TerminalError)
    assert runs == 3
    assert done.turns <= 6
    _assert_pairing(agent.scope.session.messages)


@pytest.mark.asyncio
async def test_eval_gate_3_plan_mode_masks_mutating_tools_and_allows_readonly_exploration(tmp_path: Path):
    (tmp_path / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
    model = FakeModel(
        call("Glob", {"pattern": "*.py"}, "g1"),
        call("Read", {"file_path": str(tmp_path / "app.py")}, "r1"),
        text("Plan: update VALUE in app.py once approved."),
    )
    agent = make_agent(tmp_path, model, mode="plan")
    _, schemas = agent.main_request()
    tool_names = {s["function"]["name"] for s in schemas}
    assert {"Write", "Edit", "MergeWorktree", "TaskCreate", "TaskUpdate", "KillShell"}.isdisjoint(tool_names)
    assert {"Read", "Glob", "Grep", "Bash"}.issubset(tool_names)

    events = [e async for e in query("plan the refactor", agent)]
    assert isinstance(events[-1], ev.Done) and events[-1].stop_reason == "end_turn"
    assert not any(isinstance(e, ev.PermissionDecision) and e.verdict == "deny" for e in events)


@pytest.mark.asyncio
async def test_eval_gate_4_context_pointer_recovery_after_compaction(tmp_path: Path):
    secret_metric = "EXACT_F1=0.9417"
    huge_report = ("header row\n" * 400) + f"SUMMARY_METRIC: {secret_metric}\n" + ("footer row\n" * 400)

    async def run_eval(args, ctx):
        return ToolOutput(huge_report, False)

    class PointerFollowingModel(FakeModel):
        def __init__(self):
            super().__init__()
            self.step = 0

        async def stream(self, messages, tools=None):
            self.requests.append(messages)
            self.step += 1
            if self.step == 1:
                for e in call("EvalReport", {}, "e1"):
                    yield e
            elif self.step == 2:
                # Another tool step so e1 becomes read and gets cleared by compaction
                for e in call("Glob", {"pattern": "*"}, "g1"):
                    yield e
            elif self.step == 3:
                # Find the <context-pointer> left for e1 and read it with Read
                cleared_msgs = [m["content"] for m in messages if m.get("role") == "tool" and is_cleared(m.get("content"))]
                assert cleared_msgs, "Expected EvalReport output to be compacted into a <context-pointer>"
                m_path = re.search(r'path="([^"]+)"', cleared_msgs[0])
                assert m_path is not None
                for e in call("Read", {"file_path": m_path.group(1), "offset": 390, "limit": 40}, "r_ptr"):
                    yield e
            else:
                last_tool = next(m["content"] for m in reversed(messages) if m.get("role") == "tool")
                assert secret_metric in last_tool
                for e in text(f"Recovered {secret_metric} from context pointer."):
                    yield e

    session = Session.create(tmp_path)
    try:
        agent = make_agent(
            tmp_path,
            PointerFollowingModel(),
            session=session,
            mode="default",
            compaction=CompactionConfig(clear_at=300, summarize_at=500_000, keep_tool_results=1),
        )
        agent.scope.tools.add(Tool("EvalReport", "eval", obj({}), run_eval, read_only=True, auto_allow=True))
        events = [e async for e in query("compute and verify metric", agent)]
        done = events[-1]
        assert isinstance(done, ev.Done) and done.stop_reason == "end_turn"
        assert secret_metric in done.final_text
    finally:
        session.close()


@pytest.mark.asyncio
async def test_eval_gate_5_readonly_data_analysis_survives_many_compactions_without_mutation(tmp_path: Path):
    csv_file = tmp_path / "metrics.csv"
    csv_file.write_text("group,count\nA,10\nB,15\nC,25\n", encoding="utf-8")

    steps = []
    for i in range(8):
        steps.append(call("Read", {"file_path": str(csv_file), "offset": 1, "limit": 10 + i}, f"r{i}"))
    steps.append(text("Verified 3 groups (A=10, B=15, C=25), total=50."))

    agent = make_agent(
        tmp_path,
        FakeModel(*steps),
        mode="default",
        compaction=CompactionConfig(clear_at=500, summarize_at=500_000, keep_tool_results=1),
    )
    events = [e async for e in query("analyze metrics.csv", agent)]
    done = events[-1]
    assert isinstance(done, ev.Done) and done.stop_reason == "end_turn"
    assert "total=50" in done.final_text
    assert not any(isinstance(e, ev.ToolResult) and "loop-guard-nudge" in e.content for e in events)
