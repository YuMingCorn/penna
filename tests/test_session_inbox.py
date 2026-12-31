"""Unit tests for Wave 1: config defaults, inbox events, lock separation, controller gate, and Session Inbox WAL."""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from pathlib import Path

import pytest

from penna.config.defaults import (
    CONSTANTS,
    int_constant,
    set_constant_overrides,
    without_overrides,
)
from penna.context.session import (
    BUNDLE_TURN_LOCK_NAME,
    DURABLE_KINDS,
    INBOX_WAL_KINDS,
    LIFECYCLE_KINDS,
    PROCESS_ID,
    InboxBackpressureError,
    Session,
    SessionControllerError,
    SessionLayout,
    _is_session_lock_held,
    agent_turn_lock,
    delete_session_data,
    ensure_lead_controller_writable,
    lead_wal_path_for,
    list_session_layouts,
    session_turn_lock,
    sessions_dir,
    verify_lead_controller,
)
from penna.context.session_controller import takeover_controller
from penna.context.session_inbox import InboxItem, SessionInboxState, match_steer_seqs
from penna.tools.archive import extract_archive_turns
from penna.utils.attachments import FileAttachment, ImageAttachment
from penna.utils.events import (
    BarrierRegistered,
    BarrierResolved,
    InboxUpdated,
    SteeringInjected,
    SubagentIdle,
    SubagentQuestion,
)
from penna.web.projects import _scan_one_session_stat

_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _make_png_attachment(name: str = "dot.png") -> ImageAttachment:
    raw = base64.b64decode(_TINY_PNG_B64)
    return ImageAttachment(
        media_type="image/png",
        data_b64=_TINY_PNG_B64,
        path="",
        byte_size=len(raw),
        width=1,
        height=1,
        name=name,
    )


def _make_text_attachment(name: str = "notes.txt", text: str = "hello inbox claim-check") -> FileAttachment:
    raw = text.encode("utf-8")
    return FileAttachment(
        name=name,
        path=f"/tmp/{name}",
        media_type="text/plain",
        byte_size=len(raw),
        kind="text",
        inline_text=text,
    )


def _make_workspace_ref(name: str = "spec.md", path: str = "/repo/spec.md") -> FileAttachment:
    return FileAttachment(
        name=name,
        path=path,
        media_type="text/markdown",
        byte_size=123,
        kind="workspace_ref",
    )


def test_concurrency_defaults_registered() -> None:
    with without_overrides():
        assert int_constant("MAX_SUBAGENT_WAKES") == 6
        assert int_constant("MAX_SUBAGENT_HOPS") == 12
        assert int_constant("MAX_INBOX_ITEMS") == 64

    for name, expected_min, expected_max in (
        ("MAX_SUBAGENT_WAKES", 1, 100),
        ("MAX_SUBAGENT_HOPS", 1, 200),
        ("MAX_INBOX_ITEMS", 1, 1_024),
    ):
        spec = CONSTANTS[name]
        assert spec.group == "concurrency"
        assert spec.minimum == expected_min
        assert spec.maximum == expected_max

    set_constant_overrides({"MAX_INBOX_ITEMS": 3})
    try:
        assert int_constant("MAX_INBOX_ITEMS") == 3
    finally:
        set_constant_overrides({})


def test_new_events_and_steering_preserved() -> None:
    steer = SteeringInjected(text="ping", turn=2)
    assert steer.type == "steering_injected"
    assert steer.is_delta is False

    upd = InboxUpdated(pending_count=3, action="enqueued", seq=4, item_id="abc", target_agent="lead")
    assert upd.type == "inbox_updated"
    assert upd.is_delta is True
    assert upd.to_dict()["pending_count"] == 3

    idle = SubagentIdle(name="worker", reason="question", turns=2, wake_count=1, worktree_id="wt1", summary="paused")
    assert idle.type == "subagent_idle"
    assert idle.reason == "question"

    q = SubagentQuestion(name="worker", question="Which branch?", question_id="q1", task_id="t1")
    assert q.type == "subagent_question"
    assert q.question_id == "q1"

    reg = BarrierRegistered(barrier_id="b1", targets=("a", "b"), pending=("a", "b"))
    assert reg.type == "barrier_registered"
    assert reg.pending == ("a", "b")

    res = BarrierResolved(barrier_id="b1", targets=("a", "b"), summary="all done", cancelled=False)
    assert res.type == "barrier_resolved"
    assert res.cancelled is False


