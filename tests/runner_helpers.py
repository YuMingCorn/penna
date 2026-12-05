"""背景任務執行器的測試輔助：等任務結束、取任務紀錄（正式程式碼只用 drain 與通知，不需要這兩個）。"""
from __future__ import annotations

import asyncio

from penna.task.runner import BackgroundTaskRunner, TaskRecord


async def wait_task(runner: BackgroundTaskRunner, task_id: str, timeout: float | None = None) -> TaskRecord:
    """等任務結束後回傳紀錄；timeout 到了還沒結束就回傳當下的紀錄。pending 且沒人 start 的任務不會自己結束。"""
    rec = runner._require(task_id)
    finished = runner._finished[task_id]
    try:
        await asyncio.wait_for(finished.wait(), timeout)
    except asyncio.TimeoutError:
        pass
    return rec


def task_record(runner: BackgroundTaskRunner, task_id: str) -> TaskRecord | None:
    return runner._records.get(task_id)
