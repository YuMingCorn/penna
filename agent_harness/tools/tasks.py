"""任務工具：TaskCreate / TaskUpdate / TaskList / TaskGet（取代 TodoWrite）。

這些工具只寫 .agent/tasks/，屬於 agent 自己的工作紀錄，不經權限詢問（deny 規則仍有效）。
任務改成 completed 時會跑 TaskCompleted hooks；hook 阻擋時任務退回 in_progress，理由回給模型。
"""

from __future__ import annotations

import asyncio

from ..runtime import events as ev
from ..task.store import TaskError, TaskStore
from .base import Tool, ToolContext, ToolOutput, obj


def _changed(tctx: ToolContext, task, action: str) -> None:
    tctx.send(ev.TaskChanged(task_id=task.id, subject=task.subject, status=task.status, owner=task.owner,
                             action=action))


def task_tools(store: TaskStore) -> list[Tool]:
    async def create(args: dict, tctx: ToolContext) -> ToolOutput:
        try:
            t = store.create(str(args.get("subject", "")), str(args.get("description") or ""),
                             list(args.get("blockedBy") or []), str(args.get("isolation") or "none"),
                             str(args.get("activeForm") or ""))
        except TaskError as e:
            return ToolOutput(f"Error: {e}", True)
        _changed(tctx, t, "created")
        return ToolOutput(f"Created task #{t.id}: {t.subject}\n\n{store.render()}")

    async def update(args: dict, tctx: ToolContext) -> ToolOutput:
        tid = str(args.get("taskId", "")).lstrip("#")
        mgr = getattr(tctx.agent, "worktrees", None)
        if args.get("status") == "completed" and mgr is not None:
            # worktree 任務：完成前必須 commit
            try:
                cur = store.get(tid)
            except TaskError as e:
                return ToolOutput(f"Error: {e}", True)
            if cur.isolation == "worktree" and cur.status != "completed":
                from ..task.worktree import WorktreeError
                try:
                    dirty = await asyncio.to_thread(mgr.dirty, tid)
                except WorktreeError:
                    dirty = []
                if dirty:
                    return ToolOutput(f"Error: 任務 #{tid} 的 worktree 還有未 commit 的變更：{', '.join(dirty[:10])}。"
                                      "請先在 worktree 裡 git add 與 git commit，再標成 completed。", True)
        try:
            t, old = store.update(
                tid, agent=tctx.agent_name, status=args.get("status"), owner=args.get("owner"),
                subject=args.get("subject"), description=args.get("description"),
                active_form=args.get("activeForm"), result=args.get("result"),
                add_blocked_by=args.get("addBlockedBy"), remove_blocked_by=args.get("removeBlockedBy"))
        except TaskError as e:
            return ToolOutput(f"Error: {e}", True)
        note = ""
        if t.status == "in_progress" and old != "in_progress" and t.isolation == "worktree" and mgr is not None:
            from .worktree import prepare_worktree, worktree_note
            wt, err = await prepare_worktree(mgr, store, t, tctx)
            if wt is None:
                t = store.get(t.id)
                _changed(tctx, t, "updated")
                return ToolOutput(f"Error: 任務 #{t.id} 需要隔離工作區，但建立 worktree 失敗：{err}\n"
                                  "任務已改成 needs_attention；請告訴 lead／使用者。", True)
            note = "\n\n" + worktree_note(wt)
        if t.status == "completed" and old != "completed" and tctx.agent is not None:
            from ..runtime.loop import run_hooks
            results, hook_events = await run_hooks(tctx.agent, tctx.session, "TaskCompleted",
                                                   task_id=t.id, task_subject=t.subject, task_result=t.result,
                                                   agent_name=tctx.agent_name)
            for e in hook_events:
                tctx.emit and tctx.emit(e)
            if results.blocked:
                t, _ = store.update(tid, agent=tctx.agent_name, status="in_progress")
                note = f"\n\nTaskCompleted hook 阻擋，任務退回 in_progress：{results.reason}"
            elif results.additional_context:
                note = f"\n\n{results.additional_context}"
        _changed(tctx, t, "updated")
        return ToolOutput(f"Updated task #{t.id} ({old} → {t.status}){note}\n\n{store.render()}")

    async def list_(args: dict, tctx: ToolContext) -> ToolOutput:
        return ToolOutput(store.render())

    async def get(args: dict, tctx: ToolContext) -> ToolOutput:
        try:
            t = store.get(str(args.get("taskId", "")))
        except TaskError as e:
            return ToolOutput(f"Error: {e}", True)
        lines = [t.line(store), f"status: {t.status}", f"owner: {t.owner or '-'}",
                 f"blockedBy: {', '.join('#' + b for b in t.blockedBy) or '-'}", f"isolation: {t.isolation}"]
        if t.description:
            lines += ["", t.description]
        if t.result:
            lines += ["", f"result: {t.result}"]
        return ToolOutput("\n".join(lines))

    ids = {"type": "array", "items": {"type": "string"}}
    return [
        Tool("TaskCreate",
             "Create a task in the shared task list. Use tasks to plan and track multi-step work: create one task "
             "per meaningful step, set blockedBy for ordering, then mark each in_progress when you start and "
             "completed when done. Prefer this over keeping a plan only in your head.",
             obj({"subject": {"type": "string", "description": "Short imperative title, e.g. 'Add login test'"},
                  "description": {"type": "string"},
                  "blockedBy": {**ids, "description": "Task ids that must be completed first"},
                  "isolation": {"type": "string", "enum": ["none", "worktree"],
                                "description": "worktree = run in an isolated git worktree (team mode)"},
                  "activeForm": {"type": "string", "description": "Present continuous, e.g. 'Adding login test'"}},
                 ["subject"]),
             create, kind="other", auto_allow=True),
        Tool("TaskUpdate",
             "Update a task: status (pending / in_progress / completed / needs_attention), owner, subject, "
             "description, result, or dependencies. Setting in_progress claims the task and fails if blockers "
             "are not completed or another agent owns it.",
             obj({"taskId": {"type": "string"},
                  "status": {"type": "string", "enum": ["pending", "in_progress", "completed", "needs_attention"]},
                  "owner": {"type": "string"}, "subject": {"type": "string"}, "description": {"type": "string"},
                  "activeForm": {"type": "string"},
                  "result": {"type": "string", "description": "Short outcome when completing"},
                  "addBlockedBy": ids, "removeBlockedBy": ids},
                 ["taskId"]),
             update, kind="other", auto_allow=True),
        Tool("TaskList", "List all tasks with status, owner and blockers.", obj({}), list_,
             kind="other", read_only=True, auto_allow=True),
        Tool("TaskGet", "Show one task in detail.", obj({"taskId": {"type": "string"}}, ["taskId"]), get,
             kind="other", read_only=True, auto_allow=True),
    ]


def task_reminder_hook(store: TaskStore, every: int = 3):
    """內建 Python hook（PostToolUse）：同一個 agent 連續 `every` 輪沒有碰任務工具、且還有未完成任務時，
    在工具結果後面附上目前的任務清單提醒。"""
    last_task_turn: dict[str, int] = {}
    last_reminded: dict[str, int] = {}

    def hook(payload: dict) -> str | None:
        agent, turn = payload.get("agent_name", "lead"), int(payload.get("turn", 0))
        if str(payload.get("tool_name", "")).startswith("Task"):
            last_task_turn[agent] = turn
            return None
        since = turn - last_task_turn.get(agent, 0)
        if since < every or last_reminded.get(agent) == turn or not store.open_count():
            return None
        last_reminded[agent] = turn
        last_task_turn[agent] = turn
        return ("<task-reminder>\n你已經好幾輪沒有更新任務清單。目前的任務：\n" + store.render() +
                "\n開始做某項時把它改成 in_progress，做完改成 completed；不再需要的任務也要更新。\n</task-reminder>")

    hook.__name__ = "task_reminder"
    return hook
