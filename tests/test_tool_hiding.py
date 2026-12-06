"""被 deny 規則整個擋掉的工具不送給模型；office 類型不送寫程式用的任務與 worktree 工具。"""

from __future__ import annotations

import io

import pytest
from rich.console import Console

from penna.cli.app import build
from penna.cli.args import parse_args
from penna.context.config import LoadedEnv
from penna.context.session import Session
from penna.runtime.loop import query
from penna.tools import default_tools

from .fake import FakeModel, text
from .agent_factory import make_agent, scoped_engine


def _build(tmp_path, monkeypatch):
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    return build(parse_args(["--workdir", str(tmp_path / "repo")]), Console(file=io.StringIO(), force_terminal=False))


def names(schemas: list[dict]) -> set[str]:
    return {s["function"]["name"] for s in schemas}


@pytest.mark.parametrize("deny, gone, kept", [
    (["Bash"], {"Bash", "BashOutput", "KillShell"}, {"Read", "Write"}),
    (["Bash(rm:*)"], set(), {"Bash", "BashOutput"}),
    (["WebFetch", "Write"], {"WebFetch", "Write"}, {"Bash", "Read", "Edit"}),
    (["Read(secret/**)"], set(), {"Read"}),
])
def test_only_tools_a_bare_deny_rule_blocks_are_hidden(tmp_path, deny, gone, kept):
    tools = default_tools()
    perms = scoped_engine(tmp_path, "default", deny=deny)
    shown = names(tools.schemas(include_deferred=False, hide=perms.engine.hidden_from_model))
    assert not (gone & shown) and kept <= shown


@pytest.mark.asyncio
async def test_the_model_never_sees_a_denied_tool(tmp_path):
    model = FakeModel(text("ok"))
    perms = scoped_engine(tmp_path, "default", deny=["Bash"])
    ctx = make_agent(tmp_path, model, mode="default", permissions=perms, session=Session.create(tmp_path, persist=False))
    [e async for e in query("hi", ctx)]
    sent = names(model.tools[0])
    assert "Bash" not in sent and "BashOutput" not in sent and "Read" in sent


def test_office_profile_has_no_task_or_worktree_tools(tmp_path, monkeypatch):
    (tmp_path / "repo").mkdir()
    monkeypatch.setenv("AGENT_PROFILE", "office")
    office, _ = _build(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENT_PROFILE", "coding")
    coding, _ = _build(tmp_path, monkeypatch)
    assert "TaskCreate" not in office.scope.tools.names() and "MergeTaskWorktree" not in office.scope.tools.names()
    assert "TaskCreate" in coding.scope.tools.names()



@pytest.mark.asyncio
async def test_hidden_deferred_tools_are_not_offered_or_activated(tmp_path):
    from penna.tools.base import ToolContext
    from penna.tools.bash import JobManager

    perms = scoped_engine(tmp_path, "default", deny=["Read"])
    ctx = make_agent(tmp_path, FakeModel(text("ok")), mode="default", permissions=perms)
    assert "SymbolOutline" not in ctx.system_prompt()
    search = ctx.scope.tools.get("ToolSearch")
    out = await search.run({"query": "select:SymbolOutline"}, ToolContext(tmp_path, "lead", JobManager(), agent=ctx))
    offered = out.content.partition("Deferred tools:")[2]
    assert out.content.startswith("No deferred tools match") and "SymbolOutline" not in offered
    assert "RepoMap" not in offered                   # 目錄裡只剩 coding 助理類型延遲載入的辦公室工具
    assert "SymbolOutline" not in names(ctx.scope.tools.schemas(include_deferred=False, hide=perms.engine.hidden_from_model))
