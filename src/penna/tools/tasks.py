from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Literal, cast

from penna.task.store import STATUSES, Task, TaskError, TaskStore
from penna.task.worktree import WorktreeError, WorktreeManager
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.tools.worktree import prepare_worktree, worktree_note
from penna.utils import events as ev


def _changed(tctx: ToolContext, task: Task, action: Literal["created", "updated"]) -> None:
    tctx.send(ev.TaskChanged(task_id=task.id, subject=task.subject, status=task.status, owner=task.owner,
                             action=action))


def _wip_reminder(store: TaskStore, task: Task, agent: str, limit: int) -> str:
    """One line when the agent now holds more in_progress tasks than the limit; never blocks the update."""
    others = [x.id for x in store.list() if x.id != task.id and store.holds_live_claim(x, agent)]
    if len(others) < limit:
        return ""
    ids = ", ".join(f"#{i}" for i in others)
    return (f"\n\n提醒：你現在同時有 {len(others) + 1} 個 in_progress 任務（建議上限 {limit}；其他是 {ids}）。"
            "先把手上的做完，或把暫時不做的改回 pending。")


STATUS_ALIASES = {
    "done": "completed",
    "finished": "completed",
    "complete": "completed",
    "completed": "completed",
    "wip": "in_progress",
    "active": "in_progress",
    "running": "in_progress",
    "working": "in_progress",
    "in-progress": "in_progress",
    "in progress": "in_progress",
    "in_progress": "in_progress",
    "todo": "pending",
    "open": "pending",
    "queued": "pending",
    "pending": "pending",
    "blocked": "blocked",
    "block": "blocked",
    "stuck": "blocked",
    "waiting": "blocked",
    "cancel": "cancelled",
    "canceled": "cancelled",
    "cancelled": "cancelled",
    "abort": "cancelled",
    "aborted": "cancelled",
    "delete": "deleted",
    "deleted": "deleted",
    "remove": "deleted",
    "needs_attention": "needs_attention",
    "attention": "needs_attention",
}


def _text(v: object) -> str | None:
    """JSON null／空白／非純量 → None；其他純量轉成去頭尾空白的字串（絕不產生 "None"）。"""
    if v is None or isinstance(v, (bool, list, dict)):
        return None
    s = str(v).strip()
    return s or None


def _first(args: dict[str, Any], *keys: str) -> str | None:
    for k in keys:
        v = _text(args.get(k))
        if v is not None:
            return v
    return None


