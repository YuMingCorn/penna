"""E2E regression tests for real defects uncovered during Zero-Trust / Red-Team testing (ADR 0016).

Every test here spawns a real `penna` subprocess against a real loopback HTTP server or closed TCP port.
Zero mocks or in-process tool stand-ins.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from .harness import API_KEY, ScriptedModelServer, isolated_env, message_text, run_penna, say, use


def _closed_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _penna_env(home: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["PENNA_HOME"] = str(home / ".penna")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def test_e2e_read_rejects_windows_device_names_and_nul_bytes_without_hanging(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    script = [use("Read", {"file_path": "bad\x00name.txt"})]
    if os.name == "nt":
        script.extend([
            use("Read", {"file_path": "CON"}),
            use("Read", {"file_path": "NUL"}),
            use("Read", {"file_path": "COM1"}),
            use("Read", {"file_path": "con.txt"}),
            use("Read", {"file_path": "sub\\PRN"}),
        ])
    script.append(say("HANDLED_SAFELY"))
    with ScriptedModelServer(script) as server:
        t0 = time.perf_counter()
        res = run_penna(work, server, "test dangerous paths")
        elapsed = time.perf_counter() - t0
    assert res.ok, res.describe()
    assert elapsed < 15.0
    results = res.tool_results("Read")
    assert len(results) == (6 if os.name == "nt" else 1)
    assert all(r["content"].startswith("Error:") for r in results)


def test_e2e_read_truncation_footer_marks_not_end_of_file(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    (work / "big.log").write_text(
        "\n".join(f"line {i:04d} " + ("x" * 90) for i in range(1, 520)) + "\n",
        encoding="utf-8",
    )
    script = [use("Read", {"file_path": "big.log"}), say("SAW_TRUNCATION")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "read big.log")
    assert res.ok, res.describe()
    tr = res.tool_results("Read")[0]
    assert "[TRUNCATED: showing lines 1-" in tr["content"]
    assert "of 519 total lines; NOT end of file]" in tr["content"]
    assert "more lines; continue with offset=" in tr["content"]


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


def test_e2e_isolated_home_excludes_host_personal_skills(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    home = tmp_path / "iso_home"
    (home / ".agents" / "skills" / "iso-only").mkdir(parents=True)
    (home / ".agents" / "skills" / "iso-only" / "SKILL.md").write_text(
        "---\nname: iso-only\ndescription: Isolated skill\n---\nBody.\n", encoding="utf-8"
    )
    with ScriptedModelServer([say("OK")]) as server:
        res = run_penna(work, server, "check skills", home=home)
    assert res.ok, res.describe()
    sys_prompt = message_text(server.requests[0].messages[0])
    assert "iso-only" in sys_prompt


def test_e2e_dead_localhost_server_fails_fast_under_10s(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    home.mkdir()
    dead_port = _closed_local_port()
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            sys.executable, "-m", "penna",
            "--workdir", str(work),
            "--base-url", f"http://127.0.0.1:{dead_port}/v1",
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


def test_e2e_cleared_read_output_emits_structured_context_pointer(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    (home / ".penna").mkdir(parents=True)
    # Low clear threshold so Turn 1 Read(a.log) gets cleared before Turn 3!
    (home / ".penna" / "settings.json").write_text(
        '{"config": {"compact_clear_ratio": 0.2, "compact_threshold": 0.99}, '
        '"constants": {"COMPACT_KEEP_TOOL_RESULTS": 1, "COMPACT_COOLDOWN_FLOOR_TOKENS": 100}}\n',
        encoding="utf-8",
    )
    (work / "a.log").write_text("\n".join(f"alpha line {i:04d} " + ("a" * 80) for i in range(1, 220)) + "\n", encoding="utf-8")
    (work / "b.log").write_text("\n".join(f"beta line {i:04d} " + ("b" * 80) for i in range(1, 220)) + "\n", encoding="utf-8")
    script = [
        use("Read", {"file_path": "a.log"}, prompt_tokens=1_000),
        use("Read", {"file_path": "b.log"}, prompt_tokens=9_000),
        say("DONE_COMPACT"),
    ]
    with ScriptedModelServer(script, context_window=20_000) as server:
        res = run_penna(work, server, "read both logs", home=home)
    assert res.ok, res.describe()
    # In the 3rd request sent to the model, Turn 1's Read(a.log) must be replaced by <context-pointer ... kind="file_read">!
    third_msgs = server.requests[2].messages
    tool_msgs = [m for m in third_msgs if m.get("role") == "tool"]
    assert any('<context-pointer path="a.log" kind="file_read"' in message_text(m) for m in tool_msgs)
    assert all("traces/" not in message_text(m) for m in tool_msgs)
