"""Cross-vendor agent frontmatter compatibility tests (Cursor, Claude Code, Codex, OpenCode)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.context import plugins
from penna.context.frontmatter import AGENT_FOREIGN_KNOWN_FIELDS, AGENT_KNOWN_FIELDS
from penna.runtime.agent import defs as agent_defs
from penna.runtime.subagent.runner import agent_tool
from penna.tools import default_tools
from penna.tools.base import ToolContext
from penna.utils import events as ev

from .agent_factory import make_agent
from .fake import FakeModel, text


def _write_agent_md(path: Path, frontmatter: str, body: str = "You are a helpful specialist.") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\n{frontmatter.strip()}\n---\n\n{body}\n", encoding="utf-8")
    return path


def _make_plugin_pack(pack_root: Path, name: str, agent_filename: str, frontmatter: str, body: str = "Plugin body.") -> Path:
    (pack_root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (pack_root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0", "description": "Test pack"}),
        encoding="utf-8",
    )
    _write_agent_md(pack_root / "agents" / agent_filename, frontmatter, body)
    return pack_root


def _tool_ctx(agent, events_out: list[ev.Event], call_id: str = "call_1") -> ToolContext:
    return ToolContext(
        workdir=agent.scope.workdir,
        agent_name=agent.scope.name,
        jobs=agent.services.jobs,
        emit=events_out.append,
        agent=agent,
        session=agent.scope.session,
        child_env=agent.services.child_env,
        tool_call_id=call_id,
        tool_name="Agent",
    )


def test_foreign_known_fields_single_source_of_truth():
    assert agent_defs.KNOWN_FIELDS is AGENT_KNOWN_FIELDS
    assert agent_defs.FOREIGN_KNOWN_FIELDS is AGENT_FOREIGN_KNOWN_FIELDS
    assert plugins.FOREIGN_KNOWN_FIELDS is AGENT_FOREIGN_KNOWN_FIELDS


@pytest.mark.parametrize("via_plugin", [False, True])
def test_poteto_agent_frontmatter_loads_cleanly(tmp_path: Path, via_plugin: bool):
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    fm = """
name: poteto-agent
description: Autonomous background worker
model: claude-opus-5-5-xhigh-fast
is_background: true
"""
    if via_plugin:
        pack = _make_plugin_pack(tmp_path / "packs" / "pstack", "pstack", "poteto-agent.md", fm)
        defs = agent_defs.load_agent_defs(work, home=home, trusted=True, plugin_paths=[pack])
        adef = defs.get("pstack:poteto-agent")
    else:
        _write_agent_md(work / ".penna" / "agents" / "poteto-agent.md", fm)
        defs = agent_defs.load_agent_defs(work, home=home, trusted=True, include_plugins=False)
        adef = defs.get("poteto-agent")

    assert defs.errors == []
    assert adef is not None
    assert adef.model == "claude-opus-5-5-xhigh-fast"
    assert adef.default_background is True
    assert adef.permission_mode == ""


@pytest.mark.parametrize("via_plugin", [False, True])
def test_claude_background_and_cursor_readonly_mapping(tmp_path: Path, via_plugin: bool):
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()

    fm_bg = """
name: bg-claude
description: Claude Code background agent
background: true
"""
    fm_ro = """
name: ro-cursor
description: Cursor readonly agent
readonly: true
"""
    fm_ro_explicit = """
name: ro-explicit
description: Explicit permissionMode wins over readonly
readonly: true
permissionMode: acceptEdits
"""
    if via_plugin:
        pack = tmp_path / "packs" / "compat"
        _make_plugin_pack(pack, "compat", "bg-claude.md", fm_bg)
        _write_agent_md(pack / "agents" / "ro-cursor.md", fm_ro)
        _write_agent_md(pack / "agents" / "ro-explicit.md", fm_ro_explicit)
        defs = agent_defs.load_agent_defs(work, home=home, trusted=True, plugin_paths=[pack])
        bg = defs.get("compat:bg-claude")
        ro = defs.get("compat:ro-cursor")
        ro_exp = defs.get("compat:ro-explicit")
    else:
        _write_agent_md(work / ".penna" / "agents" / "bg-claude.md", fm_bg)
        _write_agent_md(work / ".penna" / "agents" / "ro-cursor.md", fm_ro)
        _write_agent_md(work / ".penna" / "agents" / "ro-explicit.md", fm_ro_explicit)
        defs = agent_defs.load_agent_defs(work, home=home, trusted=True, include_plugins=False)
        bg = defs.get("bg-claude")
        ro = defs.get("ro-cursor")
        ro_exp = defs.get("ro-explicit")

    assert defs.errors == []
    assert bg is not None and bg.default_background is True
    assert ro is not None and ro.permission_mode == "plan" and ro.default_background is False
    assert ro_exp is not None and ro_exp.permission_mode == "acceptEdits"


@pytest.mark.parametrize("via_plugin", [False, True])
def test_all_documented_foreign_fields_produce_zero_errors(tmp_path: Path, via_plugin: bool):
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    fm = """
name: polyglot
description: Uses fields from Claude Code, Cursor, Codex, and OpenCode
skills: tdd, code-review
mcpServers: github
hooks: pre-tool
memory: project
isolation: worktree
effort: high
color: cyan
initialPrompt: Start by reading README.md
is_background: false
readonly: false
mode: subagent
temperature: 0.2
top_p: 0.9
steps: 12
permission: ask
    hidden: false
    disable: false
    sandbox_mode: read-only
    mainAgent: true
    subagent: true
