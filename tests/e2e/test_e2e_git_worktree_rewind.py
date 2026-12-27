"""Real E2E tests for Git checkpoints, worktree isolation, MergeWorktree, session rewind/resume,
and file tools (Read, Edit, Write, Glob, Grep) (ADR 0016).

Every test spawns a real `penna` subprocess against real git repos, real loopback HTTP servers,
and real files on disk.
"""

from __future__ import annotations

import json
import os
import struct
import subprocess
import time
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest

from .agent_helpers import run_script, tool_texts, write_files
from .harness import ScriptedModelServer, message_text, run_penna, say, use

# ---- Helpers -------------------------------------------------------------------------------------------------------

def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def _init_git(repo: Path, files: dict[str, str] | None = None, *, commit: bool = True) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "e2e@penna.test")
    _git(repo, "config", "user.name", "Penna E2E")
    payload = files if files is not None else {"README.md": "# initial repo\n", "app.py": "VALUE = 1\n"}
    write_files(repo, payload)
    if commit:
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "initial commit")
    return repo


def _make_png_bytes(width: int = 2, height: int = 2) -> bytes:
    def chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw_rows = b"".join(b"\x00" + (b"\xff\x00\x00" * width) for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw_rows)) + chunk(b"IEND", b"")


def _make_gif_bytes(width: int = 3, height: int = 2) -> bytes:
    return (
        b"GIF89a"
        + struct.pack("<HH", width, height)
        + b"\x80\x00\x00\x00\x00\x00\xff\xff\xff\x2c"
        + struct.pack("<HHHH", 0, 0, width, height)
        + b"\x00\x02\x02\x44\x01\x00\x3b"
    )


