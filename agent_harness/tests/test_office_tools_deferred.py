"""辦公室工具（試算表、文件）只有 office 助理類型每輪都送 schema；coding 助理類型放進延遲載入目錄，
模型要用時再用 ToolSearch 載入。助理類型的判斷只在一個地方（AgentContext），包括 /config set profile 與子 agent。"""

from __future__ import annotations

import io

import pytest
from rich.console import Console

from agent_harness.permission.engine import PermissionEngine
from agent_harness.runtime.loop import AgentContext

from .fake import FakeModel
from .test_commands import make_app, out

OFFICE_TOOLS = {"WriteSpreadsheet", "UpdateSpreadsheet", "AggregateCells", "WriteDocument"}


def _ctx(tmp_path, profile: str = "coding") -> AgentContext:
    return AgentContext(workdir=tmp_path, model=FakeModel(), profile=profile,
                        permissions=PermissionEngine.from_strings(tmp_path, "default"))


def _sent(ctx: AgentContext) -> set[str]:
    """主迴圈每輪送給模型的工具名稱（不含尚未載入的延遲工具）。"""
    schemas = ctx.tools.schemas(include_deferred=False, hide=ctx.permissions.hidden)
    return {s["function"]["name"] for s in schemas}


def _catalog(ctx: AgentContext) -> set[str]:
    return {name for name, _ in ctx.tools.deferred_catalog(ctx.permissions.hidden)}


def test_office_tool_names_match_the_office_tool_modules():
    from agent_harness.tools import OFFICE_TOOL_NAMES
    from agent_harness.tools.document_write import document_write_tools
    from agent_harness.tools.spreadsheet import spreadsheet_tools
    from agent_harness.tools.spreadsheet_calc import spreadsheet_calc_tools
    from agent_harness.tools.spreadsheet_update import spreadsheet_update_tools

    built = {t.name for t in [*spreadsheet_tools(), *spreadsheet_update_tools(), *spreadsheet_calc_tools(),
                              *document_write_tools()]}
    assert set(OFFICE_TOOL_NAMES) == built == OFFICE_TOOLS


def test_coding_profile_lists_office_tools_in_the_catalog_until_tool_search_loads_one(tmp_path):
    ctx = _ctx(tmp_path)
    assert not OFFICE_TOOLS & _sent(ctx)
    assert OFFICE_TOOLS <= _catalog(ctx)
    prompt = ctx.system_prompt()
    assert "<deferred-tools>" in prompt and all(name in prompt for name in OFFICE_TOOLS)
    assert ctx.tools.activate(["AggregateCells"]) == ["AggregateCells"]      # ToolSearch 做的事
    assert _sent(ctx) & OFFICE_TOOLS == {"AggregateCells"}
    assert "AggregateCells" not in _catalog(ctx)


def test_office_profile_sends_office_tools_every_turn(tmp_path):
    ctx = _ctx(tmp_path, "office")
    assert OFFICE_TOOLS <= _sent(ctx)
    assert not OFFICE_TOOLS & _catalog(ctx)


def test_set_profile_switches_the_live_tool_list_both_ways(tmp_path):
    ctx = _ctx(tmp_path)
    ctx.set_profile("office")
    assert ctx.profile == "office" and OFFICE_TOOLS <= _sent(ctx)
    ctx.set_profile("coding")
    assert ctx.profile == "coding" and not OFFICE_TOOLS & _sent(ctx) and OFFICE_TOOLS <= _catalog(ctx)


@pytest.mark.asyncio
async def test_config_set_profile_office_sends_the_office_tools(tmp_path, monkeypatch):
    from agent_harness.cli.commands import dispatch

    monkeypatch.chdir(tmp_path)
    app, _console = make_app(tmp_path)
    app.cfg.profile = "coding"
    assert not OFFICE_TOOLS & _sent(app.ctx)
    await dispatch("/config set profile office", app)
    assert OFFICE_TOOLS <= _sent(app.ctx)


def test_subagents_follow_the_parent_profile(tmp_path):
    coding, office = _ctx(tmp_path), _ctx(tmp_path, "office")
    assert not OFFICE_TOOLS & _sent(coding.spawn_child("helper"))
    assert OFFICE_TOOLS <= _sent(office.spawn_child("helper"))
    assert OFFICE_TOOLS <= _sent(office.spawn_child("helper", exclude_tools={"Bash"}))


@pytest.mark.parametrize("profile", ["coding", "office"])
def test_app_build_decides_once_from_the_configured_profile(tmp_path, monkeypatch, profile):
    from agent_harness.cli.app import build, parse_args

    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENT_PROFILE", profile)
    ctx, _session, cfg = build(parse_args(["--workdir", str(tmp_path)]), Console(file=io.StringIO()))
    assert cfg.profile == profile
    assert (OFFICE_TOOLS <= _sent(ctx)) == (profile == "office")
    assert (OFFICE_TOOLS <= _catalog(ctx)) == (profile == "coding")
