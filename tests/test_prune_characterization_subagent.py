"""Pins the subagent handover and stopped-job notes (prune-l2 B3), through the Agent tool's report."""
from __future__ import annotations

import asyncio
import re
import sys

import pytest

from .agent_factory import make_agent
from .fake import call, text
from .helpers.concurrency_limits import Brain, answered, first_user, results, run_all


def _scrub(report: str) -> str:
    return re.sub(r"\bjob_\w+|\bbg_\w+", "JOB", report)


async def _report(tmp_path, *, sleeper: bool, grandchild: bool) -> str:
    script = tmp_path / "sleep.py"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    gate = asyncio.Event()

    async def decide(messages):
        prompt = first_user(messages)
        if "[leaf]" in prompt:
            await gate.wait()
            return text("leaf done")
        if "[mid]" in prompt:
            if len(messages) and messages[-1].get("role") == "tool":
                steps = sum(1 for m in messages if m.get("role") == "tool")
                if steps == 1 and sleeper and grandchild:
                    return call("Agent", {"description": "leaf", "prompt": "[leaf]", "background": True}, "c2")
                return text("mid done")
            if sleeper:
                return call("Bash", {"command": f'"{sys.executable}" "{script}"', "run_in_background": True}, "c1")
            return call("Agent", {"description": "leaf", "prompt": "[leaf]", "background": True}, "c2")
        if answered(messages):
            return text("lead done")
        return call("Agent", {"description": "mid", "prompt": "[mid]"})

    agent = make_agent(tmp_path, Brain(decide), mode="bypassPermissions")
    agent.enable_subagents()
    agent.reconfigure(max_depth=2)
    try:
        events = await run_all(agent, "[lead] start")
        return [r for r in results(events, "Agent") if r.agent == "lead"][0].content
    finally:
        gate.set()
        await agent.services.aclose()


@pytest.mark.asyncio
async def test_stopped_job_note(tmp_path):
    report = _scrub(await _report(tmp_path, sleeper=True, grandchild=False))
    assert report.startswith("[subagent sub1 finished: end_turn, 2 turns")
    assert f"\n[note: {STOP}]\nmid done" in report


@pytest.mark.asyncio
async def test_handover_note(tmp_path):
    report = _scrub(await _report(tmp_path, sleeper=False, grandchild=True))
    assert report.startswith("[subagent sub1 finished: end_turn, 2 turns")
    assert f"\n[note: {HAND}]\nmid done" in report


@pytest.mark.asyncio
async def test_handover_and_stopped_notes_are_joined_with_a_semicolon(tmp_path):
    report = _scrub(await _report(tmp_path, sleeper=True, grandchild=True))
    assert report.startswith("[subagent sub1 finished: end_turn, 3 turns")
    assert f"\n[note: {HAND}; {STOP}]\nmid done" in report


STOP = "background job(s) JOB started by this subagent were stopped when it finished"
HAND = ("background task(s) task_1 launched by this subagent were handed over to you; "
        "their reports arrive at the start of a later turn")
EXPECTED_STOPPED = f"[subagent sub1 finished: end_turn, 2 turns]\n[note: {STOP}]\nmid done"
EXPECTED_HANDOVER = f"[subagent sub1 finished: end_turn, 2 turns]\n[note: {HAND}]\nmid done"
EXPECTED_BOTH = f"[subagent sub1 finished: end_turn, 3 turns]\n[note: {HAND}; {STOP}]\nmid done"