def test_session_layout_turn_lock_paths_and_delete(tmp_path: Path) -> None:
    root = tmp_path / "sessions"
    root.mkdir()

    bundle = SessionLayout.for_new_bundle(root, "sess-b1")
    assert bundle.turn_lock_path == root / "sess-b1" / BUNDLE_TURN_LOCK_NAME
    assert bundle.lock_path == root / "sess-b1" / "session.lock"
    assert bundle.turn_lock_path != bundle.lock_path

    bundle.wal_path.parent.mkdir(parents=True, exist_ok=True)
    bundle.wal_path.write_text("", encoding="utf-8")
    bundle.lock_path.write_text("", encoding="utf-8")
    bundle.turn_lock_path.write_text("", encoding="utf-8")

    b_sub = SessionLayout.for_bundle_subagent(bundle, "worker1")
    assert b_sub.turn_lock_path == bundle.subagents_dir / "worker1.turn.lock"
    b_sub.wal_path.parent.mkdir(parents=True, exist_ok=True)
    b_sub.wal_path.write_text("", encoding="utf-8")
    b_sub.turn_lock_path.write_text("", encoding="utf-8")

    assert SessionLayout.from_wal_path(bundle.wal_path).turn_lock_path == bundle.turn_lock_path
    assert SessionLayout.from_wal_path(b_sub.wal_path).turn_lock_path == b_sub.turn_lock_path

    leg_wal = root / "legacy1.jsonl"
    leg_wal.write_text("", encoding="utf-8")
    leg_turn_lock = root / "legacy1.turn.lock"
    leg_turn_lock.write_text("", encoding="utf-8")
    leg_sub_wal = root / "legacy1.worker.jsonl"
    leg_sub_wal.write_text("", encoding="utf-8")
    leg_sub_turn_lock = root / "legacy1.worker.turn.lock"
    leg_sub_turn_lock.write_text("", encoding="utf-8")

    leg = SessionLayout.from_wal_path(leg_wal)
    leg_sub = SessionLayout.from_wal_path(leg_sub_wal)
    assert leg.turn_lock_path == leg_turn_lock
    assert leg_sub.turn_lock_path == leg_sub_turn_lock

    listed = {item.session_id: item for item in list_session_layouts(root)}
    assert listed["sess-b1"].turn_lock_path == bundle.turn_lock_path
    assert listed["legacy1"].turn_lock_path == leg_turn_lock

    assert delete_session_data(root, "sess-b1") is True
    assert not bundle.bundle_dir.exists() if bundle.bundle_dir is not None else False

    assert delete_session_data(root, "legacy1") is True
    assert not leg_wal.exists()
    assert not leg_turn_lock.exists()
    assert not leg_sub_wal.exists()
    assert not leg_sub_turn_lock.exists()


@pytest.mark.asyncio
async def test_long_short_lock_separation_keeps_async_wal_and_concurrent_enqueue_live(tmp_path: Path) -> None:
    s = Session.create(tmp_path, persist=True)
    try:
        s.append({"role": "user", "content": "init"})
        assert s.path.is_file()

        errors: list[Exception] = []
        enqueued_items: list[InboxItem] = []

        with session_turn_lock(s.path, timeout_s=5.0):
            assert _is_session_lock_held(s.path) is False
            s.append({"role": "assistant", "content": "during-turn"})
            assert s.persist is True

            def _bg_enqueue() -> None:
                try:
                    other = Session.load(tmp_path, s.id)
                    try:
                        enqueued_items.append(other.enqueue_inbox("queued while turn running"))
                    finally:
                        other.close()
                except Exception as exc:
                    errors.append(exc)

            worker = threading.Thread(target=_bg_enqueue)
            worker.start()
            worker.join(timeout=5.0)
            assert not worker.is_alive()
            assert s.flush(timeout=2.0) is True
            assert s.persist is True

        assert errors == []
        assert len(enqueued_items) == 1
        assert enqueued_items[0].seq == 1

        order: list[str] = []

        async def _hold(label: str) -> None:
            async with agent_turn_lock(s.path):
                order.append(f"start-{label}")
                await asyncio.sleep(0.03)
                order.append(f"end-{label}")

        await asyncio.gather(_hold("a"), _hold("b"))
        assert order in (
            ["start-a", "end-a", "start-b", "end-b"],
            ["start-b", "end-b", "start-a", "end-a"],
        )
    finally:
        s.close()


def test_controller_takeover_and_subagent_write_gate(tmp_path: Path) -> None:
    lead = Session.create(tmp_path, persist=True)
    lead.append({"role": "user", "content": "lead start"})
    cli_res = lead.acquire_controller("cli")
    assert cli_res.acquired is True
    assert cli_res.lease is not None

    sub_layout = SessionLayout.for_bundle_subagent(lead.layout, "worker")
    sub = Session(
        sub_layout.wal_path,
        persist=True,
        workdir=tmp_path,
        layout=sub_layout,
        lead_wal_path=lead.path,
        lead_controller_lease_id=cli_res.lease.lease_id,
    )
    try:
        assert lead_wal_path_for(sub_layout) == lead.path
        assert lead_wal_path_for(lead.layout) == lead.path
        leg_sub_wal = sessions_dir(tmp_path) / "parent1.child.jsonl"
        assert lead_wal_path_for(leg_sub_wal) == sessions_dir(tmp_path) / "parent1.jsonl"

        ok, holder = verify_lead_controller(sub.layout, cli_res.lease.lease_id)
        assert ok is True
        assert holder is not None and holder.lease_id == cli_res.lease.lease_id
        ensure_lead_controller_writable(sub.layout, cli_res.lease.lease_id)
        sub.append({"role": "user", "content": "task prompt"})
        sub.enqueue_inbox("lead nudge", source="lead", sender="lead")
        sub.flush()

        with session_turn_lock(lead.path, timeout_s=5.0):
            new_lease = takeover_controller(lead.layout, "web")
        assert new_lease.lease_id != cli_res.lease.lease_id

        ok2, holder2 = verify_lead_controller(sub.layout, cli_res.lease.lease_id)
        assert ok2 is False
        assert holder2 is not None and holder2.lease_id == new_lease.lease_id

        with pytest.raises(SessionControllerError):
            ensure_lead_controller_writable(sub.layout, cli_res.lease.lease_id)

        with pytest.raises(SessionControllerError):
            sub.enqueue_inbox("stale write", source="lead", sender="lead")
        assert sub._controller_displaced is True
        assert sub.persist is False

        with pytest.raises(SessionControllerError):
            sub.append({"role": "assistant", "content": "should not persist"})

        assert sub._write_batch_locked([{"kind": "message", "message": {"role": "user", "content": "ghost"}}]) is False
        raw = sub.path.read_text(encoding="utf-8")
        assert "ghost" not in raw
        assert "should not persist" not in raw
        assert "stale write" not in raw
    finally:
        sub.close()
        lead.close()


