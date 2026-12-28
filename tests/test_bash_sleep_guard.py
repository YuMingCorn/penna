"""Tests for event-driven Bash prompt and tool guidance (Issue 03, Option A)."""

from __future__ import annotations

from penna.context.prompt import BASE, BASE_LEAN
from penna.tools.bash import _BACKGROUND_HINT, bash_tools


def test_prompts_ban_sleep_polling_and_direct_to_monitor() -> None:
    for prompt_text in (BASE, BASE_LEAN):
        assert "run_in_background=true" in prompt_text
        assert "Monitor" in prompt_text
        assert "sleep" in prompt_text
        assert "BashOutput" in prompt_text


def test_bash_output_description_marks_snapshot_only() -> None:
    tools = {tool.name: tool for tool in bash_tools()}
    desc = tools["BashOutput"].description
    assert "snapshot" in desc.lower()
    assert "never call bashoutput in a polling loop" in desc.lower()
    assert "Monitor" in desc


def test_background_hint_points_to_monitor_not_polling() -> None:
    assert "Monitor" in _BACKGROUND_HINT
    assert "run_in_background=true" in _BACKGROUND_HINT
    assert "poll" not in _BACKGROUND_HINT.lower()
    assert "BashOutput" not in _BACKGROUND_HINT