"""
    if via_plugin:
        pack = _make_plugin_pack(tmp_path / "packs" / "vendor", "vendor", "polyglot.md", fm)
        defs = agent_defs.load_agent_defs(work, home=home, trusted=True, plugin_paths=[pack])
        adef = defs.get("vendor:polyglot")
    else:
        _write_agent_md(work / ".penna" / "agents" / "polyglot.md", fm)
        defs = agent_defs.load_agent_defs(work, home=home, trusted=True, include_plugins=False)
        adef = defs.get("polyglot")

    assert defs.errors == []
    assert defs.warnings == []
    assert adef is not None
    assert adef.default_background is False
    assert adef.permission_mode == ""


@pytest.mark.parametrize("via_plugin", [False, True])
def test_typo_field_still_emits_warning(tmp_path: Path, via_plugin: bool):
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    fm = """
name: typo-agent
description: Has a genuine typo in frontmatter
is_backgrond: true
"""
    if via_plugin:
        pack = _make_plugin_pack(tmp_path / "packs" / "typo", "typo", "typo-agent.md", fm)
        defs = agent_defs.load_agent_defs(work, home=home, trusted=True, plugin_paths=[pack])
        adef = defs.get("typo:typo-agent")
    else:
        _write_agent_md(work / ".penna" / "agents" / "typo-agent.md", fm)
        defs = agent_defs.load_agent_defs(work, home=home, trusted=True, include_plugins=False)
        adef = defs.get("typo-agent")

    assert adef is not None
    assert defs.errors == []
    assert len(defs.warnings) == 1
    assert "is_backgrond" in defs.warnings[0]


@pytest.mark.asyncio
async def test_subagent_respects_default_background_and_explicit_override(tmp_path: Path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    _write_agent_md(
        work / ".penna" / "agents" / "poteto-agent.md",
        """
name: poteto-agent
description: Background worker
is_background: true
""",
    )
    defs = agent_defs.load_agent_defs(work, home=home, trusted=True, include_plugins=False)
    assert defs.errors == []

    # 1. Omitting `background` uses AgentDef.default_background=True
    bg_model = FakeModel(text("bg done"))
    parent_bg = make_agent(work, bg_model, registry=default_tools(), mode="bypassPermissions")
    tool = agent_tool(max_turns=5, defs=defs)
    events_bg: list[ev.Event] = []
    out_bg = await tool.run(
        {"subagent_type": "poteto-agent", "description": "run bg", "prompt": "Say hi"},
        _tool_ctx(parent_bg, events_bg, call_id="c_bg"),
    )
    assert not out_bg.is_error
    assert "started in background" in out_bg.content
    spawned_bg = [e for e in events_bg if isinstance(e, ev.SubagentSpawned)]
    assert len(spawned_bg) == 1 and spawned_bg[0].background is True

    # Drain background task cleanly before test teardown
    await parent_bg.services.background_tasks.shutdown()

    # 2. Explicit `background=False` overrides AgentDef.default_background=True
    fg_model = FakeModel(text("fg done"))
    parent_fg = make_agent(work, fg_model, registry=default_tools(), mode="bypassPermissions")
    events_fg: list[ev.Event] = []
    out_fg = await tool.run(
        {"subagent_type": "poteto-agent", "description": "run fg", "prompt": "Say hi", "background": False},
        _tool_ctx(parent_fg, events_fg, call_id="c_fg"),
    )
    assert not out_fg.is_error
    assert "fg done" in out_fg.content
    assert "started in background" not in out_fg.content
    spawned_fg = [e for e in events_fg if isinstance(e, ev.SubagentSpawned)]
    assert len(spawned_fg) == 1 and spawned_fg[0].background is False


@pytest.mark.asyncio
async def test_readonly_agent_runs_in_plan_mode_and_clamps_to_parent(tmp_path: Path):
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    _write_agent_md(
        work / ".penna" / "agents" / "auditor.md",
        """
name: auditor
description: Read-only auditor
readonly: true
""",
    )
    defs = agent_defs.load_agent_defs(work, home=home, trusted=True, include_plugins=False)
    assert defs.errors == []

    # Under default-mode parent, readonly agent runs in plan mode
    model_default = FakeModel(text("audit ok"))
    parent_default = make_agent(work, model_default, registry=default_tools(), mode="default")
    tool = agent_tool(max_turns=5, defs=defs)
    events_out: list[ev.Event] = []
    try:
        out = await tool.run(
            {"subagent_type": "auditor", "description": "audit", "prompt": "Inspect", "background": False},
            _tool_ctx(parent_default, events_out, call_id="c_ro"),
        )
    finally:
        await parent_default.services.aclose()
    assert not out.is_error
    from penna.runtime.subagent.runner import child_permission_mode

    adef = defs.get("auditor")
    assert adef is not None and adef.permission_mode == "plan"
    assert child_permission_mode("default", adef.permission_mode)[0] == "plan"
    assert child_permission_mode("bypassPermissions", adef.permission_mode)[0] == "bypassPermissions"