def test_inbox_wal_replay_offsets_recovery_and_no_false_cutoff(tmp_path: Path) -> None:
    assert {"inbox_enqueued", "inbox_cancelled", "subagent_idle", "agent_tombstone"} <= DURABLE_KINDS
    assert "subagent_idle" in LIFECYCLE_KINDS
    assert "agent_tombstone" in INBOX_WAL_KINDS

    s = Session.create(tmp_path, persist=True)
    sid = s.id
    s.append({"role": "user", "content": "first"})
    s.append({"role": "assistant", "content": "done"})
    s.log("event", event={"type": "done", "stop_reason": "end_turn"})

    i1 = s.enqueue_inbox("one")
    i2 = s.enqueue_inbox("two")
    i3 = s.enqueue_inbox("three")
    assert [i.seq for i in (i1, i2, i3)] == [1, 2, 3]
    assert len(s.messages) == 2

    claimed1 = s.claim_inbox_next_followup()
    assert claimed1 is not None and claimed1.seq == 1
    assert s.ack_inbox([2]) == 1
    assert s.inbox_committed_offset == 0
    s.close()

    loaded = Session.load(tmp_path, sid)
    try:
        assert loaded.recovery.cut_off is False
        assert loaded.recovery.crashed is False
        assert [item.seq for item in loaded.recovery.recovered_inbox] == [1, 3]
        assert any("2 則" in note for note in loaded.recovery.notices())
        assert len(loaded.messages) == 2

        released = loaded.release_inbox([1])
        assert [item.seq for item in released] == [1]
        assert released[0].state == "pending"
        assert loaded.ack_inbox([1]) == 1
        assert loaded.inbox_committed_offset == 2

        cancelled = loaded.cancel_inbox([3], reason="user_cancel")
        assert [item.seq for item in cancelled] == [3]
        assert cancelled[0].state == "cancelled"
        assert loaded.inbox_committed_offset == 3
        assert loaded.pending_inbox() == ()
    finally:
        loaded.close()


def test_subagent_idle_prevents_false_orphan_and_tombstone_is_irreversible(tmp_path: Path) -> None:
    lead = Session.create(tmp_path, persist=True)
    sid = lead.id
    sub_layout = SessionLayout.for_bundle_subagent(lead.layout, "helper")
    sub_layout.wal_path.parent.mkdir(parents=True, exist_ok=True)
    prior_proc = "999999-deadbeef"
    assert prior_proc != PROCESS_ID
    lines = [
        json.dumps({"kind": "subagent_started", "proc": prior_proc, "name": "helper", "background": False}),
        json.dumps({"kind": "subagent_idle", "proc": prior_proc, "name": "helper", "reason": "question"}),
    ]
    sub_layout.wal_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    lead.append({"role": "user", "content": "hi"})
    lead.log("event", event={"type": "done", "stop_reason": "end_turn"})
    lead.close()

    reloaded = Session.load(tmp_path, sid)
    try:
        assert reloaded.recovery.orphans == ()
        assert reloaded.recovery.crashed is False
    finally:
        reloaded.close()

    sub = Session.load(tmp_path, sid)
    try:
        sub.record_tombstone(state="cancelled", reason="user stop")
        assert sub.is_tombstoned is True
        assert sub.tombstone is not None and sub.tombstone.state == "cancelled"
        sub.record_tombstone(state="stopped", reason="later")
        assert sub.tombstone.state == "cancelled"
        with pytest.raises(RuntimeError, match="tombstoned"):
            sub.enqueue_inbox("zombie wake")
    finally:
        sub.close()


