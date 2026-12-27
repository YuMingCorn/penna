"""Behavioral, durability, and security equivalence tests for Forge v8 speed optimizations."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from penna.context.project import ProjectContext, Skill, skill_command_message
from penna.context.session import Session, _session_file_lock, sessions_dir
from penna.context.session_layout import BUNDLE_WAL_NAME
from penna.context.skills.usage import append_use, read_totals
from penna.utils.file_lock import file_lock
from penna.web import projects as web_projects
from penna.web.hub import WsHub
from penna.web.projection import project_messages_for_web
from penna.web.security import PathContainmentError, contain_path
from penna.web.slash import expand_web_skills, extract_loaded_skills_from_user_text


class _CollectSocket:
    def __init__(self) -> None:
        self.frames: list[str] = []
        self.closed = False

    async def send_text(self, data: str) -> None:
        self.frames.append(data)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed = True


def _make_dir_link(link_path: Path, target_dir: Path) -> bool:
    """Create a symlink or Windows NTFS junction pointing at target_dir; return False if unsupported."""
    try:
        link_path.symlink_to(target_dir, target_is_directory=True)
        return True
    except OSError:
        if sys.platform == "win32":
            res = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
                capture_output=True,
                check=False,
            )
            return res.returncode == 0
        return False


def test_contain_path_valid_traversal_and_edge_cases(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    sibling = tmp_path / "ws2"
    ws.mkdir()
    sibling.mkdir()
    (sibling / "secret.txt").write_text("secret", encoding="utf-8")
    target = ws / "src" / "penna" / "web" / "mod.py"
    target.parent.mkdir(parents=True)
    target.write_text("# ok\n", encoding="utf-8")

    expected = Path(os.path.realpath(str(target)))
    assert contain_path(ws, "src/penna/web/mod.py") == expected
    assert contain_path(ws, "./src/penna/web/mod.py") == expected
    assert contain_path(ws, "src/penna/../penna/web/mod.py") == expected

    # Deep non-existent tail stays strictly inside workspace.
    missing = contain_path(ws, "src/penna/web/new_dir/deep/file.py")
    assert missing == Path(os.path.realpath(str(ws / "src" / "penna" / "web"))) / "new_dir" / "deep" / "file.py"

    # Filename containing '..' substring is valid when it is not a parent segment.
    dotted = contain_path(ws, "src/penna/web/a..b.py")
    assert dotted.name == "a..b.py"

    # Root allowed vs rejected.
    resolved_ws = Path(os.path.realpath(str(ws)))
    assert contain_path(ws, ".", allow_root=True) == resolved_ws
    assert contain_path(ws, "", allow_root=True) == resolved_ws
    with pytest.raises(PathContainmentError):
        contain_path(ws, ".")
    with pytest.raises(PathContainmentError):
        contain_path(ws, "")
    with pytest.raises(PathContainmentError):
        contain_path(ws, "src/ok\x00evil.py")

    # Escapes: traversal, sibling prefix collision, absolute outside path.
    with pytest.raises(PathContainmentError):
        contain_path(ws, "../ws2/secret.txt")
    with pytest.raises(PathContainmentError):
        contain_path(ws, "src/../../ws2/secret.txt")
    with pytest.raises(PathContainmentError):
        contain_path(ws, str(sibling / "secret.txt"))
    with pytest.raises(PathContainmentError):
        contain_path(ws, str(ws / "nonexistent" / ".." / ".." / "ws2" / "secret.txt"))


def test_contain_path_blocks_link_escape_and_retarget(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    inside = ws / "safe_dir"
    outside = tmp_path / "outside"
    inside.mkdir(parents=True)
    outside.mkdir()
    (inside / "ok.txt").write_text("ok", encoding="utf-8")
    (outside / "secret.txt").write_text("nope", encoding="utf-8")

    link = ws / "link"
    if not _make_dir_link(link, inside):
        pytest.skip("Directory symlink/junction creation not permitted in this environment")

    # Initially pointing inside workspace succeeds.
    assert contain_path(ws, "link/ok.txt") == Path(os.path.realpath(str(inside / "ok.txt")))
    assert contain_path(ws, "link/new/missing.txt").name == "missing.txt"

    # Re-targeting the same path outside workspace must be blocked immediately (no stale cache).
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True, check=False)
    else:
        link.unlink()
    assert _make_dir_link(link, outside)
    with pytest.raises(PathContainmentError):
        contain_path(ws, "link/secret.txt")
    with pytest.raises(PathContainmentError):
        contain_path(ws, "link/new/missing.txt")


def test_contain_path_leaf_as_is_preserves_leaf_symlink(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    outside = tmp_path / "outside"
    ws.mkdir()
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_text("nope", encoding="utf-8")
    link = ws / "out_link.txt"
    try:
        link.symlink_to(outside_file)
    except OSError:
        pytest.skip("File symlink creation not permitted in this environment")

    # follow_all blocks symlink escape; leaf_as_is resolves parent only and returns the link path itself.
    with pytest.raises(PathContainmentError):
        contain_path(ws, "out_link.txt", mode="follow_all")
    kept = contain_path(ws, "out_link.txt", mode="leaf_as_is")
    assert kept == Path(os.path.realpath(str(ws))) / "out_link.txt"


def test_usage_append_lazy_mkdir_and_deleted_parent_recovery(tmp_path: Path) -> None:
    usage_file = tmp_path / "nested" / "dir" / "skill-usage.jsonl"
    assert not usage_file.parent.exists()

    append_use(usage_file, "demo", "slash", ts=1_700_000_001.0)
    append_use(usage_file, "demo", "slash", ts=1_700_000_002.0)
    totals = read_totals(usage_file)
    assert totals["demo"].count == 2
    assert totals["demo"].last_used == 1_700_000_002.0

    # Deleting parent directory must trigger lazy mkdir recovery cleanly (fresh file has 1 entry).
    shutil.rmtree(tmp_path / "nested")
    append_use(usage_file, "demo", "tool", ts=1_700_000_003.0)
    assert read_totals(usage_file)["demo"].count == 1


def test_file_lock_create_parent_and_session_reuse_lock_path(tmp_path: Path) -> None:
    missing_parent = tmp_path / "locks" / "sub" / "a.lock"
    with pytest.raises(FileNotFoundError):
        with file_lock(missing_parent, 1.0, create_parent=False):
            pass

    with file_lock(missing_parent, 1.0, create_parent=True):
        assert missing_parent.is_file()

    # Session caches lock_path matching layout.lock_path and recovers if parent folder is removed.
    wal = tmp_path / "sess_bundle" / BUNDLE_WAL_NAME
    sess = Session(path=wal, messages=[])
    assert sess._lock_path == sess.layout.lock_path
    sess.log("note", text="first")
    assert wal.is_file()
    with _session_file_lock(sess.path, lock_path=sess._lock_path, lock_key=sess._lock_key):
        sess.log("note", text="reentrant")
    lines = [json.loads(line) for line in wal.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [r["text"] for r in lines] == ["first", "reentrant"]

    shutil.rmtree(wal.parent)
    sess.log("note", text="after_rm")
    lines_after = [json.loads(line) for line in wal.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [r["text"] for r in lines_after] == ["after_rm"]


def test_expand_and_extract_skills_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    sk_path = ws / "SKILL.md"
    sk_path.write_text("---\nname: demo\ndescription: Demo skill\n---\nFollow steps.\n", encoding="utf-8")
    sk = Skill(name="demo", description="Demo skill", path=sk_path, source="project")
    project = ProjectContext(workdir=ws, skills={"demo": sk}, trusted=True)
    sess = Session(path=tmp_path / "s.jsonl", messages=[])

    expanded = expand_web_skills("/demo inspect files", project, sess)
    assert expanded is not None
    assert expanded.display_prompt == "inspect files"
    assert expanded.model_prompt == skill_command_message(sk, "/demo", "inspect files", ())
    assert [m.name for m in expanded.skills] == ["demo"]

    cleaned, metas = extract_loaded_skills_from_user_text(expanded.model_prompt)
    assert cleaned == "inspect files"
    assert metas == [{"name": "demo", "command": "/demo"}]
    assert project.skill_usage("project")["demo"].count == 1
    assert "skill_loaded" in (tmp_path / "s.jsonl").read_text(encoding="utf-8")


def test_scan_session_summaries_prefilter_unicode_escape_and_invalid_lines(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    sdir = sessions_dir(ws)
    bdir = sdir / "sess-eq-01"
    bdir.mkdir(parents=True)
    wal = bdir / BUNDLE_WAL_NAME
    # Includes: skipped metadata line, JSON \u-escaped "message" key, malformed JSON, invalid UTF-8, compact reset.
    raw_lines = [
        b'{"kind":"usage","tokens":123}\n',
        b'{"kind":"\\u006dessage","message":{"role":"user","content":"Hello unicode escape"}}\n',
        b"{not json at all\n",
        b'{"kind":"message","message":{"role":"assistant","content":"ok \xff bad"}}\n',
        b'{"kind":"compact","messages":[{"role":"user","content":"a"},{"role":"assistant","content":"b"}]}\n',
        b'{"kind":"message","message":{"role":"user","content":"After compact"}}\n',
    ]
    wal.write_bytes(b"".join(raw_lines))

    with web_projects._SESSION_SUMMARY_CACHE_LOCK:
        web_projects._SESSION_SUMMARY_CACHE.clear()
    summaries = web_projects.scan_session_summaries("proj-eq", ws, limit=10)
    assert len(summaries) == 1
    assert summaries[0].title == "Hello unicode escape"
    assert summaries[0].message_count == 3


def test_ws_hub_encoder_parity_and_cross_thread_broadcast() -> None:
    async def _run() -> None:
        hub = WsHub()
        s1 = _CollectSocket()
        s2 = _CollectSocket()
        c1 = hub.register("c1", s1)
        hub.register("c2", s2)

        ts = datetime(2026, 12, 27, 4, 0, tzinfo=timezone.utc)
        payload: dict[str, object] = {"text": "你好 🚀", "when": ts, "idx": 1}
        assert hub.broadcast("delta", payload, droppable=False) == 2

        # Cross-thread broadcast must still deliver identically via call_soon_threadsafe.
        thread_sent: list[int] = []

        def _bg() -> None:
            thread_sent.append(hub.broadcast("status", {"msg": "from-thread"}, droppable=False))

        t = threading.Thread(target=_bg)
        t.start()
        t.join()
        assert thread_sent == [2]
        await asyncio.sleep(0)

        # Direct send_to parity.
        assert hub.send_to(c1, "ping", {"n": 7}) is True

        # Yield until background writers flush.
        for _ in range(10):
            await asyncio.sleep(0)

        expected_first = json.dumps({"type": "delta", "seq": 1, **payload}, ensure_ascii=False, default=str)
        assert s1.frames[0] == expected_first
        assert s2.frames[0] == expected_first
        assert json.loads(s1.frames[1]) == {"type": "status", "seq": 2, "msg": "from-thread"}
        assert json.loads(s2.frames[1]) == {"type": "status", "seq": 2, "msg": "from-thread"}
        assert json.loads(s1.frames[2]) == {"type": "ping", "seq": 3, "n": 7}

        await hub.close_all()
        assert hub.broadcast("after_close", {"ok": True}) == 0

    asyncio.run(_run())


def test_project_messages_for_web_parity_smoke() -> None:
    msgs: list[dict[str, object]] = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "running",
            "tool_calls": [{"id": "t1", "function": {"name": "Read", "arguments": '{"a":1}'}}],
        },
        {"role": "tool", "tool_call_id": "t1", "name": "Read", "content": "done"},
    ]
    out = project_messages_for_web("s1", msgs, project_id="p1")
    assert [item["role"] for item in out] == ["user", "assistant", "tool"]
    assert out[1]["toolCalls"] == [{"id": "t1", "name": "Read", "args": {"a": 1}}]
