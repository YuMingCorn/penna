"""被 deny 規則整個擋掉的工具不送給模型；office 類型不送寫程式用的任務與 worktree 工具。"""

from __future__ import annotations

import pytest

from agent_harness.context.session import Session
from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime.loop import AgentContext, query
from agent_harness.tools import default_tools

from .fake import FakeModel, text
from .test_managed_settings import _build, managed  # noqa: F401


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
    perms = PermissionEngine.from_strings(tmp_path, "default", deny=deny)
    shown = names(tools.schemas(include_deferred=False, hide=perms.hidden))
    assert not (gone & shown) and kept <= shown


@pytest.mark.asyncio
async def test_the_model_never_sees_a_denied_tool(tmp_path):
    model = FakeModel(text("ok"))
    perms = PermissionEngine.from_strings(tmp_path, "default", deny=["Bash"])
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=perms)
    [e async for e in query("hi", ctx=ctx, session=Session.create(tmp_path, persist=False))]
    sent = names(model.tools[0])
    assert "Bash" not in sent and "BashOutput" not in sent and "Read" in sent


def test_office_profile_has_no_task_or_worktree_tools(tmp_path, managed, monkeypatch):  # noqa: F811
    (tmp_path / "repo").mkdir()
    monkeypatch.setenv("AGENT_PROFILE", "office")
    office, _, _ = _build(tmp_path, monkeypatch)
    monkeypatch.setenv("AGENT_PROFILE", "coding")
    coding, _, _ = _build(tmp_path, monkeypatch)
    assert "TaskCreate" not in office.tools.names() and "MergeTaskWorktree" not in office.tools.names()
    assert "TaskCreate" in coding.tools.names()



@pytest.mark.asyncio
async def test_hidden_deferred_tools_are_not_offered_or_activated(tmp_path):
    from agent_harness.tools.base import ToolContext
    from agent_harness.tools.bash import JobManager

    perms = PermissionEngine.from_strings(tmp_path, "default", deny=["Read"])
    ctx = AgentContext(workdir=tmp_path, model=FakeModel(text("ok")), permissions=perms)
    assert "SymbolOutline" not in ctx.system_prompt()
    search = ctx.tools.get("ToolSearch")
    out = await search.run({"query": "select:SymbolOutline"}, ToolContext(tmp_path, "lead", JobManager(), agent=ctx))
    offered = out.content.partition("Deferred tools:")[2]
    assert out.content.startswith("No deferred tools match") and "SymbolOutline" not in offered
    assert "RepoMap" not in offered                   # 目錄裡只剩 coding 助理類型延遲載入的辦公室工具
    assert "SymbolOutline" not in names(ctx.tools.schemas(include_deferred=False, hide=perms.hidden))