def test_rewind_invalidates_inbox_and_reload_preserves_state_without_epoch_bump(tmp_path: Path) -> None:
    s = Session.create(tmp_path, persist=True)
    try:
        s.append({"role": "user", "content": "turn 1"})
        s.append({"role": "assistant", "content": "reply 1"})
        s.record_user_shell("<user-shell-command>echo ok</user-shell-command>")
        s.enqueue_inbox("pending on old branch")
        assert len(s.pending_inbox()) == 1

        epoch_before = s.prefix_epoch
        s.reload_from_disk()
        assert s.prefix_epoch == epoch_before
        assert [i.text for i in s.pending_inbox()] == ["pending on old branch"]
        assert s._pending_user_shell == ["<user-shell-command>echo ok</user-shell-command>"]

        other = Session.load(tmp_path, s.id)
        try:
            other.append({"role": "user", "content": "turn 2"})
        finally:
            other.close()
        s.reload_from_disk()
        assert s.prefix_epoch == epoch_before + 1
        assert len(s.messages) == 3

        s.enqueue_inbox("will be invalidated")
        assert len(s.pending_inbox()) == 2
        s.rewind(1)
        assert s.pending_inbox() == ()
        assert s.inbox_committed_offset == 2
    finally:
        s.close()


def test_head_of_line_steer_dedup_backpressure_and_attachments(tmp_path: Path) -> None:
    s = Session.create(tmp_path, persist=True)
    sid = s.id
    try:
        first = s.enqueue_inbox("steer A", optimistic_id="opt-1")
        dup = s.enqueue_inbox("steer A duplicate", optimistic_id="opt-1")
        assert dup.seq == first.seq
        assert dup.item_id == first.item_id

        second = s.enqueue_inbox("steer B")
        third = s.enqueue_inbox(
            "with image + text + ref",
            attachments=(_make_png_attachment(), _make_text_attachment(), _make_workspace_ref()),
        )
        fourth = s.enqueue_inbox("plain after attachment")
        fifth = s.enqueue_inbox("with workspace path", workspace_paths=("src/a.py",))

        with pytest.raises(InboxBackpressureError) as exc_info:
            s.enqueue_inbox("overflow", max_items=5)
        assert exc_info.value.pending == 5
        assert exc_info.value.limit == 5

        partial = s.claim_inbox_head_steer(stop_before_seq=second.seq)
        assert [i.seq for i in partial] == [first.seq]
        s.release_inbox([first.seq])

        batch = s.claim_inbox_head_steer()
        assert [i.seq for i in batch] == [first.seq, second.seq]
        s.ack_inbox([i.seq for i in batch])

        assert s.claim_inbox_head_steer() == ()

        fup = s.claim_inbox_next_followup()
        assert fup is not None and fup.seq == third.seq
        s.close()

        reloaded = Session.load(tmp_path, sid)
        try:
            recovered_map = {item.seq: item for item in reloaded.recovery.recovered_inbox}
            assert third.seq in recovered_map
            hydrated = reloaded.hydrate_inbox_attachments(recovered_map[third.seq])
            assert len(hydrated) == 3
            assert isinstance(hydrated[0], ImageAttachment)
            assert hydrated[0].name == "dot.png"
            assert isinstance(hydrated[1], FileAttachment)
            assert hydrated[1].kind == "text"
            assert hydrated[1].inline_text == "hello inbox claim-check"
            assert isinstance(hydrated[2], FileAttachment)
            assert hydrated[2].kind == "workspace_ref"
            assert hydrated[2].path == "/repo/spec.md"

            cancelled = reloaded.cancel_inbox(include_recovered=True)
            assert [i.seq for i in cancelled] == [third.seq, fourth.seq, fifth.seq]
        finally:
            reloaded.close()
    finally:
        s.close()


