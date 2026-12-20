from __future__ import annotations

from typing import TYPE_CHECKING

from ..tools.browser import BrowserSession, browser_tool
from ..tools.project import skill_tool
from ..tools.tasks import task_reminder_hook, task_tools
from ..tools.worktree import merge_tool
from .agent_defs import AgentDefs, default_agent_defs
from .subagent import agent_tool

if TYPE_CHECKING:
    from .agent import Agent
    from ..context.project import ProjectContext
    from ..task.store import TaskStore
    from ..task.worktree import WorktreeManager


def attach_tasks(agent: Agent, store: TaskStore, reminder_every: int = 3) -> None:
    agent.services.tasks = store
    agent.scope.tools.add(*task_tools(store))
    if reminder_every > 0:
        agent.services.hooks.add("after_tool", task_reminder_hook(store, reminder_every), name="task_reminder")


def attach_browser(agent: Agent, session: BrowserSession | None = None) -> None:
    agent.services.browser = session if session is not None else BrowserSession()
    agent.scope.tools.add(browser_tool(agent.services.browser))


def attach_worktrees(agent: Agent, manager: WorktreeManager) -> None:
    agent.services.worktrees = manager
    agent.scope.tools.add(merge_tool(manager, agent.services.tasks))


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


__all__ = [
    "attach_tasks",
    "attach_browser",
    "attach_worktrees",
    "attach_project",
    "attach_subagents",
]
