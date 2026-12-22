"""Helpers moved out of tests/test_task_state_and_normalization.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

from penna.context.session import Session
from penna.permission.engine import Decision
from penna.runtime.core.executor import StreamingToolExecutor
from penna.runtime.core.hooks import HookDispatcher
from penna.task.store import TaskStore
from penna.tools.base import ToolRegistry
from penna.tools.tasks import task_tools
from tests.agent_factory import make_agent
from tests.fake import FakeModel


async def _allow(tool, args, messages):
    return Decision("allow")


class _Perms:
    def suggest_rules(self, at, tool, args):
        return []

    def persists(self, tool):
        return False

    def remember(self, at, tool, args):
        return None

    def mode_default_ask(self, at, tool, args, d):
        return False

    def convert_ask(self, at, tool, args, d):
        return d


def _task_executor(tmp_path):
    store = TaskStore.for_workdir(tmp_path)
    agent = make_agent(tmp_path, FakeModel(), session=Session(tmp_path / "s.jsonl", persist=False))
    agent.services.permissions = _Perms()
    return store, StreamingToolExecutor(ToolRegistry().add(*task_tools(store)), agent, HookDispatcher(tmp_path), _allow)
