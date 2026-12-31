"""Tests for Wave 3A: stable Session.model_messages(), token memo reuse, and O(M) compaction loops."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.context import compact, precompute
from penna.context.compact import (
    MessageTokenMemo,
    estimate_text,
    estimate_tokens,
    fit_tool_results,
    progressive_hard_truncate,
)
from penna.context.precompute import Sidecar, join_user_messages, prefix_hash
from penna.context.session import Session
from penna.model.dialect import WindowFact
from penna.runtime.core import compaction
from penna.runtime.core.compaction import Tokens
from penna.runtime.core.loop import TurnRunner, suspected_engine_truncation_notice
from penna.trace.recorder import Trace
from penna.utils import events as ev
from tests.agent_factory import make_agent


def test_model_messages_preserves_identity_and_tracks_prefix_epoch(tmp_path: Path) -> None:
    session = Session.create(tmp_path, persist=True)
    big_args = json.dumps({"content": "x" * 6000})
    m0: dict[str, object] = {"role": "user", "content": "hello"}
    m1: dict[str, object] = {
        "role": "assistant",
        "content": None,
        "_thinking": "internal thought",
        "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "Write", "arguments": big_args}},
        ],
    }
    m2: dict[str, object] = {"role": "tool", "tool_call_id": "c1", "content": "ok"}

    session.append(m0)
    session.append(m1)
    v1 = session.model_messages()
    assert len(v1) == 2
    assert "_thinking" not in v1[1]
    epoch0 = session.prefix_epoch

    # Mutating the returned list container does not affect cached sanitized view.
    v1.pop()
    assert len(session.model_messages()) == 2

    # Appending preserves object identity for unchanged messages and does not bump prefix_epoch.
    session.append(m2)
    v2 = session.model_messages()
    assert len(v2) == 3
    assert v2[0] is v1[0]
    assert v2[1] is session.model_messages()[1]
    assert session.prefix_epoch == epoch0

    # Tail-merge replace preserves shared prefix identity and bumps prefix_epoch.
    session.append({"role": "user", "content": "first"})
    v3 = session.model_messages()
    merged: dict[str, object] = {"role": "user", "content": "first\n\nsecond"}
    session.replace([*session.messages[:-1], merged])
    v4 = session.model_messages()
    assert session.prefix_epoch == epoch0 + 1
    assert v4[0] is v3[0]
    assert v4[1] is v3[1]
    assert v4[2] is v3[2]
    assert v4[3] is not v3[3]
    assert v4[3]["content"] == "first\n\nsecond"

    # clear_outputs updates only the modified index and bumps prefix_epoch.
    epoch_before_clear = session.prefix_epoch
    session.clear_outputs([{"index": 2, "tool_call_id": "c1", "content": "[cleared]"}])
    v5 = session.model_messages()
    assert session.prefix_epoch == epoch_before_clear + 1
    assert v5[0] is v4[0]
    assert v5[1] is v4[1]
    assert v5[2] is not v4[2]
    assert v5[2]["content"] == "[cleared]"
    assert v5[3] is v4[3]

    # rewind preserves prefix identity before cut_at and bumps prefix_epoch.
    epoch_before_rewind = session.prefix_epoch
    session.rewind(3)
    v6 = session.model_messages()
    assert len(v6) == 3
    assert session.prefix_epoch == epoch_before_rewind + 1
    assert v6[0] is v5[0]
    assert v6[1] is v5[1]
    assert v6[2] is v5[2]

    # Full replace with new dicts invalidates identity and bumps prefix_epoch.
    epoch_before_full = session.prefix_epoch
    session.replace([{"role": "user", "content": "summary"}])
    v7 = session.model_messages()
    assert session.prefix_epoch == epoch_before_full + 1
    assert len(v7) == 1
    assert v7[0] is not v6[0]
    assert v7[0]["content"] == "summary"

    # Unchanged reload_from_disk preserves cached view and prefix_epoch; external disk change bumps prefix_epoch.
    epoch_before_reload = session.prefix_epoch
    session.reload_from_disk()
    v8_same = session.model_messages()
    assert session.prefix_epoch == epoch_before_reload
    assert v8_same == v7
    assert v8_same[0] is v7[0]

    other = Session.load(tmp_path, session.id)
    try:
        other.append({"role": "assistant", "content": "external reply"})
    finally:
        other.close()
    session.reload_from_disk()
    v8 = session.model_messages()
    assert session.prefix_epoch == epoch_before_reload + 1
    assert len(v8) == 2
    assert v8[-1]["content"] == "external reply"
    # Direct same-length list reassignment is detected via list identity check.
    epoch_before_reassign = session.prefix_epoch
    session.messages = [{"role": "user", "content": "reassigned"}, {"role": "assistant", "content": "reassigned-2"}]
    v9 = session.model_messages()
    assert session.prefix_epoch == epoch_before_reassign + 1
    assert v9 == [{"role": "user", "content": "reassigned"}, {"role": "assistant", "content": "reassigned-2"}]
    assert v9[0] is not v8[0]


def test_message_token_memo_hits_on_session_model_messages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Session.create(tmp_path, persist=False)
    for i in range(40):
        session.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " * 20})

    memo = MessageTokenMemo()
    orig_est = compact._estimate_message
    calls = 0

    def counting_est(message: dict[str, object]) -> int:
        nonlocal calls
        calls += 1
        return orig_est(message)

    monkeypatch.setattr(compact, "_estimate_message", counting_est)

    v1 = session.model_messages()
    first_total = memo.total(v1)
    assert calls == 40
    assert first_total == estimate_tokens(v1)

    # Re-calling after append estimates only the newly appended message.
    calls = 0
    session.append({"role": "user", "content": "brand new turn"})
    v2 = session.model_messages()
    second_total = memo.total(v2)
    assert calls == 1
    assert second_total == estimate_tokens(v2)


def test_sidecar_is_stale_for_uses_prefix_epoch_fast_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = Session.create(tmp_path, persist=False)
    for i in range(4):
        session.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"msg {i}"})

    view = session.model_messages()
    snap = 2
    sc = Sidecar(
        snap,
        prefix_hash(view, snap),
        "sys",
        prefix_epoch=session.prefix_epoch,
        prefix_refs=tuple(view[:snap]),
    )

    hash_calls = 0
    orig_prefix_hash = precompute.prefix_hash

    def counting_hash(messages: list[dict[str, object]], end: int) -> str:
        nonlocal hash_calls
        hash_calls += 1
        return orig_prefix_hash(messages, end)

    monkeypatch.setattr(precompute, "prefix_hash", counting_hash)

    # Append after snapshot: prefix_epoch unchanged -> O(1) hit, zero prefix_hash calls.
    session.append({"role": "user", "content": "msg 4"})
    assert not sc.is_stale_for(session.model_messages(), prefix_epoch=session.prefix_epoch)
    assert hash_calls == 0

    # Tail-merge after snapshot: epoch bumps, but prefix_refs still match by identity -> zero prefix_hash calls.
    merged: dict[str, object] = {"role": "user", "content": "msg 4\n\nnote"}
    session.replace([*session.messages[:-1], merged])
    assert not sc.is_stale_for(session.model_messages(), prefix_epoch=session.prefix_epoch)
    assert hash_calls == 0

    # Next turn uses refreshed epoch again -> zero prefix_hash calls.
    session.append({"role": "assistant", "content": "msg 5"})
    assert not sc.is_stale_for(session.model_messages(), prefix_epoch=session.prefix_epoch)
    assert hash_calls == 0

    # Mutating before snapshot invalidates sidecar.
    new_msgs = list(session.messages)
    new_msgs[0] = {"role": "user", "content": "changed"}
    session.replace(new_msgs)
    assert sc.is_stale_for(session.model_messages(), prefix_epoch=session.prefix_epoch)
    assert hash_calls == 1


def test_trace_messages_reuses_unchanged_prefix_via_identity(tmp_path: Path) -> None:
    session = Session.create(tmp_path, persist=False)
    for i in range(5):
        session.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"hello {i}"})

    tr = Trace(tmp_path / "trace")
    try:
        v1 = session.model_messages()
        shas1 = tr.messages(v1, owner="lead")
        assert len(shas1) == 5

        # Calling with identical view returns exact same SHAs without growing/replacing cache entries.
        prev_entries, _ = tr._last_messages["lead"]
        shas2 = tr.messages(session.model_messages(), owner="lead")
        assert shas2 == shas1
        assert tr._last_messages["lead"][0] is prev_entries

        # Appending preserves prefix SHAs and only adds the new entry.
        session.append({"role": "assistant", "content": "hello 5"})
        shas3 = tr.messages(session.model_messages(), owner="lead")
        assert len(shas3) == 6
        assert shas3[:5] == shas1

        # Freshly created equal dicts still match via fallback equality and yield identical SHAs.
        copied = [dict(m) for m in session.model_messages()]
        shas4 = tr.messages(copied, owner="lead")
        assert shas4 == shas3
    finally:
        tr.close(timeout=2.0)


def test_turn_runner_reuses_tokens_cache_and_resets_per_request_state(tmp_path: Path) -> None:
    agent = make_agent(tmp_path, model=None)
    r1 = TurnRunner(agent, "first")
    r1.tokens.summary_failures = 3
    r1.tokens.auto_compact_disabled = True
    r1.tokens.next_compact_at = 9999
    r1.tokens.report(500, 2)
    agent.scope.session.append({"role": "user", "content": "hello world"})
    assert r1.tokens.current("sys", agent.scope.session.model_messages()) > 0
    memo_entries_before = len(r1.tokens._messages._entries)
    assert memo_entries_before == 1

    r2 = TurnRunner(agent, "second")
    assert r2.tokens is r1.tokens
    assert r2.tokens.summary_failures == 0
    assert r2.tokens.auto_compact_disabled is False
    assert r2.tokens.next_compact_at == 0
    assert r2.tokens.reported == 0
    assert len(r2.tokens._messages._entries) == memo_entries_before

    # adopt_session drops the previous session's Tokens cache.
    agent.adopt_session(Session.create(tmp_path, persist=False))
    r3 = TurnRunner(agent, "after switch")
    assert r3.tokens is not r1.tokens


def test_suspected_engine_truncation_notice_caches_schemas_and_matches_exact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _EngineModel:
        base_url = "http://127.0.0.1:8080/v1"
        name = "local-m"
        window = WindowFact(tokens=200, source="engine", engine_tokens=200, setting_tokens=None)

    agent = make_agent(tmp_path, model=None)
    session = agent.scope.session
    for i in range(10):
        session.append({"role": "user" if i % 2 == 0 else "assistant", "content": "word " * 12})

    messages: list[dict[str, object]] = [{"role": "system", "content": "sys prompt"}, *session.model_messages()]
    schemas: list[dict[str, object]] = [
        {"type": "function", "function": {"name": "Read", "parameters": {"type": "object"}}},
    ]
    tokens = Tokens()
    expected_sent = estimate_tokens(messages) + estimate_text(json.dumps(schemas, ensure_ascii=False))

    dumps_calls = 0
    orig_dumps = compaction.json.dumps

    def counting_dumps(obj: object, *, ensure_ascii: bool = True) -> str:
        nonlocal dumps_calls
        dumps_calls += 1
        return orig_dumps(obj, ensure_ascii=ensure_ascii)

    monkeypatch.setattr(compaction.json, "dumps", counting_dumps)

    assert tokens.total_with_schemas(messages, schemas) == expected_sent
    assert dumps_calls == 1

    # suspected_engine_truncation_notice reuses cached schema tokens without calling json.dumps again.
    usage = ev.Usage(prompt_tokens=100, completion_tokens=10, total_tokens=110)
    notice = suspected_engine_truncation_notice(agent, _EngineModel(), messages, schemas, usage, tokens=tokens)
    assert notice is not None
    assert str(expected_sent) in notice.text
    assert dumps_calls == 1

    # Calling with a fresh copy of identical schemas hits cache without re-running json.dumps.
    schemas_copy = json.loads(orig_dumps(schemas))
    assert tokens.schema_tokens(schemas_copy) == estimate_text(orig_dumps(schemas, ensure_ascii=False))
    assert dumps_calls == 1


def test_compaction_running_sums_match_exact_without_om2_loops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. fit_tool_results: only calls estimate_tokens once (for tail_total), not per iteration.
    msgs_fit: list[dict[str, object]] = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": f"c{i}", "type": "function", "function": {"name": "Bash", "arguments": "{}"}}
                for i in range(6)
            ],
        },
        *[
            {"role": "tool", "tool_call_id": f"c{i}", "content": "alpha beta " * 400}
            for i in range(6)
        ],
    ]
    est_calls = 0
    orig_est = compact.estimate_tokens

    def counting_est(messages: list[dict[str, object]]) -> int:
        nonlocal est_calls
        est_calls += 1
        return orig_est(messages)

    monkeypatch.setattr(compact, "estimate_tokens", counting_est)
    shortened = fit_tool_results(msgs_fit, max_tokens=600)
    assert shortened
    assert est_calls == 1
    assert orig_est(msgs_fit[1:]) <= 600

    # 2. progressive_hard_truncate: uses per-message running sum (0 estimate_tokens calls).
    msgs_trunc: list[dict[str, object]] = [
        {"role": "user", "content": "start"},
        *[
            {"role": "tool", "tool_call_id": f"t{i}", "content": f"line {i} " * 500}
            for i in range(8)
        ],
    ]
    est_calls = 0
    out, count = progressive_hard_truncate(msgs_trunc, target_tokens=800)
    assert count > 0
    assert est_calls == 0
    assert orig_est(out) <= 800

    # 3. join_user_messages: matches naive estimate_text(render()) <= budget behavior identically.
    old = "\n".join(f"<user-message>\nold message {i} {'z' * 260}\n</user-message>" for i in range(6))
    new = "<user-message>\nnewest message kept whole\n</user-message>"
    text_calls = 0
    orig_text = precompute.estimate_text

    def counting_text(text: str) -> int:
        nonlocal text_calls
        text_calls += 1
        return orig_text(text)

    monkeypatch.setattr(precompute, "estimate_text", counting_text)
    joined = join_user_messages(old, new, budget=320)
    assert text_calls == 0
    assert "newest message kept whole" in joined
    assert precompute.SHORTENED_NOTE in joined

    # Exact parity with naive estimate_text(render()) <= budget loop.
    items = [*precompute._items(old), *precompute._items(new)]

    def render() -> str:
        return "\n".join(f"<{precompute.USER_MESSAGE_TAG}>\n{item}\n</{precompute.USER_MESSAGE_TAG}>" for item in items)

    for n in range(len(items) - 1):
        if orig_text(render()) <= 320:
            break
        items[n] = precompute._shorten(items[n])
    assert joined == render()
