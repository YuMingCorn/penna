"""對話存檔（事件日誌）的載入與對帳：殘缺的行、使用者停止與崩潰的分辨、孤兒工作的通報、沒結束的請求、
檢查點與用量紀錄。存檔用 Session 的寫入方法或直接寫 JSON 行建立，和真的執行留下的格式一樣。
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from penna.context import session as session_module
from penna.context.session import (
    CRASHED,
    CUT_OFF_NOTE,
    INTERRUPTED,
    PROCESS_ID,
    SIDE_EFFECTS_UNKNOWN,
    Session,
    sessions_dir,
)
from penna.permission.checkpoint import CheckpointManager
from penna.runtime.core.loop import query
from penna.tools.base import Tool, ToolContext, obj
from penna.utils import events as ev

from .agent_factory import make_agent
from .fake import FakeModel, call, text
from .runner_helpers import wait_task

DONE = ev.Done(final_text="", stop_reason="end_turn", turns=1)
OTHER = "999-deadbeef"   # 另一個（已經結束的）行程


def assistant_call(*ids: str, name: str = "Edit") -> dict[str, Any]:
    return {"role": "assistant", "content": "",
            "tool_calls": [{"id": i, "type": "function", "function": {"name": name, "arguments": "{}"}} for i in ids]}


def new_session(tmp_path: Path, sid: str = "s1") -> Session:
    return Session(sessions_dir(tmp_path) / f"{sid}.jsonl")


def write_lines(path: Path, *records: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r) + "\n")


def tool_text(session: Session, tc_id: str) -> str:
    return next(m["content"] for m in session.messages if m.get("tool_call_id") == tc_id)


# ---- 殘缺與壞掉的行 ---------------------------------------------------------------------------

def test_a_torn_last_line_is_cut_off_with_a_warning_and_later_records_start_on_a_new_line(tmp_path):
    s = new_session(tmp_path)
    s.append({"role": "user", "content": "hi"})
    s.append({"role": "assistant", "content": "hello"})
    s.record(DONE)
    with s.path.open("ab") as f:
        f.write(b'{"kind": "message", "message": {"role": "us')
    loaded = Session.load(tmp_path, "s1")
    assert [m["content"] for m in loaded.messages] == ["hi", "hello"]
    assert any("只寫了一半" in w for w in loaded.recovery.warnings)
    loaded.append({"role": "user", "content": "again"})
    loaded.record(DONE)
    assert [m["content"] for m in Session.load(tmp_path, "s1").messages] == ["hi", "hello", "again"]


def test_an_undecodable_line_in_the_middle_is_skipped_with_its_line_number(tmp_path):
    path = sessions_dir(tmp_path) / "s1.jsonl"
    write_lines(path, {"kind": "message", "message": {"role": "user", "content": "a"}})
    with path.open("a", encoding="utf-8") as f:
        f.write("not json\n")
    write_lines(path, {"kind": "message", "message": {"role": "assistant", "content": "b"}},
                {"kind": "event", "event": {"type": "done"}})
    loaded = Session.load(tmp_path, "s1")
    assert [m["content"] for m in loaded.messages] == ["a", "b"]
    assert loaded.recovery.warnings == ("s1.jsonl 第 2 行不是完整的紀錄，已略過。",)


# ---- 使用者停止還是崩潰 -----------------------------------------------------------------------

def test_unicode_line_separators_inside_a_message_do_not_split_its_record(tmp_path):
    separators = "a\u2028b\u2029c\u0085d\x1ce"
    s = new_session(tmp_path)
    s.append({"role": "user", "content": separators})
    s.append({"role": "assistant", "content": "ok"})
    loaded = Session.load(tmp_path, "s1")
    assert [m["content"] for m in loaded.messages] == [separators, "ok"]
    assert loaded.recovery.warnings == ()


def test_invalid_utf8_inside_a_record_is_replaced_not_dropped(tmp_path):
    path = sessions_dir(tmp_path) / "s1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"kind": "message", "message": {"role": "user", "content": "x\xffy"}}\n')
    loaded = Session.load(tmp_path, "s1")
    assert [m["content"] for m in loaded.messages][0] == "x\ufffdy"


def test_only_calls_open_at_a_turn_cancelled_record_count_as_stopped_by_the_user(tmp_path):
    s = new_session(tmp_path)
    s.append({"role": "user", "content": "go"})
    s.append(assistant_call("c1"))
    s.log("turn_cancelled", turn=1)                       # c1 是使用者停的（還沒補上結果就被殺）
    s.append(assistant_call("c2"))
    s.log("tool_started", tool_call_id="c2", name="Edit", read_only=False)
    loaded = Session.load(tmp_path, "s1")
    assert tool_text(loaded, "c1") == INTERRUPTED
    assert tool_text(loaded, "c2") == f"{CRASHED} {SIDE_EFFECTS_UNKNOWN}"
    assert [(t.tool_call_id, t.stopped_by_user) for t in loaded.recovery.unfinished] == [("c1", True), ("c2", False)]


def test_an_old_cancel_before_a_compaction_does_not_turn_a_later_crash_into_a_user_stop(tmp_path):
    s = new_session(tmp_path)
    for n in range(3):
        s.append({"role": "user", "content": f"q{n}"})
    s.log("turn_cancelled", turn=1)                       # 舊的取消：當時沒有未完成的呼叫
    s.replace([{"role": "user", "content": "summary"}])   # 壓縮後訊息變少
    s.append(assistant_call("c9"))
    loaded = Session.load(tmp_path, "s1")
    assert tool_text(loaded, "c9").startswith(CRASHED)
    assert loaded.recovery.crashed


def test_a_read_only_call_that_started_gets_only_the_crash_sentence(tmp_path):
    s = new_session(tmp_path)
    s.append({"role": "user", "content": "go"})
    s.append(assistant_call("r1", "r2", name="Read"))
    s.log("tool_started", tool_call_id="r1", name="Read", read_only=True)   # r2 沒有開始紀錄：不確定，當成可能改過
    loaded = Session.load(tmp_path, "s1")
    assert tool_text(loaded, "r1") == CRASHED
    assert tool_text(loaded, "r2") == f"{CRASHED} {SIDE_EFFECTS_UNKNOWN}"


@pytest.mark.parametrize(("mode", "warned"), [("bypassPermissions", True), ("plan", False)])
def test_a_read_only_agent_call_counts_as_writing_when_its_subagent_could_write(tmp_path, mode, warned):
    s = new_session(tmp_path)
    s.append({"role": "user", "content": "go"})
    s.append(assistant_call("a1", name="Agent"))
    s.log("tool_started", tool_call_id="a1", name="Agent", read_only=True)
    s.log("subagent_started", name="sub1", tool_call_id="a1", mode=mode, background=False, session="s1.sub1")
    loaded = Session.load(tmp_path, "s1")
    assert (SIDE_EFFECTS_UNKNOWN in tool_text(loaded, "a1")) is warned


@pytest.mark.asyncio
async def test_an_internal_error_marks_unfinished_calls_as_a_crash_not_a_user_stop(tmp_path):
    async def broken_permission_check(_req: Any) -> Any:
        raise RuntimeError("bug in a stage")

    async def edit(args: dict[str, Any], ctx: ToolContext) -> str:
        return "edited"

    tool = Tool("Edit2", "edit", obj({}), edit, kind="other", read_only=False, auto_allow=False)
    session = new_session(tmp_path)
    agent = make_agent(tmp_path, FakeModel(call("Edit2", {}, "e1"), text("never")), tools=[tool],
                       session=session, mode="default")
    try:
        with pytest.raises(RuntimeError, match="bug in a stage"):
            async for _ in query("go", agent, can_use_tool=broken_permission_check):
                pass
        assert tool_text(agent.scope.session, "e1") == f"{CRASHED} {SIDE_EFFECTS_UNKNOWN}"
        assert Session.load(tmp_path, "s1").recovery.unfinished == ()   # 收尾時已補上，也寫了 done
    finally:
        session.close()


@pytest.mark.asyncio
async def test_an_esc_interrupted_run_reloads_as_a_user_stop_without_a_crash_notice(tmp_path):
    started = asyncio.Event()

    async def slow(args: dict[str, Any], ctx: ToolContext) -> str:
        started.set()
        await asyncio.Event().wait()
        return "unreachable"

    tool = Tool("Slow", "slow", obj({}), slow, kind="other", read_only=False, auto_allow=True)
    session = new_session(tmp_path)
    agent = make_agent(tmp_path, FakeModel(call("Slow", {}, "c1"), text("ok")), tools=[tool],
                       session=session, mode="bypassPermissions")

    async def run() -> None:
        async for _ in query("go", agent):
            pass

    try:
        task = asyncio.create_task(run())
        await started.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        loaded = Session.load(tmp_path, "s1")
        assert tool_text(loaded, "c1") == INTERRUPTED
        assert not loaded.recovery.crashed and loaded.recovery.notices() == []
    finally:
        session.close()


# ---- 沒結束的請求 ------------------------------------------------------------------------------

def test_a_request_killed_while_the_model_was_answering_gets_a_closing_note_once(tmp_path):
    s = new_session(tmp_path)
    s.append({"role": "user", "content": "first"})
    s.append({"role": "assistant", "content": "done"})
    s.record(DONE)
    s.append({"role": "user", "content": "second"})        # 模型還在串流時被殺
    loaded = Session.load(tmp_path, "s1")
    assert loaded.recovery.cut_off and loaded.messages[-1] == {"role": "assistant", "content": CUT_OFF_NOTE}
    again = Session.load(tmp_path, "s1")
    assert not again.recovery.cut_off and [m["content"] for m in again.messages][-2:] == ["second", CUT_OFF_NOTE]


# ---- 孤兒工作 ----------------------------------------------------------------------------------

def test_orphans_are_reported_until_the_model_is_told_and_this_processs_own_tasks_are_not_orphans(tmp_path):
    path = sessions_dir(tmp_path) / "s1.jsonl"
    write_lines(path,
                {"kind": "message", "message": {"role": "user", "content": "go"}},
                {"kind": "bg_task_started", "proc": OTHER, "task_id": "task_1", "task_kind": "subagent",
                 "name": "Agent sub1: watcher"},
                {"kind": "bg_task_started", "proc": OTHER, "task_id": "bg_1", "task_kind": "bash", "name": "npm run dev"},
                {"kind": "bg_task_finished", "proc": OTHER, "task_id": "bg_1", "state": "exited 0"},
                {"kind": "bg_task_started", "proc": PROCESS_ID, "task_id": "task_2", "task_kind": "subagent",
                 "name": "still running here"},
                {"kind": "message", "message": {"role": "assistant", "content": "ok"}},
                {"kind": "event", "event": {"type": "done"}})
    write_lines(path.with_name("s1.sub3.jsonl"),   # 子 agent 自己派出的背景工作
                {"kind": "bg_task_started", "proc": OTHER, "task_id": "bg_1", "task_kind": "bash", "name": "sleep 99"})
    first = Session.load(tmp_path, "s1")
    assert [(o.kind, o.id) for o in first.recovery.orphans] == [("background subagent", "task_1"),
                                                                ("background Bash job", "bg_1")]
    assert [o.id for o in Session.load(tmp_path, "s1").recovery.orphans] == ["task_1", "bg_1"]   # 還沒告訴模型
    note = first.take_recovery_note()
    assert "<session-recovered>" in note and "task_1" in note and "sleep 99" in note
    assert first.take_recovery_note() == ""
    assert Session.load(tmp_path, "s1").recovery.orphans == ()


def test_unfinished_work_in_a_child_file_is_found_among_its_messages_and_events(tmp_path):
    write_lines(sessions_dir(tmp_path) / "s1.jsonl",
                {"kind": "message", "message": {"role": "user", "content": "go"}},
                {"kind": "event", "event": {"type": "done"}})
    write_lines(sessions_dir(tmp_path) / "s1.sub1.jsonl",
                {"kind": "message", "message": {"role": "user", "content": "task"}},
                {"kind": "event", "event": {"type": "tool_result", "content": "x" * 50}},
                {"kind": "bg_task_started", "proc": OTHER, "task_id": "bg_7", "task_kind": "bash", "name": "tail -f log"},
                {"kind": "message", "message": {"role": "assistant", "content": "waiting"}},
                {"kind": "bg_task_started", "proc": OTHER, "task_id": "bg_8", "task_kind": "bash", "name": "sleep 5"},
                {"kind": "bg_task_finished", "proc": OTHER, "task_id": "bg_8", "state": "exited 0"})
    assert [o.id for o in Session.load(tmp_path, "s1").recovery.orphans] == ["bg_7"]


def test_only_a_done_event_closes_the_request_and_other_events_are_not_needed_to_load(tmp_path):
    path = sessions_dir(tmp_path) / "s1.jsonl"
    write_lines(path,
                {"kind": "message", "message": {"role": "user", "content": "q"}},
                {"kind": "event", "event": {"type": "tool_result", "content": 'says "type": "done" in text'}},
                {"kind": "message", "message": {"role": "assistant", "content": "a"}})
    assert Session.load(tmp_path, "s1").recovery.cut_off
    write_lines(sessions_dir(tmp_path) / "s2.jsonl",
                {"kind": "message", "message": {"role": "user", "content": "q"}},
                {"kind": "event", "event": {"type": "done"}})
    assert not Session.load(tmp_path, "s2").recovery.cut_off


@pytest.mark.asyncio
async def test_a_clean_shutdown_with_a_background_subagent_leaves_no_orphans(tmp_path, monkeypatch):
    class Brain:
        name = "brain"

        async def stream(self, messages, tools):
            first = next(m["content"] for m in messages if m.get("role") == "user")
            if "[bg]" in first:
                await asyncio.Event().wait()
            events = (text("started it") if messages[-1].get("role") == "tool" else
                      call("Agent", {"description": "w", "prompt": "[bg] wait", "background": True}, "a1"))
            for e in events:
                yield e

    session = new_session(tmp_path)
    agent = make_agent(tmp_path, Brain(), session=session, mode="bypassPermissions")
    agent.enable_subagents()
    try:
        async for _ in query("go", agent):
            pass
    finally:
        await agent.services.aclose()   # 結束時收掉背景工作
        session.close()
    monkeypatch.setattr(session_module, "PROCESS_ID", "restarted-process")   # 重啟後載入：這個行程的工作也可能是孤兒
    loaded = Session.load(tmp_path, "s1")
    assert loaded.recovery.orphans == () and not loaded.recovery.crashed


@pytest.mark.asyncio
async def test_a_background_task_stopped_before_it_started_still_records_its_finish(tmp_path, monkeypatch):
    from penna.task.runner import BackgroundTaskRunner

    s = new_session(tmp_path)
    try:
        s.append({"role": "user", "content": "go"})
        runner = BackgroundTaskRunner()

        async def never_runs() -> str:
            raise AssertionError("the task body ran")

        rec = await runner.submit("Agent sub1: w", never_runs, wal=s.log)
        runner.kill(rec.id)                                  # 同一個時間點就停掉：協程還沒開始
        await wait_task(runner, rec.id, 2)
        s.record(DONE)
    finally:
        s.close()
    monkeypatch.setattr(session_module, "PROCESS_ID", "restarted-process")
    assert Session.load(tmp_path, "s1").recovery.orphans == ()


@pytest.mark.asyncio
async def test_background_bash_start_and_finish_are_recorded(tmp_path):
    script = tmp_path / "quick.py"
    script.write_text("print('hi')\n", encoding="utf-8")
    turns = [call("Bash", {"command": f'"{sys.executable}" "{script}"', "run_in_background": True}, "b1"),
             text("ok")]
    session = new_session(tmp_path)
    agent = make_agent(tmp_path, FakeModel(*turns), session=session, mode="bypassPermissions")
    try:
        async for _ in query("go", agent):
            pass
        for _ in range(100):
            if agent.services.jobs.live_count() == 0:
                break
            await asyncio.sleep(0.05)
    finally:
        await agent.services.aclose()
        session.close()
    kinds = [json.loads(line) for line in agent.scope.session.path.read_text(encoding="utf-8").splitlines()]
    started = [r for r in kinds if r["kind"] == "bg_task_started"]
    finished = [r for r in kinds if r["kind"] == "bg_task_finished"]
    assert [(r["task_kind"], r["task_id"], r["proc"]) for r in started] == [("bash", "bg_1", PROCESS_ID)]
    assert [r["state"] for r in finished] == ["exited 0"]


# ---- 檢查點與用量 ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_checkpoints_and_usage_are_logged_and_the_checkpoint_list_survives_a_restart(tmp_path):
    import subprocess
    for args in (["init"], ["config", "user.email", "t@example.com"], ["config", "user.name", "T"]):
        subprocess.run(["git", *args], cwd=tmp_path, capture_output=True, check=True)
    (tmp_path / "a.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=tmp_path, capture_output=True, check=True)
    subprocess.run(["git", "commit", "-m", "i"], cwd=tmp_path, capture_output=True, check=True)
    (tmp_path / "a.txt").write_text("v2 uncommitted\n", encoding="utf-8")

    turns = [call("Write", {"file_path": "b.txt", "content": "new\n"}, "w1") + [ev.Usage(prompt_tokens=7, total_tokens=10,
                                                                                         completion_tokens=3)],
             text("done") + [ev.Usage(prompt_tokens=11, completion_tokens=2, total_tokens=13)]]
    session = new_session(tmp_path)
    agent = make_agent(tmp_path, FakeModel(*turns), session=session, mode="bypassPermissions",
                       checkpoints=CheckpointManager(tmp_path))
    try:
        async for _ in query("go", agent):
            pass
    finally:
        session.close()
    records = [json.loads(line) for line in agent.scope.session.path.read_text(encoding="utf-8").splitlines()]
    [cp] = [r for r in records if r["kind"] == "checkpoint"]
    assert cp["files"] == ["a.txt"] and cp["file_count"] == 1   # 拍快照時和 HEAD 不同的檔案
    assert [(r["agent"], r["prompt_tokens"], r["completion_tokens"]) for r in records if r["kind"] == "usage_delta"] \
        == [("lead", 7, 3), ("lead", 11, 2)]
    assert [r["read_only"] for r in records if r["kind"] == "tool_started"] == [False]

    restarted = make_agent(tmp_path, FakeModel(), session=Session.load(tmp_path, "s1"),
                           checkpoints=CheckpointManager(tmp_path))
    manager = restarted.services.checkpoints
    assert manager is not None and [c.tree_sha for c in manager.list()] == [cp["tree_sha"]]
    assert manager.rewind() is not None and not (tmp_path / "b.txt").exists()
    assert manager.snapshot("next").id == cp["id"] + 1   # 新的檢查點 id 接在後面


def test_switching_to_a_new_conversation_empties_the_checkpoint_list(tmp_path):
    mgr = CheckpointManager(tmp_path)
    s = new_session(tmp_path)
    s.log("checkpoint", id=3, tree_sha="abc", label="x", turn=1, files=[], file_count=0)
    agent = make_agent(tmp_path, FakeModel(), session=Session.load(tmp_path, "s1"), checkpoints=mgr)
    assert [c.id for c in mgr.list()] == [3]
    agent.adopt_session(Session.create(tmp_path, persist=False))
    assert mgr.list() == []


def test_a_record_nested_too_deeply_is_skipped_with_a_warning_instead_of_crashing_the_load(tmp_path):
    path = sessions_dir(tmp_path) / "s1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"kind": "message", "message": {"role": "user", "content": ' + b"[" * 100_000 + b"]" * 100_000 + b"}}\n"
                     + b'{"kind": "message", "message": {"role": "user", "content": "ok"}}\n')
    loaded = Session.load(tmp_path, "s1")
    assert [m["content"] for m in loaded.messages][0] == "ok"
    assert loaded.recovery.warnings


def test_first_append_creates_session_file_before_returning_inside_event_loop(tmp_path: Path) -> None:
    s = new_session(tmp_path, "fresh_crash_safe")

    async def _run() -> None:
        s.append({"role": "user", "content": "must survive immediate kill"})
        assert s.path.is_file(), "initial user append must materialize session JSONL before returning"
        raw = s.path.read_text(encoding="utf-8")
        assert "must survive immediate kill" in raw
        s.append({"role": "assistant", "content": "queued reply"})
        assert s.flush(timeout=5.0)

    asyncio.run(_run())
    s.close(timeout=5.0)
    loaded = Session.load(tmp_path, "fresh_crash_safe")
    assert [m["content"] for m in loaded.messages] == ["must survive immediate kill", "queued reply"]


# ---- WAL fsync thread lifecycle & leak guards -------------------------------------------------

def test_close_joins_bg_fsync_worker_even_when_exit_is_delayed_after_notify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Session.close() must not return until _bg_fsync_worker OS thread has actually exited."""
    from tests.conftest import assert_no_leaked_wal_threads, snapshot_wal_threads

    s = new_session(tmp_path, "fsync_delayed_exit")
    before = snapshot_wal_threads()
    worker_started = threading.Event()
    release_exit = threading.Event()
    fsync_called = threading.Event()

    def _delayed_fsync(_path: Path) -> None:
        fsync_called.set()

    orig_worker = Session._bg_fsync_worker

    def _wrapped_worker(self: Session) -> None:
        worker_started.set()
        orig_worker(self)
        # Simulate OS thread still alive after notify_all() and _fsync_active=False.
        release_exit.wait(timeout=5.0)

    monkeypatch.setattr(session_module, "_fsync_path", _delayed_fsync)
    monkeypatch.setattr(Session, "_bg_fsync_worker", _wrapped_worker)

    try:
        s._schedule_bg_fsync()
        assert worker_started.wait(timeout=5.0)
        assert fsync_called.wait(timeout=5.0)
        with s._fsync_cond:
            worker_threads = list(s._fsync_threads)
        assert len(worker_threads) == 1
        worker_thread = worker_threads[0]
        assert worker_thread.is_alive()

        close_finished = threading.Event()

        def _do_close() -> None:
            s.close(timeout=5.0)
            close_finished.set()

        closer = threading.Thread(target=_do_close, daemon=True)
        closer.start()
        # Even though _fsync_dirty and _fsync_in_flight are already cleared,
        # close() must stay blocked while the worker thread is still alive.
        assert not close_finished.wait(timeout=0.3)
        assert worker_thread.is_alive()

        release_exit.set()
        closer.join(timeout=5.0)
        assert close_finished.is_set()
        assert not worker_thread.is_alive()
        assert_no_leaked_wal_threads(before)
    finally:
        release_exit.set()
        s.close(timeout=5.0)


