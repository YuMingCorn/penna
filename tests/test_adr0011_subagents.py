"""ADR 0011 behavioral tests: built-in 2x2 roles, prefix identity, Explore token reduction,
DEFAULT_MAX_DEPTH=1, spawn-time task_id handoff, parallel foreground worktrees,
three-tier model dispatch, and per-endpoint slot-aware subagent throttling."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from penna.config.defaults import int_constant
from penna.context.compact import estimate_text
from penna.context.memory import FileMemoryStore, sync_index
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.model.client import OpenAIModel
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.permission.checkpoint import CheckpointManager
from penna.runtime import events as ev
from penna.runtime.agent import RunConfig
from penna.runtime.agent_defs import EXPLORE, GENERAL, GENERAL_ALIAS, PLAN, WORKER, default_agent_defs
from penna.runtime.loop import PermissionResult, query
from penna.runtime.subagent import _child_mode, agent_tool
from penna.task.store import TaskStore
from penna.task.worktree import WorktreeManager
from penna.tools.base import ToolContext

from .agent_factory import make_agent, scoped_engine
from .fake import FakeModel, call, chunk, text
from .runner_helpers import wait_task


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _init_repo(path: Path) -> Path:
    _git(path, "-c", "init.defaultBranch=main", "init", "-q")
    _git(path, "config", "user.email", "test@example.com")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")
    return path


def _tool_names(tools: list[dict[str, Any]]) -> set[str]:
    return {t["function"]["name"] for t in tools}


def _agent_tool_results(ctx) -> list[str]:
    return [str(m["content"]) for m in ctx.scope.session.model_messages() if m.get("role") == "tool"]


async def _allow_all(_req: ev.PermissionRequest) -> PermissionResult:
    return PermissionResult(True)


def _write_skill(root: Path, name: str, description: str, *, extra_frontmatter: str = "", body: str = "Do work.") -> None:
    d = root / ".penna" / "skills" / name
    d.mkdir(parents=True, exist_ok=True)
    fm = f"---\nname: {name}\ndescription: {description}\n{extra_frontmatter}---\n{body}\n"
    (d / "SKILL.md").write_text(fm, encoding="utf-8")


def _write_memory_file(store: FileMemoryStore, name: str, description: str, body: str) -> Path:
    store.root.mkdir(parents=True, exist_ok=True)
    path = store.root / f"{name}.md"
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\ntype: project\n---\n{body}\n",
        encoding="utf-8",
    )
    sync_index(store)
    return path


def _sse_response(*chunks: dict[str, Any]) -> httpx.Response:
    body = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode("utf-8"))


# ============================================================================
# 1. Built-in 2x2 role matrix: Explore, Plan, Worker, General (+ alias)
# ============================================================================


@pytest.mark.parametrize("parent_mode", ["default", "acceptEdits", "auto", "bypassPermissions"])
def test_explore_and_plan_force_strict_plan_mode_regardless_of_parent_mode(parent_mode: str) -> None:
    defs = default_agent_defs()
    for role in (EXPLORE, PLAN):
        adef = defs.agents[role]
        assert adef.strict_read_only is True
        assert adef.allow_worktree is False
        assert _child_mode(parent_mode, {}, adef) == ("plan", "")
        assert _child_mode(parent_mode, {"permission_mode": "plan"}, adef) == ("plan", "")
        mode, note = _child_mode(parent_mode, {"permission_mode": "acceptEdits"}, adef)
        assert mode == "plan"
        assert role in note and "strictly read-only" in note and "acceptEdits" in note
        bad_mode, bad_err = _child_mode(parent_mode, {"permission_mode": "not-a-mode"}, adef)
        assert bad_mode is None and bad_err


@pytest.mark.asyncio
async def test_explore_role_enforces_read_only_tools_no_worktree_no_skills_no_memory_and_max_turns_20(tmp_path: Path) -> None:
    has_git = shutil.which("git") is not None
    if has_git:
        _init_repo(tmp_path)
    home = tmp_path / "_home"
    home.mkdir()
    (tmp_path / "AGENTS.md").write_text("Project architecture guide.\n", encoding="utf-8")
    _write_skill(tmp_path, "deploy-helper", "Deploys services to staging with rollout checks.")
    mem_store = FileMemoryStore(root=tmp_path / ".penna" / "memory", scope="project", source="default")
    _write_memory_file(mem_store, "release-notes", "Weekly release process and owner list", "Details")
    project = ProjectContext.load(tmp_path, home=home, memory_stores=(mem_store,), include_bundled=False)

    # First check: Explore under bypassPermissions still runs in plan mode, excludes Edit/Write/MergeWorktree/Skill,
    # omits skills & memory, skips auto worktree, and cannot write files.
    model = FakeModel(
        call("Agent", {"description": "scan", "prompt": "inspect repo", "subagent_type": "Explore", "background": False}),
        call("Bash", {"command": "echo hi > should_not_exist.txt"}, "s1"),
        text("found app.py"),
        text("lead done"),
    )
    ctx = make_agent(tmp_path, model, mode="bypassPermissions", memory_select=False, session=Session.create(tmp_path, persist=False))
    ctx.use_project(project)
    if has_git:
        ctx.use_worktrees(WorktreeManager(tmp_path))
    ctx.enable_subagents()

    events = [e async for e in query("explore repo", ctx, can_use_tool=_allow_all)]
    assert events[-1].stop_reason == "end_turn"
    assert not (tmp_path / "should_not_exist.txt").exists()
    assert not any(isinstance(e, ev.WorktreeCreated) for e in events)

    child_tools = _tool_names(model.tools[1])
    assert {"Read", "Glob", "Grep", "Bash"} <= child_tools
    assert child_tools.isdisjoint({"Edit", "Write", "MergeWorktree", "Skill", "Agent"})

    explore_sys = str(model.requests[1][0]["content"])
    assert '<agent-definition name="Explore">' in explore_sys
    assert "Project architecture guide." in explore_sys
    assert "<available-skills>" not in explore_sys
    assert "deploy-helper" not in explore_sys
    assert "release-notes" not in explore_sys
    assert "Weekly release process" not in explore_sys

    # Explicit isolation='worktree' is rejected for Explore without consuming a subagent slot
    ctx.start_request()
    tctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=ctx.services.jobs, agent=ctx)
    tool = ctx.scope.tools.get("Agent")
    assert tool is not None
    res = await tool.run(
        {"description": "bad", "prompt": "try wt", "subagent_type": "Explore", "isolation": "worktree", "background": False},
        tctx,
    )
    assert res.is_error and "not allowed in plan mode" in res.content
    assert ctx.scope.run.subagents_started == 0

    # Verify max_turns=20 cap on Explore (distinct files so repeat-loop breaker does not trip early)
    read_turns = []
    for i in range(25):
        fp = tmp_path / f"e_{i}.txt"
        fp.write_text(f"line {i}", encoding="utf-8")
        read_turns.append(call("Read", {"file_path": str(fp)}, f"r{i}"))
    cap_model = FakeModel(
        call("Agent", {"description": "loop", "prompt": "read repeatedly", "subagent_type": "Explore", "background": False}),
        *read_turns,
        text("lead finished"),
    )
    cap_ctx = make_agent(tmp_path, cap_model, mode="bypassPermissions", session=Session.create(tmp_path, persist=False))
    cap_ctx.enable_subagents(max_turns=50)
    _ = [e async for e in query("go", cap_ctx, can_use_tool=_allow_all)]
    assert any("finished: max_turns, 20 turns" in msg for msg in _agent_tool_results(cap_ctx))


@pytest.mark.asyncio
async def test_plan_role_keeps_agents_md_skills_and_memory_with_strict_plan_mode_and_max_turns_30(tmp_path: Path) -> None:
    has_git = shutil.which("git") is not None
    if has_git:
        _init_repo(tmp_path)
    home = tmp_path / "_home"
    home.mkdir()
    (tmp_path / "AGENTS.md").write_text("Architecture conventions for Plan.\n", encoding="utf-8")
    _write_skill(tmp_path, "adr-author", "Writes architecture decision records.")
    mem_store = FileMemoryStore(root=tmp_path / ".penna" / "memory", scope="project", source="default")
    _write_memory_file(mem_store, "db-schema", "Database migration invariants", "Never drop cols")
    project = ProjectContext.load(tmp_path, home=home, memory_stores=(mem_store,), include_bundled=False)

    model = FakeModel(
        call("Agent", {"description": "design", "prompt": "plan refactor", "subagent_type": "Plan", "background": False}),
        text("Step 1: touch app.py"),
        text("lead done"),
    )
    ctx = make_agent(tmp_path, model, mode="bypassPermissions", memory_select=False, session=Session.create(tmp_path, persist=False))
    ctx.use_project(project)
    if has_git:
        ctx.use_worktrees(WorktreeManager(tmp_path))
    ctx.enable_subagents()

    events = [e async for e in query("make plan", ctx, can_use_tool=_allow_all)]
    assert not any(isinstance(e, ev.WorktreeCreated) for e in events)

    plan_tools = _tool_names(model.tools[1])
    assert {"Read", "Glob", "Grep", "Skill"} <= plan_tools
    assert plan_tools.isdisjoint({"Edit", "Write", "MergeWorktree", "Agent"})

    plan_sys = str(model.requests[1][0]["content"])
    assert '<agent-definition name="Plan">' in plan_sys
    assert "Architecture conventions for Plan." in plan_sys
    assert "<available-skills>" in plan_sys and "adr-author" in plan_sys
    assert "db-schema" in plan_sys

    # Explicit worktree rejected for Plan
    ctx.start_request()
    tctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=ctx.services.jobs, agent=ctx)
    res = await ctx.scope.tools.get("Agent").run(
        {"description": "bad", "prompt": "wt", "subagent_type": "Plan", "isolation": "worktree", "background": False},
        tctx,
    )
    assert res.is_error and "not allowed in plan mode" in res.content
    assert ctx.scope.run.subagents_started == 0

    # Verify max_turns=30 cap on Plan (distinct files so repeat-loop breaker does not trip early)
    read_turns = []
    for i in range(35):
        fp = tmp_path / f"p_{i}.txt"
        fp.write_text(f"line {i}", encoding="utf-8")
        read_turns.append(call("Read", {"file_path": str(fp)}, f"p{i}"))
    cap_model = FakeModel(
        call("Agent", {"description": "loop", "prompt": "read repeatedly", "subagent_type": "Plan", "background": False}),
        *read_turns,
        text("lead finished"),
    )
    cap_ctx = make_agent(tmp_path, cap_model, mode="bypassPermissions", session=Session.create(tmp_path, persist=False))
    cap_ctx.enable_subagents(max_turns=50)
    _ = [e async for e in query("go", cap_ctx, can_use_tool=_allow_all)]
    assert any("finished: max_turns, 30 turns" in msg for msg in _agent_tool_results(cap_ctx))


@pytest.mark.asyncio
async def test_worker_and_general_roles_including_general_purpose_alias(tmp_path: Path) -> None:
    has_git = shutil.which("git") is not None
    if has_git:
        _init_repo(tmp_path)

    model = FakeModel(
        call("Agent", {"description": "impl", "prompt": "do worker task", "subagent_type": "Worker", "background": False}, "w1"),
        text("worker done"),
        call("Agent", {"description": "gen1", "prompt": "explicit general", "subagent_type": "General", "isolation": "none", "background": False}, "g1"),
        text("gen1 done"),
        call("Agent", {"description": "gen2", "prompt": "omitted general", "isolation": "none", "background": False}, "g2"),
        text("gen2 done"),
        call("Agent", {"description": "gen3", "prompt": "alias general", "subagent_type": GENERAL_ALIAS, "isolation": "none", "background": False}, "g3"),
        text("gen3 done"),
        text("lead all done"),
    )
    ctx = make_agent(tmp_path, model, mode="default", session=Session.create(tmp_path, persist=False))
    if has_git:
        ctx.use_worktrees(WorktreeManager(tmp_path))
    ctx.enable_subagents(max_turns=50)

    events = [e async for e in query("run roles", ctx, can_use_tool=_allow_all)]
    assert events[-1].stop_reason == "end_turn"
    if has_git:
        # Worker used auto worktree isolation on clean git repo
        assert any(isinstance(e, ev.WorktreeCreated) for e in events)

    # Request indices: 0=lead, 1=Worker, 2=lead, 3=General, 4=lead, 5=omitted General, 6=lead, 7=general-purpose alias, 8=lead
    worker_tools = _tool_names(model.tools[1])
    assert {"Read", "Edit", "Write", "Bash"} <= worker_tools
    worker_sys = str(model.requests[1][0]["content"])
    assert '<agent-definition name="Worker">' in worker_sys
    assert "worktree" in worker_sys.lower()

    for idx in (3, 5, 7):
        gen_tools = _tool_names(model.tools[idx])
        assert {"Read", "Edit", "Write", "Bash"} <= gen_tools
        gen_sys = str(model.requests[idx][0]["content"])
        assert "<agent-definition" not in gen_sys

    spawned_titles = [e.title for e in events if isinstance(e, ev.SubagentSpawned)]
    assert spawned_titles == [WORKER, GENERAL, GENERAL, GENERAL]


# ============================================================================
# 2. Byte-level static prefix identity for General vs lead
# ============================================================================


@pytest.mark.asyncio
async def test_general_subagent_preserves_byte_level_static_prefix_identity_with_lead(tmp_path: Path) -> None:
    home = tmp_path / "_home"
    home.mkdir()
    (tmp_path / "AGENTS.md").write_text("Rule A: always run pytest.\nRule B: keep prefix stable.\n", encoding="utf-8")
    _write_skill(tmp_path, "general-skill", "Always available skill.")
    _write_skill(tmp_path, "orchestrator-skill", "Requires Agent tool.", extra_frontmatter="requires-tools: Agent\n")

    mem_store = FileMemoryStore(root=tmp_path / ".penna" / "memory", scope="project", source="default")
    _write_memory_file(mem_store, "initial-fact", "Initial memory present at session start", "v1")
    project = ProjectContext.load(tmp_path, home=home, memory_stores=(mem_store,), include_bundled=False)

    model = FakeModel(
        call("Agent", {"description": "gen", "prompt": "check prefix", "subagent_type": "General", "isolation": "none", "background": False}),
        text("child done"),
        text("lead done"),
    )
    ctx = make_agent(tmp_path, model, mode="default", memory_select=False, session=Session.create(tmp_path, persist=False))
    ctx.use_project(project)
    ctx.enable_subagents()

    # Freeze lead's system prompt first, then write a mid-session memory to disk
    lead_prompt_before = ctx.system_prompt()
    lead_static_prefix = "\n\n".join(txt for _, txt in ctx.static_prefix_blocks())
    assert "orchestrator-skill" in lead_static_prefix
    assert "initial-fact" in lead_static_prefix

    _write_memory_file(mem_store, "mid-session-fact", "Written after lead froze its prompt", "v2")
    assert ctx.system_prompt() == lead_prompt_before

    _ = [e async for e in query("spawn general", ctx, can_use_tool=_allow_all)]
    gen_prompt = str(model.requests[1][0]["content"])
    assert gen_prompt.startswith(lead_static_prefix)
    assert gen_prompt[:len(lead_static_prefix)].encode("utf-8") == lead_static_prefix.encode("utf-8")
    # Mid-session memory write must NOT leak into General's inherited static prefix
    assert "mid-session-fact" not in gen_prompt
    # Skill with requires-tools: Agent stays in inherited static prefix for KV-cache identity
    assert "orchestrator-skill" in gen_prompt


# ============================================================================
# 3. Measured token reduction for Explore vs lead
# ============================================================================


@pytest.mark.asyncio
async def test_explore_achieves_significant_deterministic_token_reduction_on_populated_context(tmp_path: Path) -> None:
    home = tmp_path / "_home"
    home.mkdir()
    (tmp_path / "AGENTS.md").write_text("Compact project guide.\n", encoding="utf-8")
    for i in range(18):
        _write_skill(
            tmp_path,
            f"skill-{i:02d}",
            f"Detailed workflow automation skill number {i:02d} covering build validation, deployment checks, "
            f"rollback procedures, telemetry audits, and incident runbook checklists for service group {i:02d}.",
        )
    mem_store = FileMemoryStore(root=tmp_path / ".penna" / "memory", scope="project", source="default")
    for i in range(18):
        _write_memory_file(
            mem_store,
            f"memory-topic-{i:02d}",
            f"Historical architectural decision and operational constraint for subsystem {i:02d} "
            f"including latency budgets, schema compatibility rules, and migration milestones.",
            f"Body for topic {i:02d}",
        )
    project = ProjectContext.load(tmp_path, home=home, memory_stores=(mem_store,), include_bundled=False)

    model = FakeModel(
        call("Agent", {"description": "exp", "prompt": "find files", "subagent_type": "Explore", "background": False}),
        text("found"),
        text("done"),
    )
    ctx = make_agent(tmp_path, model, mode="default", memory_select=False, session=Session.create(tmp_path, persist=False))
    ctx.use_project(project)
    ctx.enable_subagents()

    _ = [e async for e in query("explore", ctx, can_use_tool=_allow_all)]
    lead_sys = str(model.requests[0][0]["content"])
    explore_sys = str(model.requests[1][0]["content"])

    assert "<available-skills>" in lead_sys
    assert "<available-skills>" not in explore_sys
    assert "skill-00" not in explore_sys
    assert "memory-topic-00" not in explore_sys

    lead_tokens = estimate_text(lead_sys)
    explore_tokens = estimate_text(explore_sys)
    reduction = (lead_tokens - explore_tokens) / lead_tokens
    assert reduction > 0.50, f"expected >50% token reduction, got {reduction:.1%} ({lead_tokens} -> {explore_tokens})"


# ============================================================================
# 4. DEFAULT_MAX_DEPTH == 1 and reconfigure(max_depth=2)
# ============================================================================


@pytest.mark.asyncio
async def test_default_max_depth_is_1_and_reconfigure_allows_nesting(tmp_path: Path) -> None:
    assert int_constant("DEFAULT_MAX_DEPTH") == 1
    assert RunConfig().max_depth == 1

    # Default max_depth=1 drops Agent from depth-1 subagent
    m1 = FakeModel(
        call("Agent", {"description": "child", "prompt": "do work", "background": False}),
        text("child done"),
        text("lead done"),
    )
    ctx1 = make_agent(tmp_path, m1, session=Session.create(tmp_path, persist=False))
    ctx1.enable_subagents()
    _ = [e async for e in query("go", ctx1, can_use_tool=_allow_all)]
    assert "Agent" in _tool_names(m1.tools[0])
    assert "Agent" not in _tool_names(m1.tools[1])

    # Reconfiguring max_depth=2 allows depth-1 subagent to spawn depth-2 grandchild (which drops Agent)
    m2 = FakeModel(
        call("Agent", {"description": "d1", "prompt": "spawn d2", "background": False}, "c1"),
        call("Agent", {"description": "d2", "prompt": "leaf work", "background": False}, "c2"),
        text("grandchild done"),
        text("child done"),
        text("lead done"),
    )
    ctx2 = make_agent(tmp_path, m2, session=Session.create(tmp_path, persist=False))
    ctx2.enable_subagents()
    ctx2.reconfigure(max_depth=2)
    _ = [e async for e in query("nest", ctx2, can_use_tool=_allow_all)]
    assert "Agent" in _tool_names(m2.tools[0])       # depth 0
    assert "Agent" in _tool_names(m2.tools[1])       # depth 1
    assert "Agent" not in _tool_names(m2.tools[2])   # depth 2


# ============================================================================
# 5. Spawn-time task_id handoff
# ============================================================================


@pytest.mark.asyncio
async def test_task_id_handoff_injects_context_transfers_ownership_and_allows_child_completion(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path, "default")
    prereq = store.create("Done prerequisite")
    store.update(prereq.id, agent="lead", status="completed")
    task = store.create(
        "Implement feature X",
        description="Add helper in app.py",
        blocked_by=[prereq.id],
        verification_criteria="pytest tests/test_x.py passes",
    )

    model = FakeModel(
        call("Agent", {
            "description": "do task",
            "prompt": "Execute the assigned task.",
            "subagent_type": "General",
            "task_id": f"#{task.id}",
            "isolation": "none",
            "background": False,
        }),
        call("TaskUpdate", {"taskId": task.id, "status": "completed", "result": "Done"}, "t1"),
        text("completed task"),
        text("lead done"),
    )
    ctx = make_agent(tmp_path, model, session=Session.create(tmp_path, persist=False))
    ctx.use_tasks(store, reminder_every=0)
    ctx.enable_subagents()

    lead_static_prefix = "\n\n".join(txt for _, txt in ctx.static_prefix_blocks())
    observed_mid_owner: list[tuple[str, str]] = []
    ctx.services.hooks.add(
        "subagent_start",
        lambda _p: observed_mid_owner.append((store.get(task.id).status, store.get(task.id).owner)),
    )

    _ = [e async for e in query("delegate task", ctx, can_use_tool=_allow_all)]

    # Ownership transferred to sub1 in_progress before child started
    assert observed_mid_owner == [("in_progress", "sub1")]
    # Child completed the task via TaskUpdate
    final_task = store.get(task.id)
    assert final_task.status == "completed" and final_task.result == "Done"

    # Task context was injected into child's user prompt, NOT static system prompt
    child_sys = str(model.requests[1][0]["content"])
    child_user = str(model.requests[1][1]["content"])
    assert child_sys.startswith(lead_static_prefix)
    assert "<assigned-task" not in child_sys
    assert f'<assigned-task id="{task.id}">' in child_user
    assert "Implement feature X" in child_user
    assert "Add helper in app.py" in child_user
    assert "pytest tests/test_x.py passes" in child_user
    assert f"#{prereq.id}" in child_user
    assert "TaskUpdate" in child_user


@pytest.mark.asyncio
async def test_task_id_ownership_returns_to_parent_when_child_finishes_or_fails_without_completing(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path, "default")
    t_fg = store.create("Foreground incomplete")
    t_fail = store.create("Foreground max_turns fail")
    t_bg = store.create("Background incomplete")
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")

    # 1. Foreground child finishes end_turn without completing task -> ownership returns to lead
    m1 = FakeModel(
        call("Agent", {"description": "fg", "prompt": "try", "task_id": t_fg.id, "background": False}),
        text("could not finish"),
        text("lead done"),
    )
    ctx1 = make_agent(tmp_path, m1, session=Session.create(tmp_path, persist=False))
    ctx1.use_tasks(store, reminder_every=0)
    ctx1.enable_subagents()
    _ = [e async for e in query("go", ctx1, can_use_tool=_allow_all)]
    after_fg = store.get(t_fg.id)
    assert after_fg.status == "in_progress" and after_fg.owner == "lead"
    # Lead is NOT deadlocked and can complete it
    done_fg, _ = store.update(t_fg.id, agent="lead", status="completed")
    assert done_fg.status == "completed"

    # 2. Foreground child fails via max_turns -> ownership returns to lead
    m2 = FakeModel(
        call("Agent", {"description": "fail", "prompt": "try", "task_id": t_fail.id, "background": False}),
        call("Read", {"file_path": str(tmp_path / "a.txt")}, "r1"),
        call("Read", {"file_path": str(tmp_path / "a.txt")}, "r2"),
        text("lead done"),
    )
    ctx2 = make_agent(tmp_path, m2, session=Session.create(tmp_path, persist=False))
    ctx2.use_tasks(store, reminder_every=0)
    ctx2.enable_subagents(max_turns=1)
    _ = [e async for e in query("go", ctx2, can_use_tool=_allow_all)]
    after_fail = store.get(t_fail.id)
    assert after_fail.status == "in_progress" and after_fail.owner == "lead"
    store.update(t_fail.id, agent="lead", status="completed")

    # 3. Background child finishes without completing -> ownership returns to lead
    class _SplitModel:
        name = "split"

        def __init__(self, lead_m: FakeModel, sub_m: FakeModel) -> None:
            self.lead_m, self.sub_m = lead_m, sub_m

        async def stream(self, messages, tools):
            target = self.sub_m if "subagent launched by another agent" in str(messages[0]["content"]) else self.lead_m
            async for e in target.stream(messages, tools):
                yield e

    lead_bg = FakeModel(
        call("Agent", {"description": "bg", "prompt": "bg work", "task_id": t_bg.id, "background": True}),
        text("lead spawned"),
    )
    sub_bg = FakeModel(text("bg finished without completing"))
    ctx3 = make_agent(tmp_path, _SplitModel(lead_bg, sub_bg), session=Session.create(tmp_path, persist=False))
    ctx3.use_tasks(store, reminder_every=0)
    ctx3.enable_subagents()
    _ = [e async for e in query("go bg", ctx3, can_use_tool=_allow_all)]
    await wait_task(ctx3.services.background_tasks, "task_1", timeout=5)
    after_bg = store.get(t_bg.id)
    assert after_bg.status == "in_progress" and after_bg.owner == "lead"
    store.update(t_bg.id, agent="lead", status="completed")
    await ctx3.services.background_tasks.shutdown()


@pytest.mark.asyncio
async def test_task_id_in_explore_and_plan_injects_context_read_only_without_mutating_store(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path, "default")
    task = store.create("Audit auth", description="Check token validation", verification_criteria="No bypass")
    store.update(task.id, agent="lead", status="in_progress", owner="lead")

    model = FakeModel(
        call("Agent", {"description": "exp", "prompt": "read auth", "subagent_type": "Explore", "task_id": task.id, "background": False}, "e1"),
        text("explore report"),
        call("Agent", {"description": "pln", "prompt": "plan auth", "subagent_type": "Plan", "task_id": task.id, "background": False}, "p1"),
        text("plan report"),
        text("lead done"),
    )
    ctx = make_agent(tmp_path, model, mode="bypassPermissions", session=Session.create(tmp_path, persist=False))
    ctx.use_tasks(store, reminder_every=0)
    ctx.enable_subagents()

    _ = [e async for e in query("inspect", ctx, can_use_tool=_allow_all)]

    # TaskStore remains completely untouched
    cur = store.get(task.id)
    assert cur.status == "in_progress" and cur.owner == "lead"

    # Both Explore and Plan received <assigned-task> context without TaskUpdate instruction, plus read-only note
    for req_idx in (1, 3):
        child_user = str(model.requests[req_idx][1]["content"])
        assert f'<assigned-task id="{task.id}">' in child_user
        assert "Audit auth" in child_user and "Check token validation" in child_user
        assert "TaskUpdate" not in child_user
    results = _agent_tool_results(ctx)
    assert sum("context injected read-only in plan mode (ownership unchanged)" in r for r in results) == 2


@pytest.mark.asyncio
async def test_invalid_missing_completed_or_claimed_task_id_fails_before_claiming_subagent_slot(tmp_path: Path) -> None:
    store = TaskStore.for_workdir(tmp_path, "default")
    done_task = store.create("Already done")
    store.update(done_task.id, agent="lead", status="completed")
    claimed_task = store.create("Taken by alice")
    store.update(claimed_task.id, agent="alice", status="in_progress", owner="alice")

    ctx = make_agent(tmp_path, FakeModel(), session=Session.create(tmp_path, persist=False))
    ctx.use_tasks(store, reminder_every=0)
    ctx.enable_subagents()
    tctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=ctx.services.jobs, agent=ctx)
    tool = ctx.scope.tools.get("Agent")
    assert tool is not None

    for bad_id in ("../escape", "999", done_task.id, claimed_task.id):
        out = await tool.run(
            {"description": "d", "prompt": "p", "task_id": bad_id, "background": False},
            tctx,
        )
        assert out.is_error, f"expected error for task_id={bad_id!r}, got: {out.content}"
        assert ctx.scope.run.subagents_started == 0

    # Also fails cleanly when TaskStore is not enabled at all
    ctx_no_tasks = make_agent(tmp_path, FakeModel(), session=Session.create(tmp_path, persist=False))
    ctx_no_tasks.enable_subagents()
    tctx_no = ToolContext(workdir=tmp_path, agent_name="lead", jobs=ctx_no_tasks.services.jobs, agent=ctx_no_tasks)
    out_no = await ctx_no_tasks.scope.tools.get("Agent").run(
        {"description": "d", "prompt": "p", "task_id": "1", "background": False},
        tctx_no,
    )
    assert out_no.is_error and ctx_no_tasks.scope.run.subagents_started == 0


# ============================================================================
# 6. Foreground parallel worktree concurrency overlap + PermissionEngine/Edit
# ============================================================================


@pytest.mark.skipif(shutil.which("git") is None, reason="需要 git")
@pytest.mark.asyncio
async def test_foreground_parallel_worktree_subagents_overlap_concurrently_and_checkpoint_fires(tmp_path: Path) -> None:
    _init_repo(tmp_path)

    entered = 0
    both_entered = asyncio.Event()
    active = 0
    max_active = 0
    seen_workdirs: list[str] = []

    class _BarrierParallelModel:
        name = "barrier-model"

        def __init__(self) -> None:
            self._lead_turn = 0

        async def stream(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]]):
            nonlocal entered, active, max_active
            sys_text = str(messages[0]["content"])
            is_sub = "subagent launched by another agent" in sys_text
            if not is_sub:
                self._lead_turn += 1
                if self._lead_turn == 1:
                    events = [
                        *call("Agent", {
                            "description": "w1",
                            "prompt": "edit file one",
                            "subagent_type": "Worker",
                            "isolation": "worktree",
                            "background": False,
                        }, "a1", index=0),
                        *call("Agent", {
                            "description": "w2",
                            "prompt": "edit file two",
                            "subagent_type": "Worker",
                            "isolation": "worktree",
                            "background": False,
                        }, "a2", index=1),
                    ]
                    for e in events:
                        yield e
                    return
                for e in text("lead merged summary"):
                    yield e
                return

            # Subagent turn 1: prove BOTH subagents are inside stream() simultaneously via barrier
            if len(messages) == 2:
                active += 1
                max_active = max(max_active, active)
                entered += 1
                if entered >= 2:
                    both_entered.set()
                try:
                    await asyncio.wait_for(both_entered.wait(), timeout=3.0)
                finally:
                    active -= 1
                # Extract workdir line from system prompt
                for line in sys_text.splitlines():
                    if "isolated git worktree at " in line:
                        seen_workdirs.append(line.split("isolated git worktree at ", 1)[1].split(" (", 1)[0])
                tag = "one" if "edit file one" in str(messages[1]["content"]) else "two"
                for e in call("Write", {"file_path": f"file_{tag}.txt", "content": f"hello {tag}\n"}, f"wr_{tag}"):
                    yield e
                return
            for e in text("wrote worktree file"):
                yield e

    ctx = make_agent(tmp_path, _BarrierParallelModel(), mode="acceptEdits", session=Session.create(tmp_path, persist=False))
    ctx.use_worktrees(WorktreeManager(tmp_path))
    ctx.enable_subagents()
    ctx.services.checkpoints = CheckpointManager(tmp_path)

    events = [e async for e in query("run two parallel worktrees", ctx, can_use_tool=_allow_all)]
    assert events[-1].stop_reason == "end_turn"
    assert max_active == 2, f"expected both foreground worktree subagents to overlap, max_active={max_active}"
    assert len(seen_workdirs) == 2 and seen_workdirs[0] != seen_workdirs[1]
    assert all(".penna" in wd and "worktrees" in wd for wd in seen_workdirs)
    assert ctx.services.checkpoints.list(), "Checkpoint must still fire for parallel Agent(isolation='worktree') calls"

    # Plan mode still denies Agent(isolation='worktree') at PermissionEngine boundary
    tool = ctx.scope.tools.get("Agent")
    assert tool is not None
    assert tool.is_read_only({"isolation": "worktree", "background": False}) is False
    assert tool.is_parallel_safe({"isolation": "worktree", "background": False}) is True
    assert tool.is_parallel_safe({"action": "stop", "task_id": "task_1"}) is False
    plan_engine = scoped_engine(tmp_path, "plan")
    assert plan_engine.check(tool, {"description": "d", "prompt": "p", "isolation": "worktree"}).verdict == "deny"


@pytest.mark.skipif(shutil.which("git") is None, reason="需要 git")
@pytest.mark.asyncio
async def test_agent_worktree_and_edit_still_serialize_edit_into_its_own_batch(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "target.txt").write_text("before\n", encoding="utf-8")
    timeline: list[str] = []

    class _MixedBatchModel:
        name = "mixed"

        def __init__(self) -> None:
            self._lead_turn = 0

        async def stream(self, messages, tools):
            is_sub = "subagent launched by another agent" in str(messages[0]["content"])
            if not is_sub:
                self._lead_turn += 1
                if self._lead_turn == 1:
                    for e in [
                        *call("Agent", {
                            "description": "wt",
                            "prompt": "sub work",
                            "isolation": "worktree",
                            "background": False,
                        }, "c1", index=0),
                        *call("Edit", {
                            "file_path": "target.txt",
                            "old_string": "before",
                            "new_string": "after",
                        }, "c2", index=1),
                    ]:
                        yield e
                    return
                for e in text("done"):
                    yield e
                return
            timeline.append("sub_start")
            await asyncio.sleep(0.05)
            timeline.append("sub_end")
            for e in text("sub done"):
                yield e

    ctx = make_agent(tmp_path, _MixedBatchModel(), mode="acceptEdits", session=Session.create(tmp_path, persist=False))
    ctx.use_worktrees(WorktreeManager(tmp_path))
    ctx.enable_subagents()
    # Pre-read target.txt so Edit succeeds, and instrument Edit.run to verify batch serialization
    ctx.scope.read_mtimes[(tmp_path / "target.txt").resolve()] = (tmp_path / "target.txt").stat().st_mtime
    edit_tool = ctx.scope.tools.get("Edit")
    assert edit_tool is not None
    orig_edit_run = edit_tool.run

    async def tracked_edit_run(args, tctx):
        timeline.append("edit_start")
        try:
            return await orig_edit_run(args, tctx)
        finally:
            timeline.append("edit_end")

    edit_tool.run = tracked_edit_run

    _ = [e async for e in query("mixed batch", ctx, can_use_tool=_allow_all)]
    assert (tmp_path / "target.txt").read_text(encoding="utf-8") == "after\n"
    # Edit must execute strictly AFTER the Agent(isolation='worktree') batch finishes
    assert timeline == ["sub_start", "sub_end", "edit_start", "edit_end"], timeline


# ============================================================================
# 7. End-to-end three-tier dispatch & slot-aware throttling via Agent tool
# ============================================================================


def _make_mock_openai_model(
    *,
    base_url: str,
    model_name: str,
    max_concurrency: int,
    handler,
) -> OpenAIModel:
    return OpenAIModel(
        base_url=base_url,
        api_key="local",
        model=model_name,
        max_concurrency=max_concurrency,
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_one_slot_endpoint_serializes_foreground_and_background_subagents_without_deadlock(tmp_path: Path) -> None:
    sub_active = 0
    sub_max_active = 0
    lead_turn = 0

    async def fg_handler(request: httpx.Request) -> httpx.Response:
        nonlocal sub_active, sub_max_active, lead_turn
        body = json.loads(request.content)
        sys_text = str(body["messages"][0]["content"])
        if "subagent launched by another agent" not in sys_text:
            lead_turn += 1
            if lead_turn == 1:
                tc = [
                    {"index": 0, "id": "a1", "function": {"name": "Agent", "arguments": json.dumps({
                        "description": "s1", "prompt": "job 1", "isolation": "none", "background": False,
                    })}},
                    {"index": 1, "id": "a2", "function": {"name": "Agent", "arguments": json.dumps({
                        "description": "s2", "prompt": "job 2", "isolation": "none", "background": False,
                    })}},
                ]
                return _sse_response(chunk(tool_calls=tc), chunk(finish="tool_calls"))
            return _sse_response(chunk("lead done"), chunk(finish="stop"))
        sub_active += 1
        sub_max_active = max(sub_max_active, sub_active)
        try:
            await asyncio.sleep(0.06)
            return _sse_response(chunk("sub ok"), chunk(finish="stop"))
        finally:
            sub_active -= 1

    m1 = _make_mock_openai_model(base_url="http://127.0.0.1:18081/v1", model_name="one-slot", max_concurrency=1, handler=fg_handler)
    pool1 = ModelPool.single(m1)
    ctx1 = make_agent(tmp_path, m1, model_pool=pool1, session=Session.create(tmp_path, persist=False))
    ctx1.enable_subagents()
    try:
        events = [e async for e in query("run two fg on 1 slot", ctx1, can_use_tool=_allow_all)]
        assert events[-1].stop_reason == "end_turn"
        assert sub_max_active == 1
    finally:
        await pool1.aclose()

    # Background subagents on 1-slot endpoint: spawn returns immediately, execution serializes (max_concurrent == 1)
    bg_active = 0
    bg_max_active = 0
    bg_gate = asyncio.Event()
    bg_lead_turn = 0

    async def bg_handler(request: httpx.Request) -> httpx.Response:
        nonlocal bg_active, bg_max_active, bg_lead_turn
        body = json.loads(request.content)
        sys_text = str(body["messages"][0]["content"])
        if "subagent launched by another agent" not in sys_text:
            bg_lead_turn += 1
            if bg_lead_turn == 1:
                tc = [
                    {"index": 0, "id": "b1", "function": {"name": "Agent", "arguments": json.dumps({
                        "description": "bg1", "prompt": "bg job 1", "isolation": "none", "background": True,
                    })}},
                    {"index": 1, "id": "b2", "function": {"name": "Agent", "arguments": json.dumps({
                        "description": "bg2", "prompt": "bg job 2", "isolation": "none", "background": True,
                    })}},
                ]
                return _sse_response(chunk(tool_calls=tc), chunk(finish="tool_calls"))
            return _sse_response(chunk("lead spawned both"), chunk(finish="stop"))
        bg_active += 1
        bg_max_active = max(bg_max_active, bg_active)
        try:
            await asyncio.wait_for(bg_gate.wait(), timeout=3.0)
            await asyncio.sleep(0.04)
            return _sse_response(chunk("bg ok"), chunk(finish="stop"))
        finally:
            bg_active -= 1

    m2 = _make_mock_openai_model(base_url="http://127.0.0.1:18082/v1", model_name="one-slot-bg", max_concurrency=1, handler=bg_handler)
    pool2 = ModelPool.single(m2)
    ctx2 = make_agent(tmp_path, m2, model_pool=pool2, session=Session.create(tmp_path, persist=False))
    ctx2.enable_subagents()
    try:
        # Lead turn must finish BEFORE bg_gate is set (proving background spawn does NOT block on slot!)
        events = [e async for e in query("spawn two bg", ctx2, can_use_tool=_allow_all)]
        assert events[-1].stop_reason == "end_turn"
        bg_gate.set()
        r1 = await wait_task(ctx2.services.background_tasks, "task_1", timeout=5)
        r2 = await wait_task(ctx2.services.background_tasks, "task_2", timeout=5)
        assert r1.state == "completed" and r2.state == "completed"
        assert bg_max_active == 1
    finally:
        await ctx2.services.background_tasks.shutdown()
        await pool2.aclose()


@pytest.mark.asyncio
async def test_two_slot_endpoint_allows_two_foreground_subagents_to_overlap_concurrently(tmp_path: Path) -> None:
    sub_active = 0
    sub_max_active = 0
    both_in_flight = asyncio.Event()
    lead_turn = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sub_active, sub_max_active, lead_turn
        body = json.loads(request.content)
        sys_text = str(body["messages"][0]["content"])
        if "subagent launched by another agent" not in sys_text:
            lead_turn += 1
            if lead_turn == 1:
                tc = [
                    {"index": 0, "id": "a1", "function": {"name": "Agent", "arguments": json.dumps({
                        "description": "s1", "prompt": "job 1", "isolation": "none", "background": False,
                    })}},
                    {"index": 1, "id": "a2", "function": {"name": "Agent", "arguments": json.dumps({
                        "description": "s2", "prompt": "job 2", "isolation": "none", "background": False,
                    })}},
                ]
                return _sse_response(chunk(tool_calls=tc), chunk(finish="tool_calls"))
            return _sse_response(chunk("lead done"), chunk(finish="stop"))
        sub_active += 1
        sub_max_active = max(sub_max_active, sub_active)
        if sub_active >= 2:
            both_in_flight.set()
        try:
            await asyncio.wait_for(both_in_flight.wait(), timeout=3.0)
            return _sse_response(chunk("overlap ok"), chunk(finish="stop"))
        finally:
            sub_active -= 1

    model = _make_mock_openai_model(base_url="http://127.0.0.1:18083/v1", model_name="two-slot", max_concurrency=2, handler=handler)
    pool = ModelPool.single(model)
    ctx = make_agent(tmp_path, model, model_pool=pool, session=Session.create(tmp_path, persist=False))
    ctx.enable_subagents()
    try:
        events = [e async for e in query("run two fg on 2 slots", ctx, can_use_tool=_allow_all)]
        assert events[-1].stop_reason == "end_turn"
        assert sub_max_active == 2
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_three_tier_model_dispatch_through_agent_tool(tmp_path: Path) -> None:
    calls_by_node: list[str] = []

    def make_node_model(node_label: str, lead_script: list[list[dict[str, Any]]] | None = None) -> OpenAIModel:
        script = list(lead_script or [])

        async def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            sys_text = str(body["messages"][0]["content"])
            if "subagent launched by another agent" in sys_text:
                calls_by_node.append(node_label)
                return _sse_response(chunk(f"from {node_label}"), chunk(finish="stop"))
            chunks_to_send = script.pop(0)
            return _sse_response(*chunks_to_send)

        port = {"main": 18091, "fast_node": 18092, "alt_node": 18093}[node_label]
        return _make_mock_openai_model(
            base_url=f"http://127.0.0.1:{port}/v1",
            model_name=node_label,
            max_concurrency=2,
            handler=handler,
        )

    def spawn_turn(args: dict[str, Any], cid: str) -> list[dict[str, Any]]:
        return [
            chunk(tool_calls=[{"index": 0, "id": cid, "function": {"name": "Agent", "arguments": json.dumps(args)}}]),
            chunk(finish="tool_calls"),
        ]

    # Case A (ADR 0014 unified tier1 -> tier2): No routing.subagent -> Explore & Worker both select tier1 (main)
    # while spare slots exist, and explicit tier2 hint routes to fast_node
    main_a = make_node_model("main", [
        spawn_turn({"description": "exp", "prompt": "search", "subagent_type": "Explore", "background": False}, "c1"),
        spawn_turn({"description": "exp-t2", "prompt": "search", "subagent_type": "Explore", "node": "tier2", "background": False}, "c1b"),
        spawn_turn({"description": "wrk", "prompt": "code", "subagent_type": "Worker", "isolation": "none", "background": False}, "c2"),
        [chunk("done a"), chunk(finish="stop")],
    ])
    fast_a = make_node_model("fast_node")
    alt_a = make_node_model("alt_node")
    nodes_cfg = {
        "main": ModelNodeConfig("main", "http://127.0.0.1:18091/v1", model="main", tier="primary", max_concurrency=2),
        "fast_node": ModelNodeConfig("fast_node", "http://127.0.0.1:18092/v1", model="fast_node", tier="fast", max_concurrency=2),
        "alt_node": ModelNodeConfig("alt_node", "http://127.0.0.1:18093/v1", model="alt_node", tier="primary", max_concurrency=2),
    }
    pool_a = ModelPool(
        nodes_cfg,
        RoleRouting(lead="main"),
        instances={"main": main_a, "fast_node": fast_a, "alt_node": alt_a},
    )
    ctx_a = make_agent(tmp_path, main_a, model_pool=pool_a, session=Session.create(tmp_path, persist=False))
    ctx_a.enable_subagents()
    try:
        _ = [e async for e in query("tier 3", ctx_a, can_use_tool=_allow_all)]
        assert calls_by_node == ["main", "fast_node", "main"]
    finally:
        await pool_a.aclose()

    # Case B (Tier 1 > Tier 2 > Tier 3): routing.subagent='alt_node' beats Explore's fast preference,
    # and explicit node='main' beats routing.subagent='alt_node'
    calls_by_node.clear()
    main_b = make_node_model("main", [
        spawn_turn({"description": "exp-t2", "prompt": "search", "subagent_type": "Explore", "background": False}, "c3"),
        spawn_turn({"description": "exp-t1", "prompt": "search", "subagent_type": "Explore", "node": "main", "background": False}, "c4"),
        [chunk("done b"), chunk(finish="stop")],
    ])
    fast_b = make_node_model("fast_node")
    alt_b = make_node_model("alt_node")
    pool_b = ModelPool(
        nodes_cfg,
        RoleRouting(lead="main", subagent="alt_node"),
        instances={"main": main_b, "fast_node": fast_b, "alt_node": alt_b},
    )
    ctx_b = make_agent(tmp_path, main_b, model_pool=pool_b, session=Session.create(tmp_path, persist=False))
    ctx_b.enable_subagents()
    try:
        _ = [e async for e in query("tier 1 and 2", ctx_b, can_use_tool=_allow_all)]
        assert calls_by_node == ["alt_node", "main"]
    finally:
        await pool_b.aclose()
