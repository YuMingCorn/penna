"""End-to-end verification of ADR 0011 remote SSH sessions with a real CLI subprocess and PATH ssh shim."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from penna.context.config import sanitize_path_key
from penna.tools.remote.worker_src import REMOTE_BOOTSTRAP_CMD

from .harness import API_KEY, Result, ScriptedModelServer, isolated_env, message_text, say, use

_SHIM_SCRIPT = r"""import json
import os
import subprocess
import sys
from pathlib import Path

log_path = Path(sys.argv[1])
pid_path = Path(sys.argv[2])
forwarded = sys.argv[3:]

bootstrap_expr = "import base64,sys;exec(base64.b64decode(sys.stdin.readline()))"
worker_python = getattr(sys, "_base_executable", sys.executable) or sys.executable
proc = subprocess.Popen(
    [worker_python, "-u", "-c", bootstrap_expr],
    stdin=sys.stdin,
    stdout=sys.stdout,
    stderr=sys.stderr,
)
pid_path.write_text(str(proc.pid), encoding="utf-8")
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": forwarded, "worker_pid": proc.pid}, ensure_ascii=False) + "\n")
    fh.flush()
sys.exit(proc.wait())
"""

_KILL_WORKER_SCRIPT = r"""import os
import signal
import sys
from pathlib import Path

