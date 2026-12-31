"""Worktree isolation tools: MergeWorktree, EnterWorktree, and ExitWorktree for local and Remote Targets."""

from __future__ import annotations

import asyncio
import os
import posixpath
import re
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path

from penna.task.store import Task, TaskError, TaskStore, is_valid_task_id
from penna.task.worktree import (
    ActiveWorktreeState,
    MergeResult,
    Worktree,
    WorktreeError,
    WorktreeManager,
)
from penna.tools.base import Tool, ToolContext, ToolOutput, obj
from penna.tools.remote.worktree import RemoteWorktree, RemoteWorktreeManager
from penna.utils import events as ev
from penna.utils.remote import normalize_remote_posix, validate_remote_posix_input

WorktreeBackend = WorktreeManager | RemoteWorktreeManager

_ENTER_DESCRIPTION = (
    "Enter an isolated git worktree for the lead agent (works on both local workspaces and Remote SSH Targets). "
    "Either creates a new worktree/branch (optional 'name') or enters an existing registered worktree of the same "
    "repository ('path'). Switches subsequent file and shell operations into that worktree until ExitWorktree."
)
_EXIT_DESCRIPTION = (
    "Exit the currently active lead git worktree and restore the original working directory. "
    "Use action='keep' (default) to preserve the worktree and branch for later merging via MergeWorktree, "
    "or action='remove' to remove the worktree (refuses if uncommitted changes exist unless discard_changes=true)."
)


def worktree_note(wt: Worktree) -> str:
    return (
        f"This task runs in an isolated git worktree: {wt.workdir} (branch {wt.branch}). "
        "Make every file change and run every command there (absolute paths, or cd into it first). "
        "Commit your work in that worktree before marking the task completed; lead merges it afterwards."
    )


async def prepare_worktree(
    mgr: WorktreeManager,
    store: TaskStore,
    task: Task,
    tctx: ToolContext,
) -> tuple[Worktree | None, str]:
    try:
        wt = await asyncio.to_thread(mgr.ensure, task.id)
    except WorktreeError as e:
        try:
            store.update(
                task.id,
                agent=tctx.agent_name,
                status="needs_attention",
                result=f"無法建立 worktree：{e}",
            )
        except TaskError:
            pass
        return None, str(e)
    if wt.created:
        tctx.send(ev.WorktreeCreated(task_id=task.id, path=str(wt.path), branch=wt.branch))
    return wt, ""


def _normalize_worktree_id(raw: str) -> str:
    wid = str(raw or "").strip().lstrip("#")
    if wid.startswith("agent/task-"):
        wid = wid[len("agent/task-") :]
    elif wid.startswith("task-"):
        wid = wid[len("task-") :]
    return wid


def _build_lead_worktree_id(raw_name: str | None) -> tuple[str | None, str | None]:
    if raw_name is None:
        return f"wt-{uuid.uuid4().hex[:8]}", None
    trimmed = raw_name.strip()
    if not trimmed:
        return None, "Error: name must not be empty."
    if "/" in trimmed or "\\" in trimmed or ".." in trimmed:
        return None, f"Error: invalid worktree name {raw_name!r}."
    slug = re.sub(r"\s+", "-", trimmed)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    wt_id = f"wt-{slug}"
    if not slug or not is_valid_task_id(wt_id):
        return None, f"Error: invalid worktree name {raw_name!r}; use letters, digits, '.', '_', or '-'."
    return wt_id, None


