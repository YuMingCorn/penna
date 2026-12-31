"""Equivalence and edge-case tests for Forge Round 8 Slice 8C (web/session I/O hot paths)."""

from __future__ import annotations

import json
import os
import random
from collections.abc import Sequence
from pathlib import Path

import pytest

from penna.cli.commands import rewind_cmd
from penna.cli.views import collect_stats
from penna.context.session import sessions_dir
from penna.context.session_layout import BUNDLE_WAL_NAME
from penna.permission.checkpoint import Checkpoint
from penna.web import projection as web_projection
from penna.web import projects as web_projects
from penna.web.rewind_ops import rewind_timeline_payload
from penna.web.routes_files import _DEFAULT_SKIP_DIRS, _list_file_tree_sync


def _reference_active_regular(
    checkpoints: Sequence[Checkpoint],
    branch_cuts: Sequence[tuple[int, int]],
) -> list[Checkpoint]:
    regular: list[Checkpoint] = []
    for cp in checkpoints:
        if cp.undo:
            continue
        pos = cp.msg_index if cp.msg_index is not None else cp.turn
        if any(cp.epoch <= cut_ep and pos >= cut_at for cut_ep, cut_at in branch_cuts):
            continue
        regular.append(cp)
    kept_rev: list[Checkpoint] = []
    min_idx: int | None = None
    for cp in reversed(regular):
        if cp.msg_index is not None:
            if min_idx is not None and min_idx <= cp.msg_index:
                continue
            min_idx = cp.msg_index
        kept_rev.append(cp)
    kept_rev.reverse()
    return kept_rev


def _reference_match(
    msg_index: int,
    checkpoints: Sequence[Checkpoint],
    branch_cuts: Sequence[tuple[int, int]],
) -> Checkpoint | None:
    regular = _reference_active_regular(checkpoints, branch_cuts)
    if not regular:
        return None
    exact = next((cp for cp in reversed(regular) if cp.msg_index == msg_index), None)
    if exact is not None:
        return exact
    indexed_after = [cp for cp in regular if cp.msg_index is not None and cp.msg_index > msg_index]
    if indexed_after:
        return min(indexed_after, key=lambda cp: (cp.msg_index if cp.msg_index is not None else 0, -cp.id))
    legacy_after = [cp for cp in regular if cp.msg_index is None and cp.turn >= msg_index]
    if legacy_after:
        return min(legacy_after, key=lambda cp: (cp.turn, -cp.id))
    return None


