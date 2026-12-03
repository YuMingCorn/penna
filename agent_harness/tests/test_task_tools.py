"""TaskCreate / TaskGet 工具：模型看得到的輸出與錯誤。"""

from __future__ import annotations

import pytest

from agent_harness.task.store import TaskStore
from agent_harness.tools import ToolContext
from agent_harness.tools.bash import JobManager
from agent_harness.tools.tasks import task_tools


def _tools(tmp_path):
    store = TaskStore.for_workdir(tmp_path, "t")
    return {t.name: t for t in task_tools(store)}, ToolContext(tmp_path, "lead", JobManager())


@pytest.mark.asyncio
async def test_task_get_shows_every_field(tmp_path):
    tools, ctx = _tools(tmp_path)
    await tools["TaskCreate"].run({"subject": "寫測試", "description": "補 TaskGet"}, ctx)
    await tools["TaskCreate"].run({"subject": "發布", "blockedBy": ["1"]}, ctx)
    await tools["TaskUpdate"].run({"taskId": "1", "status": "completed", "result": "已完成"}, ctx)
    first = (await tools["TaskGet"].run({"taskId": "1"}, ctx)).content
    assert "status: completed" in first and "補 TaskGet" in first and "result: 已完成" in first
    second = (await tools["TaskGet"].run({"taskId": "2"}, ctx)).content
    assert "blockedBy: #1" in second and "result:" not in second and "isolation: none" in second


@pytest.mark.asyncio
async def test_task_errors_come_back_as_tool_errors(tmp_path):
    tools, ctx = _tools(tmp_path)
    missing = await tools["TaskGet"].run({"taskId": "99"}, ctx)
    assert missing.is_error and missing.content.startswith("Error:")
    bad = await tools["TaskCreate"].run({"subject": "x", "blockedBy": ["404"]}, ctx)
    assert bad.is_error and bad.content.startswith("Error:")
