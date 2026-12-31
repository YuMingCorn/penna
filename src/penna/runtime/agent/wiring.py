"""Capability attachment helpers for wiring tools and services onto an Agent."""

from __future__ import annotations

from typing import TYPE_CHECKING

from penna.runtime.agent.defs import AgentDefs, default_agent_defs
from penna.runtime.subagent.messaging import (
    cancel_supervision_tree,
    close_subagent_resources,
    format_priority_notices,
    tombstone_worktree_owner,
)
from penna.runtime.subagent.runner import agent_tool
from penna.tools.browser import BrowserSession, browser_tool
from penna.tools.plan_mode import plan_mode_tools
from penna.tools.project import skill_tool
from penna.tools.tasks import task_reminder_hook, task_tools
from penna.tools.worktree import lead_worktree_tools, merge_tool

if TYPE_CHECKING:
    from penna.context.project import ProjectContext
    from penna.runtime.agent.agent import Agent
    from penna.task.store import TaskStore
    from penna.task.worktree import WorktreeManager
    from penna.tools.remote.worktree import RemoteWorktreeManager


def attach_tasks(agent: Agent, store: TaskStore, reminder_every: int = 3) -> None:
    agent.services.tasks = store
    agent.scope.tools.add(*task_tools(store))
    if reminder_every > 0:
        agent.services.hooks.add("after_tool", task_reminder_hook(store, reminder_every), name="task_reminder")


def attach_browser(agent: Agent, session: BrowserSession | None = None) -> None:
    agent.services.browser = session if session is not None else BrowserSession()
    agent.scope.tools.add(browser_tool(agent.services.browser))


def attach_worktrees(agent: Agent, manager: WorktreeManager | RemoteWorktreeManager) -> None:
    agent.services.worktrees = manager

    def _on_merged(wid: str) -> None:
        tombstone_worktree_owner(agent.services, wid)

    agent.scope.tools.add(
        merge_tool(manager, agent.services.tasks, on_worktree_merged=_on_merged),
        *lead_worktree_tools(manager),
    )


def attach_project(agent: Agent, project: ProjectContext) -> None:
    agent.services.project = project
    agent.refresh_system_prompt()
    agent.discard_sidecar("project_reloaded")
    agent.services.permissions.memory_stores = project.memory_stores
    agent.scope.tools.add(skill_tool(project))


def attach_subagents(agent: Agent, max_turns: int = 50, defs: AgentDefs | None = None) -> None:
    if defs is None:
        defs = default_agent_defs()
    agent.services.agent_defs = defs
    agent.scope.tools.add(agent_tool(max_turns, defs))


def attach_plan_mode(agent: Agent) -> None:
    agent.scope.tools.add(*plan_mode_tools())


__all__ = [
    "attach_browser",
    "attach_plan_mode",
    "attach_project",
    "attach_subagents",
    "attach_tasks",
    "attach_worktrees",
    "cancel_supervision_tree",
    "close_subagent_resources",
    "format_priority_notices",
    "tombstone_worktree_owner",
]