# ---------------------------------------------------------------------------
# W1: routes_files._list_file_tree_sync
# ---------------------------------------------------------------------------
def test_list_file_tree_sync_ordering_skips_subdir_and_truncation(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    for skip in (".git", "node_modules", "__pycache__"):
        (proj / skip).mkdir()
    sub = proj / "SubDir"
    sub.mkdir()
    (sub / "zeta.txt").write_bytes(b"hello")
    (sub / "Alpha.txt").write_bytes(b"world!")
    (sub / "inner_dir").mkdir()

    # Subdirectory listing: dirs first, case-insensitive, proper relative path prefix
    status, payload = _list_file_tree_sync(str(proj), "SubDir", False)
    assert status == 200
    assert payload["path"] == "SubDir"
    assert payload["truncated"] is False
    entries = payload["entries"]
    assert isinstance(entries, list)
    assert [e["name"] for e in entries] == ["inner_dir", "Alpha.txt", "zeta.txt"]
    assert [e["path"] for e in entries] == ["SubDir/inner_dir", "SubDir/Alpha.txt", "SubDir/zeta.txt"]
    assert entries[0]["kind"] == "dir" and entries[0]["size"] == 0 and entries[0]["isDir"] is True
    assert entries[1]["kind"] == "file" and entries[1]["size"] == 6 and entries[1]["isDir"] is False

    # Root listing hides _DEFAULT_SKIP_DIRS when show_hidden=False, shows when True
    status_hidden, payload_hidden = _list_file_tree_sync(str(proj), "", False)
    assert status_hidden == 200
    hidden_entries = payload_hidden["entries"]
    assert isinstance(hidden_entries, list)
    names_hidden = {e["name"] for e in hidden_entries}
    assert names_hidden.isdisjoint(_DEFAULT_SKIP_DIRS)
    assert "SubDir" in names_hidden

    status_shown, payload_shown = _list_file_tree_sync(str(proj), "", True)
    assert status_shown == 200
    shown_entries = payload_shown["entries"]
    assert isinstance(shown_entries, list)
    names_shown = {e["name"] for e in shown_entries}
    assert {".git", "node_modules", "__pycache__", "SubDir"} <= names_shown

    # Exact 500-entry boundary: 500 dirs -> truncated=False; +1 file -> truncated=True
    cap_dir = tmp_path / "cap500"
    cap_dir.mkdir()
    for i in range(500):
        (cap_dir / f"d_{i:03d}").mkdir()
    st500, p500 = _list_file_tree_sync(str(cap_dir), "", False)
    assert st500 == 200
    entries500 = p500["entries"]
    assert isinstance(entries500, list)
    assert len(entries500) == 500
    assert p500["truncated"] is False

    (cap_dir / "extra_file.txt").write_text("x", encoding="utf-8")
    st501, p501 = _list_file_tree_sync(str(cap_dir), "", False)
    assert st501 == 200
    entries501 = p501["entries"]
    assert isinstance(entries501, list)
    assert len(entries501) == 500
    assert p501["truncated"] is True


def test_list_file_tree_sync_error_and_symlink_handling(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    f = proj / "plain.txt"
    f.write_text("abc", encoding="utf-8")

    # Path traversal -> 403; non-directory -> 400
    assert _list_file_tree_sync(str(proj), "../outside", False)[0] == 403
    assert _list_file_tree_sync(str(proj), "plain.txt", False)[0] == 400

    # Symlink handling when OS grants symlink creation
    link_file = proj / "link_to_file.txt"
    broken_link = proj / "broken_link"
    try:
        os.symlink(f, link_file)
        os.symlink(proj / "does_not_exist", broken_link)
    except OSError:
        pytest.skip("OS does not allow unprivileged symlinks")

    status, payload = _list_file_tree_sync(str(proj), "", False)
    assert status == 200
    sym_entries = payload["entries"]
    assert isinstance(sym_entries, list)
    by_name = {e["name"]: e for e in sym_entries}
    assert by_name["link_to_file.txt"]["isSymlink"] is True
    assert by_name["link_to_file.txt"]["kind"] == "symlink"
    assert by_name["link_to_file.txt"]["isDir"] is False
    assert by_name["broken_link"]["isSymlink"] is True
    assert by_name["broken_link"]["kind"] == "symlink"
    assert by_name["broken_link"]["isDir"] is False


# ---------------------------------------------------------------------------
# W2a: CheckpointMatcher & match_checkpoint_for_turn (web + cli)
# ---------------------------------------------------------------------------
def test_checkpoint_matcher_randomized_equivalence_web_and_cli() -> None:
    rng = random.Random(20260808)
    for _trial in range(120):
        n_cps = rng.randint(0, 25)
        n_cuts = rng.randint(0, 8)
        cuts: list[tuple[int, int]] = [
            (rng.randint(0, 6), rng.randint(0, 20)) for _ in range(n_cuts)
        ]
        checkpoints: list[Checkpoint] = []
        for i in range(n_cps):
            is_legacy = rng.random() < 0.25
            msg_idx = None if is_legacy else rng.randint(0, 20)
            checkpoints.append(
                Checkpoint(
                    id=rng.randint(1, 10) if rng.random() < 0.3 else i + 1,
                    tree_sha=f"{(i + 1):040x}",
                    label=f"cp-{i}",
                    turn=rng.randint(0, 20),
                    files=(f"f{i}.py",),
                    file_count=1,
                    undo=rng.random() < 0.2,
                    msg_index=msg_idx,
                    epoch=rng.randint(0, 6),
                )
            )

        ref_regular = _reference_active_regular(checkpoints, cuts)
        assert web_projection.active_regular_checkpoints(checkpoints, cuts) == ref_regular
        assert rewind_cmd._active_regular_checkpoints(checkpoints, cuts) == ref_regular

        web_matcher = web_projection.CheckpointMatcher(checkpoints, cuts)
        cli_matcher = rewind_cmd._CheckpointMatcher(checkpoints, cuts)
        for query_idx in range(-1, 23):
            expected = _reference_match(query_idx, checkpoints, cuts)
            assert web_matcher.match(query_idx) == expected
            assert web_projection.match_checkpoint_for_turn(query_idx, checkpoints, cuts) == expected
            assert cli_matcher.match(query_idx) == expected
            assert rewind_cmd._match_checkpoint_for_turn(query_idx, checkpoints, branch_cuts=cuts) == expected


def test_rewind_timeline_and_cli_build_points_parity() -> None:
    cuts = [(0, 10), (2, 4)]
    checkpoints = [
        Checkpoint(id=1, tree_sha="1" * 40, label="early", turn=0, files=("a.py",), file_count=1, msg_index=0, epoch=0),
        Checkpoint(id=2, tree_sha="2" * 40, label="cut-by-ep2", turn=6, files=("b.py",), file_count=1, msg_index=6, epoch=1),
        Checkpoint(id=3, tree_sha="3" * 40, label="undo", turn=8, files=("c.py",), file_count=1, undo=True, msg_index=8, epoch=3),
        Checkpoint(id=4, tree_sha="4" * 40, label="legacy", turn=12, files=("d.py",), file_count=1, msg_index=None, epoch=3),
    ]
    turns = [(0, "turn0"), (6, "turn6"), (12, "turn12"), (16, "turn16")]

    class _SessionStub:
        branch_cuts = cuts

        def user_turn_points(self) -> list[tuple[int, str]]:
            return turns

    class _MgrStub:
        disabled_reason = ""

        def list(self) -> list[Checkpoint]:
            return checkpoints

        def is_git(self) -> bool:
            return True

    class _Box:
        def __init__(self, **kw: object) -> None:
            for k, v in kw.items():
                setattr(self, k, v)

    class _HostStub:
        def get_or_load_session(self, project_id: str, session_id: str) -> object:
            return _Box(agent=_Box(scope=_Box(session=_SessionStub()), services=_Box(checkpoints=_MgrStub())))

    web_payload = rewind_timeline_payload(_HostStub(), "p", "s")
    cli_points = rewind_cmd._build_rewind_points(_SessionStub(), checkpoints)

    web_pts = web_payload["points"]
    assert isinstance(web_pts, list)
    web_ids = [pt["checkpointId"] for pt in reversed(web_pts)]
    cli_ids = [pt.checkpoint_id for pt in cli_points]
    assert web_ids == cli_ids == [1, 4, 4, None]


# ---------------------------------------------------------------------------
# W2b: _SYNTHETIC_OPEN_RE soundness & project_messages_for_web parity
# ---------------------------------------------------------------------------
def test_synthetic_open_prefilter_covers_every_synthetic_tag() -> None:
    all_tags = [
        *web_projection._SYNTHETIC_USER_TAGS.split("|"),
        "conversation-summary",
        "user-steering",
    ]
    for tag in all_tags:
        sample = f"<{tag}>payload</{tag}>\nactual user text"
        assert web_projection._SYNTHETIC_OPEN_RE.search(sample) is not None, (
            f"_SYNTHETIC_OPEN_RE missed tag <{tag}>"
        )
        projected = web_projection.project_messages_for_web("s1", [{"role": "user", "content": sample}])
        assert len(projected) == 1
        if tag == "user-steering":
            assert projected[0]["content"] == "payload\nactual user text"
        elif tag == "conversation-summary":
            assert projected[0]["role"] == "system"
            assert projected[0]["eventKind"] == "compaction"
        else:
            assert projected[0]["content"] == "actual user text"


def test_project_messages_reasoning_fallback_when_empty_reasoning_content() -> None:
    msgs: list[dict[str, object]] = [
        {"role": "assistant", "content": "ok", "reasoning_content": "", "_thinking": "fallback thought"},
        {"role": "assistant", "content": "ok2", "reasoning_content": [], "_thinking": ["part1", " part2"]},
    ]
    projected = web_projection.project_messages_for_web("s2", msgs)
    assert projected[0]["thinking"] == "fallback thought"
    assert projected[1]["thinking"] == "part1 part2"


# ---------------------------------------------------------------------------
# W5.scan: web/projects.py edge cases
# ---------------------------------------------------------------------------
def test_scan_session_summaries_truncated_brace_crlf_compact_and_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    sdir = sessions_dir(ws)
    sdir.mkdir(parents=True)

    # 1. CRLF WAL with compact reset, duplicate kind key, and truncated tail ending in '}' at _MAX_SCAN_BYTES
    b1 = sdir / "20261201T120000_0001"
    b1.mkdir()
    wal1 = b1 / BUNDLE_WAL_NAME
    head_lines = [
        json.dumps({"kind": "meta", "session_id": b1.name}) + "\r\n",
        json.dumps({"kind": "message", "message": {"role": "user", "content": "Title CRLF"}}) + "\r\n",
        json.dumps({"kind": "message", "message": {"role": "assistant", "content": "a1"}}) + "\r\n",
        json.dumps({"kind": "compact", "messages": [{"role": "user", "content": "s1"}, {"role": "assistant", "content": "s2"}]}) + "\r\n",
        json.dumps({"kind": "message", "message": {"role": "assistant", "content": "mentions \"compact\" in text"}}) + "\r\n",
        '{"kind": "message", "message": {"role": "user", "content": "x"}, "kind": "meta"}\r\n',
    ]
    head_bytes = "".join(head_lines).encode("utf-8")
    # Craft a truncated last line whose byte at _MAX_SCAN_BYTES - 1 is literally '}' (not valid JSON!)
    prefix_trunc = b'{"kind": "message", "message": {"role": "assistant", "content": "'
    remaining = web_projects._MAX_SCAN_BYTES - len(head_bytes) - len(prefix_trunc)
    assert remaining > 10
    trunc_line = prefix_trunc + (b"z" * (remaining - 1)) + b"}" + b'still_open"}\n'
    wal1.write_bytes(head_bytes + trunc_line)
    os.utime(wal1, (1_750_000_010.0, 1_750_000_010.0))

    # 2. Additional sessions to test heapq.nlargest top-K ordering and limit=0
    for idx in range(2, 6):
        bd = sdir / f"2026120{idx}T120000_000{idx}"
        bd.mkdir()
        wp = bd / BUNDLE_WAL_NAME
        wp.write_text(
            json.dumps({"kind": "message", "message": {"role": "user", "content": f"Sess {idx}"}}) + "\n",
            encoding="utf-8",
        )
        ts = 1_750_000_000.0 + idx * 100
        os.utime(wp, (ts, ts))

    with web_projects._SESSION_SUMMARY_CACHE_LOCK:
        web_projects._SESSION_SUMMARY_CACHE.clear()

    assert web_projects.scan_session_summaries("p1", ws, limit=0) == []

    top3 = web_projects.scan_session_summaries("p1", ws, limit=3)
    assert [s.id for s in top3] == [
        "20261205T120000_0005",
        "20261204T120000_0004",
        "20261203T120000_0003",
    ]

    all_items = web_projects.scan_session_summaries("p1", ws, limit=10)
    by_id = {s.id: s for s in all_items}
    s1 = by_id["20261201T120000_0001"]
    assert s1.title == "Title CRLF"
    # compact reset to 2 + 1 message mentioning "compact" = 3 (duplicate "kind":"meta" ignored, truncated '}' ignored)
    assert s1.message_count == 3


# ---------------------------------------------------------------------------
# W5.stats: cli/views.py streaming collect_stats edge cases
# ---------------------------------------------------------------------------
def test_collect_stats_streaming_edge_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    sdir = sessions_dir(ws)
    sdir.mkdir(parents=True)

    wal = sdir / "20261215T090000_s1.jsonl"
    raw = b"".join(
        [
            b'{"kind":"meta","session_id":"20261215T090000_s1"}\r\n',
            b'["done","tool_calls"]\n',
            b"{broken json with \"done\"\n",
            b'{"kind":"message","message":{"role":"assistant","content":"bad \xff","tool_calls":[{"function":{"name":"Read"}}]}}\r\n',
            b'{"kind":"event","event":{"type":"done","agent":"sub1","turns":9,"duration_s":5.0,"usage":{"prompt_tokens":100,"completion_tokens":20}}}\n',
            b'{"kind":"event","event":{"type":"done","agent":"lead","turns":2,"duration_s":1.5,"stop_reason":"end_turn","usage":{"prompt_tokens":300,"completion_tokens":50}}}\n',
        ]
    )
    wal.write_bytes(raw)

    stats = collect_stats(ws)
    assert stats.sessions == 1
    assert stats.requests == 1
    assert stats.turns == 2
    assert stats.tool_calls == 1
    assert stats.tools["Read"] == 1
    assert stats.prompt_tokens == 400
    assert stats.completion_tokens == 70
    assert stats.duration_s == pytest.approx(1.5)
    assert stats.stops["end_turn"] == 1
    assert stats.days["2026-12-15"] == 1
    assert stats.longest == ("20261215T090000_s1", 1)
