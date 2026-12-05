from __future__ import annotations

import dataclasses
import itertools
import json
import os
import types
import typing
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from penna.context.session import CRASHED, CUT_OFF_NOTE, Session, _read_records
from penna.runtime import events as ev

CONTENT_ALPHABET = ("", "plain", "é中😀", "a\nb\r\nc", "\"quoted\" \\ back", "\x00\x0b\x0c\x1c\x1d\x1e\x7f​")
PAIR_CONTENT_ALPHABET = (CONTENT_ALPHABET[1], CONTENT_ALPHABET[2] + CONTENT_ALPHABET[3] + CONTENT_ALPHABET[4]
                         + CONTENT_ALPHABET[5])
TRIPLE_CONTENT_ALPHABET = CONTENT_ALPHABET[1:2]
ALL_OPERATIONS = ("user", "assistant", "tool_round", "compact")
TRIPLE_OPERATIONS = ("user", "assistant", "tool_round")
CUT_STRIDE = 13
LINE_SEPARATORS_OUTSIDE_JSON_ESCAPING = (" ", " ", "\x85")
FINISHED = ev.Done(final_text="", stop_reason="end_turn", turns=1)
GENERATED = settings(max_examples=25, deadline=None, derandomize=True, suppress_health_check=list(HealthCheck))


