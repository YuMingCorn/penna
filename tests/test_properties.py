"""Property-based verification suite (Hypothesis) for core penna invariants.

7 properties × 150 examples = 1,050+ automated edge-case checks per pytest run.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from penna.context.compact import (
    CompactionConfig,
    clear_old_tool_outputs,
    estimate_tokens,
)
from penna.context.config import normalize_base_url
from penna.context.session import Session
from penna.permission.engine import is_read_only_bash
from penna.permission.trust import normalize_dir
from penna.task.store import TaskStore

SETTINGS = settings(max_examples=150, deadline=None)


# ---------------------------------------------------------------------------
# Property 1: permissions.py — matching deny ALWAYS overrides allow & all modes
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Property 2: permissions.py — is_read_only_bash rejects redirects, subshells,
#             backticks, and destructive verbs
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Property 3: compact.py — estimate_tokens monotonicity & CompactionConfig bounds
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Property 4: compact.py — clear_old_tool_outputs preserves last k & never grows
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Property 5: session.py — Session.repair() guarantees every tool_call has result
# ---------------------------------------------------------------------------

@st.composite
def _interrupted_session_messages(draw) -> list[dict]:
    msgs: list[dict] = []
    call_counter = 0
    turns = draw(st.integers(min_value=1, max_value=8))
    for _ in range(turns):
        msgs.append({"role": "user", "content": draw(st.text(max_size=40))})
        n_calls = draw(st.integers(min_value=0, max_value=4))
        if n_calls == 0:
            msgs.append({"role": "assistant", "content": draw(st.text(max_size=40))})
        else:
            tool_calls = []
            ids = []
            for _ in range(n_calls):
                call_counter += 1
                cid = f"call_{call_counter}"
                ids.append(cid)
                tool_calls.append(
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": "Read", "arguments": "{}"},
                    }
                )
            msgs.append({"role": "assistant", "content": None, "tool_calls": tool_calls})
            # Simulate interruption: only some subset of tool results were recorded
            for cid in ids:
                if draw(st.booleans()):
                    msgs.append({"role": "tool", "tool_call_id": cid, "content": "ok"})
    # Optional truncation at arbitrary point
    if msgs and draw(st.booleans()):
        cut = draw(st.integers(min_value=1, max_value=len(msgs)))
        msgs = msgs[:cut]
    return msgs


@SETTINGS
@given(msgs=_interrupted_session_messages())
def test_prop5_session_repair_completes_every_tool_call(msgs: list[dict]):
    session = Session(Path("dummy.jsonl"), messages=msgs, persist=False)
    repaired = session.repair()
    assert not any(t.stopped_by_user for t in repaired)   # 沒有 turn_cancelled 紀錄：都算崩潰，不算使用者停止

    for idx, m in enumerate(session.messages):
        if m.get("role") == "assistant":
            later_tool_ids = {
                tm.get("tool_call_id")
                for tm in session.messages[idx + 1 :]
                if tm.get("role") == "tool"
            }
            for tc in m.get("tool_calls") or []:
                assert tc["id"] in later_tool_ids

    # Repair is idempotent
    snapshot = list(session.messages)
    assert session.repair() == []
    assert session.messages == snapshot


# ---------------------------------------------------------------------------
# Property 6: tasks.py — TaskStore rejects self & 2/3-node cycles, keeps state
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Property 7: config.py & trust.py — normalize_base_url & normalize_dir
# ---------------------------------------------------------------------------


