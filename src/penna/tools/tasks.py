from __future__ import annotations

import asyncio

from ..runtime import events as ev
from ..task.store import TaskError, TaskStore
from .base import Tool, ToolContext, ToolOutput, obj


def _changed(tctx: ToolContext, task, action: str) -> None:
    tctx.send(ev.TaskChanged(task_id=task.id, subject=task.subject, status=task.status, owner=task.owner,
                             action=action))


STATUS_ALIASES = {"done": "completed", "finished": "completed", "complete": "completed",
                  "wip": "in_progress", "active": "in_progress", "running": "in_progress", "working": "in_progress",
                  "in-progress": "in_progress", "todo": "pending", "open": "pending", "blocked": "needs_attention",
                  "delete": "deleted", "cancel": "deleted", "cancelled": "deleted", "canceled": "deleted"}


def _text(v) -> str | None:
    """JSON null／空白 → None；其他值轉成去頭尾空白的字串（絕不產生 "None"）。"""
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def _first(args: dict, *keys: str) -> str | None:
    for k in keys:
        v = _text(args.get(k))
        if v is not None:
            return v
    return None


def _task_id(args: dict) -> str | None:
    v = _first(args, "taskId", "id", "task_id")
    return v.lstrip("#").strip() or None if v is not None else None


def _ids(v) -> list[str]:
    items = [v] if isinstance(v, (str, int)) else list(v) if isinstance(v, (list, tuple)) else []
    if len(items) == 1 and isinstance(items[0], str) and "," in items[0]:
        items = items[0].split(",")
    out = [s.lstrip("#").strip() for s in (_text(i) for i in items) if s is not None]
    return list(dict.fromkeys(i for i in out if i))


def _status(v) -> str | None:
    s = _text(v)
    if s is None:
        return None
    s = s.lower()
    return STATUS_ALIASES.get(s, s)


def _args(args) -> dict:
    return args if isinstance(args, dict) else {}


def task_tools(store: TaskStore) -> list[Tool]:
    async def create(args: dict, tctx: ToolContext) -> ToolOutput:
        args = _args(args)
        subject = _first(args, "subject", "title", "name")
        if subject is None:
            return ToolOutput("Error: TaskCreate 需要非空的 subject（簡短的祈使句標題，例如 'Add login test'）", True)
        try:
            t = store.create(subject, _first(args, "description") or "", _ids(args.get("blockedBy")),
                             _first(args, "isolation") or "none", _first(args, "activeForm") or "")
        except TaskError as e:
            return ToolOutput(f"Error: {e}", True)
        _changed(tctx, t, "created")
        return ToolOutput(f"Created task #{t.id}: {t.subject}\n\n{store.render()}")

    async def update(args: dict, tctx: ToolContext) -> ToolOutput:
        args = _args(args)
        tid = _task_id(args)
        if tid is None:
            return ToolOutput("Error: TaskUpdate 需要 taskId（例如 \"1\"）；先用 TaskList 看有哪些任務", True)
        status = _status(args.get("status"))
        if status == "deleted":
            try:
                gone = store.delete(tid)
            except TaskError as e:
                return ToolOutput(f"Error: {e}", True)
            tctx.send(ev.TaskChanged(task_id=gone.id, subject=gone.subject, status="deleted", owner=gone.owner,
                                     action="deleted"))
            return ToolOutput(f"Deleted task #{gone.id}: {gone.subject}\n\n{store.render()}")
        add = [b for b in _ids(args.get("addBlockedBy")) if b != tid]
        remove = _ids(args.get("removeBlockedBy"))
        blocks = [b for b in _ids(args.get("addBlocks")) if b != tid]
        mgr = tctx.agent.services.worktrees if tctx.agent is not None else None
        if status == "completed" and mgr is not None:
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
                tid, agent=tctx.agent_name, status=status, owner=_first(args, "owner"),
                subject=_first(args, "subject", "title"), description=_first(args, "description"),
                active_form=_first(args, "activeForm"), result=_first(args, "result"),
                add_blocked_by=add or None, remove_blocked_by=remove or None)
            for b in blocks:
                store.update(b, agent=tctx.agent_name, add_blocked_by=[tid])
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
        _changed(tctx, t, "updated")
        return ToolOutput(f"Updated task #{t.id} ({old} → {t.status}){note}\n\n{store.render()}")

    async def list_(args: dict, tctx: ToolContext) -> ToolOutput:
        args = _args(args)
        status, owner = _status(args.get("status")), _first(args, "owner")
        if status is None and owner is None:
            return ToolOutput(store.render())
        tasks = store.list()
        statuses = {t.id: t.status for t in tasks}
        shown = [t for t in tasks if (status is None or t.status == status) and (owner is None or t.owner == owner)]
        return ToolOutput("\n".join(t.line(statuses=statuses) for t in shown) or "(no matching tasks)")

    async def get(args: dict, tctx: ToolContext) -> ToolOutput:
        tid = _task_id(_args(args))
        if tid is None:
            return ToolOutput("Error: TaskGet 需要 taskId（例如 \"1\"）", True)
        try:
            t = store.get(tid)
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
                                "description": "worktree = run in an isolated git worktree"},
                  "activeForm": {"type": "string", "description": "Present continuous, e.g. 'Adding login test'"}},
                 ["subject"]),
             create, kind="other", auto_allow=True),
        Tool("TaskUpdate",
             "Update a task. Setting in_progress claims the task and fails if blockers "
             "are not completed or another agent owns it.",
             obj({"taskId": {"type": "string"},
                  "status": {"type": "string",
                             "enum": ["pending", "in_progress", "completed", "needs_attention", "deleted"],
                             "description": "deleted removes the task and unblocks its dependents"},
                  "owner": {"type": "string"}, "subject": {"type": "string"}, "description": {"type": "string"},
                  "activeForm": {"type": "string"},
                  "result": {"type": "string", "description": "Short outcome when completing"},
                  "addBlockedBy": ids, "removeBlockedBy": ids, "addBlocks": ids},
                 ["taskId"]),
             update, kind="other", auto_allow=True),
        Tool("TaskList", "List all tasks with status, owner and blockers.",
             obj({"status": {"type": "string", "description": "Optional status filter"},
                  "owner": {"type": "string", "description": "Optional owner filter"}}), list_,
             kind="other", read_only=True, auto_allow=True),
        Tool("TaskGet", "Show one task in detail.", obj({"taskId": {"type": "string"}}, ["taskId"]), get,
             kind="other", read_only=True, auto_allow=True),
    ]


def task_reminder_hook(store: TaskStore, every: int = 3):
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
