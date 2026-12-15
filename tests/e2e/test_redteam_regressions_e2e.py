"""E2E regression tests for real defects uncovered during Zero-Trust / Red-Team testing."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from penna.context.compact import clear_old_tool_outputs, read_cleared_placeholder
from penna.context.project import skill_roots
from penna.tools import default_tools
from penna.tools.base import ToolContext
from .harness import API_KEY, ScriptedModelServer, isolated_env, message_text, run_penna, say


def _penna_env(home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PENNA_HOME"] = str(home)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


@pytest.mark.asyncio
async def test_e2e_read_rejects_windows_device_names_and_nul_bytes_without_hanging(tmp_path: Path):
    rt = default_tools().get("Read")
    assert rt is not None
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=None, session=SimpleNamespace(messages=[]))

    nul_res = await rt.run({"file_path": "bad\x00name.txt"}, ctx)
    assert isinstance(nul_res, str) and nul_res.startswith("Error:")

    if os.name == "nt":
        for dev in ("CON", "NUL", "COM1", "con.txt", "sub\\PRN"):
            t0 = time.perf_counter()
            res = await rt.run({"file_path": dev}, ctx)
            assert time.perf_counter() - t0 < 2.0
            assert isinstance(res, str) and res.startswith("Error:")


def test_e2e_read_truncation_footer_marks_not_end_of_file(tmp_path: Path):
    from penna.tools.files import _page

    rows = (f"{i:>6}\tline {i} " + "x" * 80 for i in range(1, 400))
    out = _page(rows, 400, 0, "", token_budget=2500)
    assert "[TRUNCATED: showing lines 1-" in out
    assert "of 400 total lines; NOT end of file]" in out
    assert "more lines; continue with offset=" in out


def test_e2e_print_mode_does_not_hang_on_open_idle_stdin_pipe(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir()
    with ScriptedModelServer([say("ALIVE_OK")]) as server:
        cmd = [
            sys.executable, "-m", "penna",
            "--workdir", str(work),
            "--base-url", server.base_url,
            "--model", server.model,
            "--api-key", API_KEY,
            "--trust",
            "--output-format", "text",
            "-p", "just say ALIVE_OK",
        ]
        # Keep stdin open as a pipe with NO data and NO EOF (simulating IDE/CI/script parent).
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=isolated_env(home, server),
        )
        try:
            out, err = proc.communicate(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        assert proc.returncode == 0, f"stderr={err}"
        assert "ALIVE_OK" in out


def test_e2e_print_mode_still_reads_piped_stdin_alongside_prompt(tmp_path: Path):
    work = tmp_path / "work"
    with ScriptedModelServer([say("PIPED_OK")]) as server:
        res = run_penna(work, server, "summarize this", stdin_text="important piped payload\n")
    assert res.ok, res.describe()
    user_msg = message_text(server.requests[0].messages[-1])
    assert "summarize this" in user_msg and "important piped payload" in user_msg


def test_e2e_global_workdir_flag_works_before_plugin_subcommand(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir()
    proc = subprocess.run(
        [sys.executable, "-m", "penna", "--workdir", str(work), "plugin", "list"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        env=_penna_env(home),
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"


def test_e2e_explicit_home_isolates_external_user_skills(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    iso_home = tmp_path / "isolated_home"
    iso_home.mkdir()
    roots = skill_roots(work, home=iso_home, trusted=True, include_bundled=False)
    for root, src in roots:
        if src in ("agents_personal", "claude_personal", "gemini_personal"):
            assert iso_home in root.parents


def test_e2e_dead_localhost_server_fails_fast_under_10s(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir()
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            sys.executable, "-m", "penna",
            "--workdir", str(work),
            "--base-url", "http://127.0.0.1:19999/v1",
            "--model", "fake",
            "--api-key", "local",
            "--trust",
            "--output-format", "json",
            "-p", "hi",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        env=_penna_env(home),
    )
    elapsed = time.perf_counter() - t0
    assert proc.returncode != 0
    assert elapsed < 10.0, f"dead localhost took too long: {elapsed:.2f}s"
    assert "Traceback (most recent call last)" not in proc.stderr


def test_e2e_cleared_read_output_emits_structured_context_pointer():
    raw_read = "\n".join(f"{i:>6}\tline content {i} " + "a" * 60 for i in range(1, 40))
    placeholder = read_cleared_placeholder({"file_path": "server.log"}, raw_read)
    assert '<context-pointer path="server.log" kind="file_read" lines="1-39"' in placeholder
    assert "server.log lines 1-39" in placeholder
    assert "traces/" not in placeholder

    msgs = [
        {"role": "user", "content": "read"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "Read", "arguments": '{"file_path": "server.log"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": raw_read},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "next"},
    ]
    cleared = clear_old_tool_outputs(msgs, keep=0, path_for=lambda cid: ".penna/traces/run1/outputs/000012-Read.txt")
    assert cleared == ["c1"]
    assert '<context-pointer path="server.log" kind="file_read" lines="1-39"' in msgs[2]["content"]
    assert "traces/" not in msgs[2]["content"]