def _make_bmp_bytes(width: int = 2, height: int = 2) -> bytes:
    row_bytes = ((width * 3 + 3) // 4) * 4
    pixel_data = b"\x00" * (row_bytes * height)
    dib = struct.pack("<IIIHHIIIIII", 40, width, height, 1, 24, 0, len(pixel_data), 2835, 2835, 0, 0)
    header = b"BM" + struct.pack("<IHHI", 14 + len(dib) + len(pixel_data), 0, 0, 14 + len(dib))
    return header + dib + pixel_data


def _write_minimal_docx(path: Path, paragraph: str) -> None:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{paragraph}</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", doc_xml)


def _write_minimal_xlsx(path: Path, cell_value: str) -> None:
    wb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sales" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    sheet_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>'
        f"{cell_value}</t></is></c></row></sheetData></worksheet>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("xl/workbook.xml", wb_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)


def _session_files(home: Path) -> list[Path]:
    return sorted((home / ".penna" / "projects").rglob("*.jsonl"))


def _allow_merge_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    (home / ".penna").mkdir(parents=True, exist_ok=True)
    (home / ".penna" / "settings.json").write_text(
        json.dumps({"permissions": {"allow": ["MergeWorktree"]}}),
        encoding="utf-8",
    )
    return home


def _create_worktree_commit(repo: Path, wid: str, rel_file: str, content: str, msg: str = "wt commit") -> Path:
    wt_path = repo / ".penna" / "worktrees" / f"task-{wid}"
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", f"agent/task-{wid}", str(wt_path), "HEAD")
    target = wt_path / rel_file
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8", newline="\n")
    _git(wt_path, "add", rel_file)
    _git(wt_path, "commit", "-qm", msg)
    return wt_path


# ====================================================================================================================
# Section 1: Git checkpoints, worktree isolation & MergeWorktree (20 cases)
# ====================================================================================================================

@pytest.mark.parametrize("mode", ["write", "edit", "write_and_edit_chain"])
def test_git_edit_write_captures_checkpoint_without_modifying_git_history(tmp_path: Path, mode: str):
    repo = _init_git(tmp_path / "repo")
    head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
    count_before = _git(repo, "rev-list", "--count", "HEAD").stdout.strip()
    home = tmp_path / "home"

    if mode == "write":
        script = [use("Write", {"file_path": "created.txt", "content": "new content\n"}), say("DONE")]
    elif mode == "edit":
        script = [
            use("Read", {"file_path": "app.py"}),
            use("Edit", {"file_path": "app.py", "old_string": "VALUE = 1", "new_string": "VALUE = 42"}),
            say("DONE"),
        ]
    else:
        script = [
            use("Write", {"file_path": "step.txt", "content": "step1\n"}),
            use("Edit", {"file_path": "step.txt", "old_string": "step1", "new_string": "step2"}),
            say("DONE"),
        ]

    res, _ = run_script(repo, script, "modify files", "--mode", "bypassPermissions", home=home)
    assert res.ok, res.describe()
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == head_before
    assert _git(repo, "rev-list", "--count", "HEAD").stdout.strip() == count_before
    if mode == "write":
        assert (repo / "created.txt").read_text(encoding="utf-8") == "new content\n"
    elif mode == "edit":
        assert (repo / "app.py").read_text(encoding="utf-8") == "VALUE = 42\n"
    else:
        assert (repo / "step.txt").read_text(encoding="utf-8") == "step2\n"

    # Session file persisted checkpoint record(s) with valid git tree SHA
    sfiles = [p for p in _session_files(home) if "traces" not in p.parts]
    assert sfiles, "expected session jsonl"
    cp_rows = [
        json.loads(ln)
        for p in sfiles
        for ln in p.read_text(encoding="utf-8").splitlines()
        if '"checkpoint"' in ln
    ]
    assert any(r.get("kind") == "checkpoint" and len(str(r.get("tree_sha", ""))) == 40 for r in cp_rows)


@pytest.mark.parametrize(
    "case",
    ["clean_auto_creates_worktree", "dirty_auto_shares_and_warns", "explicit_none_skips_worktree",
     "plan_mode_skips_worktree", "unborn_head_handles_worktree_gracefully"],
)
def test_git_subagent_worktree_isolation_matrix(tmp_path: Path, case: str):
    if case == "unborn_head_handles_worktree_gracefully":
        repo = _init_git(tmp_path / "repo", commit=False)
        script = [
            use("Agent", {"description": "unborn", "prompt": "hi", "isolation": "worktree"}),
            say("HANDLED"),
        ]
        res, _ = run_script(repo, script, "spawn on unborn repo", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
        tr = res.tool_results("Agent")[0]
        assert tr["is_error"] and "commit" in tr["content"]
        return

    repo = _init_git(tmp_path / "repo")
    if case == "dirty_auto_shares_and_warns":
        (repo / "README.md").write_text("# dirty\n", encoding="utf-8")
        script = [use("Agent", {"description": "dirty", "prompt": "check"}), say("child"), say("done")]
        res, server = run_script(repo, script, "run on dirty", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
        assert "worktrees" not in message_text(server.requests[1].messages[0])
        assert "uncommitted changes" in res.tool_results("Agent")[0]["content"]
    elif case == "explicit_none_skips_worktree":
        script = [use("Agent", {"description": "shared", "prompt": "check", "isolation": "none"}), say("child"), say("done")]
        res, server = run_script(repo, script, "run shared", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
        assert "worktrees" not in message_text(server.requests[1].messages[0])
    elif case == "plan_mode_skips_worktree":
        script = [use("Agent", {"description": "ro", "prompt": "plan"}), say("child"), say("done")]
        res, server = run_script(repo, script, "run in plan", "--mode", "plan")
        assert res.ok, res.describe()
        assert "worktrees" not in message_text(server.requests[1].messages[0])
    else:
        script = [use("Agent", {"description": "iso", "prompt": "work isolated"}), say("child ok"), say("done")]
        res, server = run_script(repo, script, "run isolated", "--mode", "bypassPermissions")
        assert res.ok, res.describe()
        child_sys = message_text(server.requests[1].messages[0])
        assert "worktrees" in child_sys and "agent/task-sub1-" in child_sys


@pytest.mark.parametrize("id_style", ["raw", "branch_prefix", "hash_prefix"])
def test_git_merge_worktree_success_and_cleanup(tmp_path: Path, id_style: str):
    repo = _init_git(tmp_path / "repo")
    wt_path = _create_worktree_commit(repo, "feat1", "feature.txt", "merged from wt\n", "add feature")
    if id_style == "raw":
        arg = "feat1"
    elif id_style == "branch_prefix":
        arg = "agent/task-feat1"
    else:
        arg = "#feat1"

    home = _allow_merge_home(tmp_path)
    res, _ = run_script(repo, [use("MergeWorktree", {"worktree_id": arg}), say("MERGED")], "merge feat1", "--mode", "bypassPermissions", home=home)
    assert res.ok, res.describe()
    tr = res.tool_results("MergeWorktree")[0]
    assert not tr["is_error"], tr["content"]
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "merged from wt\n"
    assert not wt_path.exists()
    # Branch is kept after worktree removal
    assert _git(repo, "rev-parse", "--verify", "refs/heads/agent/task-feat1", check=False).returncode == 0


@pytest.mark.parametrize(
    "case",
    ["merge_conflict_aborts_cleanly", "dirty_main_refused", "dirty_worktree_refused", "missing_branch_refused", "empty_id_lists_worktrees"],
)
def test_git_merge_worktree_conflict_and_error_guards(tmp_path: Path, case: str):
    repo = _init_git(tmp_path / "repo", {"shared.txt": "base\n"})
    home = _allow_merge_home(tmp_path)

    if case == "merge_conflict_aborts_cleanly":
        _create_worktree_commit(repo, "conf1", "shared.txt", "branch-side\n", "branch edit")
        (repo / "shared.txt").write_text("main-side\n", encoding="utf-8", newline="\n")
        _git(repo, "add", "shared.txt")
        _git(repo, "commit", "-qm", "main edit")
        res, _ = run_script(repo, [use("MergeWorktree", {"worktree_id": "conf1"}), say("CONFLICT")], "merge", "--mode", "bypassPermissions", home=home)
        assert res.ok, res.describe()
        tr = res.tool_results("MergeWorktree")[0]
        assert tr["is_error"] and "衝突" in tr["content"] and "shared.txt" in tr["content"]
        assert (repo / "shared.txt").read_text(encoding="utf-8") == "main-side\n"
        assert _git(repo, "status", "--porcelain", "--untracked-files=no").stdout.strip() == ""
    elif case == "dirty_main_refused":
        _create_worktree_commit(repo, "wt2", "new.txt", "ok\n")
        (repo / "shared.txt").write_text("uncommitted main\n", encoding="utf-8")
        res, _ = run_script(repo, [use("MergeWorktree", {"worktree_id": "wt2"}), say("OK")], "merge", "--mode", "bypassPermissions", home=home)
        assert res.ok and res.tool_results("MergeWorktree")[0]["is_error"]
        assert "未 commit" in res.tool_results("MergeWorktree")[0]["content"]
    elif case == "dirty_worktree_refused":
        wt = _create_worktree_commit(repo, "wt3", "new.txt", "ok\n")
        (wt / "untracked.txt").write_text("dirty wt\n", encoding="utf-8")
        res, _ = run_script(repo, [use("MergeWorktree", {"worktree_id": "wt3"}), say("OK")], "merge", "--mode", "bypassPermissions", home=home)
        assert res.ok and res.tool_results("MergeWorktree")[0]["is_error"]
        assert "未 commit" in res.tool_results("MergeWorktree")[0]["content"]
    elif case == "missing_branch_refused":
        res, _ = run_script(repo, [use("MergeWorktree", {"worktree_id": "no_such_wt"}), say("OK")], "merge", "--mode", "bypassPermissions", home=home)
        assert res.ok and res.tool_results("MergeWorktree")[0]["is_error"]
        assert "找不到分支" in res.tool_results("MergeWorktree")[0]["content"]
    else:
        _create_worktree_commit(repo, "listed1", "a.txt", "1\n")
        res, _ = run_script(repo, [use("MergeWorktree", {"worktree_id": ""}), say("OK")], "merge", "--mode", "bypassPermissions", home=home)
        assert res.ok and res.tool_results("MergeWorktree")[0]["is_error"]
        assert "listed1" in res.tool_results("MergeWorktree")[0]["content"]


@pytest.mark.parametrize(
    "case",
    ["non_worktree_task_refused", "incomplete_worktree_task_refused", "completed_worktree_task_merges", "conflicting_task_marks_needs_attention"],
)
def test_git_merge_worktree_with_linked_task_status_guards(tmp_path: Path, case: str):
    from .agent_helpers import task_dir

    repo = _init_git(tmp_path / "repo", {"f.txt": "base\n"})
    home = _allow_merge_home(tmp_path)
    task_file = task_dir(repo, home=home) / "1.json"
    task_file.parent.mkdir(parents=True, exist_ok=True)

    if case == "non_worktree_task_refused":
        task_file.write_text(json.dumps({"id": "1", "subject": "plain", "status": "completed", "isolation": "none"}), encoding="utf-8")
        res, _ = run_script(repo, [use("MergeWorktree", {"worktree_id": "1"}), say("OK")], "merge", "--mode", "bypassPermissions", home=home)
        assert res.ok and res.tool_results("MergeWorktree")[0]["is_error"]
        assert "不是 worktree 任務" in res.tool_results("MergeWorktree")[0]["content"]
    elif case == "incomplete_worktree_task_refused":
        _create_worktree_commit(repo, "1", "added.txt", "x\n")
        task_file.write_text(json.dumps({"id": "1", "subject": "wip", "status": "in_progress", "isolation": "worktree"}), encoding="utf-8")
        res, _ = run_script(repo, [use("MergeWorktree", {"worktree_id": "1"}), say("OK")], "merge", "--mode", "bypassPermissions", home=home)
        assert res.ok and res.tool_results("MergeWorktree")[0]["is_error"]
        assert "完成（completed）後才能合併" in res.tool_results("MergeWorktree")[0]["content"]
    elif case == "completed_worktree_task_merges":
        _create_worktree_commit(repo, "1", "added.txt", "done!\n")
        task_file.write_text(json.dumps({"id": "1", "subject": "done", "status": "completed", "isolation": "worktree"}), encoding="utf-8")
        res, _ = run_script(repo, [use("MergeWorktree", {"worktree_id": "1"}), say("OK")], "merge", "--mode", "bypassPermissions", home=home)
        assert res.ok and not res.tool_results("MergeWorktree")[0]["is_error"]
        assert (repo / "added.txt").read_text(encoding="utf-8") == "done!\n"
    else:
        _create_worktree_commit(repo, "1", "f.txt", "wt-change\n")
        (repo / "f.txt").write_text("main-change\n", encoding="utf-8", newline="\n")
        _git(repo, "add", "f.txt")
        _git(repo, "commit", "-qm", "main conflict")
        task_file.write_text(json.dumps({"id": "1", "subject": "conflict", "status": "completed", "isolation": "worktree"}), encoding="utf-8")
        res, _ = run_script(repo, [use("MergeWorktree", {"worktree_id": "1"}), say("OK")], "merge", "--mode", "bypassPermissions", home=home)
        assert res.ok and res.tool_results("MergeWorktree")[0]["is_error"]
        updated = json.loads(task_file.read_text(encoding="utf-8"))
        assert updated["status"] == "needs_attention"


# ====================================================================================================================
# Section 2: Session resume, continue, branching, WAL corruption recovery (14 cases)
# ====================================================================================================================

@pytest.mark.parametrize("case", ["resume_by_id", "continue_latest_across_two", "resume_preserves_tool_turns", "resume_missing_id_errors"])
def test_session_resume_and_continue_multi_turn_persistence(tmp_path: Path, case: str):
    work = write_files(tmp_path / "work", {"data.txt": "alpha-123\n"})
    home = tmp_path / "home"

    if case == "resume_by_id":
        r1, _ = run_script(work, [say("Remembered code=OMEGA.")], "Store code=OMEGA", "--output-format", "json", home=home)
        sid = r1.events[-1]["session_id"]
        r2, srv2 = run_script(work, [say("Code is OMEGA.")], "Recall code", "--resume", sid, home=home)
        assert r2.ok and r2.final_text == "Code is OMEGA."
        assert "Store code=OMEGA" in message_text(srv2.requests[0].messages[1])
    elif case == "continue_latest_across_two":
        run_script(work, [say("First session.")], "SESSION-ONE", home=home)
        time.sleep(0.05)
        run_script(work, [say("Second session.")], "SESSION-TWO", home=home)
        r3, srv3 = run_script(work, [say("Continued two.")], "Which session?", "--continue", home=home)
        assert r3.ok
        joined = "\n".join(message_text(m) for m in srv3.requests[0].messages[1:])
        assert "SESSION-TWO" in joined and "SESSION-ONE" not in joined
    elif case == "resume_preserves_tool_turns":
        r1, _ = run_script(
            work,
            [use("Read", {"file_path": "data.txt"}), say("Read alpha-123.")],
            "Read data.txt",
            "--output-format",
            "json",
            home=home,
        )
        sid = r1.events[-1]["session_id"]
        r2, srv2 = run_script(work, [say("Still alpha-123.")], "What did you read?", "--resume", sid, home=home)
        assert r2.ok
        assert any(m.get("role") == "tool" and "alpha-123" in message_text(m) for m in srv2.requests[0].messages)
    else:
        with ScriptedModelServer([]) as server:
            r = run_penna(work, server, "hi", "--resume", "nonexistent-session-id-9999", home=home)
        assert r.returncode != 0
        assert "Traceback (most recent call last)" not in r.stderr


@pytest.mark.parametrize("case", ["two_resumes_preserve_base_turn", "three_turn_continue_chain"])
def test_session_branching_and_multi_turn_chain(tmp_path: Path, case: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    r1, _ = run_script(work, [say("Base answer.")], "Base prompt", "--output-format", "json", home=home)
    sid = r1.events[-1]["session_id"]

    if case == "two_resumes_preserve_base_turn":
        r2, _ = run_script(work, [say("Turn 2 reply.")], "Turn 2 prompt", "--resume", sid, home=home)
        assert r2.ok
        r3, srv3 = run_script(work, [say("Turn 3 reply.")], "Turn 3 prompt", "--resume", sid, home=home)
        assert r3.ok
        texts = [message_text(m) for m in srv3.requests[0].messages[1:]]
        assert any("Base prompt" in t for t in texts) and any("Turn 2 prompt" in t for t in texts) and texts[-1].endswith("Turn 3 prompt")
    else:
        for i in range(2, 5):
            ri, srvi = run_script(work, [say(f"Reply {i}")], f"Prompt {i}", "--continue", home=home)
            assert ri.ok
            if i == 4:
                texts = [message_text(m) for m in srvi.requests[0].messages[1:]]
                assert any("Base prompt" in t for t in texts) and any("Prompt 2" in t for t in texts) and any("Prompt 3" in t for t in texts) and texts[-1].endswith("Prompt 4")


@pytest.mark.parametrize(
    "case",
    ["wal_checkpoint_valid", "truncated_tail_recovers", "garbage_tail_recovers", "emoji_and_special_chars_survive_resume"],
)
def test_session_wal_checkpoint_records_and_corrupted_tail_recovery(tmp_path: Path, case: str):
    repo = _init_git(tmp_path / "repo")
    home = tmp_path / "home"

    if case == "wal_checkpoint_valid":
        r1, _ = run_script(
            repo,
            [use("Write", {"file_path": "cp.txt", "content": "v1\n"}), say("saved")],
            "save cp.txt",
            "--mode",
            "bypassPermissions",
            "--output-format",
            "json",
            home=home,
        )
        assert r1.ok
        sid = r1.events[-1]["session_id"]
        sfile = next(
            p for p in _session_files(home) if (p.parent.name if p.name == "session.jsonl" else p.stem) == sid
        )
        lines = [json.loads(ln) for ln in sfile.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert any(row.get("kind") == "checkpoint" for row in lines)
    elif case in ("truncated_tail_recovers", "garbage_tail_recovers"):
        r1, _ = run_script(repo, [say("Alive before crash.")], "Remember X=7", "--output-format", "json", home=home)
        sid = r1.events[-1]["session_id"]
        sfile = next(
            p for p in _session_files(home) if (p.parent.name if p.name == "session.jsonl" else p.stem) == sid
        )
        corrupt = '{"type": "message", "role": "user", "content": "half' if case == "truncated_tail_recovers" else "NOT-JSON-{{{!!"
        with sfile.open("a", encoding="utf-8") as f:
            f.write(corrupt + "\n")
        r2, srv2 = run_script(repo, [say("Recovered X=7.")], "Still remember X?", "--resume", sid, home=home)
        assert r2.ok, r2.describe()
        assert "Remember X=7" in message_text(srv2.requests[0].messages[1])
    else:
        tricky = "Quote 'single' \"double\" <tag> \\slash/ 🚀 日本語繁體"
        r1, _ = run_script(repo, [say("Echoed 🚀")], tricky, "--output-format", "json", home=home)
        sid = r1.events[-1]["session_id"]
        r2, srv2 = run_script(repo, [say("Still intact")], "verify", "--resume", sid, home=home)
        assert r2.ok
        assert message_text(srv2.requests[0].messages[1]).endswith(tricky)
        assert "<system-reminder>" in message_text(srv2.requests[0].messages[1])


@pytest.mark.parametrize(
    "case",
    ["write_then_read_continue", "edit_then_edit_resume", "failed_tool_then_recover_continue", "plan_then_edit_continue"],
)
def test_session_tool_call_sequence_survives_restart_with_new_edits(tmp_path: Path, case: str):
    work = write_files(tmp_path / "work", {"note.txt": "line1\nline2\n"})
    home = tmp_path / "home"

    if case == "write_then_read_continue":
        r1, _ = run_script(
            work,
            [use("Write", {"file_path": "gen.txt", "content": "persisted\n"}), say("wrote")],
            "write gen.txt",
            "--mode",
            "bypassPermissions",
            home=home,
        )
        assert r1.ok
        r2, _ = run_script(work, [use("Read", {"file_path": "gen.txt"}), say("read")], "read gen.txt", "--continue", home=home)
        assert r2.ok and "persisted" in r2.tool_results("Read")[0]["content"]
    elif case == "edit_then_edit_resume":
        r1, _ = run_script(
            work,
            [use("Edit", {"file_path": "note.txt", "old_string": "line1", "new_string": "LINE1"}), say("e1")],
            "edit 1",
            "--mode",
            "bypassPermissions",
            "--output-format",
            "json",
            home=home,
        )
        sid = r1.events[-1]["session_id"]
        r2, _ = run_script(
            work,
            [use("Edit", {"file_path": "note.txt", "old_string": "line2", "new_string": "LINE2"}), say("e2")],
            "edit 2",
            "--mode",
            "bypassPermissions",
            "--resume",
            sid,
            home=home,
        )
        assert r2.ok and (work / "note.txt").read_text(encoding="utf-8") == "LINE1\nLINE2\n"
    elif case == "failed_tool_then_recover_continue":
        r1, _ = run_script(work, [use("Read", {"file_path": "missing.txt"}), say("not found")], "read missing", home=home)
        assert r1.ok and r1.tool_results("Read")[0]["is_error"]
        (work / "missing.txt").write_text("now exists\n", encoding="utf-8")
        r2, _ = run_script(work, [use("Read", {"file_path": "missing.txt"}), say("found")], "retry", "--continue", home=home)
        assert r2.ok and "now exists" in r2.tool_results("Read")[0]["content"]
    else:
        r1, _ = run_script(work, [use("Write", {"file_path": "p.txt", "content": "no"}), say("denied")], "plan", "--mode", "plan", home=home)
        assert r1.ok and r1.tool_results("Write")[0]["is_error"] and not (work / "p.txt").exists()
        r2, _ = run_script(
            work,
            [use("Write", {"file_path": "p.txt", "content": "yes"}), say("wrote")],
            "build now",
            "--continue",
            "--mode",
            "bypassPermissions",
            home=home,
        )
        assert r2.ok and (work / "p.txt").read_text(encoding="utf-8") == "yes"


# ====================================================================================================================
# Section 3: Real Read tool — images, documents, encodings, directories, pagination & dedup (18 cases)
# ====================================================================================================================

@pytest.mark.parametrize(
    ("fname", "kind"),
    [
        ("sample.png", "png"),
        ("anim.gif", "gif"),
        ("bitmap.bmp", "bmp"),
        ("disguised.jpg", "png_mismatch"),
        ("corrupt.png", "corrupt_png"),
    ],
)
def test_read_real_images_attached_to_next_model_request(tmp_path: Path, fname: str, kind: str):
    work = tmp_path / "work"
    work.mkdir()
    data = {
        "png": _make_png_bytes(4, 3),
        "gif": _make_gif_bytes(5, 4),
        "bmp": _make_bmp_bytes(3, 2),
        "png_mismatch": _make_png_bytes(2, 2),
        "corrupt_png": b"\x89PNG\r\n\x1a\nBADDATA\x00\x00",
    }[kind]
    (work / fname).write_bytes(data)

    res, server = run_script(work, [use("Read", {"file_path": fname}), say("SAW-IMG")], f"read {fname}")
    assert res.ok, res.describe()
    tr = res.tool_results("Read")[0]

    if kind == "corrupt_png":
        assert tr["is_error"] and "binary file" in tr["content"]
    else:
        assert not tr["is_error"]
        assert "[Image:" in tr["content"]
        if kind == "png":
            assert "image/png" in tr["content"] and "4x3" in tr["content"]
        elif kind == "gif":
            assert "image/gif" in tr["content"] and "5x4" in tr["content"]
        elif kind == "bmp":
            assert "image/bmp" in tr["content"] and "3x2" in tr["content"]
        elif kind == "png_mismatch":
            assert "image/png" in tr["content"] and ".jpg" in tr["content"]
        # OpenAI wire format splits tool image_url attachments into the trailing user message
        last_msg = server.requests[1].messages[-1]
        assert last_msg["role"] == "user" and isinstance(last_msg["content"], list)
        assert any(part.get("type") == "image_url" for part in last_msg["content"])


@pytest.mark.parametrize("case", ["read_docx", "read_xlsx", "write_refuses_docx", "edit_refuses_xlsx"])
def test_read_real_documents_and_binary_document_write_refusal(tmp_path: Path, case: str):
    work = tmp_path / "work"
    work.mkdir()
    _write_minimal_docx(work / "report.docx", "QUARTERLY-REVENUE-9988")
    _write_minimal_xlsx(work / "sheet.xlsx", "EXCEL-CELL-HELLO")

    if case == "read_docx":
        res, _ = run_script(work, [use("Read", {"file_path": "report.docx"}), say("OK")], "read docx")
        assert res.ok and not res.tool_results("Read")[0]["is_error"]
        assert "QUARTERLY-REVENUE-9988" in res.tool_results("Read")[0]["content"]
    elif case == "read_xlsx":
        res, _ = run_script(work, [use("Read", {"file_path": "sheet.xlsx"}), say("OK")], "read xlsx")
        assert res.ok and not res.tool_results("Read")[0]["is_error"]
        assert "EXCEL-CELL-HELLO" in res.tool_results("Read")[0]["content"]
    elif case == "write_refuses_docx":
        res, _ = run_script(
            work,
            [use("Write", {"file_path": "report.docx", "content": "corrupt"}), say("OK")],
            "write docx",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and res.tool_results("Write")[0]["is_error"]
        assert "binary document format" in res.tool_results("Write")[0]["content"]
    else:
        res, _ = run_script(
            work,
            [use("Edit", {"file_path": "sheet.xlsx", "old_string": "a", "new_string": "b"}), say("OK")],
            "edit xlsx",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and res.tool_results("Edit")[0]["is_error"]
        assert "binary document format" in res.tool_results("Edit")[0]["content"]


@pytest.mark.parametrize("case", ["utf8_cjk_emoji", "utf8_bom", "cp950_big5", "binary_nul_rejected", "empty_zero_bytes"])
def test_read_encodings_bom_and_binary_detection(tmp_path: Path, case: str):
    work = tmp_path / "work"
    work.mkdir()
    if case == "utf8_cjk_emoji":
        (work / "t.txt").write_text("繁體中文 🚀 line1\n", encoding="utf-8")
    elif case == "utf8_bom":
        (work / "t.txt").write_bytes(b"\xef\xbb\xbfBOM-CONTENT-OK\n")
    elif case == "cp950_big5":
        (work / "t.txt").write_bytes("繁體中文編碼測試資料\r\n第二行內容\r\n".encode("cp950"))
    elif case == "binary_nul_rejected":
        (work / "t.txt").write_bytes(b"\x00\x01\x02\x03binary\x00payload")
    else:
        (work / "t.txt").write_bytes(b"")

    res, _ = run_script(work, [use("Read", {"file_path": "t.txt"}), say("OK")], "read t.txt")
    assert res.ok, res.describe()
    tr = res.tool_results("Read")[0]
    if case == "utf8_cjk_emoji":
        assert not tr["is_error"] and "繁體中文 🚀 line1" in tr["content"]
    elif case == "utf8_bom":
        assert not tr["is_error"] and "BOM-CONTENT-OK" in tr["content"] and "\ufeff" not in tr["content"]
    elif case == "cp950_big5":
        assert not tr["is_error"] and "繁體中文編碼測試資料" in tr["content"] and "decoded as" in tr["content"]
    elif case == "binary_nul_rejected":
        assert tr["is_error"] and "binary file" in tr["content"]
    else:
        assert not tr["is_error"] and "(empty file)" in tr["content"]


@pytest.mark.parametrize("case", ["offset_and_limit", "offset_past_eof", "dir_listing_hides_env", "dedup_read_ledger"])
def test_read_pagination_directory_listing_and_dedup_ledger(tmp_path: Path, case: str):
    work = write_files(
        tmp_path / "work",
        {
            "lines.txt": "\n".join(f"row-{i:02d}" for i in range(1, 21)) + "\n",
            "long.txt": "\n".join(f"L{i:02d} " + ("abcdefghij" * 4) for i in range(1, 30)) + "\n",
            "sub/inner.txt": "x\n",
            ".env": "SECRET_KEY=topsecret\n",
            ".env.example": "SECRET_KEY=\n",
        },
    )
    if case == "offset_and_limit":
        res, _ = run_script(work, [use("Read", {"file_path": "lines.txt", "offset": 5, "limit": 3}), say("OK")], "slice")
        tr = res.tool_results("Read")[0]
        assert not tr["is_error"] and "row-05" in tr["content"] and "row-07" in tr["content"] and "row-08" not in tr["content"]
    elif case == "offset_past_eof":
        res, _ = run_script(work, [use("Read", {"file_path": "lines.txt", "offset": 999}), say("OK")], "past")
        assert "past the end" in res.tool_results("Read")[0]["content"]
    elif case == "dir_listing_hides_env":
        res, _ = run_script(work, [use("Read", {"file_path": "."}), say("OK")], "list dir")
        out = res.tool_results("Read")[0]["content"]
        assert "sub/" in out and "lines.txt" in out and ".env.example" in out
        assert "\n.env\n" not in ("\n" + out + "\n")
    else:
        res, _ = run_script(
            work,
            [use("Read", {"file_path": "long.txt"}), use("Read", {"file_path": "long.txt"}), say("OK")],
            "read twice",
        )
        reads = res.tool_results("Read")
        assert "L01" in reads[0]["content"]
        assert "[already in context:" in reads[1]["content"]


# ====================================================================================================================
# Section 4: Real Edit & Write tools (18 cases)
# ====================================================================================================================

@pytest.mark.parametrize(
    "case",
    [
        "exact_unique",
        "replace_all_true",
        "ambiguous_without_replace_all",
        "identical_old_and_new",
        "empty_old_string",
        "missing_old_string",
        "indent_shift_resilience",
        "curly_quotes_resilience",
    ],
)
def test_edit_matching_and_resilience_modes(tmp_path: Path, case: str):
    work = write_files(
        tmp_path / "work",
        {
            "code.py": (
                "def greet():\n"
                "    if True:\n"
                "        msg = 'hello'\n"
                "        return msg\n"
            ),
            "dup.txt": "foo\nbar\nfoo\n",
            "curly.txt": "He said \u201chello world\u201d and \u2018bye\u2019.\n",
        },
    )
    if case == "exact_unique":
        call = use("Edit", {"file_path": "code.py", "old_string": "msg = 'hello'", "new_string": "msg = 'hi'"})
    elif case == "replace_all_true":
        call = use("Edit", {"file_path": "dup.txt", "old_string": "foo", "new_string": "baz", "replace_all": True})
    elif case == "ambiguous_without_replace_all":
        call = use("Edit", {"file_path": "dup.txt", "old_string": "foo", "new_string": "baz"})
    elif case == "identical_old_and_new":
        call = use("Edit", {"file_path": "dup.txt", "old_string": "bar", "new_string": "bar"})
    elif case == "empty_old_string":
        call = use("Edit", {"file_path": "dup.txt", "old_string": "", "new_string": "x"})
    elif case == "missing_old_string":
        call = use("Edit", {"file_path": "dup.txt", "old_string": "does-not-exist", "new_string": "x"})
    elif case == "indent_shift_resilience":
        call = use(
            "Edit",
            {
                "file_path": "code.py",
                "old_string": "    msg = 'hello'\n    return msg",
                "new_string": "    msg = 'shifted'\n    return msg.upper()",
            },
        )
    else:
        call = use("Edit", {"file_path": "curly.txt", "old_string": 'He said "hello world"', "new_string": 'She said "hi"'})

    res, _ = run_script(work, [call, say("OK")], "edit", "--mode", "bypassPermissions")
    assert res.ok, res.describe()
    tr = res.tool_results("Edit")[0]

    if case == "exact_unique":
        assert not tr["is_error"] and "msg = 'hi'" in (work / "code.py").read_text(encoding="utf-8")
    elif case == "replace_all_true":
        assert not tr["is_error"] and (work / "dup.txt").read_text(encoding="utf-8") == "baz\nbar\nbaz\n"
    elif case in ("ambiguous_without_replace_all", "identical_old_and_new", "empty_old_string", "missing_old_string"):
        assert tr["is_error"]
    elif case == "indent_shift_resilience":
        assert not tr["is_error"] and "re-indented" in tr["content"]
        assert "        msg = 'shifted'\n        return msg.upper()\n" in (work / "code.py").read_text(encoding="utf-8")
    else:
        assert not tr["is_error"] and "curly quotes" in tr["content"]
        assert 'She said "hi"' in (work / "curly.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("case", ["crlf_preserved", "trailing_whitespace_match", "stale_read_conflict", "non_utf8_refused"])
def test_edit_crlf_trailing_whitespace_and_external_modification_guard(tmp_path: Path, case: str):
    work = tmp_path / "work"
    work.mkdir()
    if case == "crlf_preserved":
        (work / "win.txt").write_bytes(b"line1\r\nline2\r\nline3\r\n")
        res, _ = run_script(
            work,
            [use("Edit", {"file_path": "win.txt", "old_string": "line2", "new_string": "LINE2"}), say("OK")],
            "edit crlf",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and not res.tool_results("Edit")[0]["is_error"]
        assert (work / "win.txt").read_bytes() == b"line1\r\nLINE2\r\nline3\r\n"
    elif case == "trailing_whitespace_match":
        (work / "ws.txt").write_text("alpha   \nbeta\t\n", encoding="utf-8")
        res, _ = run_script(
            work,
            [use("Edit", {"file_path": "ws.txt", "old_string": "alpha\nbeta", "new_string": "ALPHA\nBETA"}), say("OK")],
            "edit ws",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and not res.tool_results("Edit")[0]["is_error"]
        assert "ALPHA\nBETA" in (work / "ws.txt").read_text(encoding="utf-8")
    elif case == "stale_read_conflict":
        (work / "race.txt").write_text("v1\n", encoding="utf-8")
        # Modify race.txt externally via Bash between Read and Edit
        script = [
            use("Read", {"file_path": "race.txt"}),
            use("Bash", {"command": f'"{Path(os.sys.executable).as_posix()}" -c "import os, time; p=\'race.txt\'; open(p,\'w\').write(\'v1\\n\'); t=time.time()+10; os.utime(p,(t,t))"'}),
            use("Edit", {"file_path": "race.txt", "old_string": "v1", "new_string": "v2"}),
            say("OK"),
        ]
        res, _ = run_script(work, script, "stale edit", "--mode", "bypassPermissions")
        assert res.ok and res.tool_results("Edit")[0]["is_error"]
        assert "modified externally" in res.tool_results("Edit")[0]["content"]
    else:
        (work / "big5.txt").write_bytes("繁體中文".encode("cp950"))
        res, _ = run_script(
            work,
            [use("Edit", {"file_path": "big5.txt", "old_string": "a", "new_string": "b"}), say("OK")],
            "edit big5",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and res.tool_results("Edit")[0]["is_error"]


@pytest.mark.parametrize(
    "case",
    [
        "atomic_nested_creation_no_tmp_leftover",
        "overwrite_preserves_crlf",
        "python_syntax_diagnostic",
        "json_syntax_diagnostic",
        "missing_content_errors",
        "special_chars_and_emoji_roundtrip",
    ],
)
def test_write_atomic_line_endings_diagnostics_and_edge_cases(tmp_path: Path, case: str):
    work = tmp_path / "work"
    work.mkdir()

    if case == "atomic_nested_creation_no_tmp_leftover":
        res, _ = run_script(
            work,
            [use("Write", {"file_path": "a/b/c/out.txt", "content": "atomic!\n"}), say("OK")],
            "write nested",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and (work / "a/b/c/out.txt").read_text(encoding="utf-8") == "atomic!\n"
        assert [p.name for p in (work / "a/b/c").iterdir()] == ["out.txt"]
    elif case == "overwrite_preserves_crlf":
        (work / "crlf.txt").write_bytes(b"a\r\nb\r\n")
        res, _ = run_script(
            work,
            [use("Write", {"file_path": "crlf.txt", "content": "x\ny\n"}), say("OK")],
            "overwrite crlf",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and (work / "crlf.txt").read_bytes() == b"x\r\ny\r\n"
    elif case == "python_syntax_diagnostic":
        res, _ = run_script(
            work,
            [use("Write", {"file_path": "broken.py", "content": "def f(:\n  pass\n"}), say("OK")],
            "write broken py",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and "[diagnostic] Python SyntaxError" in res.tool_results("Write")[0]["content"]
    elif case == "json_syntax_diagnostic":
        res, _ = run_script(
            work,
            [use("Write", {"file_path": "broken.json", "content": '{"a": 1,}\n'}), say("OK")],
            "write broken json",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and "[diagnostic] JSONDecodeError" in res.tool_results("Write")[0]["content"]
    elif case == "missing_content_errors":
        res, _ = run_script(
            work,
            [use("Write", {"file_path": "nocontent.txt"}), say("OK")],
            "write no content",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and res.tool_results("Write")[0]["is_error"]
        assert not (work / "nocontent.txt").exists()
    else:
        payload = "quotes 'a' \"b\" <tag> \\path/ 🎉 中文\n"
        res, _ = run_script(
            work,
            [
                use("Write", {"file_path": "emoji.txt", "content": payload}),
                use("Read", {"file_path": "emoji.txt"}),
                say("OK"),
            ],
            "roundtrip",
            "--mode",
            "bypassPermissions",
        )
        assert res.ok and (work / "emoji.txt").read_text(encoding="utf-8") == payload
        assert "🎉 中文" in res.tool_results("Read")[0]["content"]


# ====================================================================================================================
# Section 5: Real Glob & Grep tools (16 cases)
# ====================================================================================================================

@pytest.mark.parametrize(
    "case",
    [
        "recursive_star_star_py",
        "top_level_only_depth",
        "char_class_and_question_mark",
        "skips_prune_dirs",
        "skips_gitignore_dir",
        "explicit_path_searches_ignored_dir",
        "hides_env_keeps_example",
        "rejects_absolute_pattern",
    ],
)
def test_glob_patterns_depth_ignores_and_secret_exclusion(tmp_path: Path, case: str):
    work = write_files(
        tmp_path / "work",
        {
            ".gitignore": "build_out/\n",
            "top.py": "1\n",
            "top.txt": "1\n",
            "src/mod.py": "2\n",
            "src/sub/deep.py": "3\n",
            "src/sub/deep.txt": "3\n",
            "a1.log": "a\n",
            "b2.log": "b\n",
            "c3.log": "c\n",
            "node_modules/pkg/index.py": "ignored\n",
            "__pycache__/mod.py": "ignored\n",
            "build_out/gen.py": "ignored\n",
            ".env": "SECRET=1\n",
            ".env.local": "SECRET=2\n",
            ".env.example": "EXAMPLE=1\n",
        },
    )
    if case == "recursive_star_star_py":
        args = {"pattern": "**/*.py"}
    elif case == "top_level_only_depth":
        args = {"pattern": "*.txt"}
    elif case == "char_class_and_question_mark":
        args = {"pattern": "[ab]?.log"}
    elif case == "skips_prune_dirs":
        args = {"pattern": "**/*.py"}
    elif case == "skips_gitignore_dir":
        args = {"pattern": "**/*.py"}
    elif case == "explicit_path_searches_ignored_dir":
        args = {"pattern": "*.py", "path": "build_out"}
    elif case == "hides_env_keeps_example":
        args = {"pattern": ".env*"}
    else:
        args = {"pattern": "C:/Windows/*" if os.name == "nt" else "/etc/*"}

    res, _ = run_script(work, [use("Glob", args), say("OK")], "glob")
    assert res.ok, res.describe()
    tr = res.tool_results("Glob")[0]
    out = tr["content"]

    if case == "recursive_star_star_py":
        assert "top.py" in out and "src/mod.py" in out and "src/sub/deep.py" in out
    elif case == "top_level_only_depth":
        assert "top.txt" in out and "deep.txt" not in out
    elif case == "char_class_and_question_mark":
        assert "a1.log" in out and "b2.log" in out and "c3.log" not in out
    elif case == "skips_prune_dirs":
        assert "node_modules" not in out and "__pycache__" not in out
    elif case == "skips_gitignore_dir":
        assert "build_out" not in out
    elif case == "explicit_path_searches_ignored_dir":
        assert "build_out/gen.py" in out
    elif case == "hides_env_keeps_example":
        assert ".env.example" in out
        assert ".env.local" not in out
        assert ".env" not in out.splitlines()
    else:
        assert tr["is_error"] and "must be relative" in out


@pytest.mark.parametrize(
    "case",
    [
        "content_mode",
        "files_with_matches_mode",
        "count_mode",
        "context_lines",
        "offset_and_head_limit_pagination",
        "ignore_case_toggle",
        "glob_filter",
        "hides_env_and_handles_bad_regex",
    ],
)
def test_grep_modes_context_pagination_case_and_secret_exclusion(tmp_path: Path, case: str):
    work = write_files(
        tmp_path / "work",
        {
            "a.py": "line1\nNEEDLE_ONE\nline3\nline4\nneedle_two\nline6\n",
            "b.txt": "NEEDLE_ONE in txt\nNEEDLE_ONE again\n",
            ".env": "NEEDLE_ONE=secret_value\n",
        },
    )
    if case == "content_mode":
        call = use("Grep", {"pattern": "NEEDLE_ONE", "output_mode": "content"})
    elif case == "files_with_matches_mode":
        call = use("Grep", {"pattern": "NEEDLE_ONE", "output_mode": "files_with_matches"})
    elif case == "count_mode":
        call = use("Grep", {"pattern": "NEEDLE_ONE", "output_mode": "count"})
    elif case == "context_lines":
        call = use("Grep", {"pattern": "NEEDLE_ONE", "path": "a.py", "context": 1})
    elif case == "offset_and_head_limit_pagination":
        call = use("Grep", {"pattern": "NEEDLE_ONE", "head_limit": 1, "offset": 1})
    elif case == "ignore_case_toggle":
        call = use("Grep", {"pattern": "needle_", "path": "a.py", "ignore_case": True})
    elif case == "glob_filter":
        call = use("Grep", {"pattern": "NEEDLE_ONE", "glob": "*.py"})
    else:
        call = use("Grep", {"pattern": "[unclosed_regex"})

    res, _ = run_script(work, [call, say("OK")], "grep")
    assert res.ok, res.describe()
    tr = res.tool_results("Grep")[0]
    out = tr["content"]

    if case == "content_mode":
        assert "a.py:2:NEEDLE_ONE" in out and "b.txt:1:NEEDLE_ONE" in out and "secret_value" not in out
    elif case == "files_with_matches_mode":
        lines = out.splitlines()
        assert "a.py" in lines and "b.txt" in lines and ".env" not in lines
    elif case == "count_mode":
        assert "a.py:1" in out and "b.txt:2" in out
    elif case == "context_lines":
        assert "line1" in out and "NEEDLE_ONE" in out and "line3" in out
    elif case == "offset_and_head_limit_pagination":
        assert "more matches; continue with offset=2" in out
    elif case == "ignore_case_toggle":
        assert "NEEDLE_ONE" in out and "needle_two" in out
    elif case == "glob_filter":
        assert "a.py" in out and "b.txt" not in out
    else:
        assert tr["is_error"]