@pytest.mark.asyncio
async def test_rapid_durable_writes_followed_by_close_leave_zero_wal_threads(tmp_path: Path) -> None:
    """Rapid DURABLE_KINDS writes inside an event loop followed immediately by close() leak no threads."""
    from tests.conftest import assert_no_leaked_wal_threads, snapshot_wal_threads

    before = snapshot_wal_threads()
    s = new_session(tmp_path, "rapid_durable")
    try:
        for i in range(10):
            s.log("checkpoint", id=i + 1, tree_sha=f"sha-{i}", label=f"cp-{i}", turn=i, files=[], file_count=0)
    finally:
        s.close(timeout=5.0)
    assert_no_leaked_wal_threads(before)


def test_close_is_idempotent_and_recovers_after_zero_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out close(timeout=0.0) keeps still-alive fsync threads tracked so retry close() joins them."""
    from tests.conftest import assert_no_leaked_wal_threads, snapshot_wal_threads

    s = new_session(tmp_path, "close_retry")
    before = snapshot_wal_threads()
    entered_fsync = threading.Event()
    release_fsync = threading.Event()

    def _blocking_fsync(_path: Path) -> None:
        entered_fsync.set()
        release_fsync.wait(timeout=5.0)

    monkeypatch.setattr(session_module, "_fsync_path", _blocking_fsync)

    try:
        s._schedule_bg_fsync()
        assert entered_fsync.wait(timeout=5.0)
        with s._fsync_cond:
            tracked = list(s._fsync_threads)
        assert len(tracked) == 1
        worker_thread = tracked[0]

        s.close(timeout=0.0)
        assert worker_thread.is_alive()
        with s._fsync_cond:
            assert worker_thread in s._fsync_threads

        release_fsync.set()
        s.close(timeout=2.0)
        assert not worker_thread.is_alive()
        s.close(timeout=2.0)
        assert_no_leaked_wal_threads(before)
    finally:
        release_fsync.set()
        s.close(timeout=2.0)


@pytest.mark.asyncio
async def test_post_close_durable_write_never_spawns_fsync_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After close(), a durable write runs fsync synchronously without spawning penna-wal-fsync-*."""
    import os

    from tests.conftest import assert_no_leaked_wal_threads, snapshot_wal_threads

    fsync_path_calls: list[Path] = []
    inline_fsync_fds: list[int] = []
    orig_os_fsync = os.fsync

    def _record_fsync_path(path: Path) -> None:
        fsync_path_calls.append(path)

    def _record_os_fsync(fd: int) -> None:
        inline_fsync_fds.append(fd)
        orig_os_fsync(fd)

    monkeypatch.setattr(session_module, "_fsync_path", _record_fsync_path)
    monkeypatch.setattr(session_module.os, "fsync", _record_os_fsync)

    s = new_session(tmp_path, "post_close_durable")
    s.append({"role": "user", "content": "before close"})
    s.close(timeout=5.0)
    inline_fsync_fds.clear()
    fsync_path_calls.clear()

    before = snapshot_wal_threads()
    s.log("checkpoint", id=1, tree_sha="after-close", label="after", turn=1, files=[], file_count=0)
    assert len(inline_fsync_fds) == 1
    assert fsync_path_calls == []
    assert_no_leaked_wal_threads(before)

    s._schedule_bg_fsync()
    assert fsync_path_calls == [s.path]
    assert_no_leaked_wal_threads(before)


