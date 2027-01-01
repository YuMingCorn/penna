"""Equivalence and behavioral tests for Forge v7 Stage 7A speed optimizations (S1-S4)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from penna.context.memory.store import (
    FileMemoryStore,
    MemoryHeader,
    _header_token_sets,
    _tokens,
    delete_memory,
    is_safe_memory_root,
    keyword_select,
    select_relevant_memories,
    write_memory_checked,
)
from penna.task import worktree as wt_mod
from penna.task.worktree import WorktreeError, WorktreeManager
from penna.trace.cache_attribution import (
    index_events_by_seq as _index_events_by_seq,
)
from penna.trace.cache_attribution import (
    intervening_events as _intervening_events,
)
from penna.trace.diagnostics import (
    analyze_cache,
    is_loop_guard_text,
    safe_int,
)
from penna.trace.recorder import Trace

REPO_ROOT = Path(__file__).resolve().parents[1]
MEMORY_EVAL_DIR = REPO_ROOT / "tests" / "fixtures" / "memory_eval"


def _ref_intervening_events(
    events: tuple[dict[str, object], ...],
    agent: str,
    prev_seq: int,
    curr_seq: int,
) -> list[dict[str, object]]:
    matched: list[dict[str, object]] = []
    for row in events:
        seq = safe_int(row.get("seq"))
        if seq <= prev_seq or seq >= curr_seq:
            continue
        row_agent = str(row.get("agent") or "")
        etype = str(row.get("type") or "")
        if row_agent in ("", agent) or etype in ("setting_changed", "workspace_rewound"):
            matched.append(row)
    return matched


def _ref_keyword_select(headers: list[MemoryHeader], user_prompt: str, limit: int) -> list[MemoryHeader]:
    want = _tokens(user_prompt)
    if not want:
        return []
    scored: list[tuple[int, int, MemoryHeader]] = []
    for i, h in enumerate(headers):
        strong = _tokens(h.name)
        weak = _tokens(h.description + " " + h.rel.removesuffix(".md").replace("-", " ").replace("/", " "))
        score = 2 * len(want & strong) + len(want & (weak - strong))
        if score > 0:
            scored.append((-score, i, h))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [h for _, _, h in scored[:max(limit, 0)]]


def test_s1_intervening_events_matches_linear_reference() -> None:
    sorted_events: tuple[dict[str, object], ...] = (
        {"seq": 1, "type": "request", "agent": "lead"},
        {"seq": 2, "type": "obs", "agent": "lead"},
        {"seq": 3, "type": "obs", "agent": "sub1"},
        {"seq": 4, "type": "setting_changed", "agent": "other", "key": "mode"},
        {"seq": 4, "type": "tool_result", "agent": "lead", "name": "Read"},
        {"seq": 5, "type": "workspace_rewound", "agent": "sub1", "checkpoint_id": 1},
        {"seq": 6, "type": "model_call", "agent": "lead"},
        {"seq": 7, "type": "tool_call", "agent": "", "name": "ToolSearch"},
        {"seq": 10, "type": "model_call", "agent": "lead"},
    )
    unsorted_events: tuple[dict[str, object], ...] = (
        {"seq": 10, "type": "model_call", "agent": "lead"},
        {"seq": 4, "type": "setting_changed", "agent": "other", "key": "mode"},
        {"seq": 2, "type": "obs", "agent": "lead"},
        {"seq": 5, "type": "workspace_rewound", "agent": "sub1", "checkpoint_id": 2},
        {"seq": 4, "type": "tool_result", "agent": "lead", "name": "Grep"},
        {"seq": 7, "type": "tool_call", "agent": "", "name": "ToolSearch"},
        {"seq": 3, "type": "obs", "agent": "sub1"},
        {"seq": 1, "type": "request", "agent": "lead"},
    )
    for events in ((), sorted_events, unsorted_events):
        idx = _index_events_by_seq(events)
        for agent in ("lead", "sub1"):
            for prev_seq in (0, 1, 2, 4, 6):
                for curr_seq in (1, 2, 4, 5, 6, 10, 12):
                    expected = _ref_intervening_events(events, agent, prev_seq, curr_seq)
                    actual = _intervening_events(events, agent, prev_seq, curr_seq, seq_index=idx)
                    assert actual == expected


def test_s1_analyze_cache_and_loop_guard_markers(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    (run_dir / "tools").mkdir(parents=True)
    (run_dir / "tools" / "aaaaaaaaaaaa.json").write_text(
        json.dumps([{"type": "function", "function": {"name": "Read"}}]), encoding="utf-8"
    )
    (run_dir / "tools" / "bbbbbbbbbbbb.json").write_text(
        json.dumps([{"type": "function", "function": {"name": "Read"}}, {"type": "function", "function": {"name": "Bash"}}]),
        encoding="utf-8",
    )
    (run_dir / "manifest.json").write_text(json.dumps({"schema": 2, "run_id": "eq-s1"}), encoding="utf-8")
    rows = [
        {"seq": 1, "ts": 1.0, "type": "model_call", "agent": "lead", "role": "turn", "model": "m1",
         "prompt_sha": "111111111111", "tools_sha": "aaaaaaaaaaaa", "message_shas": ["a"],
         "usage": {"prompt_tokens": 100, "completion_tokens": 10, "cached_tokens": 0}},
        {"seq": 2, "ts": 1.1, "type": "tool_call", "agent": "lead", "name": "ToolSearch"},
        {"seq": 3, "ts": 1.2, "type": "model_call", "agent": "lead", "role": "turn", "model": "m1",
         "prompt_sha": "111111111111", "tools_sha": "bbbbbbbbbbbb", "message_shas": ["a", "b"],
         "usage": {"prompt_tokens": 120, "completion_tokens": 10, "cached_tokens": 80}},
        {"seq": 4, "ts": 1.3, "type": "compaction_done", "agent": "lead"},
        {"seq": 5, "ts": 1.4, "type": "model_call", "agent": "lead", "role": "turn", "model": "m1",
         "prompt_sha": "111111111111", "tools_sha": "bbbbbbbbbbbb", "message_shas": ["c"],
         "usage": {"prompt_tokens": 90, "completion_tokens": 10, "cached_tokens": 10}},
    ]
    (run_dir / "events.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    report = analyze_cache(run_dir, redact=False)
    assert report.total_turns == 3
    assert report.busted_turns == 2
    assert report.cause_counts == {"tool_search": 1, "compaction": 1}
    assert is_loop_guard_text("triggered [LOOP_GUARD] stop")
    assert is_loop_guard_text("已攔截重複呼叫")
    assert not is_loop_guard_text("ordinary tool output")


def test_s2_batched_trace_ordering_and_flush(tmp_path: Path) -> None:
    root = tmp_path / "trace_s2"
    root.mkdir()

    async def _run() -> list[int]:
        tr = Trace(root)
        seqs: list[int] = []
        for i in range(150):
            if i == 50:
                tr._put_once("prompts/p1.txt", "prompt-body")
            seqs.append(tr.record("obs", file_template="outputs/{seq:06d}.txt", agent="lead", idx=i))
        assert tr.flush(timeout=10.0)
        assert not tr.write_errors
        tr.close(timeout=5.0)
        return seqs

    seqs = asyncio.run(_run())
    assert seqs == list(range(1, 151))
    assert (root / "prompts" / "p1.txt").read_text(encoding="utf-8") == "prompt-body"
    lines = [json.loads(ln) for ln in (root / "events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [int(r["seq"]) for r in lines] == list(range(1, 151))
    assert [int(r["idx"]) for r in lines] == list(range(150))
    assert lines[0]["file"] == "outputs/000001.txt"
    assert lines[-1]["file"] == "outputs/000150.txt"


def test_s2_batched_trace_reconciles_external_append(tmp_path: Path) -> None:
    root = tmp_path / "trace_ext"
    root.mkdir()
    events_path = root / "events.jsonl"
    events_path.write_text(json.dumps({"seq": 10, "ts": 1.0, "type": "obs", "agent": "ext"}) + "\n", encoding="utf-8")

    async def _run() -> None:
        tr = Trace(root)
        tr.record("obs", file_template="outputs/{seq:06d}.txt", agent="lead", idx=0)
        tr.record("obs", file_template="outputs/{seq:06d}.txt", agent="lead", idx=1)
        tr.record("obs", file_template="outputs/{seq:06d}.txt", agent="lead", idx=2)
        assert tr.flush(timeout=10.0)
        assert not tr.write_errors
        tr.close(timeout=5.0)

    asyncio.run(_run())
    rows = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    seqs = [int(r["seq"]) for r in rows]
    assert seqs == [10, 11, 12, 13]
    assert rows[1]["file"] == "outputs/000011.txt"
    assert rows[3]["file"] == "outputs/000013.txt"


def test_s2_batched_trace_reconciles_external_append_across_split_batches(tmp_path: Path) -> None:
    root = tmp_path / "trace_ext_split"
    root.mkdir()
    events_path = root / "events.jsonl"
    events_path.write_text(json.dumps({"seq": 10, "ts": 1.0, "type": "obs", "agent": "ext"}) + "\n", encoding="utf-8")

    async def _run() -> None:
        tr = Trace(root)
        tr.record("obs", file_template="outputs/{seq:06d}.txt", agent="lead", idx=0)
        tr._put_once("prompts/split1.txt", "body-1")
        tr.record("obs", file_template="outputs/{seq:06d}.txt", agent="lead", idx=1)
        tr.record("obs", file_template="outputs/{seq:06d}.txt", agent="lead", idx=2)
        tr._put_once("prompts/split2.txt", "body-2")
        tr.record("obs", file_template="outputs/{seq:06d}.txt", agent="lead", idx=3)
        assert tr.flush(timeout=10.0)
        assert not tr.write_errors
        tr.close(timeout=5.0)

    asyncio.run(_run())
    rows = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [int(r["seq"]) for r in rows] == [10, 11, 12, 13, 14]
    assert [r.get("file") for r in rows[1:]] == [
        "outputs/000011.txt",
        "outputs/000012.txt",
        "outputs/000013.txt",
        "outputs/000014.txt",
    ]


def test_s2_batched_trace_reconciles_concurrent_enqueue_without_seq_gaps(tmp_path: Path) -> None:
    from penna.trace.recorder import _RecordJob

    root = tmp_path / "trace_ext_concurrent"
    root.mkdir()
    events_path = root / "events.jsonl"
    events_path.write_text(json.dumps({"seq": 10, "ts": 1.0, "type": "obs", "agent": "ext"}) + "\n", encoding="utf-8")

    # Batch 1 writes seq=11 (updating _disk_seq=11, _seq=11) while an older queued job(seq=2)
    # sits ahead of newly enqueued jobs(seq=12, 13) in Batch 2.
    tr = Trace(root)
    tr._drain_batch([_RecordJob(1, "obs", "outputs/{seq:06d}.txt", {"agent": "lead", "idx": 0}, 1.1)])
    tr._seq = 13
    tr._drain_batch([
        _RecordJob(2, "obs", "outputs/{seq:06d}.txt", {"agent": "lead", "idx": 1}, 1.2),
        _RecordJob(12, "obs", "outputs/{seq:06d}.txt", {"agent": "lead", "idx": 2}, 1.3),
        _RecordJob(13, "obs", "outputs/{seq:06d}.txt", {"agent": "lead", "idx": 3}, 1.4),
    ])
    tr.close(timeout=5.0)
    rows = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [int(r["seq"]) for r in rows] == [10, 11, 12, 13, 14]
    assert [r.get("file") for r in rows[1:]] == [
        "outputs/000011.txt",
        "outputs/000012.txt",
        "outputs/000013.txt",
        "outputs/000014.txt",
    ]


def test_s3_memory_headers_cache_observes_external_and_internal_edits(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memories"
    mem_dir.mkdir()
    topic = mem_dir / "alpha.md"
    topic.write_text("---\nname: Alpha\ndescription: first version\ntype: project\n---\nbody\n", encoding="utf-8")

    store = FileMemoryStore(root=mem_dir, scope="project")
    h1 = store.headers()
    assert len(h1) == 1
    assert h1[0].description == "first version"

    h2 = store.headers()
    assert h2 == h1

    # External in-place edit with SAME byte length + bumped mtime_ns
    old_ns = topic.stat().st_mtime_ns
    topic.write_text("---\nname: Alpha\ndescription: secnd version\ntype: project\n---\nbody\n", encoding="utf-8")
    os.utime(topic, ns=(old_ns + 10_000_000, old_ns + 10_000_000))
    h3 = store.headers()
    assert h3[0].description == "secnd version"

    write_memory_checked(
        store,
        "beta.md",
        "---\nname: Beta\ndescription: internal write\ntype: reference\n---\nhello\n",
        today="2026-12-25",
    )
    h4 = store.headers()
    assert {h.rel for h in h4} == {"alpha.md", "beta.md"}

    delete_memory(store, "beta.md")
    h5 = store.headers()
    assert [h.rel for h in h5] == ["alpha.md"]

    topic.unlink()
    assert store.headers() == []


def test_s3_keyword_recall_matches_reference_and_safe_root_cache(tmp_path: Path) -> None:
    mem_dir = MEMORY_EVAL_DIR / "memories"
    store = FileMemoryStore(root=mem_dir, scope="project")
    headers = store.headers()
    assert len(headers) == 48

    queries = [
        json.loads(ln)
        for ln in (MEMORY_EVAL_DIR / "queries.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert len(queries) == 60

    async def _check(ordered: list[MemoryHeader]) -> tuple[int, int, int, list[float]]:
        tp = fp = fn = 0
        qf1s: list[float] = []
        for q in queries:
            prompt = str(q["query"])
            expected = _ref_keyword_select(ordered, prompt, 5)
            actual = keyword_select(ordered, prompt, 5)
            assert actual == expected
            sel = await select_relevant_memories(ordered, prompt, None, recent_tools=list(q.get("recent_tools") or []))
            assert sel.headers == expected
            if actual:
                strong, weak_only = _header_token_sets(actual[0])
                raw_s = _tokens(actual[0].name)
                raw_w = _tokens(actual[0].description + " " + actual[0].rel.removesuffix(".md").replace("-", " ").replace("/", " "))
                assert strong == raw_s
                assert weak_only == (raw_w - raw_s)
            gold = set(str(g) for g in (q.get("gold") or []))
            pred = set(h.rel for h in sel.headers)
            qtp = len(gold & pred)
            qfp = len(pred - gold)
            qfn = len(gold - pred)
            tp += qtp
            fp += qfp
            fn += qfn
            p = qtp / (qtp + qfp) if (qtp + qfp) else (1.0 if not qfn else 0.0)
            r = qtp / (qtp + qfn) if (qtp + qfn) else (1.0 if not qfp else 0.0)
            qf1s.append((2 * p * r / (p + r)) if (p + r) else 0.0)
        return tp, fp, fn, qf1s

    asyncio.run(_check(headers))
    canonical_headers = sorted(headers, key=lambda h: h.rel)
    tp, fp, fn, qf1s = asyncio.run(_check(canonical_headers))
    p = tp / (tp + fp)
    r = tp / (tp + fn)
    micro_f1 = 2 * p * r / (p + r)
    macro_f1 = sum(qf1s) / len(qf1s)
    assert round(micro_f1, 4) == 0.1840
    assert round(macro_f1, 4) == 0.1756

    good_store = FileMemoryStore(root=tmp_path / "safe_mem", scope="project", source="env")
    bad_store = FileMemoryStore(root=tmp_path / ".git" / "mem", scope="project", source="env")
    assert is_safe_memory_root(good_store, tmp_path) is True
    assert is_safe_memory_root(good_store, tmp_path) is True
    assert is_safe_memory_root(bad_store, tmp_path) is False
    assert is_safe_memory_root(bad_store, tmp_path) is False


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True)


def test_s4_worktree_caching_never_caches_failures_or_dirty_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    mgr = WorktreeManager(repo)

    assert mgr.is_git() is False
    assert mgr.repo_status() == (False, [])

    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    assert mgr.is_git() is False
    assert mgr.repo_status() == (False, [])

    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    assert mgr.is_git() is True

    mgr.ensure("1")
    mgr.ensure("2")

    real_run = subprocess.run
    count = 0

    def counting_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal count
        count += 1
        cwd = kwargs.get("cwd")
        timeout = kwargs.get("timeout")
        return real_run(
            cmd,
            cwd=cwd if isinstance(cwd, (str, Path)) else None,
            capture_output=bool(kwargs.get("capture_output", False)),
            text=bool(kwargs.get("text", False)),
            encoding=str(kwargs.get("encoding", "utf-8")),
            errors=str(kwargs.get("errors", "replace")),
            timeout=timeout if isinstance(timeout, (int, float)) else None,
        )

    with monkeypatch.context() as mp:
        mp.setattr(wt_mod.subprocess, "run", counting_run)
        count = 0
        ok, dirty = mgr.repo_status()
        assert ok is True
        assert dirty == []
        assert count == 1

        (repo / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        count = 0
        ok2, dirty2 = mgr.repo_status()
        assert ok2 is True
        assert "untracked.txt" in dirty2
        assert count == 1
        (repo / "untracked.txt").unlink()

        fresh = WorktreeManager(repo)
        count = 0
        for _ in range(5):
            assert fresh.is_git() is True
            assert fresh.main_dirty() == []
            assert len(fresh.list()) == 2
            assert fresh.get("1") is not None
        assert count <= 16

    wt1 = mgr.get("1")
    assert wt1 is not None
    (wt1.path / "dirty.txt").write_text("x\n", encoding="utf-8")
    try:
        mgr.remove("1")
        raise AssertionError("expected WorktreeError for dirty worktree")
    except WorktreeError:
        pass
    (wt1.path / "dirty.txt").unlink()
    assert mgr.remove("1") is True
    assert mgr.get("1") is None
    assert mgr.remove("1") is False


def _ref_fit_row(text: str, width: int) -> list[tuple[str, str]]:
    import re as _re

    from penna.cli.screen.transcript import MUTED, wrap_fragments

    ctrl = _re.compile(r"[\x00-\x1f\x7f-\x9f]")
    frags = [(MUTED, ctrl.sub(" ", text.replace("\r\n", "⏎").replace("\n", "⏎")))]
    if len(wrap_fragments(frags, width)) == 1:
        return frags
    return wrap_fragments(frags, width - 1)[0] + [(MUTED, "…")]


def test_s5_transcript_streaming_cjk_ansi_fit_and_cut_parity() -> None:
    from penna.cli.screen.transcript import (
        Transcript,
        _coalesce_fragments,
        cut_cells,
        fit_row,
        wrap_fragments,
    )

    tr = Transcript(max_lines=10, width=20, height=6)
    stream = [
        "hello ",
        "世界測試",
        "\x1b[31mRED",
        "text\x1b[0m",
        " 長行換行測試abc",
        "xyz\r\nsecond ",
        "line\rmid\n",
    ]
    for chunk in stream:
        tr.write(chunk)
        expected = wrap_fragments(_coalesce_fragments(tr.open), tr.width) if tr.open else [[]]
        assert tr._ensure_open_rows() == expected

    for w in (1, 5, 13, 40, 20):
        tr.resize(w, 6)
        tr.write("中a")
        expected = wrap_fragments(_coalesce_fragments(tr.open), tr.width) if tr.open else [[]]
        assert tr._ensure_open_rows() == expected

    for i in range(25):
        tr.write(f"line-{i}\n")
    assert len(tr.lines) == 10
    assert tr.dropped > 0

    samples = [
        "",
        "abc",
        "中a",
        "這是一段混合 English 與\n換行\r\n\t控制字元的文字",
        "x" * 60,
    ]
    for s in samples:
        for w in (1, 2, 5, 10, 40):
            assert fit_row(s, w) == _ref_fit_row(s, w), f"fit_row mismatch for {s!r}, w={w}"

    assert cut_cells("hello", 10) == "hello"
    assert cut_cells("hello", 0) == ""
    assert cut_cells("中文字測試", 1) == "…"
    assert cut_cells("中文字測試", 5) == "中文…"
    assert cut_cells("ab中cd", 4) == "ab…"


def test_s6_iter_response_lines_split_crlf_and_200kb_frame() -> None:
    import re as _re

    import httpx

    from penna.model.client import iter_response_lines

    line_end = _re.compile(r"\r\n|\r|\n")

    class _Stream(httpx.AsyncByteStream):
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = chunks

        async def __aiter__(self):
            for c in self._chunks:
                yield c

    def _ref_lines(chunks: list[str]) -> list[str]:
        out: list[str] = []
        buf = ""
        for text in chunks:
            buf += text
            if buf.endswith("\r"):
                continue
            *lines, buf = line_end.split(buf)
            out.extend(lines)
        if buf:
            out.extend(line_end.split(buf))
        return out

    cases = [
        ["hello\r", "\nworld\n"],
        ["a\r", "b\r", "c"],
        ["a\r", "\r", "\nb\n"],
        ["a\n\r", "\n"],
        ["a\r"],
        ["\r"],
        ["\r", "\n"],
        ["", "abc", "", "\n", ""],
        ["prefix\u2028mid\u2029end\x85tail\n"],
        ["a\r\nb\rc\nd\r", "\ne\r"],
        ["data: " + ("x" * 200_000) + "\n\n"],
    ]

    async def _collect(chunks: list[str]) -> list[str]:
        resp = httpx.Response(200, stream=_Stream([c.encode("utf-8") for c in chunks]))
        return [ln async for ln in iter_response_lines(resp)]

    for chunks in cases:
        assert asyncio.run(_collect(chunks)) == _ref_lines(chunks), f"mismatch on {chunks!r}"

    tricky = "a\r\nb\rc\n\nd\r\n\re"
    assert asyncio.run(_collect(list(tricky))) == _ref_lines(list(tricky))

    big = "data: " + ("a" * 200_000) + "\n\n"
    big_chunks = [big[i:i + 512] for i in range(0, len(big), 512)]
    assert asyncio.run(_collect(big_chunks)) == _ref_lines(big_chunks)


def test_s6_repetition_detector_parity() -> None:
    from penna.model.repetition import RepetitionConfig, RepetitionDetector

    phrase = "repeating-phrase-with-enough-distinct-chars-123456! "
    full_phrase = ("unique lead-in header 0123456789 " * 50) + (phrase * 5)
    for step in (1, 3, len(full_phrase)):
        det = RepetitionDetector(RepetitionConfig(max_repeats=4, min_pattern_chars=24))
        alert = None
        for i in range(0, len(full_phrase), step):
            alert = det.feed("text", full_phrase[i:i + step])
            if alert is not None:
                break
        assert alert is not None
        assert alert.reason == "phrase_loop"

    line = "duplicate status line 98765\n"
    full_lines = line * 6
    for step in (2, 7, len(full_lines)):
        det = RepetitionDetector(RepetitionConfig(max_line_repeats=6))
        alert = None
        for i in range(0, len(full_lines), step):
            alert = det.feed("text", full_lines[i:i + step])
            if alert is not None:
                break
        assert alert is not None
        assert alert.reason == "line_loop"

    det_run = RepetitionDetector(RepetitionConfig(max_channel_chars=100))
    res = det_run.feed("text", "".join(f"{i:02d}" for i in range(60)))
    assert res is not None and res.reason.startswith("runaway:")


def test_s7_session_incremental_replay_matches_unanswered_oracle(tmp_path: Path) -> None:
    from penna.context.session import Session, _unanswered

    wal = tmp_path / "inc_replay.jsonl"
    recs: list[dict[str, object]] = [
        {"kind": "message", "message": {"role": "user", "content": "start"}},
        {"kind": "message", "message": {
            "role": "assistant", "content": "",
            "tool_calls": [{"id": "c1", "function": {"name": "Read", "arguments": "{}"}},
                           {"id": "c2", "function": {"name": "Edit", "arguments": "{}"}}],
        }},
        {"kind": "message", "message": {"role": "tool", "tool_call_id": "c1", "content": "ok"}},
        {"kind": "turn_cancelled"},
        {"kind": "message", "message": {"role": "tool", "tool_call_id": "c2", "content": "done"}},
        {"kind": "append_user_note", "text": "note-1"},
        {"kind": "message", "message": {
            "role": "assistant", "content": "",
            "tool_calls": [{"id": "c3", "function": {"name": "Bash", "arguments": "{}"}}],
        }},
        {"kind": "turn_cancelled"},
        {"kind": "compact", "messages": [{"role": "user", "content": "summary"}]},
        {"kind": "message", "message": {
            "role": "assistant", "content": "",
            "tool_calls": [{"id": "c4", "function": {"name": "Grep", "arguments": "{}"}}],
        }},
        {"kind": "turn_cancelled"},
        {"kind": "rewind", "messages": [{"role": "user", "content": "start"}], "cut_at": 1, "epoch": 1},
        {"kind": "turn_cancelled"},
    ]
    wal.write_text("\n".join(json.dumps(r) for r in recs) + "\n", encoding="utf-8")

    s_inc = Session(tmp_path / "inc.jsonl", persist=False)
    s_ref = Session(tmp_path / "ref.jsonl", persist=False)
    expected_cancelled: set[str] = set()
    for r in recs:
        s_inc._apply(r)
        if r["kind"] == "message" and isinstance(r.get("message"), dict) and r["message"].get("role") == "tool":
            expected_cancelled.discard(str(r["message"].get("tool_call_id")))
        if r["kind"] == "turn_cancelled":
            expected_cancelled.update(tc_id for tc_id, _ in _unanswered(s_ref.messages))
        s_ref._apply(r)
        if r["kind"] == "turn_cancelled":
            assert s_inc._cancelled == expected_cancelled

    s_inc.messages.append({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": "ext1", "function": {"name": "Read", "arguments": "{}"}}],
    })
    s_inc._apply({"kind": "turn_cancelled"})
    assert "ext1" in s_inc._cancelled
    assert isinstance(s_inc._pending_disk, list)


def test_s7_compact_search_and_redact_parity(tmp_path: Path) -> None:
    from penna.context.compact import MessageTokenMemo, select_recent_tail
    from penna.context.compact_clearing import externalize_tool_call_inputs
    from penna.tools.files.search import ignored_dirs
    from penna.utils.redact import redact

    msgs: list[dict[str, object]] = []
    for i in range(60):
        msgs.append({"role": "user", "content": f"u{i}"})
        if i % 3 == 0:
            cid = f"tc{i}"
            msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": cid, "function": {"name": "Read", "arguments": "{}"}}]})
            msgs.append({"role": "tool", "tool_call_id": cid, "content": f"res-{i}" * 20})
        else:
            msgs.append({"role": "assistant", "content": f"a{i}" * 10})

    memo = MessageTokenMemo()
    for max_tok in (0, 200, 1000):
        for max_rounds in (0, 2, 6):
            a = select_recent_tail(msgs, keep_turns=10, max_tokens=max_tok, max_tail_rounds=max_rounds)
            b = select_recent_tail(msgs, keep_turns=10, max_tokens=max_tok, max_tail_rounds=max_rounds, memo=memo)
            assert a == b
            if max_rounds > 0 and len(a) > 0:
                rounds = sum(1 for m in a if m.get("role") == "assistant" and m.get("tool_calls"))
                assert rounds <= max_rounds

    bad_msgs: list[dict[str, object]] = [
        {"role": "assistant", "content": "", "tool_calls": [{"id": "m1", "function": {"name": "Write", "arguments": "{bad json" + ("x" * 2000)}}]},
        {"role": "tool", "tool_call_id": "m1", "content": "error: bad json"},
    ]
    out, changed = externalize_tool_call_inputs(bad_msgs, max_chars=200, spill_dir=tmp_path / "spill", workdir=tmp_path)
    assert changed == 1
    assert "_externalized" in str(out[0]["tool_calls"][0]["function"]["arguments"])  # type: ignore[index]

    # ignored_dirs cache observes .gitignore edits with same byte length and bumped mtime_ns
    gi = tmp_path / ".gitignore"
    gi.write_text("alpha/\n", encoding="utf-8")
    assert "alpha" in ignored_dirs(tmp_path)
    old_ns = gi.stat().st_mtime_ns
    gi.write_text("bravo/\n", encoding="utf-8")
    os.utime(gi, ns=(old_ns + 10_000_000, old_ns + 10_000_000))
    res = ignored_dirs(tmp_path)
    assert "bravo" in res and "alpha" not in res

    mixed = "Authorization: Bearer abcdef123456 token=supersecret999"
    red = redact(mixed)
    assert "abcdef123456" not in red and "supersecret999" not in red
    plain = "ordinary log line 1234567890 src/foo/bar.py\n" * 50
    assert redact(plain) == plain


def test_s8_cold_start_no_heavy_imports() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    checks = {
        "penna.context.session": ("httpx", "asyncio", "ssl"),
        "penna.context.memory.store": ("httpx", "asyncio", "ssl"),
        "penna.model.tiers": ("httpx", "asyncio", "ssl"),
        "penna.model.json_repair": ("httpx", "asyncio", "ssl"),
        "penna.runtime.core.hook_origin": ("httpx", "asyncio", "ssl"),
        "penna.runtime.agent.defs": ("httpx",),
        "penna.tools.files.read": ("httpx",),
    }
    for mod, forbidden in checks.items():
        code = f"import sys, {mod}; bad = [x for x in {forbidden!r} if x in sys.modules]; assert not bad, bad"
        p = subprocess.run([sys.executable, "-c", code], cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert p.returncode == 0, f"{mod} unexpectedly imported heavy module(s): {p.stderr}"


def test_s8_model_pool_reexports_model_tiers() -> None:
    from penna.model.pool import MODEL_TIERS, normalize_tier, parse_tier_hint

    assert MODEL_TIERS == ("tier1", "tier2")
    assert normalize_tier("fast") == "tier2"
    assert parse_tier_hint("primary") == "tier1"


def test_s2_writer_loop_isolates_failing_job_and_serialization_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ExplodingStr:
        def __str__(self) -> str:
            raise RuntimeError("boom-serialize")

    root = tmp_path / "trace_isolate"
    root.mkdir()
    tr = Trace(root)
    real_put_sync = tr._put_sync

    def _flaky_put(rel: str, text: str) -> bool:
        if rel == "prompts/bad.txt":
            raise RuntimeError("boom-put")
        return real_put_sync(rel, text)

    monkeypatch.setattr(tr, "_put_sync", _flaky_put)

    async def _run() -> None:
        tr.record("obs", agent="lead", idx=0)
        tr._put_once("prompts/bad.txt", "bad")
        tr._put_once("prompts/good.txt", "good")
        tr.record("obs", agent="lead", idx=1)
        tr.record("obs", agent="lead", idx=2, payload=_ExplodingStr())
        tr.record("obs", agent="lead", idx=3)
        assert tr.flush(timeout=10.0)
        tr.close(timeout=5.0)

    asyncio.run(_run())
    assert "prompts/bad.txt" not in tr._files_known_to_exist
    assert (root / "prompts" / "good.txt").read_text(encoding="utf-8") == "good"
    rows = [json.loads(ln) for ln in (root / "events.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert [int(r["idx"]) for r in rows] == [0, 1, 3]
    assert any("boom-put" in err for err in tr.write_errors)
    assert any("boom-serialize" in err for err in tr.write_errors)


def test_s7_session_open_calls_normalizes_ids_and_resyncs_mutations(tmp_path: Path) -> None:
    from penna.context.session import Session, _unanswered

    s = Session(tmp_path / "norm.jsonl", persist=False)
    s._apply({"kind": "message", "message": {
        "role": "assistant", "content": "",
        "tool_calls": [
            {"id": 101, "function": {"name": "Read", "arguments": "{}"}},
            {"id": "102", "function": {"name": "Edit", "arguments": "{}"}},
            {"id": 103, "function": {"name": "Bash", "arguments": "{}"}},
        ],
    }})
    s._apply({"kind": "message", "message": {"role": "tool", "tool_call_id": 101, "content": "ok"}})
    s._apply({"kind": "message", "message": {"role": "tool", "tool_call_id": 102, "content": "ok"}})
    assert _unanswered(s.messages) == [("103", "Bash")]
    s._apply({"kind": "turn_cancelled"})
    assert s._cancelled == {"103"}

    s._rebuild_open_calls()
    s._apply({"kind": "turn_cancelled"})
    assert s._cancelled == {"103"}

    s.messages.append({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": 104, "function": {"name": "Grep", "arguments": "{}"}}],
    })
    s._apply({"kind": "append_user_note", "text": "note"})
    s._apply({"kind": "turn_cancelled"})
    assert "104" in s._cancelled

    s.messages.append({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": 105, "function": {"name": "Glob", "arguments": "{}"}}],
    })
    s.clear_outputs([{"index": 1, "tool_call_id": "101", "content": "cleared"}])
    s._apply({"kind": "turn_cancelled"})
    assert "105" in s._cancelled

    s.messages.append({
        "role": "assistant", "content": "",
        "tool_calls": [{"id": 106, "function": {"name": "Write", "arguments": "{}"}}],
    })
    s.replace([
        {"role": "assistant", "content": "", "tool_calls": [{"id": 201, "function": {"name": "Read", "arguments": "{}"}}]},
    ])
    s._apply({"kind": "turn_cancelled"})
    assert "106" not in s._cancelled
    assert "201" in s._cancelled

    s.rewind(0)
    assert _unanswered(s.messages) == []
    s._cancelled.clear()
    s._apply({"kind": "turn_cancelled"})
    assert s._cancelled == set()
