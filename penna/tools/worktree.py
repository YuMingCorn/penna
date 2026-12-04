"""MergeTaskWorktree 工具，以及任務工具在認領／完成 worktree 任務時共用的輔助函式。"""

from __future__ import annotations

import asyncio

from ..runtime import events as ev
from ..task.store import TaskError, TaskStore
from ..task.worktree import WorktreeError, WorktreeManager
from .base import Tool, ToolContext, ToolOutput, obj


def worktree_note(wt) -> str:
    return (f"This task runs in an isolated git worktree: {wt.workdir} (branch {wt.branch}). "
            "Make every file change and run every command there (absolute paths, or cd into it first). "
            "Commit your work in that worktree before marking the task completed; lead merges it afterwards.")


async def _worktree_hook(tctx: ToolContext, event: str, task_id: str, wt) -> None:
    """跑 WorktreeCreate／WorktreeRemove hook（只通知）；沒有 agent 或 session 的呼叫端略過。"""
    if tctx.agent is None or tctx.session is None:
        return
    from ..runtime.loop import run_hooks
    _, hook_events = await run_hooks(tctx.agent, tctx.session, event, task_id=task_id, path=str(wt.path),
                                     branch=wt.branch, agent_name=tctx.agent_name)
    for e in hook_events:
        tctx.send(e)


async def prepare_worktree(mgr: WorktreeManager, store: TaskStore, task, tctx: ToolContext):
    """認領 worktree 任務後呼叫：建立 worktree；失敗時把任務改成 needs_attention。回傳 (worktree, 錯誤訊息)。"""
    try:
        wt = await asyncio.to_thread(mgr.ensure, task.id)
    except WorktreeError as e:
        try:
            store.update(task.id, agent=tctx.agent_name, status="needs_attention",
                         result=f"無法建立 worktree：{e}")
        except TaskError:
            pass
        return None, str(e)
    if wt.created:
        tctx.send(ev.WorktreeCreated(task_id=task.id, path=str(wt.path), branch=wt.branch))
        await _worktree_hook(tctx, "WorktreeCreate", task.id, wt)
    return wt, ""


def merge_tool(mgr: WorktreeManager, store: TaskStore) -> Tool:
    async def merge_and_cleanup(tid: str, tctx: ToolContext) -> ToolOutput:
        try:
            res = await asyncio.to_thread(mgr.merge, tid)
        except WorktreeError as e:
            return ToolOutput(f"Error: {e}", True)
        if not res.ok:
            t, _ = store.update(tid, agent=tctx.agent_name, status="needs_attention",
                                result="合併衝突：" + ", ".join(res.conflicts))
            tctx.send(ev.TaskChanged(task_id=t.id, subject=t.subject, status=t.status, owner=t.owner))
            return ToolOutput(f"Error: 合併 {mgr.branch_for(tid)} 發生衝突，已執行 git merge --abort，主目錄維持原狀。\n"
                              f"衝突檔案：{', '.join(res.conflicts) or '（未知）'}\n{res.message}\n"
                              f"任務 #{tid} 已改成 needs_attention；請告訴使用者，由使用者決定怎麼處理。", True)
        wt = await asyncio.to_thread(mgr.get, tid)
        removed = ""
        if wt is not None:
            try:
                if await asyncio.to_thread(mgr.remove, tid):
                    tctx.send(ev.WorktreeRemoved(task_id=tid, path=str(wt.path), branch=wt.branch, merged=True))
                    await _worktree_hook(tctx, "WorktreeRemove", tid, wt)
                    removed = f"\n已刪除 worktree {wt.path}（分支 {wt.branch} 保留）。"
            except WorktreeError as e:
                removed = f"\n沒有刪除 worktree：{e}"
        return ToolOutput(res.message + removed)

    async def run(args: dict, tctx: ToolContext) -> ToolOutput:
        tid = str(args.get("taskId", "")).lstrip("#")
        try:
            task = store.get(tid)
        except TaskError as e:
            return ToolOutput(f"Error: {e}", True)
        if task.isolation != "worktree":
            return ToolOutput(f"Error: 任務 #{tid} 不是 worktree 任務", True)
        if task.status != "completed":
            return ToolOutput(f"Error: 任務 #{tid} 目前是 {task.status}，完成（completed）後才能合併", True)
        # git merge 在 thread 裡開始後無法中途收回：從合併到任務更新、移除 worktree 整段當成一個單位，
        # 取消只會讓這裡等它做完（吞掉取消），好讓實際結果進到對話；取消由 executor 的 gather 照樣往上傳。
        unit = asyncio.ensure_future(merge_and_cleanup(tid, tctx))
        while not unit.done():
            try:
                await asyncio.shield(unit)
            except asyncio.CancelledError:
                continue
        return unit.result()

    return Tool(
        "MergeTaskWorktree",
        "Merge a completed worktree task's branch (agent/task-<id>) into the main working tree with "
        "git merge --no-ff, then remove its worktree (the branch is kept). The user must approve every merge. "
        "On conflict the merge is aborted, nothing changes, and the task becomes needs_attention.",
        obj({"taskId": {"type": "string"}}, ["taskId"]),
        run, kind="git_merge", read_only=False)
