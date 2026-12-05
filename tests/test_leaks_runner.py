from __future__ import annotations

import pytest

from penna.task import runner as task_runner
from penna.task.runner import BackgroundTaskRunner
from .runner_helpers import wait_task, task_record


async def _report() -> str:
    return "x" * 1_000


async def _run_to_completion(runner: BackgroundTaskRunner, count: int, owner: str = "lead") -> list[str]:
    ids = []
    for _ in range(count):
        record = await runner.submit("work", _report, owner=owner)
        await wait_task(runner, record.id, timeout=5)
        ids.append(record.id)
    return ids


@pytest.mark.asyncio
async def test_delivered_task_records_are_forgotten_beyond_the_kept_limit(monkeypatch):
    monkeypatch.setattr(task_runner, "DELIVERED_TASKS_KEPT", 3)
    runner = BackgroundTaskRunner()
    ids = await _run_to_completion(runner, 8)
    assert [r.id for r in runner.drain("lead")] == ids
    assert [task_record(runner, i) is not None for i in ids] == [False] * 5 + [True] * 3


@pytest.mark.asyncio
async def test_finished_task_nobody_has_collected_yet_is_never_forgotten(monkeypatch):
    monkeypatch.setattr(task_runner, "DELIVERED_TASKS_KEPT", 2)
    runner = BackgroundTaskRunner()
    waiting = await _run_to_completion(runner, 1, owner="slow reader")
    for _ in range(3):
        await _run_to_completion(runner, 3, owner="lead")
        runner.drain("lead")
    assert [r.id for r in runner.drain("slow reader")] == waiting
    assert runner.drain("slow reader") == []


@pytest.mark.asyncio
async def test_live_count_ignores_forgotten_tasks(monkeypatch):
    monkeypatch.setattr(task_runner, "DELIVERED_TASKS_KEPT", 1)
    runner = BackgroundTaskRunner()
    await _run_to_completion(runner, 5)
    runner.drain("lead")
    assert runner.live_count() == 0
    assert runner.has_room(1)