def test_archive_and_web_summary_scanner_skip_inbox_records(tmp_path: Path) -> None:
    s = Session.create(tmp_path, persist=True)
    s.append({"role": "user", "content": "real user prompt"})
    s.append({"role": "assistant", "content": "real reply"})
    s.enqueue_inbox("queued message should not appear in message count")
    s.record_subagent_idle("worker", reason="turn_complete", turns=1, wake_count=0)
    s.record_tombstone(state="stopped", reason="done")
    s.flush()
    wal_path = s.path
    sid = s.id
    s.close()

    records = [json.loads(line) for line in wal_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    turns, epochs = extract_archive_turns(records)
    assert epochs == 1
    assert len(turns) == 1
    assert [m.role for m in turns[0].messages] == ["user", "assistant"]

    st = wal_path.stat()
    summary = _scan_one_session_stat(
        "proj1",
        sid,
        str(wal_path),
        st.st_mtime_ns,
        time.time(),
        st.st_size,
        wal_path=wal_path,
    )
    assert summary is not None
    assert summary.title == "real user prompt"
    assert summary.message_count == 2


def test_inbox_reducer_unit_idempotency() -> None:
    state = SessionInboxState()
    state.apply_record("inbox_enqueued", {"item": {"seq": 1, "item_id": "a", "text": "hi", "optimistic_id": "o1"}})
    state.apply_record("inbox_enqueued", {"item": {"seq": 1, "item_id": "a", "text": "dup", "optimistic_id": "o1"}})
    assert len(state.items) == 1
    assert state.items[1].text == "hi"
    state.apply_record("inbox_claimed", {"seqs": [1]})
    assert state.claimed_items()[0].seq == 1
    state.apply_record("inbox_released", {"seq": 1})
    assert state.pending_items()[0].seq == 1
    state.apply_record("inbox_acked", {"seqs": [1]})
    assert state.committed_offset == 1
    state.apply_record("inbox_claimed", {"seqs": [1]})
    assert state.items[1].state == "acked"


def test_session_load_quarantines_recovered_inbox_until_dismissed(tmp_path: Path) -> None:
    s = Session.create(tmp_path, persist=True)
    sid = s.id
    s.enqueue_inbox("crash pending 1")
    s.enqueue_inbox("crash pending 2")
    s.close()

    loaded = Session.load(tmp_path, sid)
    try:
        assert [i.seq for i in loaded.recovery.recovered_inbox] == [1, 2]
        assert loaded.pending_inbox() == ()
        assert [i.seq for i in loaded.pending_inbox(include_recovered=True)] == [1, 2]
        assert loaded.claim_inbox_head_steer() == ()
        assert loaded.claim_inbox_next_followup() is None

        loaded.reload_from_disk()
        assert loaded.pending_inbox() == ()
        assert [i.seq for i in loaded.pending_inbox(include_recovered=True)] == [1, 2]

        fresh = loaded.enqueue_inbox("live item")
        assert [i.seq for i in loaded.pending_inbox()] == [fresh.seq]
        claimed_live = loaded.claim_inbox_next_followup()
        assert claimed_live is not None and claimed_live.seq == fresh.seq
        assert loaded.ack_inbox([fresh.seq]) == 1

        fresh2 = loaded.enqueue_inbox("live cancel me")
        cancelled_active = loaded.cancel_inbox(reason="active_only")
        assert [i.seq for i in cancelled_active] == [fresh2.seq]
        assert [i.seq for i in loaded.pending_inbox(include_recovered=True)] == [1, 2]

        dismissed = loaded.dismiss_recovered_inbox(reason="recovery_dismissed")
        assert [i.seq for i in dismissed] == [1, 2]
        assert all(i.state == "cancelled" for i in dismissed)
        assert loaded.pending_inbox(include_recovered=True) == ()
        assert loaded.dismiss_recovered_inbox() == []
    finally:
        loaded.close()

    reloaded = Session.load(tmp_path, sid)
    try:
        assert reloaded.recovery.recovered_inbox == ()
    finally:
        reloaded.close()


def test_synthetic_subagent_blocks_stripped_from_turn_points_and_archive(tmp_path: Path) -> None:
    blocks = (
        '<subagent-question from="w1" task_id="t1">need info</subagent-question>\n'
        '<barrier-resolved id="b1">done</barrier-resolved>\n'
        '<subagent-escalation from="w1" task_id="t1">cap hit</subagent-escalation>\n'
        '<lead-message>keep going</lead-message>\n'
    )
    s = Session.create(tmp_path, persist=True)
    try:
        s.append({"role": "user", "content": f"{blocks}actual prompt"})
        s.append_user_note(f"{blocks}user note")
        s.append({"role": "assistant", "content": "answer"})
        s.flush()
        assert s.user_turn_points() == [(0, "actual prompt user note")]
        wal_path = s.path
    finally:
        s.close()

    records = [json.loads(line) for line in wal_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    turns, _epochs = extract_archive_turns(records)
    assert len(turns) == 1
    assert "user note" in turns[0].messages[0].text
    note_only = [r for r in records if r.get("kind") == "append_user_note"]
    note_turns, _ = extract_archive_turns(note_only)
    assert len(note_turns) == 1
    assert note_turns[0].messages[0].text == "user note"
    for tag in ("subagent-question", "barrier-resolved", "subagent-escalation", "lead-message"):
        assert tag not in note_turns[0].messages[0].text


def test_durable_kinds_include_inbox_acked_and_released() -> None:
    assert {"inbox_enqueued", "inbox_acked", "inbox_released", "inbox_cancelled"} <= DURABLE_KINDS


def test_ce8_claimed_attachment_blocks_head_steer_overtaking(tmp_path: Path) -> None:
    s = Session.create(tmp_path, persist=True)
    try:
        att_item = s.enqueue_inbox("inspect image", attachments=(_make_png_attachment(),))
        plain_after = s.enqueue_inbox("plain after attachment")

        claimed_att = s.claim_inbox_next_followup()
        assert claimed_att is not None and claimed_att.seq == att_item.seq
        assert s.claim_inbox_head_steer() == ()

        s.ack_inbox([att_item.seq])
        steered = s.claim_inbox_head_steer()
        assert [i.seq for i in steered] == [plain_after.seq]
        s.ack_inbox([plain_after.seq])

        # Plain-text claimed item does NOT block subsequent plain-text steering.
        p1 = s.enqueue_inbox("plain 1")
        p2 = s.enqueue_inbox("plain 2")
        assert [i.seq for i in s.claim_inbox_head_steer(max_items=1)] == [p1.seq]
        assert [i.seq for i in s.claim_inbox_head_steer()] == [p2.seq]
        s.ack_inbox([p1.seq, p2.seq])

        # Pending plain-text BEFORE a claimed attachment is still claimed, while plain-text AFTER is blocked.
        pre = s.enqueue_inbox("before att")
        mid_att = s.enqueue_inbox("mid att", workspace_paths=("src/a.py",))
        post = s.enqueue_inbox("after att")
        s.claim_inbox_head_steer(max_items=1)
        s.release_inbox([pre.seq])
        # Simulate mid_att being claimed directly via WAL record.
        s._commit({"kind": "inbox_claimed", "seqs": [mid_att.seq], "committed_offset": s.inbox_committed_offset})
        claimed_prefix = s.claim_inbox_head_steer()
        assert [i.seq for i in claimed_prefix] == [pre.seq]
        assert post.seq not in [i.seq for i in claimed_prefix]
    finally:
        s.close()


def test_ce10_preview_committed_offset_bounded_by_last_seq() -> None:
    state = SessionInboxState()
    assert state.preview_committed_offset([1, 2, 3]) == 0
    assert state.preview_committed_offset([1]) <= state.last_seq

    state.apply_record("inbox_enqueued", {"item": {"seq": 1, "item_id": "a", "text": "one"}})
    state.apply_record("inbox_enqueued", {"item": {"seq": 2, "item_id": "b", "text": "two"}})
    assert state.preview_committed_offset([1, 2, 3, 4]) == 2
    assert state.preview_committed_offset([1, 2, 3, 4]) <= state.last_seq

    # Gap at seq 1 prevents advancing past missing seq even if target_seqs claims [1, 2].
    gapped = SessionInboxState()
    gapped.apply_record("inbox_enqueued", {"item": {"seq": 2, "item_id": "b", "text": "two"}})
    assert gapped.preview_committed_offset([1, 2]) == 0


def test_acquire_controller_idempotent_and_release_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from penna.context import session_controller as sc

    s = Session.create(tmp_path, persist=True)
    try:
        s.append({"role": "user", "content": "hi"})
        first = s.acquire_controller("cli")
        assert first.acquired is True and first.lease is not None
        assert s.controller_read_only is False

        second = s.acquire_controller("cli")
        assert second.acquired is True and second.lease is not None
        assert second.lease.lease_id == first.lease.lease_id
        assert s.controller_read_only is False
        assert s.persist is True

        real_release = sc.release_controller
        calls = 0

        def _flaky_release(target: object, lease_id: str, **kw: object) -> bool:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise OSError("transient lock error")
            return real_release(target, lease_id)  # type: ignore[arg-type]

        monkeypatch.setattr(sc, "release_controller", _flaky_release)
        with pytest.raises(OSError, match="transient lock error"):
            s.release_controller()
        assert s.controller_lease is not None
        assert s.controller_lease.lease_id == first.lease.lease_id

        assert s.release_controller() is True
        assert s.controller_lease is None
        assert s.release_controller() is False
    finally:
        s.close()


def test_dismiss_recovered_inbox_commits_before_clearing_quarantine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = Session.create(tmp_path, persist=True)
    sid = s.id
    s.enqueue_inbox("recovered 1")
    s.enqueue_inbox("recovered 2")
    s.close()

    loaded = Session.load(tmp_path, sid)
    try:
        assert [i.seq for i in loaded.recovery.recovered_inbox] == [1, 2]
        real_commit = loaded._commit
        fail_once = True

        def _flaky_commit(rec: dict[str, object]) -> None:
            nonlocal fail_once
            if fail_once:
                fail_once = False
                raise RuntimeError("transient commit error")
            real_commit(rec)

        monkeypatch.setattr(loaded, "_commit", _flaky_commit)
        with pytest.raises(RuntimeError, match="transient commit error"):
            loaded.dismiss_recovered_inbox()

        # Quarantine must still be intact so retry cancels both items.
        assert loaded._inbox._recovered_seqs == {1, 2}
        dismissed = loaded.dismiss_recovered_inbox()
        assert [i.seq for i in dismissed] == [1, 2]
        assert loaded._inbox._recovered_seqs == set()
        assert loaded.dismiss_recovered_inbox() == []
    finally:
        loaded.close()


def test_rewind_double_call_is_idempotent(tmp_path: Path) -> None:
    s = Session.create(tmp_path, persist=True)
    try:
        s.append({"role": "user", "content": "turn 1"})
        s.append({"role": "assistant", "content": "reply 1"})
        s.append({"role": "user", "content": "turn 2"})
        s.flush()

        prompt = s.rewind(2)
        assert prompt == "turn 2"
        epoch_after_first = s.rewind_epoch
        cuts_after_first = s.branch_cuts
        wal_lines_after_first = len(s.path.read_text(encoding="utf-8").splitlines())

        prompt2 = s.rewind(2)
        assert prompt2 == ""
        assert s.rewind_epoch == epoch_after_first
        assert s.branch_cuts == cuts_after_first
        assert len(s.path.read_text(encoding="utf-8").splitlines()) == wal_lines_after_first

        # If a pending inbox item exists at msg_index == len(messages), rewind still invalidates it.
        s.enqueue_inbox("queued after rewind")
        s.rewind(2)
        assert s.pending_inbox() == ()
        assert s.rewind_epoch == epoch_after_first + 1
    finally:
        s.close()


def test_cross_wal_reconciliation_clears_false_lead_orphan_and_catches_second_wake_crash(
    tmp_path: Path,
) -> None:
    prior_proc = "777777-deadbeef"
    assert prior_proc != PROCESS_ID

    # Case 1: Lead recorded bg_task_started, crashed before writing lead subagent_idle,
    # but child WAL already persisted subagent_idle for that task_id.
    lead1 = Session.create(tmp_path, persist=True)
    sid1 = lead1.id
    lead1.append({"role": "user", "content": "start worker"})
    lead1.append({"role": "assistant", "content": "spawned"})
    lead1.log("event", event={"type": "done", "stop_reason": "end_turn"})
    lead1.flush()
    lead1.path.write_text(
        lead1.path.read_text(encoding="utf-8")
        + json.dumps({
            "kind": "bg_task_started",
            "proc": prior_proc,
            "task_id": "task_1",
            "task_kind": "subagent",
            "name": "Agent worker: analyze",
            "agent_name": "worker",
        })
        + "\n",
        encoding="utf-8",
    )
    sub1 = SessionLayout.for_bundle_subagent(lead1.layout, "worker")
    sub1.wal_path.parent.mkdir(parents=True, exist_ok=True)
    sub1.wal_path.write_text(
        json.dumps({"kind": "subagent_idle", "proc": prior_proc, "name": "worker", "task_id": "task_1"}) + "\n",
        encoding="utf-8",
    )
    lead1.close()

    loaded1 = Session.load(tmp_path, sid1)
    try:
        assert loaded1.recovery.orphans == ()
        assert loaded1.recovery.crashed is False
    finally:
        loaded1.close()

    # Case 2: Child WAL has irreversible agent_tombstone -> also reconciles Lead bg_task_started.
    lead2 = Session.create(tmp_path, persist=True)
    sid2 = lead2.id
    lead2.append({"role": "user", "content": "start worker 2"})
    lead2.log("event", event={"type": "done", "stop_reason": "end_turn"})
    lead2.flush()
    lead2.path.write_text(
        lead2.path.read_text(encoding="utf-8")
        + json.dumps({
            "kind": "bg_task_started",
            "proc": prior_proc,
            "task_id": "task_2",
            "task_kind": "subagent",
            "name": "Agent researcher: scan",
        })
        + "\n",
        encoding="utf-8",
    )
    sub2 = SessionLayout.for_bundle_subagent(lead2.layout, "researcher")
    sub2.wal_path.parent.mkdir(parents=True, exist_ok=True)
    sub2.wal_path.write_text(
        json.dumps({"kind": "agent_tombstone", "state": "stopped", "reason": "done", "at": 1.0}) + "\n",
        encoding="utf-8",
    )
    lead2.close()

    loaded2 = Session.load(tmp_path, sid2)
    try:
        assert loaded2.recovery.orphans == ()
        assert loaded2.recovery.crashed is False
    finally:
        loaded2.close()

    # Case 3: Multi-wake crash: Lead has 2 starts and 1 idle; child has only 1 idle -> MUST still report orphan.
    lead3 = Session.create(tmp_path, persist=True)
    sid3 = lead3.id
    lead3.append({"role": "user", "content": "wake worker"})
    lead3.log("event", event={"type": "done", "stop_reason": "end_turn"})
    lead3.flush()
    lead3.path.write_text(
        lead3.path.read_text(encoding="utf-8")
        + "\n".join([
            json.dumps({
                "kind": "bg_task_started",
                "proc": prior_proc,
                "task_id": "task_3",
                "task_kind": "subagent",
                "name": "Agent worker3: wake",
                "agent_name": "worker3",
            }),
            json.dumps({"kind": "subagent_idle", "proc": prior_proc, "name": "worker3", "task_id": "task_3"}),
            json.dumps({
                "kind": "bg_task_started",
                "proc": prior_proc,
                "task_id": "task_3",
                "task_kind": "subagent",
                "name": "Agent worker3: wake",
                "agent_name": "worker3",
            }),
        ])
        + "\n",
        encoding="utf-8",
    )
    sub3 = SessionLayout.for_bundle_subagent(lead3.layout, "worker3")
    sub3.wal_path.parent.mkdir(parents=True, exist_ok=True)
    sub3.wal_path.write_text(
        json.dumps({"kind": "subagent_idle", "proc": prior_proc, "name": "worker3", "task_id": "task_3"}) + "\n",
        encoding="utf-8",
    )
    lead3.close()

    loaded3 = Session.load(tmp_path, sid3)
    try:
        assert len(loaded3.recovery.orphans) == 1
        assert loaded3.recovery.orphans[0].id == "task_3"
        assert loaded3.recovery.crashed is True
    finally:
        loaded3.close()


def test_find_inbox_by_optimistic_id_across_all_states_and_reload(tmp_path: Path) -> None:
    s = Session.create(tmp_path, persist=True)
    sid = s.id
    try:
        i_pending = s.enqueue_inbox("p", optimistic_id="opt-pending")
        i_claimed = s.enqueue_inbox("c", optimistic_id="opt-claimed")
        i_acked = s.enqueue_inbox("a", optimistic_id="opt-acked")
        i_cancelled = s.enqueue_inbox("x", optimistic_id="opt-cancelled")

        s._commit({"kind": "inbox_claimed", "seqs": [i_claimed.seq], "committed_offset": 0})
        s.ack_inbox([i_acked.seq])
        s.cancel_inbox([i_cancelled.seq])

        assert s.find_inbox_by_optimistic_id("opt-pending") == s._inbox.items[i_pending.seq]
        assert s.find_inbox_by_optimistic_id("opt-claimed") == s._inbox.items[i_claimed.seq]
        assert s.find_inbox_by_optimistic_id("opt-acked") == s._inbox.items[i_acked.seq]
        assert s.find_inbox_by_optimistic_id("opt-cancelled") == s._inbox.items[i_cancelled.seq]
        assert s.find_inbox_by_optimistic_id("missing") is None
        assert s.find_inbox_by_optimistic_id("") is None
    finally:
        s.close()

    reloaded = Session.load(tmp_path, sid)
    try:
        for opt_id, expected_state in (
            ("opt-pending", "pending"),
            ("opt-claimed", "claimed"),
            ("opt-acked", "acked"),
            ("opt-cancelled", "cancelled"),
        ):
            found = reloaded.find_inbox_by_optimistic_id(opt_id)
            assert found is not None
            assert found.state == expected_state
    finally:
        reloaded.close()


def test_match_steer_seqs_fifo_whitespace_and_once_only() -> None:
    items = (
        InboxItem(seq=1, item_id="i1", text="  alpha  ", state="claimed"),
        InboxItem(seq=2, item_id="i2", text="beta\n", state="claimed"),
        InboxItem(seq=3, item_id="i3", text="alpha", state="claimed"),
    )
    assert match_steer_seqs(items, ["alpha", "  beta  ", "alpha", "alpha", "gamma"]) == [1, 2, 3]
    assert match_steer_seqs(items, ["alpha"]) == [1]
    assert match_steer_seqs((), ["alpha"]) == []
    assert match_steer_seqs(items, ()) == []


def test_reload_from_disk_quarantines_external_claimed_items_without_consuming_capacity(
    tmp_path: Path,
) -> None:
    s = Session.create(tmp_path, persist=True)
    try:
        s.append({"role": "user", "content": "init"})
        own = s.enqueue_inbox("own claimed")
        claimed_own = s.claim_inbox_next_followup()
        assert claimed_own is not None and claimed_own.seq == own.seq
        s.flush()

        # Simulate a crashed prior owner leaving seq=2 claimed on disk.
        s.path.write_text(
            s.path.read_text(encoding="utf-8")
            + json.dumps({
                "kind": "inbox_enqueued",
                "item": {"seq": 2, "item_id": "ext2", "text": "crashed claim", "state": "pending"},
            })
            + "\n"
            + json.dumps({"kind": "inbox_claimed", "seqs": [2], "committed_offset": 0})
            + "\n",
            encoding="utf-8",
        )
        s.reload_from_disk()

        # Own claimed item stays live in _claimed_seqs; foreign claimed item is quarantined.
        assert [i.seq for i in s._inbox.claimed_items()] == [own.seq]
        assert 2 in s._inbox._recovered_seqs
        assert s._inbox.active_count() == 1
        # Capacity check with max_items=2 allows one more live item because seq 2 is quarantined.
        extra = s.enqueue_inbox("fresh live", max_items=2)
        assert extra.seq == 3
        assert s._inbox.active_count() == 2
    finally:
        s.close()


def test_inbox_state_active_index_consistency_and_reset() -> None:
    state = SessionInboxState()
    for seq in range(1, 51):
        state.apply_record(
            "inbox_enqueued",
            {"item": {"seq": seq, "item_id": f"id-{seq}", "text": f"msg-{seq}"}},
        )
    assert state.active_count() == 50
    state.apply_record("inbox_acked", {"seqs": list(range(1, 49))})
    assert state.active_count() == 2
    assert [i.seq for i in state.pending_items()] == [49, 50]
    state.apply_record("inbox_claimed", {"seqs": [49]})
    assert state.active_count() == 2
    assert [i.seq for i in state.claimed_items()] == [49]
    assert [i.seq for i in state.pending_items()] == [50]

    state.mark_recovered_quarantine()
    assert state.active_count() == 0
    assert state.pending_items() == ()
    assert state.claimed_items() == ()
    assert [i.seq for i in state.pending_items(include_recovered=True)] == [50]
    assert [i.seq for i in state.claimed_items(include_recovered=True)] == [49]

    state.reset()
    assert state.last_seq == 0
    assert state.committed_offset == 0
    assert state.active_count() == 0
    assert state.items == {}
    assert state._recovered_seqs == set()
