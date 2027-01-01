"""Deterministic golden pin for turn inputs, memory selection, and TurnRunner decisions (#90)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

from penna.context.memory.store import FileMemoryStore
from penna.model.dialect import WindowFact
from penna.runtime.core.executor import EventQueue, StreamingToolExecutor, ToolCallState
from penna.runtime.core.loop import (
    ModelTurn,
    TurnDecision,
    TurnRunner,
    inject_turn_inputs,
    suspected_engine_truncation_notice,
)
from penna.runtime.core.turn_inputs import (
    background_task_text,
    late_notices,
    render_memories,
    select_memories,
)
from penna.runtime.core.turn_io import (
    Answered,
    FirstTurn,
    ModelFailed,
    NextTurn,
    RepetitionCut,
    Stop,
    ToolsRan,
)
from penna.task.runner import TaskRecord
from penna.utils import events as ev
from tests.agent_factory import make_agent
from tests.fake import FakeModel

GOLDEN_PATH = Path(__file__).parent / "fixtures" / "golden" / "loop_turn_inputs.golden.json"


def _normalize_text(text: str, root: Path, raw_root: Path | None = None) -> str:
    norm = text
    candidates = [root]
    if raw_root is not None and raw_root != root:
        candidates.append(raw_root)
    for cand in candidates:
        s = str(cand)
        norm = norm.replace(s, "<ROOT>").replace(s.replace("\\", "/"), "<ROOT>")
    norm = norm.replace("\\", "/")
    norm = re.sub(r"Current date: \d{4}-\d{2}-\d{2}", "Current date: <DATE>", norm)
    norm = re.sub(r'modified="\d{4}-\d{2}-\d{2}"', 'modified="<DATE>"', norm)
    return norm


def _event_summary(event: ev.Event) -> dict[str, object]:
    data: dict[str, object] = {"type": type(event).__name__}
    if isinstance(event, ev.Notice):
        data["text"] = event.text
    elif isinstance(event, ev.SteeringInjected):
        data["text"] = event.text
        data["turn"] = event.turn
    elif isinstance(event, ev.MemorySelected):
        data["candidates"] = event.candidates
        data["method"] = event.method
        data["memories"] = [
            {k: v for k, v in m.items() if k != "path"}
            for m in event.memories
        ]
    elif isinstance(event, ev.Error):
        data["message"] = event.message
    elif isinstance(event, ev.BackgroundJobDone):
        data["job_id"] = event.job_id
        data["command"] = event.command
        data["exit_code"] = event.exit_code
    return data


def _decision_summary(decision: TurnDecision) -> dict[str, object]:
    if isinstance(decision, NextTurn):
        return {
            "kind": "NextTurn",
            "compact": decision.compact,
            "user_note": decision.user_note,
            "events": [_event_summary(e) for e in decision.events],
        }
    assert isinstance(decision, Stop)
    return {
        "kind": "Stop",
        "terminal": type(decision.terminal).__name__,
        "stop_reason": decision.terminal.stop_reason,
        "events": [_event_summary(e) for e in decision.events],
    }


def _outcome_summary(outcome: object) -> dict[str, object]:
    data: dict[str, object] = {"kind": type(outcome).__name__}
    if isinstance(outcome, ToolsRan):
        data["hook_stop"] = outcome.hook_stop
    elif isinstance(outcome, Answered):
        data["text"] = outcome.text
    elif isinstance(outcome, ModelFailed):
        data["message"] = outcome.message
        data["overflow"] = outcome.overflow
        data["got_output"] = outcome.got_output
    elif isinstance(outcome, RepetitionCut):
        data["message"] = outcome.message
        data["thinking_runaway"] = outcome.thinking_runaway
    return data


async def _collect_golden_snapshot() -> dict[str, object]:
    with tempfile.TemporaryDirectory() as td:
        raw_root = Path(td)
        root = raw_root.resolve()
        mem_dir = root / "mem"
        mem_dir.mkdir()
        (mem_dir / "pytest.md").write_text(
            "---\ntype: project\ndescription: Always run pytest with uv\n---\nUse uv run pytest for unit tests.\n",
            encoding="utf-8",
        )
        (mem_dir / "deploy.md").write_text(
            "---\ntype: project\ndescription: Release workflow notes\n---\nTag releases on master.\n",
            encoding="utf-8",
        )
        store = FileMemoryStore(mem_dir, scope="project")
        headers = store.headers()

        # 1. _render_memories
        block, rendered = render_memories(headers, [store])
        render_snap = {
            "block": _normalize_text(block, root, raw_root),
            "rendered_rels": sorted(m.rel for m in rendered),
        }

        # 2. _select_memories (keyword fallback when no pool configured)
        model = FakeModel()
        agent = make_agent(root, model, memory_select=True, max_turns=4)
        agent.services.project = SimpleNamespace(
            memory_stores=[store],
            rescan_memories=store.headers,
        )
        sel_block, sel_events = await select_memories(agent, "how should I run pytest tests?")
        sel_block_dup, sel_events_dup = await select_memories(agent, "how should I run pytest tests?")
        select_snap = {
            "first_block_nonempty": bool(sel_block),
            "first_events": [_event_summary(e) for e in sel_events],
            "second_block": sel_block_dup,
            "second_events": [_event_summary(e) for e in sel_events_dup],
        }

        # 3. suspected_engine_truncation_notice
        fake_engine_model = SimpleNamespace(
            window=WindowFact(tokens=100, source="engine", engine_tokens=100, setting_tokens=None),
            base_url="http://127.0.0.1:8080",
            name="local-qwen",
        )
        long_msgs: list[dict[str, object]] = [{"role": "user", "content": "word " * 400}]
        usage = ev.Usage(prompt_tokens=90, completion_tokens=5, total_tokens=95, cached_tokens=0)
        trunc_first = suspected_engine_truncation_notice(agent, fake_engine_model, long_msgs, [], usage)
        trunc_second = suspected_engine_truncation_notice(agent, fake_engine_model, long_msgs, [], usage)
        trunc_snap = {
            "first": _event_summary(trunc_first) if trunc_first is not None else None,
            "second": _event_summary(trunc_second) if trunc_second is not None else None,
        }

        # 4. _background_task_text
        records = [
            TaskRecord(id="t1", name="scan", description="scan files", state="completed", result="done ok"),
            TaskRecord(id="t2", name="build", description="build wheel", state="failed", error="boom"),
        ]
        bg_snap = background_task_text(records)

        # 5. _late_notices
        late_agent = make_agent(root, FakeModel(), max_turns=4)
        late_agent.services.model_pool = SimpleNamespace(
            drain_notices=lambda: [ev.Notice(text="late pool notice")]
        )
        late_snap = [_event_summary(e) for e in late_notices(late_agent)]

        # 6. inject_turn_inputs (turn 0 with memory + turn 1 with steer)
        steer_items = ["focus on unit tests"]
        inj_agent = make_agent(root, FakeModel(), max_turns=4, steer=lambda: list(steer_items))
        ev_t0 = inject_turn_inputs(
            inj_agent,
            turn=0,
            prompt="hello",
            memory_context="<selected-memories>m1</selected-memories>",
            session_context="sess ctx",
            prompt_context="prompt ctx",
        )
        ev_t1 = inject_turn_inputs(
            inj_agent,
            turn=1,
            pending_steers=["prior steer"],
            drain_agent_steer=True,
        )
        inject_snap = {
            "turn0_events": [_event_summary(e) for e in ev_t0],
            "turn0_messages": [
                {k: _normalize_text(v, root, raw_root) if isinstance(v, str) else v for k, v in m.items()}
                for m in inj_agent.scope.session.messages[:1]
            ],
            "turn1_events": [_event_summary(e) for e in ev_t1],
            "turn1_messages": [
                {k: _normalize_text(v, root, raw_root) if isinstance(v, str) else v for k, v in m.items()}
                for m in inj_agent.scope.session.messages[1:]
            ],
        }

        # 7. TurnRunner.evaluate_termination transitions
        runner = TurnRunner(make_agent(root, FakeModel(), max_turns=3), "go")
        d_first = await runner.evaluate_termination(FirstTurn())

        runner.turns = 1
        d_tools = await runner.evaluate_termination(ToolsRan(hook_stop=None))
        d_tools_stop = await runner.evaluate_termination(ToolsRan(hook_stop="policy stop"))

        runner_ans = TurnRunner(make_agent(root, FakeModel(), max_turns=3), "go")
        runner_ans.turns = 1
        d_answered = await runner_ans.evaluate_termination(Answered(text="final reply"))

        runner_fail = TurnRunner(make_agent(root, FakeModel(), max_turns=3), "go")
        runner_fail.turns = 1
        d_overflow_retry = await runner_fail.evaluate_termination(
            ModelFailed(message="ctx overflow", overflow=True, got_output=False)
        )
        runner_fail.turns = 1
        d_overflow_stop = await runner_fail.evaluate_termination(
            ModelFailed(message="ctx overflow", overflow=True, got_output=False)
        )

        runner_rep = TurnRunner(make_agent(root, FakeModel(), max_turns=3), "go")
        runner_rep.turns = 1
        d_rep_1 = await runner_rep.evaluate_termination(RepetitionCut(message="loop", thinking_runaway=False))
        d_rep_2 = await runner_rep.evaluate_termination(RepetitionCut(message="think", thinking_runaway=True))

        # 8. ModelTurn.outcome()
        exec_agent = make_agent(root, FakeModel(), max_turns=3)
        def _mk_turn() -> ModelTurn:
            ex = StreamingToolExecutor(
                exec_agent.scope.tools,
                exec_agent,
                exec_agent.services.hooks,
                emit=EventQueue(16),
                can_use_tool=None,
                turn=0,
                cp_taken=[False],
                cp_label="t",
                breaker=runner.breaker,
                loop_guard=runner.loop_guard,
            )
            return ModelTurn(index=0, executor=ex, started=0.0, usage_at_turn_start=(0, 0))

        t_ans = _mk_turn()
        t_ans.text.append("hi")
        t_tools = _mk_turn()
        t_tools.calls[0] = ToolCallState(id="c1", name="Read", raw_args="{}")
        t_tools.hook_stop = "done"
        t_fail = _mk_turn()
        t_fail.failed = ModelFailed("boom", False, True)
        t_cut = _mk_turn()
        t_cut.cut = RepetitionCut("rep", False)

        return {
            "render_memories": render_snap,
            "select_memories": select_snap,
            "suspected_engine_truncation_notice": trunc_snap,
            "background_task_text": bg_snap,
            "late_notices": late_snap,
            "inject_turn_inputs": inject_snap,
            "evaluate_termination": {
                "first_turn": _decision_summary(d_first),
                "tools_ran": _decision_summary(d_tools),
                "tools_ran_hook_stop": _decision_summary(d_tools_stop),
                "answered": _decision_summary(d_answered),
                "model_failed_overflow_retry": _decision_summary(d_overflow_retry),
                "model_failed_overflow_stop": _decision_summary(d_overflow_stop),
                "repetition_cut_text": _decision_summary(d_rep_1),
                "repetition_cut_thinking": _decision_summary(d_rep_2),
            },
            "model_turn_outcome": {
                "answered": _outcome_summary(t_ans.outcome),
                "tools_ran": _outcome_summary(t_tools.outcome),
                "model_failed": _outcome_summary(t_fail.outcome),
                "repetition_cut": _outcome_summary(t_cut.outcome),
            },
        }


def test_loop_turn_inputs_and_decisions_golden() -> None:
    actual = asyncio.run(_collect_golden_snapshot())
    if os.environ.get("PENNA_UPDATE_GOLDEN") == "1" or not GOLDEN_PATH.exists():
        GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN_PATH.write_text(json.dumps(actual, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    expected = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    assert actual == expected


if __name__ == "__main__":
    snap = asyncio.run(_collect_golden_snapshot())
    GOLDEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN_PATH.write_text(json.dumps(snap, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Wrote {GOLDEN_PATH}", file=sys.stderr)
