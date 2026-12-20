from __future__ import annotations

import asyncio
from typing import Any

from penna.task.store import Task, TaskError, TaskStore
from penna.task.worktree import Worktree, WorktreeError, WorktreeManager
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.utils import events as ev


def worktree_note(wt: Worktree) -> str:
    return (f"This task runs in an isolated git worktree: {wt.workdir} (branch {wt.branch}). "
            "Make every file change and run every command there (absolute paths, or cd into it first). "
            "Commit your work in that worktree before marking the task completed; lead merges it afterwards.")


async def prepare_worktree(mgr: WorktreeManager, store: TaskStore, task: Task, tctx: ToolContext) -> tuple[Worktree | None, str]:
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
    return wt, ""


def _normalize_worktree_id(raw: str) -> str:
    wid = str(raw or "").strip().lstrip("#")
    if wid.startswith("agent/task-"):
        wid = wid[len("agent/task-"):]
    elif wid.startswith("task-"):
        wid = wid[len("task-"):]
    return wid


def merge_tool(mgr: WorktreeManager, store: TaskStore | None = None) -> Tool:
    async def merge_and_cleanup(wid: str, tctx: ToolContext, active_store: TaskStore | None, has_task: bool) -> ToolOutput:
        try:
            res = await asyncio.to_thread(mgr.merge, wid)
        except WorktreeError as e:
            return ToolOutput(f"Error: {e}", True)
        if not res.ok:
            marked = False
            if has_task and active_store is not None:
                try:
                    t, _ = active_store.update(wid, agent=tctx.agent_name, status="needs_attention",
                                               result="合併衝突：" + ", ".join(res.conflicts))
                    tctx.send(ev.TaskChanged(task_id=t.id, subject=t.subject, status=t.status, owner=t.owner))
                    marked = True
                except TaskError:
                    marked = False
            return ToolOutput(f"Error: 合併 {mgr.branch_for(wid)} 發生衝突，已執行 git merge --abort，主目錄維持原狀。\n"
                              f"衝突檔案：{', '.join(res.conflicts) or '（未知）'}\n{res.message}\n"
                              + (f"任務 #{wid} 已改成 needs_attention；" if marked else "")
                              + "請告訴使用者，由使用者決定怎麼處理。", True)
        wt = await asyncio.to_thread(mgr.get, wid)
        removed = ""
        if wt is not None:
            try:
                if await asyncio.to_thread(mgr.remove, wid):
                    tctx.send(ev.WorktreeRemoved(task_id=wid, path=str(wt.path), branch=wt.branch, merged=True))
                    removed = f"\n已刪除 worktree {wt.path}（分支 {wt.branch} 保留）。"
            except WorktreeError as e:
                removed = f"\n沒有刪除 worktree：{e}"
        return ToolOutput(res.message + removed)

    async def run(args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
        raw = args.get("worktree_id") or args.get("taskId") or args.get("branch") or ""
        wid = _normalize_worktree_id(str(raw))
        if not wid:
            known = await asyncio.to_thread(mgr.list)
            listing = ", ".join(f"{w.task_id} ({w.branch})" for w in known) or "(none)"
            return ToolOutput(f"Error: MergeWorktree 需要 worktree_id（例如任務 ID \"1\" 或子代理人 worktree ID \"sub1-xxxx\"）。目前 worktrees: {listing}", True)
        has_task = False
        active_store = store or (tctx.agent.services.tasks if tctx.agent is not None else None)
        if active_store is not None:
            try:
                task = active_store.get(wid)
            except TaskError:
                task = None
            if task is not None:
                has_task = True
                if task.isolation != "worktree":
                    return ToolOutput(f"Error: 任務 #{wid} 不是 worktree 任務", True)
                if task.status != "completed":
                    return ToolOutput(f"Error: 任務 #{wid} 目前是 {task.status}，完成（completed）後才能合併", True)
        unit = asyncio.ensure_future(merge_and_cleanup(wid, tctx, active_store, has_task))
        while not unit.done():
            try:
                await asyncio.shield(unit)
            except asyncio.CancelledError:
                continue
        return unit.result()

    return Tool(
        "MergeWorktree",
        "Merge a completed task or subagent worktree branch (agent/task-<worktree_id>) into the main working tree with "
        "git merge --no-ff, then remove its worktree (the branch is kept). The user must approve every merge. "
        "On conflict the merge is aborted, nothing changes, and any linked task becomes needs_attention.",
        obj({"worktree_id": {"type": "string", "description": "Worktree id, task id (e.g. '1'), or branch name ('agent/task-...')."},
             "taskId": {"type": "string", "description": "Alias for worktree_id when merging a task worktree."}}, []),
        run, kind="git_merge", read_only=False)
