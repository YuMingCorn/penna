"""任務綁定的 git worktree：建立、未 commit 不能完成、合併（成功／衝突／主目錄髒）、成員在 worktree 裡工作、非 git 失敗。"""

from __future__ import annotations

import asyncio
import shutil
import subprocess

import pytest

from agent_harness.runtime import events as ev
from agent_harness.runtime.loop import AgentContext, PermissionResult, query
from agent_harness.permission.engine import PermissionEngine
from agent_harness.context.session import Session
from agent_harness.task.store import TaskStore
from agent_harness.task.team import Team
from agent_harness.task.worktree import WorktreeError, WorktreeManager

from .fake import FakeModel, call, text
from .test_team import RoutedModel, until

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="需要 git")


def git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def repo(path):
    git(path, "-c", "init.defaultBranch=main", "init", "-q")
    git(path, "config", "user.email", "t@example.com")
    git(path, "config", "user.name", "t")
    git(path, "config", "commit.gpgsign", "false")
    (path / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    git(path, "add", ".")
    git(path, "commit", "-qm", "init")
    return path


async def allow(req):
    return PermissionResult(True)


def make(tmp_path, model, mode="default"):
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=PermissionEngine.from_strings(tmp_path, mode))
    ctx.use_tasks(TaskStore.for_workdir(tmp_path, "default"), 0)
    ctx.use_worktrees(WorktreeManager(tmp_path))
    return ctx, Session.create(tmp_path)


async def run(ctx, s, prompt="go", answer=allow):
    return [e async for e in query(prompt, ctx=ctx, session=s, can_use_tool=answer)]


def results(events):
    return [e for e in events if isinstance(e, ev.ToolResult)]


@pytest.mark.asyncio
async def test_non_git_fails_closed(tmp_path):
    ctx, s = make(tmp_path, FakeModel(call("TaskUpdate", {"taskId": "1", "status": "in_progress"}), text("x")))
    ctx.tasks.create("隔離任務", isolation="worktree")
    res = results(await run(ctx, s))
    assert res[0].is_error and "不是 git repo" in res[0].content
    t = ctx.tasks.get("1")
    assert t.status == "needs_attention" and "worktree" in t.result
    assert not (tmp_path / ".agent/worktrees").exists()


@pytest.mark.asyncio
async def test_claim_creates_worktree_and_commit_required(tmp_path):
    repo(tmp_path)
    model = FakeModel(call("TaskUpdate", {"taskId": "1", "status": "in_progress"}, "c1"), text("ok"),
                      call("TaskUpdate", {"taskId": "1", "status": "completed"}, "c2"), text("ok"),
                      call("TaskUpdate", {"taskId": "1", "status": "completed"}, "c3"), text("ok"))
    ctx, s = make(tmp_path, model)
    ctx.tasks.create("修 add", isolation="worktree")
    ev1 = await run(ctx, s)
    wt = tmp_path / ".agent/worktrees/task-1"
    created = [e for e in ev1 if isinstance(e, ev.WorktreeCreated)]
    assert created and created[0].branch == "agent/task-1" and wt.is_dir()
    assert str(wt) in results(ev1)[0].content and "Commit your work" in results(ev1)[0].content
    assert ".agent/" in (tmp_path / ".git/info/exclude").read_text(encoding="utf-8")
    assert "agent/task-1" in git(tmp_path, "branch")
    # 改了但沒 commit：不能完成
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    res = results(await run(ctx, s))
    assert res[0].is_error and "未 commit" in res[0].content and ctx.tasks.get("1").status == "in_progress"
    git(wt, "commit", "-qam", "fix add")
    res = results(await run(ctx, s))
    assert not res[0].is_error and ctx.tasks.get("1").status == "completed"
    assert "a - b" in (tmp_path / "calc.py").read_text(encoding="utf-8")        # 主目錄還沒變


