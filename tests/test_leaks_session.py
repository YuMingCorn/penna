from __future__ import annotations

from pathlib import Path

from penna.context.session import INTERRUPTED, Session


def _assistant_call(call_id: str) -> dict:
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": call_id, "type": "function", "function": {"name": "Read", "arguments": "{}"}}]}


def _session() -> Session:
    return Session(Path("unused.jsonl"), persist=False)


def test_answered_tool_calls_leave_no_per_call_state_behind():
    session = _session()
    for n in range(50):
        call_id = f"call_{n}"
        session.append(_assistant_call(call_id))
        session.log("tool_started", tool_call_id=call_id, name="Read", read_only=True)
        session.append({"role": "tool", "tool_call_id": call_id, "content": "ok"})
    assert session._read_only == {}
    assert session._cancelled == set()


def test_cancelled_call_is_reported_as_interrupted_and_then_forgotten():
    session = _session()
    session.append(_assistant_call("call_1"))
    session.log("tool_started", tool_call_id="call_1", name="Read", read_only=False)
    session.log("turn_cancelled", turn=1)
    repaired = session.repair()
    assert [(t.tool_call_id, t.stopped_by_user) for t in repaired] == [("call_1", True)]
    assert session.messages[-1]["content"] == INTERRUPTED
    assert session._cancelled == set() and session._read_only == {}


def test_call_without_a_result_keeps_its_state_until_repaired():
    session = _session()
    session.append(_assistant_call("call_1"))
    session.log("tool_started", tool_call_id="call_1", name="Read", read_only=True)
    assert session._read_only == {"call_1": True}
    repaired = session.repair()
    assert [(t.may_have_changed_files, t.stopped_by_user) for t in repaired] == [(False, False)]
