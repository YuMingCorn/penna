"""Regression tests for Event subclassing under @dataclass(slots=True) across Python 3.11+."""

from __future__ import annotations

from dataclasses import dataclass

from penna.utils.events import Done, Event, ThinkingDelta, ToolCallArgsDelta


def test_event_base_and_builtin_subclasses_keep_slots_and_snake_case_type() -> None:
    base = Event()
    assert Event.type == "event"
    assert not hasattr(base, "__dict__")
    assert base.to_dict() == {"type": "event", "agent": "lead"}

    delta = ThinkingDelta(text="hi")
    assert ThinkingDelta.type == "thinking_delta"
    assert not hasattr(delta, "__dict__")
    assert delta.to_dict() == {
        "type": "thinking_delta",
        "agent": "lead",
        "text": "hi",
        "omitted": False,
    }

    args_delta = ToolCallArgsDelta(index=0, text="{}")
    assert ToolCallArgsDelta.type == "tool_call_args_delta"
    assert not hasattr(args_delta, "__dict__")

    done = Done(final_text="ok", stop_reason="end_turn", turns=1)
    assert Done.type == "done"
    assert not hasattr(done, "__dict__")
    assert done.terminal is not None
    assert done.terminal.kind == "completed"


def test_custom_nested_and_mixin_event_subclasses_work_with_slots() -> None:
    seen: list[str] = []

    class _TagMixin:
        __slots__ = ()

        def __init_subclass__(cls, **kwargs: object) -> None:
            super().__init_subclass__(**kwargs)
            seen.append(cls.__name__)

    @dataclass(kw_only=True, slots=True)
    class CustomPulseEvent(Event):
        value: int

    @dataclass(kw_only=True, slots=True)
    class DeepPulseEvent(CustomPulseEvent):
        extra: str = ""

    @dataclass(kw_only=True, slots=True)
    class TaggedNoticeEvent(Event, _TagMixin):
        note: str

    pulse = CustomPulseEvent(value=7)
    assert CustomPulseEvent.type == "custom_pulse_event"
    assert not hasattr(pulse, "__dict__")
    assert pulse.to_dict() == {"type": "custom_pulse_event", "agent": "lead", "value": 7}

    deep = DeepPulseEvent(value=9, extra="x")
    assert DeepPulseEvent.type == "deep_pulse_event"
    assert not hasattr(deep, "__dict__")
    assert deep.to_dict() == {"type": "deep_pulse_event", "agent": "lead", "value": 9, "extra": "x"}

    tagged = TaggedNoticeEvent(note="hello")
    assert TaggedNoticeEvent.type == "tagged_notice_event"
    assert not hasattr(tagged, "__dict__")
    assert "TaggedNoticeEvent" in seen
