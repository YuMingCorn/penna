"""Behavior tests for default background subagent spawning and removal of dead Ctrl+B / F4 promotion scaffolding."""

from __future__ import annotations

from pathlib import Path

from prompt_toolkit.data_structures import Size
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.output import DummyOutput

import penna.cli.keymap as keymap
from penna.cli.keymap import (
    SCREEN_ACTION_SHORTCUTS,
    add_screen_action_bindings,
)
from penna.cli.screen import FullScreen
from penna.cli.screen.bindings import build_key_bindings
from penna.runtime.agent.config import RunConfig
from penna.runtime.agent.defs import default_agent_defs
from penna.runtime.subagent.policy import SubagentSpawnPlan, parse_spawn_request
from penna.runtime.subagent.runner import agent_tool
from penna.tools import default_tools

from .agent_factory import make_agent
from .fake import FakeModel


class _SizedDummyOutput(DummyOutput):
    def get_size(self) -> Size:
        return Size(rows=28, columns=100)

    def encoding(self) -> str:
        return "utf-8"


def _dummy_screen() -> FullScreen:
    return FullScreen(output=_SizedDummyOutput(), mouse=False, guard_s=0.0)


def test_run_config_defaults_subagent_background_true() -> None:
    assert RunConfig().default_subagent_background is True
    assert RunConfig(default_subagent_background=False).default_subagent_background is False


def test_parse_spawn_request_defaults_background_and_respects_explicit_override(tmp_path: Path) -> None:
    parent = make_agent(tmp_path, FakeModel(), registry=default_tools(), mode="bypassPermissions")
    defs = default_agent_defs()

    plan_default = parse_spawn_request(parent, defs, {"description": "d", "prompt": "do work"})
    assert isinstance(plan_default, SubagentSpawnPlan)
    assert plan_default.background is True

    plan_fg_bool = parse_spawn_request(
        parent, defs, {"description": "d", "prompt": "do work", "background": False}
    )
    assert isinstance(plan_fg_bool, SubagentSpawnPlan)
    assert plan_fg_bool.background is False

    plan_fg_str = parse_spawn_request(
        parent, defs, {"description": "d", "prompt": "do work", "background": "false"}
    )
    assert isinstance(plan_fg_str, SubagentSpawnPlan)
    assert plan_fg_str.background is False

    plan_bg = parse_spawn_request(
        parent, defs, {"description": "d", "prompt": "do work", "background": True}
    )
    assert isinstance(plan_bg, SubagentSpawnPlan)
    assert plan_bg.background is True

    plan_none = parse_spawn_request(
        parent, defs, {"description": "d", "prompt": "do work", "background": None}
    )
    assert isinstance(plan_none, SubagentSpawnPlan)
    assert plan_none.background is True


def test_parse_spawn_request_respects_run_config_foreground_override(tmp_path: Path) -> None:
    parent = make_agent(
        tmp_path,
        FakeModel(),
        registry=default_tools(),
        mode="bypassPermissions",
    )
    parent.reconfigure(default_subagent_background=False)
    defs = default_agent_defs()

    plan = parse_spawn_request(parent, defs, {"description": "d", "prompt": "do work"})
    assert isinstance(plan, SubagentSpawnPlan)
    assert plan.background is False


def test_agent_tool_schema_advertises_background_default_true() -> None:
    tool = agent_tool()
    bg_prop = tool.parameters["properties"]["background"]
    assert bg_prop["type"] == "boolean"
    assert "default true" in bg_prop["description"].lower()
    assert "default false" not in bg_prop["description"].lower()


def test_dead_background_promotion_shortcuts_removed() -> None:
    assert not hasattr(keymap, "BACKGROUND_AGENT_KEY")
    assert not hasattr(keymap, "BACKGROUND_AGENT_CTRL_KEY")
    assert all("F4" not in key and "Ctrl+B" not in key for key, _ in SCREEN_ACTION_SHORTCUTS)
    assert [key for key, _ in SCREEN_ACTION_SHORTCUTS] == ["F2", "F3"]

    kb = KeyBindings()
    calls: list[str] = []
    add_screen_action_bindings(
        kb,
        on_toggle_select_mode=lambda _e: calls.append("f2"),
        on_copy_last=lambda _e: calls.append("f3"),
    )
    assert any(b.keys == (Keys.F2,) for b in kb.get_bindings_for_keys((Keys.F2,)))
    assert any(b.keys == (Keys.F3,) for b in kb.get_bindings_for_keys((Keys.F3,)))
    assert not any(b.keys == (Keys.F4,) for b in kb.get_bindings_for_keys((Keys.F4,)))
    assert not any(b.keys == (Keys.ControlB,) for b in kb.get_bindings_for_keys((Keys.ControlB,)))

    screen = _dummy_screen()
    assert not hasattr(screen, "on_background_agent")
    assert not hasattr(screen, "_background_foreground_agents")
    fs_kb = build_key_bindings(screen)
    assert any(b.keys == (Keys.F2,) for b in fs_kb.get_bindings_for_keys((Keys.F2,)))
    assert any(b.keys == (Keys.F3,) for b in fs_kb.get_bindings_for_keys((Keys.F3,)))
    assert not any(b.keys == (Keys.F4,) for b in fs_kb.get_bindings_for_keys((Keys.F4,)))
    assert not any(b.keys == (Keys.ControlB,) for b in fs_kb.get_bindings_for_keys((Keys.ControlB,)))