@pytest.mark.asyncio
async def test_merge_success_removes_worktree_keeps_branch(tmp_path):
    repo(tmp_path)
    model = FakeModel(call("MergeTaskWorktree", {"taskId": "1"}, "c1"), text("x"),
                      call("MergeTaskWorktree", {"taskId": "1"}, "c2"), text("merged"))
    ctx, s = make(tmp_path, model)
    t = ctx.tasks.create("修 add", isolation="worktree")
    mgr = ctx.worktrees
    tool = ctx.tools.get("MergeTaskWorktree")
    assert ctx.permissions.check(tool, {"taskId": "1"}).verdict == "ask"
    assert ctx.permissions.suggest_rules(tool, {"taskId": "1"}) == []
    plan = PermissionEngine.from_strings(tmp_path, "plan")
    assert plan.check(tool, {"taskId": "1"}).verdict == "deny"
    wt = mgr.ensure(t.id)
    (wt.path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    git(wt.path, "commit", "-qam", "fix add")
    asked = []

    async def answer(req):
        asked.append((req.tool, list(req.suggestion)))
        return PermissionResult(True)

    res = results(await run(ctx, s, answer=answer))
    assert res[0].is_error and "完成（completed）後才能合併" in res[0].content
    ctx.tasks.claim("1", "lead")
    ctx.tasks.update("1", status="completed")
    events = await run(ctx, s, answer=answer)
    res = results(events)
    assert not res[0].is_error, res[0].content
    assert asked == [("MergeTaskWorktree", []), ("MergeTaskWorktree", [])]
    assert "a + b" in (tmp_path / "calc.py").read_text(encoding="utf-8")
    assert not wt.path.exists() and "agent/task-1" in git(tmp_path, "branch")
    assert any(isinstance(e, ev.WorktreeRemoved) and e.merged for e in events)
    assert "Merge task #1" in git(tmp_path, "log", "-1", "--format=%s")


def test_merge_conflict_aborts_and_dirty_main_refused(tmp_path):
    repo(tmp_path)
    mgr = WorktreeManager(tmp_path)
    wt = mgr.ensure("1")
    (wt.path / "calc.py").write_text("def add(a, b):\n    return b + a\n", encoding="utf-8")
    git(wt.path, "commit", "-qam", "worktree change")
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b  # main\n", encoding="utf-8")
    with pytest.raises(WorktreeError, match="主目錄有未 commit"):
        mgr.merge("1")
    git(tmp_path, "commit", "-qam", "main change")
    res = mgr.merge("1")
    assert not res.ok and res.conflicts == ["calc.py"]
    assert not git(tmp_path, "status", "--porcelain").strip()    # .agent/ 已在 info/exclude，主目錄乾淨
    assert "# main" in (tmp_path / "calc.py").read_text(encoding="utf-8")       # merge --abort 後主目錄維持原狀
    (wt.path / "new.txt").write_text("x", encoding="utf-8")
    with pytest.raises(WorktreeError, match="不刪除"):
        mgr.remove("1")                                         # 髒的 worktree 永遠不刪
    assert wt.path.exists()


@pytest.mark.asyncio
async def test_conflict_via_tool_marks_needs_attention(tmp_path):
    repo(tmp_path)
    ctx, s = make(tmp_path, FakeModel(call("MergeTaskWorktree", {"taskId": "1"}), text("x")))
    ctx.tasks.create("t", isolation="worktree")
    wt = ctx.worktrees.ensure("1")
    (wt.path / "calc.py").write_text("A\n", encoding="utf-8")
    git(wt.path, "commit", "-qam", "a")
    (tmp_path / "calc.py").write_text("B\n", encoding="utf-8")
    git(tmp_path, "commit", "-qam", "b")
    ctx.tasks.claim("1", "lead")
    ctx.tasks.update("1", status="completed")
    res = results(await run(ctx, s))
    assert res[0].is_error and "衝突" in res[0].content and "calc.py" in res[0].content
    assert ctx.tasks.get("1").status == "needs_attention"
    assert (tmp_path / "calc.py").read_text(encoding="utf-8") == "B\n" and wt.path.exists()


@pytest.mark.asyncio
async def test_teammate_works_inside_worktree(tmp_path):
    repo(tmp_path)
    mate = FakeModel(text("待命"),
                     call("Write", {"file_path": "feature.txt", "content": "hello"}, "m1"),
                     call("Bash", {"command": "git add -A && git commit -qm feature"}, "m2"),
                     call("TaskUpdate", {"taskId": "1", "status": "completed"}, "m3"),
                     text("做完了"))
    lead = FakeModel()
    ctx, s = make(tmp_path, RoutedModel(lead, w=mate), mode="bypass")
    team = Team(ctx, s, allow, idle_poll=0.05)
    ctx.use_team(team)
    m = team.spawn("w", "worker", "待命")
    assert "MergeTaskWorktree" not in m.ctx.tools.names()
    await until(lambda: m.state == "idle")
    hooks_dir = ctx.hooks.workdir
    ctx.tasks.create("加 feature", isolation="worktree")
    await until(lambda: ctx.tasks.get("1").status == "completed", timeout=15)
    await until(lambda: m.state == "idle", timeout=15)
    wt = tmp_path / ".agent/worktrees/task-1"
    assert (wt / "feature.txt").read_text(encoding="utf-8") == "hello"
    assert not (tmp_path / "feature.txt").exists()
    assert "feature" in git(tmp_path, "log", "agent/task-1", "-1", "--format=%s")
    assert m.ctx.workdir == tmp_path.resolve() and ctx.hooks.workdir == hooks_dir   # 做完換回主目錄
    system = mate.requests[1][0]["content"]
    assert str(wt) in system and "<worktree>" in system
    await team.shutdown()


@pytest.mark.asyncio
async def test_teammate_worktree_task_in_non_git_reports_to_lead(tmp_path):
    ctx, s = make(tmp_path, RoutedModel(FakeModel(), w=FakeModel(text("待命"))))
    team = Team(ctx, s, allow, idle_poll=0.05)
    ctx.use_team(team)
    m = team.spawn("w", "worker", "待命")
    await until(lambda: m.state == "idle")
    ctx.tasks.create("隔離任務", isolation="worktree")
    await until(lambda: team.mailbox("lead").pending() == 1)
    mail = team.mailbox("lead").drain()[0]
    assert mail.sender == "w" and "needs_attention" in mail.content
    assert ctx.tasks.get("1").status == "needs_attention"
    await team.shutdown()


def test_workdir_in_repo_subdirectory(tmp_path):
    repo(tmp_path)
    sub = tmp_path / "pkg"
    sub.mkdir()
    (sub / "m.py").write_text("x = 1\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "pkg")
    mgr = WorktreeManager(sub)
    wt = mgr.ensure("3")
    assert wt.path == (sub / ".agent/worktrees/task-3").resolve()
    assert wt.workdir == wt.path / "pkg" and (wt.workdir / "m.py").is_file()
    assert [w.task_id for w in mgr.list()] == ["3"]
