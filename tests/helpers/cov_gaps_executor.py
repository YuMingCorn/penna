"""Helpers moved out of tests/test_cov_gaps_executor.py so other test files can import them
without depending on that file (a deleted test file must not break an importer)."""

from __future__ import annotations

from penna.context.session import Session
from penna.permission.engine import Decision
from penna.runtime import events as ev
from penna.runtime.core.executor import StreamingToolExecutor, ToolCallState
from penna.runtime.core.hooks import HookDispatcher
from penna.tools.base import Tool, ToolRegistry, obj
from tests.agent_factory import make_agent
from tests.fake import FakeModel


class FakePerms:
    def __init__(self):
        self.remembered = []
        self.suggestions = []

    def suggest_rules(self, at, tool, args):
        return self.suggestions

    def persists(self, tool):
        return False

    def remember(self, at, tool, args):
        self.remembered.append(args)

    def mode_default_ask(self, at, tool, args, d):
        return False

    def convert_ask(self, at, tool, args, d):
        return d


async def allow(tool, args, messages):
    return Decision("allow")


def _tool(name="Read", run=None, read_only=True, required=("x",), kind="read", read_only_fn=None):
    async def default_run(args, ctx):
        return f"ran {name} {args.get('x')}"

    return Tool(
        name,
        "d",
        obj({"x": {"type": "string"}}, list(required)),
        run or default_run,
        kind=kind,
        read_only=read_only,
        read_only_fn=read_only_fn,
    )


def _make(tmp_path, *tools, hooks=None, check=allow, can_use_tool=None, checkpoints=None, cp_taken=None):
    agent = make_agent(tmp_path, FakeModel(), session=Session(tmp_path / "s1.jsonl", persist=False),
                       checkpoints=checkpoints)
    agent.services.permissions = FakePerms()
    agent.scope.name = "main"
    registry = ToolRegistry().add(*tools)
    return StreamingToolExecutor(
        registry,
        agent,
        hooks or HookDispatcher(tmp_path),
        check,
        can_use_tool=can_use_tool,
        cp_taken=cp_taken,
        cp_label="L",
    )


def _call(i, name="Read", raw='{"x": "1"}', id_=None):
    return ToolCallState(id=id_ or f"c{i}", name=name, raw_args=raw, index=i)


async def _drain(ex, calls):
    return [e async for e in ex.finish(calls)]


def _results_of(events):
    return [e for e in events if isinstance(e, ev.ToolResult)]