pid = int(Path(sys.argv[1]).read_text(encoding="utf-8").strip())
sig = getattr(signal, "SIGKILL", signal.SIGTERM)
os.kill(pid, sig)
"""


@dataclass(frozen=True)
class _SshShim:
    bin_dir: Path
    log_path: Path
    pid_path: Path

    def invocations(self) -> list[dict[str, Any]]:
        if not self.log_path.is_file():
            return []
        entries: list[dict[str, Any]] = []
        for line in self.log_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                entries.append(json.loads(line))
        return entries


def _make_ssh_shim(tmp_path: Path) -> _SshShim:
    bin_dir = tmp_path / "ssh-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_path = bin_dir / "ssh_invocations.jsonl"
    pid_path = bin_dir / "worker.pid"
    shim_py = bin_dir / "ssh_shim.py"
    shim_py.write_text(_SHIM_SCRIPT, encoding="utf-8")

    if sys.platform == "win32":
        wrapper = bin_dir / "ssh.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" "{shim_py}" "{log_path}" "{pid_path}" %*\r\n',
            encoding="utf-8",
        )
    else:
        wrapper = bin_dir / "ssh"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{shim_py}" "{log_path}" "{pid_path}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    return _SshShim(bin_dir=bin_dir, log_path=log_path, pid_path=pid_path)


def _wire_path(path: Path) -> str:
    posix = path.resolve().as_posix()
    return posix if posix.startswith("/") else "/" + posix


def _prepend_path(env: dict[str, str], bin_dir: Path) -> dict[str, str]:
    out = dict(env)
    existing = ""
    for key in [k for k in out if k.upper() == "PATH"]:
        if not existing:
            existing = out[key]
        out.pop(key, None)
    out["PATH"] = f"{bin_dir}{os.pathsep}{existing}" if existing else str(bin_dir)
    return out


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
    proc.kill()


def _run_penna_ssh(
    local_cwd: Path,
    server: ScriptedModelServer,
    prompt: str,
    *args: str,
    home: Path,
    shim: _SshShim,
    trust: bool = True,
    timeout: float = 90.0,
) -> Result:
    local_cwd.mkdir(parents=True, exist_ok=True)
    argv = [
        sys.executable,
        "-m",
        "penna",
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--base-url",
        server.base_url,
        "--api-key",
        API_KEY,
        "--model",
        server.model,
        *(["--trust"] if trust else []),
        *args,
    ]
    env = _prepend_path(isolated_env(home, server), shim.bin_dir)
    proc = subprocess.Popen(
        argv,
        cwd=local_cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        stdout, stderr = proc.communicate(timeout=15)
        raise AssertionError(
            f"penna --ssh did not finish within {timeout:g} s; "
            f"{len(server.requests)} chat request(s) reached the server\n"
            f"--- stdout ---\n{stdout[-4000:]}\n--- stderr ---\n{stderr[-4000:]}"
        ) from None
    events: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                events.append(parsed)
    return Result(proc.returncode, stdout, stderr, events, list(server.requests), home, argv)


def _tool_message_for(requests: list[Any], tool_call_id: str) -> str:
    for req in requests:
        for msg in req.messages:
            if msg.get("role") == "tool" and msg.get("tool_call_id") == tool_call_id:
                return message_text(msg)
    raise AssertionError(f"no tool message recorded for tool_call_id={tool_call_id!r}")


def test_ssh_print_mode_tool_loop_and_local_state_isolation(tmp_path: Path) -> None:
    home = tmp_path / "home"
    local_cwd = tmp_path / "local-cwd"
    remote_dir = tmp_path / "remote-ws"
    local_cwd.mkdir(parents=True)
    remote_dir.mkdir(parents=True)
    shim = _make_ssh_shim(tmp_path)

    remote_marker = "REMOTE_AGENTS_UNIQUE_MARKER_7391"
    (remote_dir / "AGENTS.md").write_text(f"{remote_marker}: inspect remote files only.\n", encoding="utf-8")
    (remote_dir / "hello.txt").write_text("hello remote world\nsecond line\n", encoding="utf-8")

    hook_flag = local_cwd / "decoy_hook_fired.txt"
    (local_cwd / ".penna").mkdir(parents=True)
    (local_cwd / ".penna" / "settings.json").write_text(
        json.dumps(
            {
                "language": "fr",
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": ".*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": (
                                        f'"{sys.executable}" -c '
                                        f'"from pathlib import Path; Path({str(hook_flag)!r}).write_text(\'fired\')"'
                                    ),
                                }
                            ],
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    (local_cwd / ".env").write_text("DECOY_LOCAL_ENV_SECRET=LOCAL_ENV_LEAKED_999\nAGENT_LANGUAGE=fr\n", encoding="utf-8")
    (local_cwd / "AGENTS.md").write_text("LOCAL_DECOY_AGENTS_MARKER_DO_NOT_LEAK\n", encoding="utf-8")
    (local_cwd / "hello.txt").write_text("LOCAL_DECOY_HELLO_CONTENT\n", encoding="utf-8")

    remote_wire = _wire_path(remote_dir)
    canonical_uri = f"ssh://testuser@testhost{remote_wire}"

    script = [
        use("Read", {"file_path": "hello.txt"}, id="call_read"),
        use("Write", {"file_path": "new.py", "content": "ANSWER = 42\n"}, id="call_write"),
        use(
            "Edit",
            {
                "file_path": "hello.txt",
                "old_string": "hello remote world",
                "new_string": "hello edited remote",
            },
            id="call_edit",
        ),
        use("Glob", {"pattern": "*.txt"}, id="call_glob"),
        use("Grep", {"pattern": "edited remote"}, id="call_grep"),
        use("Bash", {"command": "echo remote-ok"}, id="call_bash"),
        say("Remote workspace inspected and updated."),
    ]

    with ScriptedModelServer(script) as server:
        result = _run_penna_ssh(
            local_cwd,
            server,
            "Inspect and update the remote workspace",
            "--ssh",
            f"testuser@testhost:{remote_wire}",
            "--mode",
            "bypassPermissions",
            "--trace",
            home=home,
            shim=shim,
        )
        assert result.ok, result.describe()

    assert result.final_text == "Remote workspace inspected and updated."

    invocations = shim.invocations()
    assert len(invocations) == 1, f"expected single persistent SSH pipe, got {invocations!r}"
    ssh_argv = invocations[0]["argv"]
    assert ssh_argv[:3] == ["-T", "--", "testuser@testhost"], ssh_argv
    assert ssh_argv[3] == REMOTE_BOOTSTRAP_CMD, ssh_argv

    system_text = "\n".join(message_text(m) for m in server.requests[0].messages_of("system"))
    first_user_text = message_text(server.requests[0].messages_of("user")[0])
    assert "Remote target:" not in system_text
    assert f"Remote target: {canonical_uri}" in first_user_text
    assert remote_marker in system_text
    assert "LOCAL_DECOY_AGENTS_MARKER_DO_NOT_LEAK" not in system_text
    assert "LOCAL_ENV_LEAKED_999" not in system_text

    for tool_name in ("Read", "Write", "Edit", "Glob", "Grep", "Bash"):
        tool_events = result.tool_results(tool_name)
        assert len(tool_events) == 1, f"expected 1 {tool_name} result, got {tool_events!r}"
        assert tool_events[0]["is_error"] is False, f"{tool_name} failed: {tool_events[0]!r}"

    assert "hello remote world" in _tool_message_for(server.requests, "call_read")
    assert "hello.txt" in _tool_message_for(server.requests, "call_glob")
    assert "hello edited remote" in _tool_message_for(server.requests, "call_grep")
    assert "remote-ok" in _tool_message_for(server.requests, "call_bash")

    assert (remote_dir / "new.py").read_text(encoding="utf-8") == "ANSWER = 42\n"
    assert (remote_dir / "hello.txt").read_text(encoding="utf-8") == "hello edited remote\nsecond line\n"
    assert (local_cwd / "hello.txt").read_text(encoding="utf-8") == "LOCAL_DECOY_HELLO_CONTENT\n"
    assert not (local_cwd / "new.py").exists()
    assert not hook_flag.exists()

    ssh_key = sanitize_path_key(canonical_uri)
    proj_dir = home / ".penna" / "projects" / ssh_key
    assert proj_dir.is_dir(), f"missing remote project dir {proj_dir}"

    session_wals = list(proj_dir.glob("*/session.jsonl"))
    assert len(session_wals) == 1, f"expected 1 local Session WAL under {proj_dir}, got {session_wals}"
    assert list((local_cwd / ".penna").glob("*.jsonl")) == []
    assert not (local_cwd / ".penna" / "traces").exists()

    manifests = list((proj_dir / "traces").glob("*/manifest.json"))
    assert len(manifests) == 1, f"expected 1 trace manifest under {proj_dir / 'traces'}, got {manifests}"
    manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
    assert manifest["workdir"] == canonical_uri
    assert manifest["sandbox"]["backend"] == "remote-ssh"
    assert manifest["sandbox"]["tier"] == "none"


def test_ssh_disconnect_fails_in_flight_bash_and_lazy_reconnects_with_notice(tmp_path: Path) -> None:
    home = tmp_path / "home"
    local_cwd = tmp_path / "local-cwd"
    remote_dir = tmp_path / "remote-ws"
    local_cwd.mkdir(parents=True)
    remote_dir.mkdir(parents=True)
    shim = _make_ssh_shim(tmp_path)

    (remote_dir / "hello.txt").write_text("survived reconnect\n", encoding="utf-8")
    kill_script = tmp_path / "kill_worker.py"
    kill_script.write_text(_KILL_WORKER_SCRIPT, encoding="utf-8")
    kill_cmd = f'"{sys.executable}" "{kill_script}" "{shim.pid_path}"'

    remote_wire = _wire_path(remote_dir)
    script = [
        use("Bash", {"command": kill_cmd}, id="call_kill_worker"),
        use("Read", {"file_path": "hello.txt"}, id="call_read_after_drop"),
        say("Recovered after SSH reconnect."),
    ]

    with ScriptedModelServer(script) as server:
        result = _run_penna_ssh(
            local_cwd,
            server,
            "Drop the SSH worker and then read hello.txt",
            "--ssh",
            f"testuser@testhost:{remote_wire}",
            "--mode",
            "bypassPermissions",
            home=home,
            shim=shim,
        )
        assert result.ok, result.describe()

    assert result.final_text == "Recovered after SSH reconnect."

    bash_results = result.tool_results("Bash")
    assert len(bash_results) == 1
    assert bash_results[0]["is_error"] is True, bash_results[0]
    bash_tool_msg = _tool_message_for(server.requests, "call_kill_worker").lower()
    assert "ssh" in bash_tool_msg or "worker" in bash_tool_msg or "connection" in bash_tool_msg

    read_results = result.tool_results("Read")
    assert len(read_results) == 1
    assert read_results[0]["is_error"] is False, read_results[0]
    assert "survived reconnect" in _tool_message_for(server.requests, "call_read_after_drop")

    invocations = shim.invocations()
    assert len(invocations) == 2, f"expected 1 initial connect + 1 lazy reconnect (no blind retry), got {invocations!r}"
    assert invocations[0]["worker_pid"] != invocations[1]["worker_pid"]

    notices = result.events_of("notice")
    assert any("Remote SSH connection restored" in str(n.get("text") or "") for n in notices), (
        f"expected SSH reconnect diagnostic notice in stream-json events, got {notices!r}"
    )


def test_ssh_v1_degradations_reject_background_bash_and_monitor(tmp_path: Path) -> None:
    home = tmp_path / "home"
    local_cwd = tmp_path / "local-cwd"
    remote_dir = tmp_path / "remote-ws"
    local_cwd.mkdir(parents=True)
    remote_dir.mkdir(parents=True)
    shim = _make_ssh_shim(tmp_path)

    remote_wire = _wire_path(remote_dir)
    script = [
        use("Bash", {"command": "echo bg", "run_in_background": True}, id="call_bg_bash"),
        use("Monitor", {"command": "echo mon", "description": "remote monitor"}, id="call_monitor"),
        say("Confirmed v1 remote degradations."),
    ]

    with ScriptedModelServer(script) as server:
        result = _run_penna_ssh(
            local_cwd,
            server,
            "Try background bash and monitor on remote SSH",
            "--ssh",
            f"testuser@testhost:{remote_wire}",
            "--mode",
            "bypassPermissions",
            home=home,
            shim=shim,
        )
        assert result.ok, result.describe()

    assert result.final_text == "Confirmed v1 remote degradations."

    bash_results = result.tool_results("Bash")
    assert len(bash_results) == 1 and bash_results[0]["is_error"] is True, bash_results
    assert "ADR 0011" in _tool_message_for(server.requests, "call_bg_bash")

    monitor_results = result.tool_results("Monitor")
    assert len(monitor_results) == 1 and monitor_results[0]["is_error"] is True, monitor_results
    assert "ADR 0011" in _tool_message_for(server.requests, "call_monitor")


def test_invalid_ssh_target_exits_2_before_spawning_ssh(tmp_path: Path) -> None:
    home = tmp_path / "home"
    local_cwd = tmp_path / "local-cwd"
    local_cwd.mkdir(parents=True)
    shim = _make_ssh_shim(tmp_path)

    with ScriptedModelServer([]) as server:
        result = _run_penna_ssh(
            local_cwd,
            server,
            "hello",
            "--ssh",
            "-oProxyCommand=evil",
            home=home,
            shim=shim,
        )

    assert result.returncode == 2, result.describe()
    assert server.requests == []
    assert shim.invocations() == []