def _pick_raw(args: dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in args and args[k] is not None:
            return args[k]
    lowered = {str(k).lower(): v for k, v in args.items()}
    for k in keys:
        val = lowered.get(k.lower())
        if val is not None:
            return val
    return None


def _pick_text(args: dict[str, Any], *keys: str) -> str | None:
    for k in keys:
        if k in args:
            v = _text(args[k])
            if v is not None:
                return v
    lowered = {str(k).lower(): v for k, v in args.items()}
    for k in keys:
        v = _text(lowered.get(k.lower()))
        if v is not None:
            return v
    return None


def _copy_text_field(args: dict[str, Any], out: dict[str, Any], target: str, *aliases: str) -> None:
    text = _pick_text(args, target, *aliases)
    if text is not None:
        out[target] = text
        return
    raw = _pick_raw(args, target, *aliases)
    if raw is not None and (isinstance(raw, bool) or not isinstance(raw, (str, int, float))):
        out[target] = raw


def _normalize_id(val: Any) -> str | None:
    if isinstance(val, bool) or not isinstance(val, (str, int)):
        return None
    s = str(val).strip().lstrip("#").strip()
    return s or None


def _task_id(args: dict[str, Any]) -> str | None:
    v = _first(args, "taskId", "id", "task_id")
    return v.lstrip("#").strip() or None if v is not None else None


def _ids(v: object) -> list[str]:
    items: Sequence[object] = [v] if isinstance(v, (str, int)) and not isinstance(v, bool) else list(v) if isinstance(v, (list, tuple)) else []
    if len(items) == 1 and isinstance(items[0], str) and "," in items[0]:
        items = items[0].split(",")
    out = [s.lstrip("#").strip() for s in (_text(i) for i in items) if s is not None]
    return list(dict.fromkeys(i for i in out if i))


def _status(v: Any) -> str | None:
    s = _text(v)
    if s is None:
        return None
    s = s.lower()
    return STATUS_ALIASES.get(s, s)


def _args(args: Any) -> dict[str, Any]:
    return args if isinstance(args, dict) else {}


_LIST_ALL = ("all", "*")
LIST_STATUS_HELP = (f"Valid statuses: {', '.join(STATUSES)} "
                    "(a single status, an array, or a comma-separated string; \"all\" or omit for every task)")


def _list_status_filter(raw: object) -> str | list[object] | None:
    """把 TaskList 的 status 整理成逗號分隔的標準字串；None 表示不篩選。

    不認得的字串照樣保留（交給 list_ 回報錯誤）；陣列裡有非字串的項目就原樣傳下去，同樣由 list_ 拒絕。
    最外層的非字串純量（true、0）一律當成沒給，跟以前一樣列出全部。"""
    if isinstance(raw, (list, tuple)):
        if any(not isinstance(item, str) for item in raw):
            return list(raw)
        tokens = [part for item in raw for part in item.split(",")]
    elif isinstance(raw, str):
        tokens = raw.split(",")
    else:
        return None
    parts: list[str] = []
    for token in tokens:
        norm = _status(token)
        if norm is None:
            continue
        if norm in _LIST_ALL:
            return None
        parts.append(norm)
    return ",".join(dict.fromkeys(parts)) or None


def _normalize_task_list_args(args: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    status = _list_status_filter(_pick_raw(args, "status", "statuses", "state", "filter"))
    if status is not None:
        out["status"] = status
    raw_owner = _pick_raw(args, "owner", "assignee", "agent")
    if isinstance(raw_owner, str):
        owner = raw_owner.strip()
        if owner and owner.lower() not in _LIST_ALL:
            out["owner"] = owner
    return out


def _metadata_value(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """回傳 (metadata, 錯誤訊息)。接受 dict 或內容是 JSON 物件的字串；None 表示沒給。"""
    if raw is None:
        return None, None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None, None
        try:
            raw = json.loads(text)
        except (ValueError, RecursionError):
            return None, "metadata 必須是 JSON 物件，例如 {\"priority\": \"high\"}"
    if not isinstance(raw, dict):
        return None, f"metadata 必須是 JSON 物件，收到 {type(raw).__name__}"
    return raw, None


def _normalize_task_create_args(args: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    _copy_text_field(args, out, "subject", "title", "name")
    _copy_text_field(args, out, "description", "desc", "details")
    raw_blocked = _pick_raw(args, "blockedBy", "blocked_by", "depends_on", "dependencies")
    if raw_blocked is not None:
        coerced = _ids(raw_blocked)
        if coerced or isinstance(raw_blocked, list):
            out["blockedBy"] = coerced
    raw_iso = _pick_raw(args, "isolation")
    if isinstance(raw_iso, str):
        out["isolation"] = raw_iso.strip().lower() or "none"
    elif raw_iso is not None:
        out["isolation"] = raw_iso
    _copy_text_field(args, out, "activeForm", "active_form")
    _copy_text_field(args, out, "verification_criteria", "verificationCriteria", "criteria")
    raw_meta = _pick_raw(args, "metadata", "meta")
    if raw_meta is not None:
        out["metadata"] = raw_meta
    return out


def _copy_task_id(args: dict[str, Any], out: dict[str, Any]) -> None:
    raw_id = _pick_raw(args, "taskId", "task_id", "id")
    if raw_id is not None:
        tid = _normalize_id(raw_id)
        if tid is not None:
            out["taskId"] = tid
        elif isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
            out["taskId"] = raw_id


def _normalize_task_update_args(args: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    _copy_task_id(args, out)
    raw_status = _pick_raw(args, "status", "state")
    if isinstance(raw_status, str):
        norm = _status(raw_status)
        if norm is not None:
            out["status"] = norm
    elif raw_status is not None:
        out["status"] = raw_status
    _copy_text_field(args, out, "owner", "assignee")
    _copy_text_field(args, out, "subject", "title")
    _copy_text_field(args, out, "description", "desc")
    _copy_text_field(args, out, "activeForm", "active_form")
    _copy_text_field(args, out, "result", "summary")
    _copy_text_field(args, out, "verification_criteria", "verificationCriteria", "criteria")
    _copy_text_field(args, out, "verification_evidence", "verificationEvidence", "evidence")
    for target, alias in (("addBlockedBy", "add_blocked_by"),
                          ("removeBlockedBy", "remove_blocked_by"),
                          ("addBlocks", "add_blocks")):
        raw_ids = _pick_raw(args, target, alias)
        if raw_ids is not None:
            coerced = _ids(raw_ids)
            if coerced or isinstance(raw_ids, list):
                out[target] = coerced
    raw_meta = _pick_raw(args, "metadata", "meta")
    if raw_meta is not None:
        out["metadata"] = raw_meta
    return out


def _normalize_task_get_args(args: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    out: dict[str, Any] = {}
    _copy_task_id(args, out)
    return out


async def _create_task(store: TaskStore, args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
    args = _normalize_task_create_args(_args(args))
    subject = _first(args, "subject", "title", "name")
    if subject is None:
        return ToolOutput("Error: TaskCreate 需要非空的 subject（簡短的祈使句標題，例如 'Add login test'）", True)
    isolation = _first(args, "isolation") or "none"
    if tctx.remote is not None and isolation == "worktree":
        return ToolOutput(
            "Error: Worktree isolation is not supported on remote SSH targets in v1 (ADR 0011).",
            True,
        )
    metadata, bad_meta = _metadata_value(args.get("metadata"))
    if bad_meta is not None:
        return ToolOutput(f"Error: {bad_meta}", True)
    try:
        t = store.create(subject, _first(args, "description") or "", _ids(args.get("blockedBy")),
                         isolation, _first(args, "activeForm") or "",
                         verification_criteria=_first(args, "verification_criteria") or "",
                         metadata=metadata, owner=_first(args, "owner") or "")
    except TaskError as e:
        return ToolOutput(f"Error: {e}", True)
    _changed(tctx, t, "created")
    return ToolOutput(f"Created task #{t.id}: {t.subject}\n\n{store.render()}")


async def _check_dirty_worktree_before_complete(store: TaskStore, tid: str, mgr: WorktreeManager) -> ToolOutput | None:
    try:
        cur = store.get(tid)
    except TaskError as e:
        return ToolOutput(f"Error: {e}", True)
    if cur.isolation == "worktree" and cur.status != "completed":
        try:
            dirty = await asyncio.to_thread(mgr.dirty, tid)
        except WorktreeError:
            dirty = []
        if dirty:
            return ToolOutput(f"Error: 任務 #{tid} 的 worktree 還有未 commit 的變更：{', '.join(dirty[:10])}。"
                              "請先在 worktree 裡 git add 與 git commit，再標成 completed。", True)
    return None


async def _update_task(store: TaskStore, args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
    args = _normalize_task_update_args(_args(args))
    tid = _task_id(args)
    if tid is None:
        return ToolOutput("Error: TaskUpdate 需要 taskId（例如 \"1\"）；先用 TaskList 看有哪些任務", True)
    status = _status(args.get("status"))
    metadata, bad_meta = _metadata_value(args.get("metadata"))
    if bad_meta is not None:
        return ToolOutput(f"Error: {bad_meta}", True)
    if status == "deleted":
        try:
            gone = store.delete(tid)
        except TaskError as e:
            return ToolOutput(f"Error: {e}", True)
        tctx.send(ev.TaskChanged(task_id=gone.id, subject=gone.subject, status="deleted", owner=gone.owner,
                                 action=cast(Literal["created", "updated"], "deleted")))
        return ToolOutput(f"Deleted task #{gone.id}: {gone.subject}\n\n{store.render()}")
    add = [b for b in _ids(args.get("addBlockedBy")) if b != tid]
    remove = _ids(args.get("removeBlockedBy"))
    blocks = [b for b in _ids(args.get("addBlocks")) if b != tid]
    mgr = tctx.agent.services.worktrees if tctx.agent is not None else None
    if status == "completed" and mgr is not None:
        dirty_err = await _check_dirty_worktree_before_complete(store, tid, mgr)
        if dirty_err is not None:
            return dirty_err
    try:
        t, old = store.update(
            tid, agent=tctx.agent_name, status=status, owner=_first(args, "owner"),
            subject=_first(args, "subject", "title"), description=_first(args, "description"),
            active_form=_first(args, "activeForm"), result=_first(args, "result"),
            verification_criteria=_first(args, "verification_criteria"),
            verification_evidence=_first(args, "verification_evidence"),
            add_blocked_by=add or None, remove_blocked_by=remove or None,
            add_blocks=blocks or None, metadata=metadata)
    except TaskError as e:
        return ToolOutput(f"Error: {e}", True)
    note = ""
    if t.status == "in_progress" and old != "in_progress" and t.isolation == "worktree" and mgr is not None:
        wt, err = await prepare_worktree(mgr, store, t, tctx)
        if wt is None:
            t = store.get(t.id)
            _changed(tctx, t, "updated")
            return ToolOutput(f"Error: 任務 #{t.id} 需要隔離工作區，但建立 worktree 失敗：{err}\n"
                              "任務已改成 needs_attention；請告訴 lead／使用者。", True)
        note = "\n\n" + worktree_note(wt)
    _changed(tctx, t, "updated")
    if t.status == "in_progress" and old != "in_progress" and tctx.agent is not None:
        note += _wip_reminder(store, t, tctx.agent_name, tctx.agent.config.max_concurrent_in_progress_tasks)
    return ToolOutput(f"Updated task #{t.id} ({old} → {t.status}){note}\n\n{store.render()}")


async def _list_tasks(store: TaskStore, args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
    args = _normalize_task_list_args(_args(args))
    raw_status, owner = args.get("status"), _first(args, "owner")
    wanted_statuses: set[str] | None = None
    if raw_status is not None:
        items: Sequence[object] = list(raw_status) if isinstance(raw_status, list) else str(raw_status).split(",")
        odd = [item for item in items if not isinstance(item, str)]
        if odd:
            return ToolOutput(f"Error: TaskList 的 status 陣列只能放字串，收到 {json.dumps(odd, ensure_ascii=False, default=str)}。"
                              f"{LIST_STATUS_HELP}", True)
        wanted = {n for n in (_status(item) for item in items) if n is not None}
        unknown = sorted(n for n in wanted if n not in STATUSES and n not in _LIST_ALL)
        if unknown:
            why = "（deleted 的任務已經移除，無法列出）" if "deleted" in unknown else ""
            return ToolOutput(f"Error: TaskList 不認得的 status：{', '.join(unknown)}{why}。{LIST_STATUS_HELP}", True)
        if wanted and not wanted & set(_LIST_ALL):
            wanted_statuses = wanted
    if wanted_statuses is None and owner is None:
        return ToolOutput(store.render())
    tasks = store.list()
    statuses = {t.id: t.status for t in tasks}
    shown = [t for t in tasks
             if (wanted_statuses is None or t.status in wanted_statuses)
             and (owner is None or t.owner == owner)]
    return ToolOutput("\n".join(t.line(statuses=statuses) for t in shown) or "(no matching tasks)")


async def _get_task(store: TaskStore, args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
    tid = _task_id(_normalize_task_get_args(_args(args)))
    if tid is None:
        return ToolOutput("Error: TaskGet 需要 taskId（例如 \"1\"）", True)
    try:
        t = store.get(tid)
        blocks = store.blocks(tid)
    except TaskError as e:
        return ToolOutput(f"Error: {e}", True)
    lines = [
        t.line(store),
        f"status: {t.status}",
        f"owner: {t.owner or '-'}",
        f"blockedBy: {', '.join('#' + b for b in t.blockedBy) or '-'}",
        f"blocks: {', '.join('#' + b for b in blocks) or '-'}",
        f"isolation: {t.isolation}",
        f"verification_criteria: {t.verification_criteria or '-'}",
        f"verification_evidence: {t.verification_evidence or '-'}",
        f"created_at: {t.created_at}",
        f"updated_at: {t.updated_at}",
        f"metadata: {json.dumps(t.metadata, ensure_ascii=False, sort_keys=True, default=str) if t.metadata else '-'}",
    ]
    if t.description:
        lines += ["", t.description]
    if t.result:
        lines += ["", f"result: {t.result}"]
    return ToolOutput("\n".join(lines))


def task_tools(store: TaskStore) -> list[Tool]:
    async def create(args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
        return await _create_task(store, args, tctx)

    async def update(args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
        return await _update_task(store, args, tctx)

    async def list_(args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
        return await _list_tasks(store, args, tctx)

    async def get(args: dict[str, Any], tctx: ToolContext) -> ToolOutput:
        return await _get_task(store, args, tctx)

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
                  "activeForm": {"type": "string", "description": "Present continuous, e.g. 'Adding login test'"},
                  "verification_criteria": {"type": "string",
                                            "description": "Concrete check/command proving the task is complete"},
                  "metadata": {"type": "object",
                               "description": "Optional free-form key/value data to attach to the task"}},
                 ["subject"]),
             create, kind="other", auto_allow=True,
             normalize_args=_normalize_task_create_args,
             example_args={"subject": "Add login test", "verification_criteria": "pytest passes"}),
        Tool("TaskUpdate",
             "Update a task. Setting in_progress claims the task and fails if a blocker is still open "
             "(not completed or cancelled) or another agent owns it. Completing a task fails while a blocker is open "
             "or while another running agent has it in_progress.",
             obj({"taskId": {"type": "string"},
                  "status": {"type": "string",
                             "enum": ["pending", "in_progress", "completed", "blocked", "cancelled",
                                      "needs_attention", "deleted"],
                             "description": "deleted removes the task and unblocks its dependents"},
                  "owner": {"type": "string",
                            "description": "Exact name of the agent that works on the task (as shown by TaskList). "
                                           "Omit it to claim the task for yourself; a made-up name leaves the task "
                                           "owned by nobody who exists, and then you cannot complete it."},
                  "subject": {"type": "string"}, "description": {"type": "string"},
                  "activeForm": {"type": "string"},
                  "result": {"type": "string", "description": "Short outcome when completing"},
                  "verification_criteria": {"type": "string",
                                            "description": "Concrete check/command proving the task is complete"},
                  "verification_evidence": {"type": "string",
                                            "description": "Observed verification output or evidence"},
                  "addBlockedBy": ids, "removeBlockedBy": ids, "addBlocks": ids,
                  "metadata": {"type": "object",
                               "description": "Keys to merge into the task's metadata; set a key to null to delete it"}},
                 ["taskId"]),
             update, kind="other", auto_allow=True,
             normalize_args=_normalize_task_update_args,
             example_args={"taskId": "1", "status": "in_progress"}),
        Tool("TaskList", "List all tasks with status, owner and blockers.",
             obj({"status": {"anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
                             "description": "Optional status filter: one status, an array of statuses, or a "
                                            "comma-separated string. One of: " + ", ".join(STATUSES)
                                            + ". Omit or use \"all\" for every task."},
                  "owner": {"type": "string", "description": "Optional owner filter (exact agent name)"}}), list_,
             kind="other", read_only=True, auto_allow=True,
             normalize_args=_normalize_task_list_args,
             example_args={}),
        Tool("TaskGet", "Show one task in detail.", obj({"taskId": {"type": "string"}}, ["taskId"]), get,
             kind="other", read_only=True, auto_allow=True,
             normalize_args=_normalize_task_get_args,
             example_args={"taskId": "1"}),
    ]


def task_reminder_hook(store: TaskStore, every: int = 3) -> Callable[[dict[str, Any]], Awaitable[str | None]]:
    last_task_turn: dict[str, int] = {}
    last_reminded: dict[str, int] = {}

    async def hook(payload: dict[str, Any]) -> str | None:
        if (
            int(payload.get("depth", 0) or 0) > 0
            or payload.get("agent") not in (None, "", "lead")
            or payload.get("agent_name") not in (None, "", "lead")
        ):
            return None
        agent = payload.get("agent_name") or payload.get("agent") or "lead"
        turn = int(payload.get("turn", 0))
        if str(payload.get("tool_name", "")).startswith("Task"):
            last_task_turn[agent] = turn
            return None
        since = turn - last_task_turn.get(agent, 0)
        if since < every or last_reminded.get(agent) == turn:
            return None
        cached = store.cached_open_count()
        if cached == 0:
            return None
        open_n = cached if cached is not None else await asyncio.to_thread(store.open_count)
        if not open_n:
            return None
        last_reminded[agent] = turn
        last_task_turn[agent] = turn
        body = await asyncio.to_thread(store.render)
        return ("<task-reminder>\n你已經好幾輪沒有更新任務清單。目前的任務：\n" + body +
                "\n開始做某項時把它改成 in_progress，做完改成 completed；不再需要的任務也要更新。\n</task-reminder>")

    hook.__name__ = "task_reminder"
    return hook
