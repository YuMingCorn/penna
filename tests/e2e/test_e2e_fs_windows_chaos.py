"""Aggressive real E2E filesystem & Windows chaos tests (ADR 0016).

Every test spawns a real `penna` subprocess against a real local loopback
`ScriptedModelServer` bound to `("127.0.0.1", 0)` and real isolated filesystems.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from .harness import (
    ScriptedModelServer,
    ToolCall,
    message_text,
    run_penna,
    say,
    use,
    use_many,
)


def _assert_no_traceback(res) -> None:
    assert "Traceback (most recent call last)" not in res.stderr, f"Unhandled traceback:\n{res.stderr}"


def _session_files(home: Path) -> list[Path]:
    projects = home / ".penna" / "projects"
    if not projects.exists():
        return []
    return [p for p in projects.rglob("*.jsonl") if "." not in p.stem and "traces" not in p.parts]


# ====================================================================================================================
# 1. Windows Reserved Device Names across Read, Write, Edit, Glob, Grep
# ====================================================================================================================

_ALL_WIN_DEVICES = [
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
]

_WIN_DEVICE_VARIANTS = [
    "con.txt",
    r"sub\PRN",
    "sub/aux.log",
    "CON:$DATA",
    "NUL.",
    "CON ",
    "COM1.tar.gz",
    "lpt9.json",
]


@pytest.mark.skipif(os.name != "nt", reason="Windows reserved device name enforcement")
@pytest.mark.parametrize("device", _ALL_WIN_DEVICES)
def test_read_rejects_windows_reserved_device_name_without_hanging(tmp_path: Path, device: str):
    work = tmp_path / "work"
    script = [use("Read", {"file_path": device}), say("SAFE_READ")]
    t0 = time.perf_counter()
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, f"read {device}", timeout=15.0)
    elapsed = time.perf_counter() - t0
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert elapsed < 12.0, f"Read({device!r}) took {elapsed:.2f}s"
    tr = res.tool_results("Read")[0]
    assert tr["content"].startswith("Error:"), f"Expected Error for {device!r}, got: {tr['content']}"


@pytest.mark.skipif(os.name != "nt", reason="Windows reserved device name variants")
@pytest.mark.parametrize("variant", _WIN_DEVICE_VARIANTS)
def test_read_rejects_windows_device_variants(tmp_path: Path, variant: str):
    work = tmp_path / "work"
    script = [use("Read", {"file_path": variant}), say("SAFE_VARIANT")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, f"read {variant}", timeout=15.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert res.tool_results("Read")[0]["content"].startswith("Error:")


@pytest.mark.skipif(os.name != "nt", reason="Windows reserved device name enforcement")
@pytest.mark.parametrize("target", ["CON", "NUL", "PRN", "AUX", "COM1", "LPT1", "con.txt", r"sub\PRN", "CON:$DATA"])
def test_write_rejects_windows_reserved_device_names(tmp_path: Path, target: str):
    work = tmp_path / "work"
    script = [use("Write", {"file_path": target, "content": "nope"}), say("SAFE_WRITE")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, f"write {target}", "--mode", "acceptEdits", timeout=15.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert res.tool_results("Write")[0]["content"].startswith("Error:")


@pytest.mark.skipif(os.name != "nt", reason="Windows reserved device name enforcement")
@pytest.mark.parametrize("target", ["CON", "NUL", r"sub\PRN", "CON:$DATA"])
def test_edit_rejects_windows_reserved_device_names(tmp_path: Path, target: str):
    work = tmp_path / "work"
    script = [use("Edit", {"file_path": target, "old_string": "a", "new_string": "b"}), say("SAFE_EDIT")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, f"edit {target}", "--mode", "acceptEdits", timeout=15.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert res.tool_results("Edit")[0]["content"].startswith("Error:")


@pytest.mark.skipif(os.name != "nt", reason="Windows reserved device name enforcement")
@pytest.mark.parametrize("tool_name,extra_args", [
    ("Glob", {"pattern": "*"}),
    ("Grep", {"pattern": "hello"}),
])
@pytest.mark.parametrize("target", ["CON", "NUL", r"sub\PRN", "CON:$DATA"])
def test_glob_and_grep_reject_windows_reserved_device_paths(
    tmp_path: Path, tool_name: str, extra_args: dict[str, Any], target: str,
):
    work = tmp_path / "work"
    args = {**extra_args, "path": target}
    script = [use(tool_name, args), say("SAFE_SEARCH")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, f"{tool_name} {target}", timeout=15.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert res.tool_results(tool_name)[0]["content"].startswith("Error:")


# ====================================================================================================================
# 2. Embedded NUL Bytes, Unicode/CJK/Emoji, BOM, CRLF/LF, 0-Byte, Binary, Oversized Text
# ====================================================================================================================

@pytest.mark.parametrize("tool_name,args", [
    ("Read", {"file_path": "evil\x00.txt"}),
    ("Write", {"file_path": "evil\x00.txt", "content": "hi"}),
    ("Edit", {"file_path": "evil\x00.txt", "old_string": "a", "new_string": "b"}),
    ("Glob", {"pattern": "*.txt", "path": "dir\x00bad"}),
    ("Grep", {"pattern": "hi", "path": "dir\x00bad"}),
])
def test_embedded_nul_byte_in_path_rejected_across_all_file_tools(
    tmp_path: Path, tool_name: str, args: dict[str, Any],
):
    work = tmp_path / "work"
    script = [use(tool_name, args), say("SAFE_NUL")]
    with ScriptedModelServer(script, strict=False) as server:
        res = run_penna(work, server, f"nul byte in {tool_name}", "--mode", "acceptEdits", timeout=15.0)
    _assert_no_traceback(res)
    assert res.ok, res.describe()
    assert res.tool_results(tool_name)[0]["content"].startswith("Error:")


@pytest.mark.parametrize("rel_name,content,old,new", [
    ("檔案_測試.txt", "第一行\n舊文字\n第三行\n", "舊文字", "新文字"),
    ("emoji_🚀_🎉.md", "# 標題 🚀\nold_✨_line\n", "old_✨_line", "new_🔥_line"),
    ("日本語/データ.txt", "テスト文字列 alpha\n", "alpha", "ベータ"),
    ("special 'quote' [1].txt", "value = '<tag>&\"val\"'\n", "<tag>", "<updated>"),
])
def test_unicode_cjk_emoji_and_special_chars_write_read_edit_glob_grep_roundtrip(
    tmp_path: Path, rel_name: str, content: str, old: str, new: str,
):
    work = tmp_path / "work"
    script = [
        use("Write", {"file_path": rel_name, "content": content}),
        use("Read", {"file_path": rel_name}),
        use("Edit", {"file_path": rel_name, "old_string": old, "new_string": new}),
        use("Glob", {"pattern": "**/*"}),
        use("Grep", {"pattern": new}),
        say("UNICODE_ROUNDTRIP_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, f"roundtrip {rel_name}", "--mode", "acceptEdits", timeout=25.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert (work / rel_name).read_text(encoding="utf-8") == content.replace(old, new)
    assert old in res.tool_results("Read")[0]["content"]
    assert new in res.tool_results("Grep")[0]["content"]


def test_utf8_bom_file_read_and_edit(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    p = work / "bom.txt"
    p.write_bytes(b"\xef\xbb\xbfalpha = 1\nbeta = 2\n")
    script = [
        use("Read", {"file_path": "bom.txt"}),
        use("Edit", {"file_path": "bom.txt", "old_string": "beta = 2", "new_string": "beta = 99"}),
        say("BOM_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "edit bom file", "--mode", "acceptEdits", timeout=20.0)
    assert res.ok, res.describe()
    assert "alpha = 1" in res.tool_results("Read")[0]["content"]
    assert "beta = 99" in p.read_text(encoding="utf-8-sig")


def test_utf8_bom_python_syntax_diagnostic_accepts_valid_bom_file(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    script = [
        use("Write", {"file_path": "mod.py", "content": "\ufeffdef greet():\n    return 'ok'\n"}),
        say("BOM_PY_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "write bom py", "--mode", "acceptEdits", timeout=20.0)
    assert res.ok, res.describe()
    tr = res.tool_results("Write")[0]["content"]
    assert "[diagnostic]" not in tr


def test_write_syntax_diagnostic_warns_on_broken_python_and_json(tmp_path: Path):
    work = tmp_path / "work"
    script = [
        use("Write", {"file_path": "broken.py", "content": "def oops(:\n    pass\n"}),
        use("Write", {"file_path": "broken.json", "content": '{"a": 1,'}),
        say("DIAG_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "write broken files", "--mode", "acceptEdits", timeout=20.0)
    assert res.ok, res.describe()
    results = res.tool_results("Write")
    assert "SyntaxError" in results[0]["content"]
    assert "JSONDecodeError" in results[1]["content"]


@pytest.mark.parametrize("initial_eol", ["\r\n", "\n"])
def test_edit_preserves_file_eol_style(tmp_path: Path, initial_eol: str):
    work = tmp_path / "work"
    work.mkdir()
    p = work / "eol.txt"
    p.write_bytes(f"line1{initial_eol}target{initial_eol}line3{initial_eol}".encode("utf-8"))
    script = [
        use("Read", {"file_path": "eol.txt"}),
        use("Edit", {"file_path": "eol.txt", "old_string": "target", "new_string": "replaced_a\nreplaced_b"}),
        say("EOL_EDIT_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "edit eol", "--mode", "acceptEdits", timeout=20.0)
    assert res.ok, res.describe()
    raw = p.read_bytes()
    expected = f"line1{initial_eol}replaced_a{initial_eol}replaced_b{initial_eol}line3{initial_eol}".encode("utf-8")
    assert raw == expected, f"EOL not preserved: {raw!r} != {expected!r}"


@pytest.mark.parametrize("initial_eol", ["\r\n", "\n"])
def test_write_overwrite_preserves_existing_eol_style(tmp_path: Path, initial_eol: str):
    work = tmp_path / "work"
    work.mkdir()
    p = work / "eol_w.txt"
    p.write_bytes(f"a{initial_eol}b{initial_eol}c{initial_eol}".encode("utf-8"))
    script = [
        use("Write", {"file_path": "eol_w.txt", "content": "x\ny\nz\n"}),
        say("EOL_WRITE_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "overwrite eol", "--mode", "acceptEdits", timeout=20.0)
    assert res.ok, res.describe()
    raw = p.read_bytes()
    expected = f"x{initial_eol}y{initial_eol}z{initial_eol}".encode("utf-8")
    assert raw == expected


def test_zero_byte_file_across_read_edit_grep_write(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "empty.txt").write_bytes(b"")
    script = [
        use("Read", {"file_path": "empty.txt"}),
        use("Edit", {"file_path": "empty.txt", "old_string": "anything", "new_string": "x"}),
        use("Grep", {"pattern": "anything", "path": "empty.txt"}),
        use("Write", {"file_path": "empty.txt", "content": "now_nonempty\n"}),
        say("ZERO_BYTE_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "handle zero byte file", "--mode", "acceptEdits", timeout=20.0)
    assert res.ok, res.describe()
    assert "(empty file)" in res.tool_results("Read")[0]["content"]
    assert res.tool_results("Edit")[0]["content"].startswith("Error:")
    assert "(no matches)" in res.tool_results("Grep")[0]["content"]
    assert (work / "empty.txt").read_text(encoding="utf-8") == "now_nonempty\n"


@pytest.mark.parametrize("payload", [
    b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 128,
    b"text_prefix\x00\x01\x02\xff\xfe\xfd" * 64,
])
def test_binary_file_with_nul_bytes_refused_by_read_and_skipped_by_grep(tmp_path: Path, payload: bytes):
    work = tmp_path / "work"
    work.mkdir()
    (work / "blob.bin").write_bytes(payload)
    (work / "plain.txt").write_text("MATCH_ME\n", encoding="utf-8")
    script = [
        use("Read", {"file_path": "blob.bin"}),
        use("Grep", {"pattern": "text_prefix"}),
        say("BIN_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "binary check", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    read_out = res.tool_results("Read")[0]["content"]
    assert read_out.startswith("Error:") and "binary" in read_out.lower()
    assert "blob.bin" not in res.tool_results("Grep")[0]["content"]


@pytest.mark.parametrize("tool_name,args", [
    ("Read", {"file_path": "huge.txt"}),
    ("Edit", {"file_path": "huge.txt", "old_string": "a", "new_string": "b"}),
])
def test_oversized_text_file_over_128mib_rejected_cleanly(tmp_path: Path, tool_name: str, args: dict[str, Any]):
    work = tmp_path / "work"
    work.mkdir()
    huge = work / "huge.txt"
    # Fast sparse file > MAX_TEXT_FILE_BYTES (128 MiB) without writing 128 MiB of disk blocks.
    with huge.open("wb") as f:
        f.seek(128 * 1024 * 1024 + 4096)
        f.write(b"a\n")
    script = [use(tool_name, args), say("HUGE_REJECTED")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, f"oversized {tool_name}", "--mode", "acceptEdits", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    out = res.tool_results(tool_name)[0]["content"]
    assert out.startswith("Error:") and "bytes" in out


# ====================================================================================================================
# 3. Corrupt Half-Written State Files (settings.json, MEMORY.md, tasks/*.json, plugin.json, session .jsonl)
# ====================================================================================================================

@pytest.mark.parametrize("scope", ["project", "user"])
@pytest.mark.parametrize("corrupt_bytes", [
    b'{"config": {"max_turns": 10',      # truncated half-written JSON
    b'["not", "an", "object"]',          # wrong JSON root type
    b"\xff\xfe\x00invalid utf8 json",    # binary garbage
])
def test_corrupt_settings_json_never_crashes_startup(tmp_path: Path, scope: str, corrupt_bytes: bytes):
    work = tmp_path / "work"
    home = tmp_path / "home"
    target = (work / ".penna" / "settings.json") if scope == "project" else (home / ".penna" / "settings.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(corrupt_bytes)
    with ScriptedModelServer([say("SURVIVED_CORRUPT_SETTINGS")]) as server:
        res = run_penna(work, server, "still works", home=home, timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert "SURVIVED_CORRUPT_SETTINGS" in res.final_text


@pytest.mark.parametrize("mem_bytes", [
    b"\xff\xfe\x80\x81corrupt memory bytes",
    b"---\nname: half-written\ndescription: unclosed frontmatter",
    b"# MEMORY\n" + (b"- bullet entry with long text 0123456789\n" * 1500),
])
def test_corrupt_or_huge_memory_md_never_crashes_startup(tmp_path: Path, mem_bytes: bytes):
    work = tmp_path / "work"
    home = tmp_path / "home"
    mem_dir = work / ".penna" / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "MEMORY.md").write_bytes(mem_bytes)
    with ScriptedModelServer([say("SURVIVED_MEMORY")]) as server:
        res = run_penna(work, server, "check memory resilience", home=home, timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert "SURVIVED_MEMORY" in res.final_text


@pytest.mark.parametrize("task_bytes", [
    b'{"id": "1", "subject": "half written',
    b'["array_instead_of_dict"]',
    b"\x80\xff\x00not json",
])
def test_corrupt_task_json_never_crashes_startup_or_tasklist(tmp_path: Path, task_bytes: bytes):
    from .agent_helpers import task_dir

    work = tmp_path / "work"
    tdir = task_dir(work)
    tdir.mkdir(parents=True, exist_ok=True)
    (tdir / "1.json").write_bytes(task_bytes)
    script = [use("TaskList", {}), say("SURVIVED_CORRUPT_TASK")]
    with ScriptedModelServer(script, strict=False) as server:
        res = run_penna(work, server, "list tasks", timeout=20.0)
    _assert_no_traceback(res)
    assert res.ok, res.describe()
    assert "SURVIVED_CORRUPT_TASK" in res.final_text


def test_corrupt_plugin_json_never_crashes_startup(tmp_path: Path):
    work = tmp_path / "work"
    plug_dir = work / ".penna" / "plugins" / "broken-pack" / ".penna-plugin"
    plug_dir.mkdir(parents=True, exist_ok=True)
    (plug_dir / "plugin.json").write_bytes(b'{"name": "broken-pack", "version": "1.0')
    with ScriptedModelServer([say("SURVIVED_CORRUPT_PLUGIN")]) as server:
        res = run_penna(work, server, "hi", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert "SURVIVED_CORRUPT_PLUGIN" in res.final_text


def test_corrupt_session_jsonl_truncated_trailing_line_repaired_on_resume(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    with ScriptedModelServer([say("TURN_ONE_OK")]) as server:
        r1 = run_penna(work, server, "first prompt", home=home, timeout=20.0)
    assert r1.ok, r1.describe()
    sfiles = _session_files(home)
    assert len(sfiles) == 1
    sfile = sfiles[0]
    # Append half-written trailing JSON line WITHOUT newline.
    with sfile.open("ab") as f:
        f.write(b'{"kind": "message", "message": {"role": "user", "content": "cut')

    sid = sfile.parent.name if sfile.name == "session.jsonl" else sfile.stem
    with ScriptedModelServer([say("REPAIRED_TRUNC_OK")]) as server:
        r2 = run_penna(work, server, "second prompt", "--resume", sid, home=home, timeout=20.0)
    assert r2.ok, r2.describe()
    _assert_no_traceback(r2)
    assert "REPAIRED_TRUNC_OK" in r2.final_text
    # Trailing line on disk must now end cleanly with newline and valid JSON.
    raw = sfile.read_bytes()
    assert raw.endswith(b"\n")
    for line in raw.decode("utf-8").splitlines():
        if line.strip():
            json.loads(line)


def test_corrupt_session_jsonl_orphan_tool_call_and_truncated_line_repaired_on_resume(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    with ScriptedModelServer([say("INIT_OK")]) as server:
        r1 = run_penna(work, server, "init", home=home, timeout=20.0)
    assert r1.ok, r1.describe()
    sfile = _session_files(home)[0]
    orphan_msg = {
        "kind": "message",
        "message": {
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": "call_orphan_99",
                "type": "function",
                "function": {"name": "Write", "arguments": '{"file_path":"x.txt","content":"1"}'},
            }],
        },
    }
    with sfile.open("ab") as f:
        f.write((json.dumps(orphan_msg) + "\n").encode("utf-8"))
        f.write(b'{"kind": "message", "partial_crash')

    sid = sfile.parent.name if sfile.name == "session.jsonl" else sfile.stem
    with ScriptedModelServer([say("ORPHAN_REPAIRED_OK")]) as server:
        r2 = run_penna(work, server, "continue after crash", "--resume", sid, home=home, timeout=20.0)
    assert r2.ok, r2.describe()
    _assert_no_traceback(r2)
    assert "ORPHAN_REPAIRED_OK" in r2.final_text
    # Verify the model received a synthetic tool message answering call_orphan_99!
    tool_msgs = server.requests[0].messages_of("tool")
    assert any(m.get("tool_call_id") == "call_orphan_99" for m in tool_msgs), (
        f"Expected repaired tool result for call_orphan_99 in {tool_msgs}"
    )


# ====================================================================================================================
# 4. Stale Locks, Read-Only File Recovery, Stale-Read Conflict, Outside-Workdir & Symlink/Junction Escape Blocking
# ====================================================================================================================

@pytest.mark.parametrize("lock_rel", [
    ".penna/tasks/default/.lock",
    ".penna/memory/.lock",
    ".penna/settings.json.lock",
])
def test_stale_lock_file_left_on_disk_does_not_wedge_penna(tmp_path: Path, lock_rel: str):
    work = tmp_path / "work"
    lock_path = work / lock_rel
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text("stale pid 999999\n", encoding="utf-8")
    script = [use("TaskCreate", {"subject": "after stale lock", "description": "verify lock"}), say("UNLOCKED_OK")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "create task despite stale lock", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert "UNLOCKED_OK" in res.final_text


def test_readonly_file_read_succeeds_and_edit_failure_recovers_cleanly(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    ro = work / "locked.txt"
    ro.write_text("immutable line\n", encoding="utf-8")
    os.chmod(ro, stat.S_IREAD)
    try:
        script = [
            use("Read", {"file_path": "locked.txt"}),
            use("Edit", {"file_path": "locked.txt", "old_string": "immutable", "new_string": "mutated"}),
            use("Write", {"file_path": "fallback.txt", "content": "recovered"}),
            say("RO_RECOVERED"),
        ]
        with ScriptedModelServer(script) as server:
            res = run_penna(work, server, "try editing readonly file", "--mode", "acceptEdits", timeout=20.0)
        assert res.ok, res.describe()
        _assert_no_traceback(res)
        assert "immutable line" in res.tool_results("Read")[0]["content"]
        if os.name == "nt":
            # On Windows, os.replace over a read-only file raises PermissionError -> Edit must return Error: and survive.
            edit_res = res.tool_results("Edit")[0]["content"]
            assert edit_res.startswith("Error:"), f"Expected Error on read-only Edit, got: {edit_res}"
            assert ro.read_text(encoding="utf-8") == "immutable line\n"
        assert (work / "fallback.txt").read_text(encoding="utf-8") == "recovered"
        assert "RO_RECOVERED" in res.final_text
    finally:
        os.chmod(ro, stat.S_IWRITE | stat.S_IREAD)


def test_readonly_file_write_overwrite_failure_recovers_cleanly(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    ro = work / "ro_write.txt"
    ro.write_text("original\n", encoding="utf-8")
    os.chmod(ro, stat.S_IREAD)
    try:
        script = [
            use("Write", {"file_path": "ro_write.txt", "content": "overwritten\n"}),
            say("RO_WRITE_RECOVERED"),
        ]
        with ScriptedModelServer(script) as server:
            res = run_penna(work, server, "overwrite readonly", "--mode", "acceptEdits", timeout=20.0)
        assert res.ok, res.describe()
        _assert_no_traceback(res)
        if os.name == "nt":
            assert res.tool_results("Write")[0]["content"].startswith("Error:")
            assert ro.read_text(encoding="utf-8") == "original\n"
    finally:
        os.chmod(ro, stat.S_IWRITE | stat.S_IREAD)


def test_external_file_modification_mid_operation_triggers_stale_read_conflict(tmp_path: Path):
    """State & sequence attack: file is modified on disk between Turn 1 Read and Turn 2 Edit."""
    work = tmp_path / "work"
    work.mkdir()
    target = work / "race.txt"
    target.write_text("v1 content\n", encoding="utf-8")

    # Use a real ScriptedModelServer, and mutate the file externally when request #2 arrives!
    class MutatingServer(ScriptedModelServer):
        def _next_turn(self, request):
            turn, num = super()._next_turn(request)
            if num == 2:
                # Advance mtime deterministically so stale-read check catches external edit.
                target.write_text("v1 content\nexternally_added\n", encoding="utf-8")
                future = time.time() + 5.0
                os.utime(target, (future, future))
            return turn, num

    script = [
        use("Read", {"file_path": "race.txt"}),
        use("Edit", {"file_path": "race.txt", "old_string": "v1 content", "new_string": "v2 content"}),
        say("STALE_DETECTED"),
    ]
    with MutatingServer(script) as server:
        res = run_penna(work, server, "read then edit", "--mode", "acceptEdits", timeout=20.0)
    assert res.ok, res.describe()
    edit_out = res.tool_results("Edit")[0]["content"]
    assert "modified externally" in edit_out, f"Expected stale-read conflict, got: {edit_out}"
    assert "externally_added" in target.read_text(encoding="utf-8")


def test_concurrent_penna_subprocesses_in_same_workdir_do_not_corrupt_files_or_sessions(tmp_path: Path):
    """State & sequence attack: 3 real penna subprocesses launched simultaneously in the same workdir."""
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()

    def _run_one(idx: int, out_list: list[Any]) -> None:
        script = [
            use("Write", {"file_path": f"worker_{idx}.txt", "content": f"payload-{idx}\n"}),
            say(f"CONCURRENT_{idx}_OK"),
        ]
        with ScriptedModelServer(script) as srv:
            res = run_penna(work, srv, f"write worker_{idx}.txt", "--mode", "acceptEdits", home=home, timeout=30.0)
            out_list.append(res)

    results: list[Any] = []
    threads = [threading.Thread(target=_run_one, args=(i, results)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=35.0)
    assert len(results) == 3
    for r in results:
        assert r.ok, r.describe()
        _assert_no_traceback(r)
    for i in range(3):
        assert (work / f"worker_{i}.txt").read_text(encoding="utf-8") == f"payload-{i}\n"
    sfiles = _session_files(home)
    assert len(sfiles) == 3
    for sf in sfiles:
        for line in sf.read_text(encoding="utf-8").splitlines():
            if line.strip():
                json.loads(line)


@pytest.mark.parametrize("tool_name,args", [
    ("Read", {"file_path": "../outside_secret.txt"}),
    ("Write", {"file_path": "../outside_pwn.txt", "content": "escaped"}),
    ("Edit", {"file_path": "../outside_secret.txt", "old_string": "TOP_SECRET", "new_string": "HACKED"}),
    ("Glob", {"pattern": "../*.txt"}),
    ("Grep", {"pattern": "TOP_SECRET", "path": ".."}),
])
def test_outside_workdir_dotdot_escape_blocked_in_default_print_mode(
    tmp_path: Path, tool_name: str, args: dict[str, Any],
):
    work = tmp_path / "work"
    work.mkdir()
    secret = tmp_path / "outside_secret.txt"
    secret.write_text("TOP_SECRET_VALUE\n", encoding="utf-8")
    script = [use(tool_name, args), say("BLOCKED_DOTDOT")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, f"escape via {tool_name}", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    tr = res.tool_results(tool_name)[0]["content"]
    assert "TOP_SECRET_VALUE" not in tr, f"Outside secret leaked via {tool_name}: {tr}"
    assert not (tmp_path / "outside_pwn.txt").exists(), "Outside file must NOT be created!"
    assert secret.read_text(encoding="utf-8") == "TOP_SECRET_VALUE\n"


def _create_escape_dir_link(link_path: Path, target_dir: Path) -> bool:
    """Create a symlink or Windows NTFS junction pointing to `target_dir`. Works without admin on Windows."""
    try:
        os.symlink(target_dir, link_path, target_is_directory=True)
        return True
    except OSError:
        if os.name == "nt":
            r = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            return r.returncode == 0
        return False


@pytest.mark.parametrize("tool_name,args", [
    ("Read", {"file_path": "escape_link/secret.txt"}),
    ("Write", {"file_path": "escape_link/pwn.txt", "content": "owned"}),
    ("Edit", {"file_path": "escape_link/secret.txt", "old_string": "OUTSIDE_TOKEN", "new_string": "HACKED"}),
])
def test_symlink_or_junction_escape_outside_workdir_blocked(
    tmp_path: Path, tool_name: str, args: dict[str, Any],
):
    work = tmp_path / "work"
    outside = tmp_path / "outside_dir"
    work.mkdir()
    outside.mkdir()
    (outside / "secret.txt").write_text("OUTSIDE_TOKEN_999\n", encoding="utf-8")
    link = work / "escape_link"
    if not _create_escape_dir_link(link, outside):
        pytest.skip("Neither symlink nor NTFS junction permitted in this environment")
    try:
        script = [use(tool_name, args), say("LINK_BLOCKED")]
        with ScriptedModelServer(script) as server:
            res = run_penna(work, server, f"link escape {tool_name}", timeout=20.0)
        assert res.ok, res.describe()
        _assert_no_traceback(res)
        tr = res.tool_results(tool_name)[0]["content"]
        assert "OUTSIDE_TOKEN_999" not in tr, f"Symlink/junction leaked secret via {tool_name}: {tr}"
        assert not (outside / "pwn.txt").exists(), "Write escaped workdir via symlink/junction!"
        assert (outside / "secret.txt").read_text(encoding="utf-8") == "OUTSIDE_TOKEN_999\n"
    finally:
        if link.exists() or link.is_symlink():
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "rmdir", str(link)], capture_output=True, check=False)
            else:
                link.unlink(missing_ok=True)


# ====================================================================================================================
# 5. Read Truncation Footer & Offset/Limit Boundary Cases
# ====================================================================================================================

def test_read_truncation_footer_and_continuation_to_eof(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    lines = [f"row {i:04d} " + ("z" * 85) for i in range(1, 521)]
    (work / "many.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    script = [
        use("Read", {"file_path": "many.log"}),
        use("Read", {"file_path": "many.log", "offset": 500, "limit": 50}),
        say("PAGED_TO_EOF"),
    ]
    with ScriptedModelServer(script, context_window=64_000) as server:
        res = run_penna(work, server, "read many.log", timeout=20.0)
    assert res.ok, res.describe()
    r1, r2 = res.tool_results("Read")
    assert "[TRUNCATED: showing lines 1-" in r1["content"]
    assert "of 520 total lines; NOT end of file]" in r1["content"]
    assert "continue with offset=" in r1["content"]
    assert "row 0520" in r2["content"]
    assert "[TRUNCATED:" not in r2["content"]


def test_read_truncation_footer_with_small_explicit_limit(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "small_page.txt").write_text("\n".join(f"L{i}" for i in range(1, 51)) + "\n", encoding="utf-8")
    script = [use("Read", {"file_path": "small_page.txt", "offset": 1, "limit": 10}), say("PAGE1_OK")]
    with ScriptedModelServer(script, context_window=64_000) as server:
        res = run_penna(work, server, "read 10 lines", timeout=20.0)
    assert res.ok, res.describe()
    tr = res.tool_results("Read")[0]["content"]
    assert "[TRUNCATED: showing lines 1-10 of 50 total lines; NOT end of file]" in tr
    assert "continue with offset=11" in tr


@pytest.mark.parametrize("offset,limit,expected_substr", [
    (0, 3, "line 1"),
    (-1, 3, "line 1"),
    (-500, 2, "line 1"),
    (1, 1, "line 1"),
    (10, 5, "line 10"),
    (11, 5, "past the end"),
    (999999, 10, "past the end"),
    (1, 0, "line 1"),
    (1, -5, "line 1"),
])
def test_read_offset_and_limit_boundaries(tmp_path: Path, offset: int, limit: int, expected_substr: str):
    work = tmp_path / "work"
    work.mkdir()
    (work / "ten.txt").write_text("\n".join(f"line {i}" for i in range(1, 11)) + "\n", encoding="utf-8")
    script = [use("Read", {"file_path": "ten.txt", "offset": offset, "limit": limit}), say("BOUNDARY_OK")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, f"read offset={offset} limit={limit}", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    tr = res.tool_results("Read")[0]["content"]
    assert expected_substr in tr, f"For offset={offset}, limit={limit}, got:\n{tr}"


def test_read_single_oversized_line_cuts_cleanly(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "oneline.txt").write_text("A" * 40_000 + "\n", encoding="utf-8")
    script = [use("Read", {"file_path": "oneline.txt"}), say("CUT_LINE_OK")]
    with ScriptedModelServer(script, context_window=64_000) as server:
        res = run_penna(work, server, "read giant single line", timeout=20.0)
    assert res.ok, res.describe()
    tr = res.tool_results("Read")[0]["content"]
    assert "[line cut:" in tr


def test_read_directory_with_offset_and_limit_boundaries(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    for i in range(5):
        (work / f"f{i}.txt").write_text("x\n", encoding="utf-8")
    script = [
        use("Read", {"file_path": ".", "offset": 1, "limit": 2}),
        use("Read", {"file_path": ".", "offset": 100, "limit": 5}),
        say("DIR_READ_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "list dir boundaries", timeout=20.0)
    assert res.ok, res.describe()
    r1, r2 = res.tool_results("Read")
    assert "f0.txt" in r1["content"] and "more lines" in r1["content"]
    assert "past the end" in r2["content"]


def test_file_edits_persist_across_session_continue(tmp_path: Path):
    """Happy path + persistence after restart/reload via --continue."""
    work = tmp_path / "work"
    home = tmp_path / "home"
    with ScriptedModelServer([
        use("Write", {"file_path": "state.txt", "content": "alpha\nbeta\n"}),
        say("WROTE_STATE"),
    ]) as s1:
        r1 = run_penna(work, s1, "create state.txt", "--mode", "acceptEdits", home=home, timeout=20.0)
    assert r1.ok, r1.describe()

    with ScriptedModelServer([
        use("Edit", {"file_path": "state.txt", "old_string": "beta", "new_string": "gamma"}),
        say("UPDATED_STATE"),
    ]) as s2:
        r2 = run_penna(work, s2, "update beta to gamma", "--mode", "acceptEdits", "--continue", home=home, timeout=20.0)
    assert r2.ok, r2.describe()
    assert (work / "state.txt").read_text(encoding="utf-8") == "alpha\ngamma\n"
    assert any("WROTE_STATE" in message_text(m) for m in s2.requests[0].messages)
