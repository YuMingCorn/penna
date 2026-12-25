"""Tests for Wave 4: Session async WAL writer, append_user_note, Trace async _put/output_paths, memory lock discipline, and S8."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from penna.context.memory.extract import (
    maybe_consolidate_project_store,
)
from penna.context.memory.store import (
    CONSOLIDATION_LOCK_NAME,
    ConsolidationState,
    FileMemoryStore,
    save_consolidation_state,
)
from penna.context.session import Session, session_turn_lock, sessions_dir
from penna.runtime.core.loop import _inject_user_note
from penna.trace.recorder import Trace
from penna.utils import events as ev
from penna.utils.file_lock import file_lock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import guard


def _new_session(tmp_path: Path, sid: str = "wal-test") -> Session:
    return Session(sessions_dir(tmp_path) / f"{sid}.jsonl")


def _read_jsonl(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


@pytest.mark.asyncio
async def test_session_async_wal_batches_and_flushes_on_barriers(tmp_path: Path) -> None:
    s = _new_session(tmp_path, "batch")
    write_gate = threading.Event()
    entered_write = threading.Event()
    orig_write = s._write_batch_locked
    batch_sizes: list[int] = []

    def _gated_write(batch: list[dict[str, object]], *, force_sync: bool = False) -> bool:
        batch_sizes.append(len(batch))
        if not entered_write.is_set():
            entered_write.set()
            write_gate.wait(timeout=5.0)
        return orig_write(batch, force_sync=force_sync)

    s._write_batch_locked = _gated_write  # type: ignore[method-assign]

    # First append on a brand-new session materializes the .jsonl file synchronously for crash durability.
    s.append({"role": "user", "content": "m0"})
    assert s.path.is_file()

    # Next append occupies the async WAL writer thread; enqueue a burst behind it to exercise batching.
    s.append({"role": "assistant", "content": "m1"})
    assert entered_write.wait(timeout=2.0)
    for i in range(2, 6):
        s.append({"role": "assistant", "content": f"m{i}"})
        s.record(ev.Notice(text=f"n{i}"))
    s.append_user_note("tail-note")

    # Release gate and verify rewind barrier flushes all queued records before rewriting
    write_gate.set()
    s.rewind(2)
    s.close()

    assert any(size >= 2 for size in batch_sizes), f"Expected batched WAL writes, got {batch_sizes}"
    recs = _read_jsonl(s.path)
    kinds = [r["kind"] for r in recs]
    assert "append_user_note" in kinds
    assert kinds[-1] == "rewind"
    loaded = Session.load(tmp_path, "batch")
    assert [m["content"] for m in loaded.messages] == ["m0", "m1"]


@pytest.mark.asyncio
async def test_session_flush_barriers_for_replace_clear_outputs_and_reload(tmp_path: Path) -> None:
    s = _new_session(tmp_path, "barriers")
    s.append({"role": "user", "content": "q1"})
    s.append(
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Read", "arguments": "{}"}}],
        }
    )
    s.append({"role": "tool", "tool_call_id": "c1", "content": "full output"})
    s.clear_outputs([{"index": 2, "tool_call_id": "c1", "content": "cleared"}])
    recs = _read_jsonl(s.path)
    assert [r["kind"] for r in recs] == ["message", "message", "message", "clear_outputs"]

    s.append({"role": "assistant", "content": "done"})
    s.replace([{"role": "user", "content": "summary"}])
    recs_after = _read_jsonl(s.path)
    assert recs_after[-2]["kind"] == "message"
    assert recs_after[-1]["kind"] == "compact"

    s.append_user_note("follow up")
    s.reload_from_disk()
    assert s.messages == [{"role": "user", "content": "summary\n\nfollow up"}]
    s.close()


def test_inject_user_note_uses_incremental_append_user_note_and_replays(tmp_path: Path) -> None:
    s = _new_session(tmp_path, "notes")
    s.append({"role": "user", "content": "hello"})
    s.append({"role": "assistant", "content": "world"})
    s.append({"role": "user", "content": "first"})
    epoch_before = s.prefix_epoch

    _inject_user_note(s, "note one")
    _inject_user_note(s, "note two")
    _inject_user_note(s, "   ")  # ignored whitespace
    s.record(ev.Done(stop_reason="end_turn", turns=1, final_text=""))
    s.close()

    assert s.prefix_epoch == epoch_before + 2
    recs = _read_jsonl(s.path)
    kinds = [r["kind"] for r in recs]
    assert "compact" not in kinds
    assert kinds.count("append_user_note") == 2

    loaded = Session.load(tmp_path, "notes")
    assert loaded.messages == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "world"},
        {"role": "user", "content": "first\n\nnote one\n\nnote two"},
    ]

    # Backward compatibility: legacy WAL without append_user_note replays unchanged
    legacy_path = sessions_dir(tmp_path) / "legacy.jsonl"
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        json.dumps({"kind": "message", "message": {"role": "user", "content": "old"}}) + "\n"
        + json.dumps({"kind": "event", "event": {"type": "done"}}) + "\n",
        encoding="utf-8",
    )
    legacy = Session.load(tmp_path, "legacy")
    assert legacy.messages == [{"role": "user", "content": "old"}]
    assert not legacy.recovery.crashed


def test_session_append_user_note_after_non_text_user_or_assistant(tmp_path: Path) -> None:
    s = _new_session(tmp_path, "notes-edge")
    s.append_user_note("leading")
    s.append({"role": "user", "content": [{"type": "text", "text": "multi"}]})
    s.append_user_note("after-list")
    s.append({"role": "user", "content": ""})
    s.append_user_note("into-empty")
    s.record(ev.Done(stop_reason="end_turn", turns=1, final_text=""))
    s.close()

    loaded = Session.load(tmp_path, "notes-edge")
    assert loaded.messages == [
        {"role": "user", "content": "leading"},
        {"role": "user", "content": [{"type": "text", "text": "multi"}]},
        {"role": "user", "content": "after-list"},
        {"role": "user", "content": "into-empty"},
    ]


@pytest.mark.asyncio
async def test_session_turn_lock_does_not_deadlock_with_async_wal(tmp_path: Path) -> None:
    s = _new_session(tmp_path, "locked")
    s.append({"role": "user", "content": "before-lock"})
    with session_turn_lock(s.path, timeout_s=2.0):
        s.append({"role": "assistant", "content": "inside-lock"})
        s.append_user_note("note-inside-lock")
        assert s.flush(timeout=1.0) is True
    s.record(ev.Done(stop_reason="end_turn", turns=1, final_text=""))
    s.close()
    loaded = Session.load(tmp_path, "locked")
    assert [m["content"] for m in loaded.messages] == [
        "before-lock",
        "inside-lock",
        "note-inside-lock",
    ]


@pytest.mark.asyncio
async def test_trace_put_routes_through_writer_and_output_paths_does_not_flush(tmp_path: Path) -> None:
    trace = Trace(tmp_path / "trace")
    gate = threading.Event()
    entered = threading.Event()
    orig_write = trace._write_locked

    def _blocked_write(
        type_: str,
        file_template: str,
        fields: dict[str, object],
        *,
        seq: int | None = None,
        ts: float | None = None,
    ) -> int:
        if not entered.is_set():
            entered.set()
            gate.wait(timeout=5.0)
        return orig_write(type_, file_template, fields, seq=seq, ts=ts)

    trace._write_locked = _blocked_write  # type: ignore[method-assign]

    # Trigger background writer thread and stall it on the first record
    trace.record("blocker")
    assert entered.wait(timeout=2.0)

    # _put() and tool_output() return immediately without blocking on disk while writer is stalled
    t0 = time.monotonic()
    put_ok = trace._put("prompts/abc.txt", "hello prompt")
    assert put_ok is True
    assert not (trace.root / "prompts" / "abc.txt").exists()
    out_path = trace.tool_output("tc1", "Read", "body", agent="lead")
    paths = trace.output_paths("lead", "tc1")
    elapsed = time.monotonic() - t0

    assert elapsed < 0.5, f"output_paths/_put blocked event loop for {elapsed:.3f}s"
    assert paths == [str(out_path)]

    gate.set()
    assert trace.flush(timeout=5.0) is True
    assert (trace.root / "prompts" / "abc.txt").read_text(encoding="utf-8") == "hello prompt"
    assert out_path.read_text(encoding="utf-8") == "body"
    trace.close()


@pytest.mark.asyncio
async def test_maybe_consolidate_does_not_hold_os_file_lock_across_await(tmp_path: Path) -> None:
    store = FileMemoryStore(tmp_path / "mem", scope="project")
    store.root.mkdir(parents=True, exist_ok=True)
    for i in range(2):
        (store.root / f"topic_{i}.md").write_text(
            f"---\nname: Topic {i}\ndescription: Desc {i}\ntype: project\n---\nBody {i}\n",
            encoding="utf-8",
        )
    save_consolidation_state(store, ConsolidationState(last_consolidated_at=1000.0, sessions_since_last=5))

    started = asyncio.Event()
    gate = asyncio.Event()

    class _SlowModel:
        name = "slow-mem"

        async def stream(self, messages: list[dict[str, object]], tools: list[dict[str, object]]):
            started.set()
            await gate.wait()
            yield ev.TextDelta(text='{"updates": [], "deletes": []}')
            yield ev.StreamDone(finish_reason="stop")

    class _SimplePool:
        is_configured = True

        async def dispatch_auxiliary(self, role: str, **kwargs: object) -> object:
            class _Decision:
                model = _SlowModel()
                reservation = None

            return _Decision()

    pool = _SimplePool()
    task = asyncio.create_task(maybe_consolidate_project_store(store, pool, now=90_000.0))  # type: ignore[arg-type]
    await asyncio.wait_for(started.wait(), timeout=5.0)

    # OS file_lock MUST be free while paused inside await model.stream(...)
    lock_path = store.root / CONSOLIDATION_LOCK_NAME
    with file_lock(lock_path, -1.0):
        pass

    # Concurrent caller must still see the logical lease and skip as locked
    second = await maybe_consolidate_project_store(store, pool, now=90_000.0)  # type: ignore[arg-type]
    assert second.skipped_reason == "locked"

    gate.set()
    first = await task
    assert first.skipped_reason == ""


def test_real_repo_has_zero_module_level_runtime_sccs() -> None:
    _, metrics = guard.scan_repo(REPO_ROOT)
    assert guard._tarjan_sccs(metrics.mod_graph) == []