def _local_key(path: Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def _remote_key(path: str, *, platform: str) -> str:
    norm = normalize_remote_posix("/", path)
    return norm.lower() if platform == "win32" else norm


async def _mgr_is_git(mgr: WorktreeBackend) -> bool:
    if isinstance(mgr, WorktreeManager):
        return await asyncio.to_thread(mgr.is_git)
    return await mgr.is_git()


async def _mgr_list(mgr: WorktreeBackend) -> list[Worktree | RemoteWorktree]:
    if isinstance(mgr, WorktreeManager):
        return list(await asyncio.to_thread(mgr.list))
    return list(await mgr.list())


async def _mgr_get(mgr: WorktreeBackend, wid: str) -> Worktree | RemoteWorktree | None:
    if isinstance(mgr, WorktreeManager):
        return await asyncio.to_thread(mgr.get, wid)
    return await mgr.get(wid)


async def _mgr_merge(mgr: WorktreeBackend, wid: str) -> MergeResult:
    if isinstance(mgr, WorktreeManager):
        return await asyncio.to_thread(mgr.merge, wid)
    return await mgr.merge(wid)


async def _mgr_remove(mgr: WorktreeBackend, wid: str, *, force: bool = False) -> bool:
    if isinstance(mgr, WorktreeManager):
        return await asyncio.to_thread(mgr.remove, wid, force=force)
    return await mgr.remove(wid, force=force)


async def _mgr_dirty_path(mgr: WorktreeBackend, path: str) -> list[str]:
    if isinstance(mgr, WorktreeManager):
        return await asyncio.to_thread(mgr.dirty_path, Path(path))
    return await mgr.dirty_path(path)


async def _mgr_remove_path(mgr: WorktreeBackend, path: str, branch: str = "", *, force: bool = False) -> bool:
    if isinstance(mgr, WorktreeManager):
        return await asyncio.to_thread(mgr.remove_path, Path(path), branch, force=force)
    return await mgr.remove_path(path, branch, force=force)


def merge_tool(
    mgr: WorktreeBackend,
    store: TaskStore | None = None,
    *,
    on_worktree_merged: Callable[[str], None] | None = None,
) -> Tool:
    async def merge_and_cleanup(
        wid: str,
        tctx: ToolContext,
        active_store: TaskStore | None,
        has_task: bool,
    ) -> ToolOutput:
        try:
            res = await _mgr_merge(mgr, wid)
        except WorktreeError as e:
            return ToolOutput(f"Error: {e}", True)
        if not res.ok:
            marked = False
            if has_task and active_store is not None:
                try:
                    t, _ = active_store.update(
                        wid,
                        agent=tctx.agent_name,
                        status="needs_attention",
                        result="合併衝突：" + ", ".join(res.conflicts),
                    )
                    tctx.send(ev.TaskChanged(task_id=t.id, subject=t.subject, status=t.status, owner=t.owner))
                    marked = True
                except TaskError:
                    marked = False
            return ToolOutput(
                f"Error: 合併 {mgr.branch_for(wid)} 發生衝突，已執行 git merge --abort，主目錄維持原狀。\n"
                f"衝突檔案：{', '.join(res.conflicts) or '（未知）'}\n{res.message}\n"
                + (f"任務 #{wid} 已改成 needs_attention；" if marked else "")
                + "請告訴使用者，由使用者決定怎麼處理。",
                True,
            )
        wt = await _mgr_get(mgr, wid)
        removed = ""
        if wt is not None:
            try:
                if await _mgr_remove(mgr, wid):
                    tctx.send(ev.WorktreeRemoved(task_id=wid, path=str(wt.path), branch=wt.branch, merged=True))
                    removed = f"\n已刪除 worktree {wt.path}（分支 {wt.branch} 保留）。"
            except WorktreeError as e:
                removed = f"\n沒有刪除 worktree：{e}"
        if on_worktree_merged is not None:
            on_worktree_merged(wid)
        return ToolOutput(res.message + removed)

    async def run(args: Mapping[str, object], tctx: ToolContext) -> ToolOutput:
        raw = args.get("worktree_id") or args.get("taskId") or args.get("branch") or ""
        wid = _normalize_worktree_id(str(raw))
        if not wid:
            known = await _mgr_list(mgr)
            listing = ", ".join(f"{w.task_id} ({w.branch})" for w in known) or "(none)"
            return ToolOutput(
                'Error: MergeWorktree 需要 worktree_id（例如任務 ID "1" 或子代理人 worktree ID "sub1-xxxx"）。'
                f"目前 worktrees: {listing}",
                True,
            )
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
                    return ToolOutput(
                        f"Error: 任務 #{wid} 目前是 {task.status}，完成（completed）後才能合併",
                        True,
                    )
        unit = asyncio.ensure_future(merge_and_cleanup(wid, tctx, active_store, has_task))
        while not unit.done():
            try:
                await asyncio.shield(unit)
            except asyncio.CancelledError:
                continue
        return unit.result()

    return Tool(
        "MergeWorktree",
        "Merge a completed task, lead, or subagent worktree branch (agent/task-<worktree_id>) into the main working "
        "tree with git merge --no-ff, then remove its worktree (the branch is kept). The user must approve every merge. "
        "On conflict the merge is aborted, nothing changes, and any linked task becomes needs_attention.",
        obj(
            {
                "worktree_id": {
                    "type": "string",
                    "description": "Worktree id, task id (e.g. '1'), or branch name ('agent/task-...').",
                },
                "taskId": {
                    "type": "string",
                    "description": "Alias for worktree_id when merging a task worktree.",
                },
            },
            [],
        ),
        run,
        kind="git_merge",
        read_only=False,
    )


async def _enter_existing_local(
    mgr: WorktreeManager,
    raw_path: str,
    tctx: ToolContext,
) -> ToolOutput:
    agent = tctx.agent
    if agent is None:
        return ToolOutput("Error: EnterWorktree requires an active lead agent.", is_error=True)
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = (agent.scope.workdir / candidate).resolve()
    else:
        candidate = candidate.resolve()
    try:
        top = await asyncio.to_thread(mgr.toplevel)
        all_wts = await asyncio.to_thread(mgr.list_all_worktrees)
    except WorktreeError as err:
        return ToolOutput(f"Error: {err}", is_error=True)
    cand_key = _local_key(candidate)
    if cand_key == _local_key(top):
        return ToolOutput(
            "Error: cannot enter the main repository root as an isolated worktree.",
            is_error=True,
        )
    matched: tuple[Path, str] | None = None
    for wt_path, wt_branch in all_wts:
        if _local_key(wt_path) == cand_key:
            matched = (wt_path, wt_branch)
            break
    if matched is None:
        return ToolOutput(
            f"Error: {raw_path!r} is not a registered git worktree of this repository.",
            is_error=True,
        )
    wt_path, wt_branch = matched
    wt_id = wt_path.name[5:] if wt_path.name.startswith("task-") else wt_path.name
    original_workdir = str(agent.scope.workdir)
    agent.scope.workdir = wt_path
    if agent.services.checkpoints is not None:
        agent.services.checkpoints.set_workdir(wt_path)
    agent.scope.active_worktree = ActiveWorktreeState(
        worktree_id=wt_id,
        path=str(wt_path),
        branch=wt_branch,
        original_workdir=original_workdir,
        is_remote=False,
        created_by_enter=False,
    )
    return ToolOutput(
        f"Entered existing worktree {wt_id}.\n"
        f"Path: {wt_path}\n"
        f"Branch: {wt_branch or '(detached HEAD)'}\n"
        f"Original working directory: {original_workdir}"
    )


async def _enter_existing_remote(
    mgr: RemoteWorktreeManager,
    raw_path: str,
    tctx: ToolContext,
) -> ToolOutput:
    agent = tctx.agent
    if agent is None:
        return ToolOutput("Error: EnterWorktree requires an active lead agent.", is_error=True)
    if bad := validate_remote_posix_input(raw_path):
        return ToolOutput(f"Error: {bad}", is_error=True)
    try:
        info = await mgr.remote.ensure_connected()
        candidate = await mgr.resolve_worktree_path(raw_path)
        top = await mgr.toplevel()
        all_wts = await mgr.list_all_worktrees()
    except (WorktreeError, ValueError, RuntimeError) as err:
        return ToolOutput(f"Error: {err}", is_error=True)
    cand_key = _remote_key(candidate, platform=info.platform)
    if cand_key == _remote_key(top, platform=info.platform):
        return ToolOutput(
            "Error: cannot enter the main repository root as an isolated worktree.",
            is_error=True,
        )
    matched: tuple[str, str] | None = None
    for wt_path, wt_branch in all_wts:
        if _remote_key(wt_path, platform=info.platform) == cand_key:
            matched = (wt_path, wt_branch)
            break
    if matched is None:
        return ToolOutput(
            f"Error: {raw_path!r} is not a registered git worktree of this remote repository.",
            is_error=True,
        )
    wt_path, wt_branch = matched
    base_name = posixpath.basename(wt_path)
    wt_id = base_name[5:] if base_name.startswith("task-") else base_name
    original_workdir = mgr.remote.base_cwd
    mgr.remote.set_active_cwd(wt_path)
    agent.scope.active_worktree = ActiveWorktreeState(
        worktree_id=wt_id,
        path=wt_path,
        branch=wt_branch,
        original_workdir=original_workdir,
        is_remote=True,
        created_by_enter=False,
    )
    return ToolOutput(
        f"Entered existing remote worktree {wt_id}.\n"
        f"Path: {wt_path}\n"
        f"Branch: {wt_branch or '(detached HEAD)'}\n"
        f"Original working directory: {original_workdir}"
    )


async def _enter_new_worktree(
    mgr: WorktreeBackend,
    wt_id: str,
    tctx: ToolContext,
) -> ToolOutput:
    agent = tctx.agent
    if agent is None:
        return ToolOutput("Error: EnterWorktree requires an active lead agent.", is_error=True)
    if isinstance(mgr, WorktreeManager):
        try:
            wt = await asyncio.to_thread(mgr.ensure, wt_id)
        except WorktreeError as err:
            return ToolOutput(f"Error: {err}", is_error=True)
        if wt.created:
            tctx.send(ev.WorktreeCreated(task_id=wt_id, path=str(wt.path), branch=wt.branch))
        original_workdir = str(agent.scope.workdir)
        agent.scope.workdir = wt.workdir
        if agent.services.checkpoints is not None:
            agent.services.checkpoints.set_workdir(wt.workdir)
        agent.scope.active_worktree = ActiveWorktreeState(
            worktree_id=wt_id,
            path=str(wt.workdir),
            branch=wt.branch,
            original_workdir=original_workdir,
            is_remote=False,
            created_by_enter=True,
        )
        return ToolOutput(
            f"Entered worktree {wt_id}.\n"
            f"Path: {wt.workdir}\n"
            f"Branch: {wt.branch}\n"
            f"Original working directory: {original_workdir}"
        )

    try:
        rwt = await mgr.ensure(wt_id)
    except WorktreeError as err:
        return ToolOutput(f"Error: {err}", is_error=True)
    tctx.send(ev.WorktreeCreated(task_id=wt_id, path=rwt.path, branch=rwt.branch))
    original_workdir = mgr.remote.base_cwd
    mgr.remote.set_active_cwd(rwt.path)
    agent.scope.active_worktree = ActiveWorktreeState(
        worktree_id=wt_id,
        path=rwt.path,
        branch=rwt.branch,
        original_workdir=original_workdir,
        is_remote=True,
        created_by_enter=True,
    )
    return ToolOutput(
        f"Entered remote worktree {wt_id}.\n"
        f"Path: {rwt.path}\n"
        f"Branch: {rwt.branch}\n"
        f"Original working directory: {original_workdir}"
    )


def lead_worktree_tools(mgr: WorktreeBackend) -> list[Tool]:
    """Return EnterWorktree and ExitWorktree tools bound to a local or remote worktree manager."""

    async def run_enter(args: Mapping[str, object], tctx: ToolContext) -> ToolOutput:
        agent = tctx.agent
        if agent is None or not agent.scope.is_lead:
            return ToolOutput("Error: EnterWorktree is only available to the lead agent.", is_error=True)
        if agent.scope.active_worktree is not None:
            cur = agent.scope.active_worktree
            return ToolOutput(
                f"Error: already inside worktree {cur.path} (branch {cur.branch}); "
                "nested worktrees are not allowed. Call ExitWorktree first.",
                is_error=True,
            )
        raw_name = args.get("name")
        raw_path = args.get("path")
        if raw_name is not None and not isinstance(raw_name, str):
            return ToolOutput("Error: name must be a string.", is_error=True)
        if raw_path is not None and not isinstance(raw_path, str):
            return ToolOutput("Error: path must be a string.", is_error=True)
        clean_path = raw_path.strip() if isinstance(raw_path, str) else ""
        if clean_path and isinstance(raw_name, str) and raw_name.strip():
            return ToolOutput("Error: provide either 'name' or 'path', not both.", is_error=True)
        if not await _mgr_is_git(mgr):
            return ToolOutput(
                "Error: current workspace is not a git repository (or has no initial commit); "
                "cannot enter a worktree.",
                is_error=True,
            )
        if clean_path:
            if isinstance(mgr, WorktreeManager):
                return await _enter_existing_local(mgr, clean_path, tctx)
            return await _enter_existing_remote(mgr, clean_path, tctx)
        wt_id, err_msg = _build_lead_worktree_id(raw_name)
        if err_msg is not None or wt_id is None:
            return ToolOutput(err_msg or "Error: invalid worktree name.", is_error=True)
        return await _enter_new_worktree(mgr, wt_id, tctx)

    async def run_exit(args: Mapping[str, object], tctx: ToolContext) -> ToolOutput:
        agent = tctx.agent
        if agent is None or agent.scope.active_worktree is None:
            return ToolOutput("Error: not currently inside a lead worktree.", is_error=True)
        raw_action = args.get("action", "keep")
        if not isinstance(raw_action, str) or raw_action not in ("keep", "remove"):
            return ToolOutput("Error: action must be 'keep' or 'remove'.", is_error=True)
        raw_discard = args.get("discard_changes", False)
        if not isinstance(raw_discard, bool):
            return ToolOutput("Error: discard_changes must be a boolean.", is_error=True)

        state = agent.scope.active_worktree
        if raw_action == "remove":
            try:
                dirty = await _mgr_dirty_path(mgr, state.path)
            except WorktreeError as err:
                return ToolOutput(f"Error: failed to inspect worktree status: {err}", is_error=True)
            if dirty and not raw_discard:
                listing = ", ".join(dirty[:20])
                return ToolOutput(
                    f"Error: worktree {state.path} has uncommitted changes ({len(dirty)} file(s)): {listing}. "
                    "Commit or stash your changes, use action='keep', or pass discard_changes=true to discard "
                    f"and remove. Remaining inside worktree {state.path}.",
                    is_error=True,
                )
            try:
                if state.created_by_enter:
                    removed = await _mgr_remove(mgr, state.worktree_id, force=raw_discard)
                else:
                    removed = await _mgr_remove_path(mgr, state.path, state.branch, force=raw_discard)
            except WorktreeError as err:
                return ToolOutput(f"Error: failed to remove worktree {state.path}: {err}", is_error=True)
            if removed:
                tctx.send(
                    ev.WorktreeRemoved(
                        task_id=state.worktree_id,
                        path=state.path,
                        branch=state.branch,
                        merged=False,
                    )
                )

        if state.is_remote and isinstance(mgr, RemoteWorktreeManager):
            mgr.remote.reset_active_cwd()
        else:
            orig = Path(state.original_workdir)
            agent.scope.workdir = orig
            if agent.services.checkpoints is not None:
                agent.services.checkpoints.set_workdir(orig)
        agent.scope.active_worktree = None

        if raw_action == "keep":
            return ToolOutput(
                f"Exited worktree {state.worktree_id} (kept).\n"
                f"Path: {state.path}\n"
                f"Branch: {state.branch}\n"
                f"Restored working directory to {state.original_workdir}.\n"
                f"You can merge this branch later with MergeWorktree(worktree_id={state.worktree_id!r})."
            )
        return ToolOutput(
            f"Exited and removed worktree {state.worktree_id} ({state.path}, branch {state.branch}).\n"
            f"Restored working directory to {state.original_workdir}."
        )

    enter_tool = Tool(
        name="EnterWorktree",
        description=_ENTER_DESCRIPTION,
        parameters=obj(
            {
                "name": {
                    "type": "string",
                    "description": "Optional short name for the new worktree (creates wt-<name>).",
                },
                "path": {
                    "type": "string",
                    "description": "Optional path of an existing registered git worktree of this repo to enter.",
                },
            },
            [],
        ),
        run=run_enter,
        kind="other",
        read_only=False,
        defer=False,
        parallel_safe_fn=lambda _args: False,
    )
    exit_tool = Tool(
        name="ExitWorktree",
        description=_EXIT_DESCRIPTION,
        parameters=obj(
            {
                "action": {
                    "type": "string",
                    "enum": ["keep", "remove"],
                    "description": "Whether to keep the worktree/branch (default) or remove it.",
                },
                "discard_changes": {
                    "type": "boolean",
                    "description": "When action='remove', set true to force removal even with uncommitted changes.",
                },
            },
            [],
        ),
        run=run_exit,
        kind="other",
        read_only=False,
        defer=False,
        parallel_safe_fn=lambda _args: False,
    )
    return [enter_tool, exit_tool]
