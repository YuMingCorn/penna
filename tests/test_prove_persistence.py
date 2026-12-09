from __future__ import annotations

import dataclasses
import types
import typing


from penna.context.session import Session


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


def test_every_call_of_one_message_that_shares_an_id_gets_its_own_result_on_load(tmp_path):
    session = Session.create(tmp_path, persist=True)
    call = {"id": "call_0", "type": "function", "function": {"name": "Read", "arguments": "{}"}}
    session.append({"role": "user", "content": "go"})
    session.append({"role": "assistant", "content": "", "tool_calls": [call, call]})
    roles = [m["role"] for m in Session.load(tmp_path, session.id).messages]
    assert roles[:4] == ["user", "assistant", "tool", "tool"]


def test_appending_a_message_with_a_lone_surrogate_does_not_raise(tmp_path):
    session = Session.create(tmp_path, persist=True)
    message = {"role": "user", "content": "a\ud800b"}
    session.append(message)
    assert Session.load(tmp_path, session.id).messages[0] == message
