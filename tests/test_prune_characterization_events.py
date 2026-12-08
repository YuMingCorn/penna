"""Pins every event `type` string (prune-l2 B11).

These names are written to conversation files and trace events.jsonl, so they must never change.
"""
from __future__ import annotations

import re

from penna.runtime import events as ev

EVENT_TYPES = [
    "event",   # the Event base class itself
    "thinking_delta", "text_delta", "tool_call_start", "tool_call_args_delta", "usage", "tool_call",
    "permission_request", "permission_decision", "user_question", "tool_result", "background_job_done",
    "notice", "steering_injected", "compaction_started", "compaction_done", "sidecar_started", "sidecar_ready",
    "sidecar_failed", "sidecar_waiting", "hook_ran", "task_changed",
    "subagent_spawned", "subagent_finished", "worktree_created", "worktree_removed", "turn_start", "turn_end",
    "error", "tool_progress", "repetition_warning", "memory_selected", "skill_loaded", "setting_changed",
    "workspace_rewound", "stream_restart", "stream_done", "done",
]


def _subclasses(cls: type) -> list[type]:
    found: list[type] = []
    for sub in cls.__subclasses__():
        found.append(sub)
        found.extend(_subclasses(sub))
    return found


def test_event_type_names_are_pinned():
    assert len(EVENT_TYPES) == 38
    assert [ev.Event.type] + [c.type for c in _subclasses(ev.Event)] == EVENT_TYPES


def test_every_type_is_the_snake_case_class_name():
    for cls in _subclasses(ev.Event):
        assert cls.type == re.sub(r"(?<!^)(?=[A-Z])", "_", cls.__name__).lower(), cls.__name__


def test_to_dict_carries_the_type_name():
    assert ev.TextDelta(text="hi").to_dict() == {"type": "text_delta", "text": "hi", "agent": "lead"}
