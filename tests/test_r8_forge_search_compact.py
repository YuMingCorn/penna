"""Behavioral equivalence and edge-case tests for Forge R8 Slice 8D (search, compact_clearing, json_text)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from penna.context.compact_clearing import (
    OVERSIZED_TOOL_INPUT_CHARS,
    clear_old_tool_outputs,
    externalize_tool_call_inputs,
    read_cleared_placeholder,
)
from penna.tools.files.search import _py_grep, filter_rg_lines, walk_files
from penna.utils.json_text import loads_untrusted


def _create_dir_link(link_path: Path, target_dir: Path) -> None:
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert proc.returncode == 0, f"mklink /J failed: {proc.stderr or proc.stdout}"
    else:
        link_path.symlink_to(target_dir, target_is_directory=True)


def _remove_dir_link(link_path: Path) -> None:
    if os.name == "nt":
        if link_path.exists() or os.path.isjunction(link_path):
            os.rmdir(link_path)
    elif link_path.is_symlink():
        link_path.unlink()


# ---------------------------------------------------------------------------
# W3a / W3b: tools/files/search.py
# ---------------------------------------------------------------------------


def test_walk_files_excludes_secrets_links_and_handles_tilde_names(tmp_path: Path) -> None:
    work = tmp_path / "ws"
    outside = tmp_path / "outside"
    work.mkdir()
    outside.mkdir()
    (outside / "secret_out.py").write_text("NO\n", encoding="utf-8")

    (work / "pkg" / "sub").mkdir(parents=True)
    (work / "pkg" / "sub" / "ok.py").write_text("ok\n", encoding="utf-8")
    (work / "dir~1").mkdir()
    (work / "dir~1" / "file~1.txt").write_text("tilde ok\n", encoding="utf-8")
    (work / ".env").write_text("TOKEN=1\n", encoding="utf-8")
    (work / ".env.local").write_text("TOKEN=2\n", encoding="utf-8")
    (work / ".penna" / "traces").mkdir(parents=True)
    (work / ".penna" / "settings.local.json").write_text('{"api_key":"x"}\n', encoding="utf-8")
    (work / ".penna" / "settings.json").write_text("{}\n", encoding="utf-8")
    (work / ".penna" / "traces" / "t.jsonl").write_text("{}\n", encoding="utf-8")
    (work / "node_modules").mkdir()
    (work / "node_modules" / "dep.js").write_text("x\n", encoding="utf-8")

    junc = work / "pkg" / "escape"
    _create_dir_link(junc, outside)
    try:
        rels = sorted(
            Path(e.path).relative_to(work).as_posix()
            for e in walk_files(work, frozenset({"node_modules"}))
        )
        assert rels == [
            ".penna/settings.json",
            "dir~1/file~1.txt",
            "pkg/sub/ok.py",
        ]

        denied_rels = sorted(
            Path(e.path).relative_to(work).as_posix()
            for e in walk_files(
                work,
                frozenset({"node_modules"}),
                denied=lambda p: p.name == "file~1.txt" or "sub" in p.parts,
            )
        )
        assert denied_rels == [".penna/settings.json"]

        shallow_rels = sorted(
            Path(e.path).relative_to(work).as_posix()
            for e in walk_files(work, frozenset({"node_modules"}), hidden=False, max_depth=1)
        )
        assert shallow_rels == ["dir~1/file~1.txt"]
    finally:
        _remove_dir_link(junc)


def test_filter_rg_lines_caches_ancestors_and_blocks_escapes_and_secrets(tmp_path: Path) -> None:
    work = tmp_path / "ws"
    outside = tmp_path / "outside"
    (work / "a" / "b" / "c").mkdir(parents=True)
    (work / ".penna").mkdir(parents=True)
    outside.mkdir()

    (work / "a" / "b" / "c" / "one.py").write_text("hit1\nhit2\n", encoding="utf-8")
    (work / "a" / "b" / "c" / "two.py").write_text("hit3\n", encoding="utf-8")
    (work / ".env.prod").write_text("KEY=1\n", encoding="utf-8")
    (work / ".penna" / "settings.local.json").write_text('{"k":"v"}\n', encoding="utf-8")
    (outside / "leak.py").write_text("hit_leak\n", encoding="utf-8")

    junc = work / "a" / "b" / "link_out"
    _create_dir_link(junc, outside)
    try:
        raw = [
            "a/b/c/one.py:1:hit1",
            "--",
            "a/b/link_out/leak.py:1:hit_leak",
            "--",
            ".env.prod:1:KEY=1",
            ".penna/settings.local.json:1:{\"k\":\"v\"}",
            "../outside/leak.py:1:hit_leak",
            "--",
            "a/b/c/two.py:1:hit3",
        ]
        filtered = filter_rg_lines(
            raw,
            work,
            work,
            files_only=False,
            count=False,
            context=0,
            denied=None,
        )
        assert filtered == ["a/b/c/one.py:1:hit1", "--", "a/b/c/two.py:1:hit3"]

        # With explicit denied callback (forces canonical realpath path)
        filtered_denied = filter_rg_lines(
            raw,
            work,
            work,
            files_only=False,
            count=False,
            context=0,
            denied=lambda p: p.name == "two.py",
        )
        assert filtered_denied == ["a/b/c/one.py:1:hit1"]

        # Count & files_only modes
        assert filter_rg_lines(
            ["a/b/c/one.py:2", "a/b/link_out/leak.py:1", ".env.prod:1"],
            work,
            work,
            files_only=False,
            count=True,
            context=0,
            denied=None,
        ) == ["a/b/c/one.py:2"]
        assert filter_rg_lines(
            ["a/b/c/one.py", "a/b/link_out/leak.py", ".penna/settings.local.json"],
            work,
            work,
            files_only=True,
            count=False,
            context=0,
            denied=None,
        ) == ["a/b/c/one.py"]

        # Context mode with both ':' match lines and '-' context lines
        ctx_raw = [
            "a/b/c/one.py:1:hit1",
            "a/b/c/one.py-2-hit2",
            "a/b/link_out/leak.py:1:hit_leak",
        ]
        assert filter_rg_lines(
            ctx_raw,
            work,
            work,
            files_only=False,
            count=False,
            context=1,
            denied=None,
        ) == ["a/b/c/one.py:1:hit1", "a/b/c/one.py-2-hit2"]

        # Base pointing directly at .penna must still block settings.local.json
        assert filter_rg_lines(
            ["settings.local.json:1:secret"],
            work / ".penna",
            work / ".penna",
            files_only=False,
            count=False,
            context=0,
            denied=None,
        ) == []
    finally:
        _remove_dir_link(junc)


def test_py_grep_handles_literals_regex_unicode_nul_and_modes(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("alpha\nNEEDLE_one\n狀態列完成\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("no match here\n", encoding="utf-8")
    (tmp_path / "stray_nul.txt").write_bytes(b"prefix line\nhello\x00world\nsuffix\n")
    (tmp_path / "bin.dat").write_bytes(b"\x00" * 512 + b"NEEDLE_one\n")

    assert _py_grep(tmp_path, tmp_path, "NEEDLE_one", None, False, False) == ["a.py:2:NEEDLE_one"]
    assert _py_grep(tmp_path, tmp_path, "needle_one", None, True, False) == ["a.py:2:NEEDLE_one"]
    assert _py_grep(tmp_path, tmp_path, r"NEEDLE_\w+", "*.py", False, False, count=True) == ["a.py:1"]
    assert _py_grep(tmp_path, tmp_path, "狀態列", None, False, True) == ["a.py"]
    # Stray NUL stripped before matching so split literal still matches
    assert _py_grep(tmp_path, tmp_path, "helloworld", None, False, False) == ["stray_nul.txt:2:helloworld"]
    # Context formatting
    assert _py_grep(tmp_path, tmp_path, "NEEDLE_one", "*.py", False, False, context=1) == [
        "a.py-1-alpha",
        "a.py:2:NEEDLE_one",
        "a.py-3-狀態列完成",
    ]


# ---------------------------------------------------------------------------
# W4.ext / W4.clear: context/compact_clearing.py
# ---------------------------------------------------------------------------


def test_externalize_and_clear_utf8_bytes_idempotency_and_cow(tmp_path: Path) -> None:
    spill_dir = tmp_path / ".penna" / "spills"
    unicode_body = "你好世界🚀" * 1500  # non-ASCII multi-byte UTF-8 (> 4096 chars)
    write_args = json.dumps({"file_path": "src/i18n.txt", "content": unicode_body}, ensure_ascii=False)
    expected_bytes = len(write_args.encode("utf-8", errors="replace"))
    assert expected_bytes > len(write_args)

    read_body = "".join(f"{n:6d}\t你好行_{n}_payload_data\n" for n in range(1, 400))
    read_expected_bytes = len(read_body.encode("utf-8", errors="replace"))

    malformed_args = "{not-valid-json " + ("x" * (OVERSIZED_TOOL_INPUT_CHARS + 100))

    msgs: list[dict[str, object]] = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c_write", "type": "function", "function": {"name": "Write", "arguments": write_args}},
                {"id": "c_bad", "type": "function", "function": {"name": "Read", "arguments": malformed_args}},
            ],
        },
        {"role": "tool", "tool_call_id": "c_write", "name": "Write", "content": "Wrote src/i18n.txt"},
        {"role": "tool", "tool_call_id": "c_bad", "name": "Read", "content": "ok"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c_read",
                    "type": "function",
                    "function": {"name": "Read", "arguments": json.dumps({"file_path": "src/doc.txt"})},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c_read", "name": "Read", "content": read_body},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c_recent",
                    "type": "function",
                    "function": {"name": "Bash", "arguments": json.dumps({"command": "echo hi"})},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c_recent", "name": "Bash", "content": "recent output " * 500},
        {"role": "assistant", "content": "done"},
    ]

    cleared = clear_old_tool_outputs(
        msgs,
        keep=1,
        spill_dir=spill_dir,
        workdir=tmp_path,
        externalize_inputs=True,
    )
    assert "c_read" in cleared
    assert "c_write" in cleared
    assert "c_bad" in cleared
    assert "c_recent" not in cleared

    # Verify externalized Write stub preserves exact multi-byte UTF-8 size & file_path
    first_tcs = msgs[0]["tool_calls"]
    assert isinstance(first_tcs, list)
    write_fn = first_tcs[0]["function"]
    assert isinstance(write_fn, dict)
    write_stub = json.loads(str(write_fn["arguments"]))
    assert write_stub["_externalized"] is True
    assert write_stub["tool"] == "Write"
    assert write_stub["reason"] == "cleared_old_input"
    assert write_stub["original_chars"] == len(write_args)
    assert write_stub["original_bytes"] == expected_bytes
    assert write_stub["file_path"] == "src/i18n.txt"
    assert f'bytes="{expected_bytes}"' in str(write_stub["context_pointer"])

    bad_fn = first_tcs[1]["function"]
    assert isinstance(bad_fn, dict)
    bad_stub = json.loads(str(bad_fn["arguments"]))
    assert bad_stub["reason"] == "failed_oversized_input"

    # Verify cleared Read output carries exact multi-byte UTF-8 byte count
    read_cleared = str(msgs[4]["content"])
    assert 'kind="file_read"' in read_cleared
    assert 'lines="1-399"' in read_cleared
    assert f'bytes="{read_expected_bytes}"' in read_cleared

    # Second pass must be a no-op (copy-on-write: assistant message object identities preserved)
    assistant_ids_before = [id(m) for m in msgs if m.get("role") == "assistant"]
    cleared_again = clear_old_tool_outputs(
        msgs,
        keep=1,
        spill_dir=spill_dir,
        workdir=tmp_path,
        externalize_inputs=True,
    )
    assert cleared_again == []
    assert [id(m) for m in msgs if m.get("role") == "assistant"] == assistant_ids_before

    # Direct externalize_tool_call_inputs on already-externalized messages is also a no-op
    out_again, count_again = externalize_tool_call_inputs(msgs, keep_recent_tool_results=1)
    assert count_again == 0
    assert out_again == msgs


def test_read_cleared_placeholder_utf8_and_short_boundary() -> None:
    ascii_text = "     1\thello\n     2\tworld\n"
    ptr_ascii = read_cleared_placeholder({"file_path": "a.py"}, ascii_text)
    assert f'bytes="{len(ascii_text)}"' in ptr_ascii

    utf8_text = "     1\t日本語テスト\n"
    ptr_utf8 = read_cleared_placeholder({"file_path": "u.py"}, utf8_text)
    assert f'bytes="{len(utf8_text.encode("utf-8"))}"' in ptr_utf8


# ---------------------------------------------------------------------------
# W4.json: utils/json_text.py
# ---------------------------------------------------------------------------


def test_loads_untrusted_depth_boundary_and_wide_payloads() -> None:
    # Wide flat payloads (> 4,000 brackets, depth <= 3) succeed and match json.loads
    wide_list = [{"id": i, "tags": ["a", "b"], "meta": {"ok": True}} for i in range(1500)]
    raw_wide = json.dumps(wide_list)
    assert loads_untrusted(raw_wide) == wide_list
    assert loads_untrusted(raw_wide.encode("utf-8")) == wide_list

    # Many brackets inside a string literal do not trigger false depth rejection
    bracket_str = json.dumps({"payload": "[" * 2000 + "{" * 2000})
    assert loads_untrusted(bracket_str) == {"payload": "[" * 2000 + "{" * 2000}

    # Exact depth 900 succeeds (both lists and dicts)
    depth_900_list = "[" * 900 + "]" * 900
    assert isinstance(loads_untrusted(depth_900_list), list)
    depth_900_dict = '{"a":' * 900 + "1" + "}" * 900
    assert isinstance(loads_untrusted(depth_900_dict), dict)

    # Depth 901 raises ValueError("JSON is nested too deeply") for lists, dicts, and mixed
    depth_901_list = "[" * 901 + "]" * 901
    with pytest.raises(ValueError, match="JSON is nested too deeply"):
        loads_untrusted(depth_901_list)

    depth_901_dict = '{"a":' * 901 + "1" + "}" * 901
    with pytest.raises(ValueError, match="JSON is nested too deeply"):
        loads_untrusted(depth_901_dict)

    depth_901_mixed = '{"a":[' * 450 + '{"b":1}' + "]}" * 450
    with pytest.raises(ValueError, match="JSON is nested too deeply"):
        loads_untrusted(depth_901_mixed)

    # Bytes input at depth 901 also rejected
    with pytest.raises(ValueError, match="JSON is nested too deeply"):
        loads_untrusted(depth_901_list.encode("utf-8"))