def test_assert_no_leaked_wal_threads_detects_leak() -> None:
    """Negative self-test: assert_no_leaked_wal_threads raises AssertionError on a live penna-wal-* thread."""
    from tests.conftest import assert_no_leaked_wal_threads, snapshot_wal_threads

    before = snapshot_wal_threads()
    stop = threading.Event()
    started = threading.Event()

    def _hold() -> None:
        started.set()
        stop.wait(timeout=5.0)

    leaked = threading.Thread(target=_hold, name="penna-wal-selftest-leak", daemon=True)
    leaked.start()
    try:
        assert started.wait(timeout=5.0)
        with pytest.raises(AssertionError, match="penna-wal-selftest-leak"):
            assert_no_leaked_wal_threads(before)
    finally:
        stop.set()
        leaked.join(timeout=5.0)
    assert_no_leaked_wal_threads(before)


@pytest.mark.asyncio
async def test_assert_no_leaked_asyncio_tasks_detects_leak() -> None:
    """Negative self-test: assert_no_leaked_asyncio_tasks catches a live pending asyncio task."""
    from tests.conftest import assert_no_leaked_asyncio_tasks

    loop = asyncio.get_running_loop()
    current = asyncio.current_task()
    leaked = asyncio.create_task(asyncio.sleep(60), name="penna-selftest-leaked-task")
    try:
        with pytest.raises(AssertionError, match="penna-selftest-leaked-task"):
            assert_no_leaked_asyncio_tasks(loop, current=current)
    finally:
        leaked.cancel()
        await asyncio.gather(leaked, return_exceptions=True)
