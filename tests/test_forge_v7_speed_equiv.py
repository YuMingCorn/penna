"""Equivalence and behavioral tests for Forge v7 Stage 7A speed optimizations (S1-S4)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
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
from penna.trace.diagnostics import (
    _index_events_by_seq,
    _intervening_events,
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
    # Pre-seed an external line with seq=10 before Trace opens without _open()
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


def test_s3_memory_headers_cache_observes_external_and_internal_edits(tmp_path: Path) -> None:
    mem_dir = tmp_path / "memories"
    mem_dir.mkdir()
    topic = mem_dir / "alpha.md"
    topic.write_text("---\nname: Alpha\ndescription: first version\ntype: project\n---\nbody\n", encoding="utf-8")

    store = FileMemoryStore(root=mem_dir, scope="project")
    h1 = store.headers()
    assert len(h1) == 1
    assert h1[0].description == "first version"

    # Second call hits cache with identical result
    h2 = store.headers()
    assert h2 == h1

    # External in-place edit with SAME byte length + bumped mtime_ns
    old_ns = topic.stat().st_mtime_ns
    topic.write_text("---\nname: Alpha\ndescription: secnd version\ntype: project\n---\nbody\n", encoding="utf-8")
    os.utime(topic, ns=(old_ns + 10_000_000, old_ns + 10_000_000))
    h3 = store.headers()
    assert h3[0].description == "secnd version"

    # Internal write invalidates immediately
    write_memory_checked(
        store,
        "beta.md",
        "---\nname: Beta\ndescription: internal write\ntype: reference\n---\nhello\n",
        today="2026-12-25",
    )
    h4 = store.headers()
    assert {h.rel for h in h4} == {"alpha.md", "beta.md"}

    # Internal delete invalidates immediately
    delete_memory(store, "beta.md")
    h5 = store.headers()
    assert [h.rel for h in h5] == ["alpha.md"]

    # External file removal observed immediately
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

    async def _check() -> tuple[int, int, int, list[float]]:
        tp = fp = fn = 0
        qf1s: list[float] = []
        for q in queries:
            prompt = str(q["query"])
            expected = _ref_keyword_select(headers, prompt, 5)
            actual = keyword_select(headers, prompt, 5)
            assert actual == expected
            sel = await select_relevant_memories(headers, prompt, None, recent_tools=list(q.get("recent_tools") or []))
            assert sel.headers == expected
            # Sanity check token cache matches raw _tokens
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

    tp, fp, fn, qf1s = asyncio.run(_check())
    p = tp / (tp + fp)
    r = tp / (tp + fn)
    micro_f1 = 2 * p * r / (p + r)
    macro_f1 = sum(qf1s) / len(qf1s)
    assert round(micro_f1, 4) == 0.1779
    assert round(macro_f1, 4) == 0.1700

    # is_safe_memory_root caches consistently and rejects .git override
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

    # Non-git dir: must NOT cache failure
    assert mgr.is_git() is False
    assert mgr.repo_status() == (False, [])

    # Initialized empty repo (no commits yet): still False, still NOT cached
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    assert mgr.is_git() is False
    assert mgr.repo_status() == (False, [])

    # First commit: same WorktreeManager instance immediately succeeds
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

    monkeypatch.setattr(wt_mod.subprocess, "run", counting_run)
    # Warm single-call repo_status(): exactly 1 git subprocess
    count = 0
    ok, dirty = mgr.repo_status()
    assert ok is True
    assert dirty == []
    assert count == 1

    # Dirty state must NEVER be cached
    (repo / "untracked.txt").write_text("dirty\n", encoding="utf-8")
    count = 0
    ok2, dirty2 = mgr.repo_status()
    assert ok2 is True
    assert "untracked.txt" in dirty2
    assert count == 1
    (repo / "untracked.txt").unlink()

    # Repeated 5x check cycle on fresh WorktreeManager: <= 16 spawns (down from 75)
    fresh = WorktreeManager(repo)
    count = 0
    for _ in range(5):
        assert fresh.is_git() is True
        assert fresh.main_dirty() == []
        assert len(fresh.list()) == 2
        assert fresh.get("1") is not None
    assert count <= 16
    monkeypatch.undo()

    # remove() refuses dirty worktree and deletes clean worktree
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