def messages_for(op: str, content: str, call_id: str) -> list[dict]:
    if op == "tool_round":
        call = {"id": call_id, "type": "function", "function": {"name": "Read", "arguments": "{}"}}
        return [{"role": "assistant", "content": content, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": call_id, "content": content}]
    return [{"role": op, "content": content}]


def play(workdir: Path, operations: tuple[tuple[str, str], ...], reuse_call_id: bool = False) -> tuple[Session, list[dict]]:
    session = Session.create(workdir, persist=True)
    expected: list[dict] = []
    for number, (op, content) in enumerate(operations):
        if op == "compact":
            expected = [{"role": "user", "content": content}]
            session.replace(expected)
        else:
            for message in messages_for(op, content, "call_0" if reuse_call_id else f"call_{number}"):
                expected.append(message)
                session.append(message)
    session.record(FINISHED, trace=False)
    return session, expected


def operation_alphabet(operations: tuple[str, ...], contents: tuple[str, ...]) -> list[tuple[str, str]]:
    return [(op, c) for op in operations for c in contents]


def all_operation_sequences():
    yield from itertools.product(operation_alphabet(ALL_OPERATIONS, CONTENT_ALPHABET), repeat=1)
    yield from itertools.product(operation_alphabet(ALL_OPERATIONS, PAIR_CONTENT_ALPHABET), repeat=2)
    yield from itertools.product(operation_alphabet(TRIPLE_OPERATIONS, TRIPLE_CONTENT_ALPHABET), repeat=3)


@pytest.fixture
def without_fsync(monkeypatch):
    monkeypatch.setattr(os, "fsync", lambda fd: None)


def test_session_save_then_load_is_identity_for_every_operation_sequence(tmp_path, without_fsync):
    for sequence in all_operation_sequences():
        session, expected = play(tmp_path, sequence)
        loaded = Session.load(tmp_path, session.id)
        assert loaded.messages == expected, sequence
        assert loaded.recovery.warnings == () and not loaded.recovery.crashed, sequence


safe_text = st.text(alphabet=st.characters(exclude_categories=("Cs",), exclude_characters="".join(
    LINE_SEPARATORS_OUTSIDE_JSON_ESCAPING)), max_size=40)
generated_operations = st.lists(st.tuples(st.sampled_from(("user", "assistant", "tool_round", "compact")), safe_text),
                                min_size=1, max_size=5)


@GENERATED
@given(generated_operations)
def test_session_save_then_load_is_identity_for_generated_histories(operations):
    import tempfile

    with tempfile.TemporaryDirectory() as d:
        session, expected = play(Path(d), tuple(operations))
        assert Session.load(Path(d), session.id).messages == expected


def synthetic(message: dict) -> bool:
    content = message.get("content") or ""
    return message.get("role") in ("tool", "assistant") and (content.startswith(CRASHED) or content == CUT_OFF_NOTE)


def answered_tool_calls(messages: list[dict]) -> bool:
    pending: list[str] = []
    for m in messages:
        if m["role"] == "assistant":
            if pending:
                return False
            pending = [c["id"] for c in m.get("tool_calls") or []]
        elif m["role"] == "tool":
            if m["tool_call_id"] not in pending:
                return False
            pending.remove(m["tool_call_id"])
        elif pending:
            return False
    return not pending


def truncation_offsets(full: bytes) -> list[int]:
    boundaries = [i + 1 for i, byte in enumerate(full) if byte == 0x0A]
    near_boundaries = {b + d for b in boundaries for d in range(-3, 4) if 0 <= b + d <= len(full)}
    return sorted(set(range(0, len(full) + 1, CUT_STRIDE)) | near_boundaries)


TRUNCATED_HISTORY = (("tool_round", "result 中"), ("assistant", "é"), ("tool_round", "x"))


@pytest.mark.parametrize("reuse_call_id", [
    False,
    pytest.param(True, marks=pytest.mark.xfail(strict=True, reason=(
        "Session._unanswered builds one global set of answered ids, so a second call that reuses an id "
        "(local models emit call_0 every turn) counts as answered and is never repaired "
        "(context/session.py:133-141)"))),
], ids=["distinct_call_ids", "reused_call_id"])
def test_truncating_the_session_file_at_any_sampled_offset_loads_to_a_valid_prefix(reuse_call_id, tmp_path):
    session, expected = play(tmp_path, TRUNCATED_HISTORY, reuse_call_id)
    full = session.path.read_bytes()
    for cut in truncation_offsets(full):
        session.path.write_bytes(full[:cut])
        loaded = Session.load(tmp_path, session.id)
        kept = list(loaded.messages)
        while kept and synthetic(kept[-1]):
            kept.pop()
        assert kept == expected[:len(kept)], cut
        assert answered_tool_calls(loaded.messages), cut


def sample_for(hint, seen=()):
    origin = typing.get_origin(hint)
    if hint is typing.Any or hint is type(None):
        return None
    if origin is typing.Literal:
        return typing.get_args(hint)[0]
    if origin in (typing.Union, types.UnionType):
        options = [a for a in typing.get_args(hint) if a is not type(None)]
        return sample_for(options[0], seen) if options else None
    if origin is list:
        return [sample_for(typing.get_args(hint)[0], seen)]
    if origin is dict:
        key, value = typing.get_args(hint)
        return {sample_for(key, seen): sample_for(value, seen)}
    if dataclasses.is_dataclass(hint):
        return build(hint, seen)
    return {str: "x", int: 1, float: 0.5, bool: True}[hint]


def build(cls, seen=()):
    hints = typing.get_type_hints(cls)
    required = {f.name: sample_for(hints[f.name], seen + (cls,)) for f in dataclasses.fields(cls)
                if f.init and f.default is dataclasses.MISSING and f.default_factory is dataclasses.MISSING}
    return cls(**required)


def concrete_events() -> list[type[ev.Event]]:
    found, stack = [], [ev.Event]
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        if cls is not ev.Event and cls.__module__ == ev.__name__:
            found.append(cls)
    return found


PERSISTED_EVENTS = [cls for cls in concrete_events() if not cls.is_delta]


def test_every_persisted_event_class_is_covered_by_the_enumeration():
    assert {cls.__name__ for cls in PERSISTED_EVENTS} >= {"Done", "PermissionRequest", "UserQuestion", "ToolResult",
                                                           "CompactionDone", "SettingChanged", "MemorySelected"}


@pytest.mark.parametrize("cls", PERSISTED_EVENTS, ids=lambda c: c.__name__)
def test_every_persisted_event_survives_the_session_file_unchanged(cls, tmp_path):
    event = build(cls)
    session = Session.create(tmp_path, persist=True)
    session.record(event, trace=False)
    records = _read_records(session.path, [])
    assert records == [{"kind": "event", "event": event.to_dict()}]
    assert json.loads(json.dumps(event.to_dict(), ensure_ascii=False)) == event.to_dict()
    assert event.to_dict()["type"] == cls.type


@pytest.mark.xfail(strict=True, reason="_read_records splits the file with str.splitlines, which also breaks on "
                                       "U+2028, U+2029 and U+0085 that json.dumps(ensure_ascii=False) writes raw: "
                                       "the message is silently dropped on load (context/session.py:112)")
@pytest.mark.parametrize("separator", LINE_SEPARATORS_OUTSIDE_JSON_ESCAPING, ids=lambda c: f"U+{ord(c):04X}")
def test_a_message_containing_a_unicode_line_separator_survives_load(separator, tmp_path):
    session, expected = play(tmp_path, (("user", f"before{separator}after"), ("assistant", "ok")))
    assert Session.load(tmp_path, session.id).messages == expected


@pytest.mark.xfail(strict=True, reason="_append_record writes with strict UTF-8, so a message holding a lone "
                                       "surrogate raises UnicodeEncodeError out of Session.append "
                                       "(context/session.py:125-128)")
def test_appending_a_message_with_a_lone_surrogate_does_not_raise(tmp_path):
    session = Session.create(tmp_path, persist=True)
    session.append({"role": "user", "content": "a\ud800b"})
    assert len(Session.load(tmp_path, session.id).messages) >= 1
