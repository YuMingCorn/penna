"""Aggressive real E2E process-destructive, Bash, stdin, session, and CLI chaos tests (ADR 0016).

Every test spawns real `penna` subprocesses against real local loopback HTTP servers
bound to `("127.0.0.1", 0)` and real isolated filesystems.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from .harness import (
    API_KEY,
    MODEL,
    RecordedRequest,
    Result,
    ScriptedModelServer,
    isolated_env,
    message_text,
    run_penna,
    say,
    use,
)


def _assert_no_traceback(res: Result | subprocess.CompletedProcess[str]) -> None:
    assert "Traceback (most recent call last)" not in res.stderr, f"Unhandled traceback:\n{res.stderr}"


def _session_files(home: Path) -> list[Path]:
    projects = home / ".penna" / "projects"
    if not projects.exists():
        return []
    return sorted(
        (p for p in projects.rglob("*.jsonl") if "." not in p.stem and "traces" not in p.parts),
        key=lambda p: p.stat().st_mtime,
    )


def _bare_env(home: Path) -> dict[str, str]:
    import penna

    env = {
        k: v for k, v in os.environ.items()
        if not k.upper().startswith(("AGENT_", "PENNA_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "NO_COLOR"))
        and k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "TERM")
    }
    home.mkdir(parents=True, exist_ok=True)
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        PENNA_HOME=str(home / ".penna"),
        AGENT_BROWSER="false",
        PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8",
        NO_PROXY="127.0.0.1,localhost",
        PYTHONPATH=str(Path(penna.__file__).resolve().parents[1]),
    )
    return env


def _run_cli(workdir: Path, home: Path, *args: str, stdin_text: str | None = None,
             timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    workdir.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, "-m", "penna", *args],
        cwd=workdir,
        env=_bare_env(home),
        input=stdin_text,
        stdin=None if stdin_text is not None else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _py_cmd(code: str) -> str:
    py = Path(sys.executable).as_posix()
    escaped = code.replace('"', '\\"')
    return f'"{py}" -c "{escaped}"'


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _lock_held(lock_file: Path) -> bool:
    import fcntl

    if not lock_file.exists():
        return False
    with lock_file.open("a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        return False


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
    try:
        proc.kill()
    except OSError:
        pass


# ---- Controllable blocking SSE server for mid-flight terminate()/kill() tests -------------------------------------

@dataclass
class _BlockingAction:
    handler: Callable[[_BlockingHandler, int], None]


class _BlockingHandler(BaseHTTPRequestHandler):
    server: _BlockingHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass

    def _json(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.wfile.flush()

    def start_sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

    def send_delta(self, num: int, delta: dict[str, Any], finish: str | None = None) -> None:
        chunk = {
            "id": f"chatcmpl-blk-{num}",
            "object": "chat.completion.chunk",
            "created": 1700000000,
            "model": MODEL,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
        self.wfile.flush()

    def do_GET(self) -> None:
        if self.path.rstrip("/") == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": MODEL, "object": "model"}]})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:
        owner = self.server.owner
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            body = None
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._json(404, {"error": {"message": "not found"}})
            return
        act, num = owner._next(RecordedRequest(self.command, self.path, dict(self.headers.items()), body))
        if act is None:
            self._json(422, {"error": {"message": "exhausted"}})
            return
        try:
            act.handler(self, num)
        except (BrokenPipeError, ConnectionError, OSError):
            pass


class _BlockingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    owner: BlockingStreamServer


class BlockingStreamServer:
    """Real loopback HTTP server that can pause mid-stream on a threading.Event for deterministic kill tests."""

    def __init__(self, actions: Sequence[_BlockingAction]) -> None:
        self.actions = list(actions)
        self.model = MODEL
        self.requests: list[RecordedRequest] = []
        self._lock = threading.Lock()
        self._httpd: _BlockingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def __enter__(self) -> BlockingStreamServer:
        self._httpd = _BlockingHTTPServer(("127.0.0.1", 0), _BlockingHandler)
        self._httpd.owner = self
        self.base_url = f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="blocking-sse", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _next(self, req: RecordedRequest) -> tuple[_BlockingAction | None, int]:
        with self._lock:
            self.requests.append(req)
            n = len(self.requests)
            if n > len(self.actions):
                return None, n
            return self.actions[n - 1], n


# ====================================================================================================================
# 1. Piped Stdin & Print-Mode Input Edge Cases
# ====================================================================================================================

@pytest.mark.parametrize("prompt,stdin_text", [
    (None, None),
    (None, ""),
    (None, "   \n\t\r\n   "),
    ("   \t  ", ""),
])
def test_print_mode_empty_or_whitespace_input_rejected_with_exit_2(
    tmp_path: Path, prompt: str | None, stdin_text: str | None,
):
    work = tmp_path / "work"
    with ScriptedModelServer([]) as server:
        res = run_penna(work, server, prompt, stdin_text=stdin_text, timeout=15.0)
    assert res.returncode == 2, res.describe()
    _assert_no_traceback(res)
    assert server.requests == []


@pytest.mark.parametrize("payload", [
    "simple piped prompt from stdin",
    "多行管線輸入 🚀\nline 2 with 'quotes' & <tags>\n",
])
def test_bare_print_flag_reads_piped_stdin_as_prompt(tmp_path: Path, payload: str):
    work = tmp_path / "work"
    with ScriptedModelServer([say("PIPE_ONLY_OK")]) as server:
        res = run_penna(work, server, None, stdin_text=payload, timeout=20.0)
    assert res.ok, res.describe()
    user_msg = message_text(server.requests[0].messages[-1])
    assert payload.strip() in user_msg
    assert "PIPE_ONLY_OK" in res.final_text


@pytest.mark.parametrize("cli_prompt,piped", [
    ("Summarize:", "raw log line 1\nraw log line 2\n"),
    ("Extract JSON", '{"key": "val", "emoji": "🔥"}'),
])
def test_print_prompt_and_piped_stdin_composed_with_stdin_tags(tmp_path: Path, cli_prompt: str, piped: str):
    work = tmp_path / "work"
    with ScriptedModelServer([say("COMPOSED_OK")]) as server:
        res = run_penna(work, server, cli_prompt, stdin_text=piped, timeout=20.0)
    assert res.ok, res.describe()
    user_msg = message_text(server.requests[0].messages[-1])
    assert cli_prompt in user_msg
    assert "<stdin>" in user_msg and piped.strip() in user_msg


@pytest.mark.parametrize("size_bytes", [200_000, 1_100_000])
def test_huge_piped_stdin_handled_without_crash_and_bounded(tmp_path: Path, size_bytes: int):
    work = tmp_path / "work"
    payload = ("X" * 100 + "\n") * (size_bytes // 101)
    with ScriptedModelServer([say("HUGE_STDIN_OK")]) as server:
        res = run_penna(work, server, "process huge stdin", stdin_text=payload, timeout=25.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    user_msg = message_text(server.requests[0].messages[-1])
    # PRINT_STDIN_MAX_CHARS = 1_000_000 -> must stay bounded cleanly.
    assert len(user_msg) <= 1_001_000
    assert "HUGE_STDIN_OK" in res.final_text


@pytest.mark.parametrize("fmt", ["text", "json", "stream-json"])
def test_open_idle_stdin_pipe_never_hangs_in_any_output_format(tmp_path: Path, fmt: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    with ScriptedModelServer([say("IDLE_PIPE_OK")]) as server:
        argv = [
            sys.executable, "-m", "penna",
            "--workdir", str(work), "--base-url", server.base_url,
            "--model", server.model, "--api-key", API_KEY, "--trust",
            "--output-format", fmt, "-p", "ping",
        ]
        proc = subprocess.Popen(
            argv, cwd=work, env=isolated_env(home, server),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        try:
            # Deliberately leave proc.stdin open and idle with zero bytes written.
            t0 = time.perf_counter()
            out, err = proc.communicate(timeout=15.0)
            elapsed = time.perf_counter() - t0
        finally:
            if proc.poll() is None:
                _kill_tree(proc)
                proc.wait(timeout=5)
    assert proc.returncode == 0, f"stderr={err}"
    assert elapsed < 12.0
    assert "IDLE_PIPE_OK" in out


def test_piped_stdin_with_control_chars_survives_cleanly(tmp_path: Path):
    work = tmp_path / "work"
    with ScriptedModelServer([say("CTRL_STDIN_OK")]) as server:
        res = run_penna(work, server, "clean control chars", stdin_text="abc\x01\x02\x07def\n", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    assert "CTRL_STDIN_OK" in res.final_text


# ====================================================================================================================
# 2. --continue & --resume Edge & Corrupt Session Cases
# ====================================================================================================================

@pytest.mark.parametrize("fmt", ["text", "json"])
def test_continue_with_no_prior_sessions_fails_cleanly_with_exit_2(tmp_path: Path, fmt: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    with ScriptedModelServer([]) as server:
        proc = _run_cli(
            work, home, "--workdir", str(work), "--base-url", server.base_url,
            "--api-key", API_KEY, "--model", MODEL, "--trust",
            "--output-format", fmt, "--continue", "-p", "resume nothing",
        )
    assert proc.returncode == 2, f"rc={proc.returncode}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    _assert_no_traceback(proc)


@pytest.mark.parametrize("bad_id", [
    "does-not-exist-9999",
    "../../outside_evil",
    r"..\..\outside_win",
    "bad/slash/id",
])
def test_resume_missing_or_traversal_session_id_fails_cleanly(tmp_path: Path, bad_id: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    with ScriptedModelServer([]) as server:
        res = run_penna(work, server, "hi", "--resume", bad_id, home=home, timeout=15.0)
    assert res.returncode == 2, res.describe()
    _assert_no_traceback(res)
    assert server.requests == []


def test_resume_empty_zero_byte_session_jsonl_survives(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    # First create one session to discover the project session directory cleanly.
    with ScriptedModelServer([say("SEED")]) as s1:
        r1 = run_penna(work, s1, "seed", home=home, timeout=20.0)
    assert r1.ok, r1.describe()
    first_sfile = _session_files(home)[0]
    sdir = first_sfile.parent.parent if first_sfile.name == "session.jsonl" else first_sfile.parent
    empty_s = sdir / "zero-byte-session.jsonl"
    empty_s.write_bytes(b"")

    with ScriptedModelServer([say("RESUMED_EMPTY_OK")]) as s2:
        r2 = run_penna(work, s2, "hello", "--resume", "zero-byte-session", home=home, timeout=20.0)
    assert r2.ok, r2.describe()
    _assert_no_traceback(r2)
    assert "RESUMED_EMPTY_OK" in r2.final_text


def test_resume_totally_corrupt_garbage_session_jsonl_warns_and_survives(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    with ScriptedModelServer([say("SEED")]) as s1:
        r1 = run_penna(work, s1, "seed", home=home, timeout=20.0)
    assert r1.ok, r1.describe()
    first_sfile = _session_files(home)[0]
    sdir = first_sfile.parent.parent if first_sfile.name == "session.jsonl" else first_sfile.parent
    bad_s = sdir / "corrupt-garbage.jsonl"
    bad_s.write_bytes(b"not json line 1\n\xff\xfe{broken\n[1,2,3]\nhalf_no_newline")

    with ScriptedModelServer([say("RESUMED_GARBAGE_OK")]) as s2:
        r2 = run_penna(work, s2, "keep going", "--resume", "corrupt-garbage", home=home, timeout=20.0)
    assert r2.ok, r2.describe()
    _assert_no_traceback(r2)
    assert "RESUMED_GARBAGE_OK" in r2.final_text


@pytest.mark.parametrize("with_ext", [False, True])
def test_resume_by_session_id_with_and_without_jsonl_suffix(tmp_path: Path, with_ext: bool):
    work = tmp_path / "work"
    home = tmp_path / "home"
    with ScriptedModelServer([say("FIRST_ANSWER_TOKEN")]) as s1:
        r1 = run_penna(work, s1, "turn 1", home=home, timeout=20.0)
    assert r1.ok, r1.describe()
    sfile = _session_files(home)[0]
    sid = sfile.parent.name if sfile.name == "session.jsonl" else sfile.stem
    arg = f"{sid}.jsonl" if with_ext else sid

    with ScriptedModelServer([say("SECOND_ANSWER_TOKEN")]) as s2:
        r2 = run_penna(work, s2, "turn 2", "--resume", arg, home=home, timeout=20.0)
    assert r2.ok, r2.describe()
    assert any("FIRST_ANSWER_TOKEN" in message_text(m) for m in s2.requests[0].messages)


def test_continue_selects_most_recent_session_among_multiple(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    with ScriptedModelServer([say("OLDER_SESSION_MARK")]) as s1:
        assert run_penna(work, s1, "first", home=home, timeout=20.0).ok
    time.sleep(0.05)
    with ScriptedModelServer([say("NEWER_SESSION_MARK")]) as s2:
        assert run_penna(work, s2, "second", home=home, timeout=20.0).ok

    with ScriptedModelServer([say("CONTINUED_NEWEST")]) as s3:
        r3 = run_penna(work, s3, "third", "--continue", home=home, timeout=20.0)
    assert r3.ok, r3.describe()
    all_sent = "\n".join(message_text(m) for m in s3.requests[0].messages)
    assert "NEWER_SESSION_MARK" in all_sent
    assert "OLDER_SESSION_MARK" not in all_sent


# ====================================================================================================================
# 3. Mid-Request terminate() / kill() Survival & --continue Clean Repair
# ====================================================================================================================

def _spawn_penna_async(workdir: Path, home: Path, base_url: str, prompt: str, *extra: str) -> subprocess.Popen[str]:
    workdir.mkdir(parents=True, exist_ok=True)
    env = _bare_env(home)
    env.update(OPENAI_BASE_URL=base_url, OPENAI_API_KEY=API_KEY, AGENT_MODEL=MODEL)
    argv = [
        sys.executable, "-m", "penna",
        "-p", prompt, "--output-format", "stream-json",
        "--base-url", base_url, "--api-key", API_KEY, "--model", MODEL,
        "--workdir", str(workdir), "--trust", *extra,
    ]
    return subprocess.Popen(
        argv, cwd=workdir, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )


@pytest.mark.parametrize("kill_method", ["terminate", "kill"])
def test_mid_text_stream_kill_preserves_session_and_continue_repairs(tmp_path: Path, kill_method: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    sent_first = threading.Event()
    release = threading.Event()

    def _stall_text(h: _BlockingHandler, num: int) -> None:
        h.start_sse()
        h.send_delta(num, {"role": "assistant"})
        h.send_delta(num, {"content": "streaming before kill..."})
        sent_first.set()
        release.wait(timeout=15.0)

    with BlockingStreamServer([_BlockingAction(_stall_text)]) as server:
        proc = _spawn_penna_async(work, home, server.base_url, "start long text")
        try:
            assert sent_first.wait(timeout=15.0), "penna did not reach streaming handler"
            time.sleep(0.15)
            getattr(proc, kill_method)()
            proc.wait(timeout=10.0)
        finally:
            release.set()
            if proc.poll() is None:
                _kill_tree(proc)

    assert _session_files(home), "session JSONL must survive mid-stream kill"
    with ScriptedModelServer([say("REPAIRED_AFTER_TEXT_KILL")]) as s2:
        r2 = run_penna(work, s2, "continue after kill", "--continue", home=home, timeout=20.0)
    assert r2.ok, r2.describe()
    _assert_no_traceback(r2)
    assert "REPAIRED_AFTER_TEXT_KILL" in r2.final_text


@pytest.mark.parametrize("kill_method", ["terminate", "kill"])
def test_mid_tool_args_stream_kill_leaves_no_dirty_file_and_continue_repairs(tmp_path: Path, kill_method: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    sent_partial = threading.Event()
    release = threading.Event()

    def _stall_tool(h: _BlockingHandler, num: int) -> None:
        h.start_sse()
        h.send_delta(num, {"role": "assistant"})
        h.send_delta(num, {"tool_calls": [{
            "index": 0, "id": "call_killed_mid_json", "type": "function",
            "function": {"name": "Write", "arguments": '{"file_path": "dirty.txt", "content": "unfin'},
        }]})
        sent_partial.set()
        release.wait(timeout=15.0)

    with BlockingStreamServer([_BlockingAction(_stall_tool)]) as server:
        proc = _spawn_penna_async(work, home, server.base_url, "write dirty.txt", "--mode", "acceptEdits")
        try:
            assert sent_partial.wait(timeout=15.0)
            time.sleep(0.15)
            getattr(proc, kill_method)()
            proc.wait(timeout=10.0)
        finally:
            release.set()
            if proc.poll() is None:
                _kill_tree(proc)

    assert not (work / "dirty.txt").exists(), "half-streamed Write must not leave dirty file on kill"
    assert _session_files(home)
    with ScriptedModelServer([say("REPAIRED_AFTER_TOOL_STREAM_KILL")]) as s2:
        r2 = run_penna(work, s2, "recover now", "--continue", home=home, timeout=20.0)
    assert r2.ok, r2.describe()
    _assert_no_traceback(r2)
    assert "REPAIRED_AFTER_TOOL_STREAM_KILL" in r2.final_text


@pytest.mark.parametrize("kill_method", ["terminate", "kill"])
def test_mid_active_bash_tool_execution_kill_repairs_unfinished_tool_on_continue(tmp_path: Path, kill_method: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir()
    marker = work / "tool_started.flag"
    cmd = _py_cmd(
        "import pathlib, time; pathlib.Path('tool_started.flag').write_text('started'); time.sleep(30)"
    )
    script = [use("Bash", {"command": cmd}, id="call_killed_bash"), say("UNREACHABLE")]
    with ScriptedModelServer(script, strict=False) as server:
        proc = _spawn_penna_async(work, home, server.base_url, "run slow bash", "--mode", "bypassPermissions")
        try:
            deadline = time.monotonic() + 15.0
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert marker.exists(), "Bash tool never started"
            if kill_method == "kill":
                _kill_tree(proc)
            else:
                proc.terminate()
            proc.wait(timeout=10.0)
        finally:
            if proc.poll() is None:
                _kill_tree(proc)

    # Now --continue must detect the unfinished Bash tool call, repair it with a synthetic tool result, and succeed!
    with ScriptedModelServer([say("REPAIRED_BASH_CRASH")]) as s2:
        r2 = run_penna(work, s2, "continue after bash kill", "--continue", home=home, timeout=20.0)
    assert r2.ok, r2.describe()
    _assert_no_traceback(r2)
    assert "REPAIRED_BASH_CRASH" in r2.final_text
    tool_msgs = s2.requests[0].messages_of("tool")
    assert any(m.get("tool_call_id") == "call_killed_bash" for m in tool_msgs), (
        f"Expected repaired synthetic tool result for call_killed_bash, got: {tool_msgs}"
    )


@pytest.mark.parametrize("kill_method", ["terminate", "kill"])
def test_mid_turn2_kill_after_turn1_write_preserves_turn1_in_continued_session(tmp_path: Path, kill_method: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    in_turn2 = threading.Event()
    release = threading.Event()

    def _turn1_write(h: _BlockingHandler, num: int) -> None:
        h.start_sse()
        h.send_delta(num, {"role": "assistant"})
        h.send_delta(num, {"tool_calls": [{
            "index": 0, "id": "call_t1_ok", "type": "function",
            "function": {"name": "Write", "arguments": '{"file_path":"kept.txt","content":"turn1_saved"}'},
        }]})
        h.send_delta(num, {}, "tool_calls")
        h.wfile.write(b"data: [DONE]\n\n")
        h.wfile.flush()

    def _turn2_stall(h: _BlockingHandler, num: int) -> None:
        h.start_sse()
        h.send_delta(num, {"content": "turn2 partial"})
        in_turn2.set()
        release.wait(timeout=15.0)

    with BlockingStreamServer([_BlockingAction(_turn1_write), _BlockingAction(_turn2_stall)]) as server:
        proc = _spawn_penna_async(work, home, server.base_url, "write kept.txt", "--mode", "acceptEdits")
        try:
            assert in_turn2.wait(timeout=15.0)
            time.sleep(0.15)
            getattr(proc, kill_method)()
            proc.wait(timeout=10.0)
        finally:
            release.set()
            if proc.poll() is None:
                _kill_tree(proc)

    assert (work / "kept.txt").read_text(encoding="utf-8") == "turn1_saved"
    with ScriptedModelServer([say("TURN2_RECOVERED")]) as s2:
        r2 = run_penna(work, s2, "finish up", "--continue", home=home, timeout=20.0)
    assert r2.ok, r2.describe()
    assert any(m.get("tool_call_id") == "call_t1_ok" for m in s2.requests[0].messages_of("tool"))


def test_rapid_kill_during_startup_leaves_no_wedging_locks(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    with ScriptedModelServer([], strict=False) as server:
        proc = _spawn_penna_async(work, home, server.base_url, "startup kill")
        time.sleep(0.25)
        proc.kill()
        proc.wait(timeout=10.0)

    with ScriptedModelServer([say("FRESH_AFTER_STARTUP_KILL")]) as s2:
        r2 = run_penna(work, s2, "hello", home=home, timeout=20.0)
    assert r2.ok, r2.describe()
    assert "FRESH_AFTER_STARTUP_KILL" in r2.final_text


# ====================================================================================================================
# 4. Bash Tool Edge & Destructive Cases
# ====================================================================================================================

@pytest.mark.parametrize("code", [1, 2, 42, 127, 255])
def test_bash_nonzero_exit_code_reported_with_error_flag(tmp_path: Path, code: int):
    work = tmp_path / "work"
    cmd = _py_cmd(f"import sys; print('exiting {code}'); sys.exit({code})")
    script = [use("Bash", {"command": cmd}), say(f"SAW_EXIT_{code}")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, f"exit {code}", "--mode", "bypassPermissions", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    tr = res.tool_results("Bash")[0]
    assert tr.get("is_error") is True
    assert f"[exit code {code}]" in tr["content"]
    assert f"exiting {code}" in tr["content"]


def test_bash_stdout_and_stderr_both_captured(tmp_path: Path):
    work = tmp_path / "work"
    cmd = _py_cmd("import sys; print('OUT_TOKEN_1'); print('ERR_TOKEN_2', file=sys.stderr)")
    script = [use("Bash", {"command": cmd}), say("MIXED_OK")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "mix stdout stderr", "--mode", "bypassPermissions", timeout=20.0)
    assert res.ok, res.describe()
    out = res.tool_results("Bash")[0]["content"]
    assert "OUT_TOKEN_1" in out and "ERR_TOKEN_2" in out


def test_bash_stderr_only_and_empty_output(tmp_path: Path):
    work = tmp_path / "work"
    cmd_err = _py_cmd("import sys; print('ONLY_STDERR', file=sys.stderr)")
    cmd_empty = _py_cmd("pass")
    script = [
        use("Bash", {"command": cmd_err}),
        use("Bash", {"command": cmd_empty}),
        say("STDERR_EMPTY_OK"),
    ]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "stderr and empty", "--mode", "bypassPermissions", timeout=20.0)
    assert res.ok, res.describe()
    r_err, r_empty = res.tool_results("Bash")
    assert "ONLY_STDERR" in r_err["content"]
    assert "(no output)" in r_empty["content"]


@pytest.mark.parametrize("prints_first", [False, True])
def test_bash_timeout_kills_hanging_command_promptly(tmp_path: Path, prints_first: bool):
    work = tmp_path / "work"
    body = (
        "import time; print('BEFORE_TIMEOUT', flush=True); time.sleep(30)"
        if prints_first
        else "import time; time.sleep(30)"
    )
    script = [use("Bash", {"command": _py_cmd(body), "timeout": 1}), say("AFTER_TIMEOUT")]
    t0 = time.perf_counter()
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "timeout test", "--mode", "bypassPermissions", timeout=20.0)
    elapsed = time.perf_counter() - t0
    assert res.ok, res.describe()
    assert elapsed < 12.0, f"timeout=1 took {elapsed:.2f}s"
    tr = res.tool_results("Bash")[0]
    assert tr.get("is_error") is True
    assert "timed out" in tr["content"].lower()
    if prints_first:
        assert "BEFORE_TIMEOUT" in tr["content"]


def test_bash_timeout_kills_grandchild_subprocess_tree(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    pid_file = work / "grandchild.pid"
    lock_file = work / "grandchild.lock"
    (work / "grandchild.py").write_text(
        "import os, pathlib, sys, time\n"
        "_lock = None\n"
        "if sys.platform != 'win32':\n"
        "    import fcntl\n"
        "    _lock = open('grandchild.lock', 'w', encoding='utf-8')\n"
        "    fcntl.flock(_lock.fileno(), fcntl.LOCK_EX)\n"
        "pathlib.Path('grandchild.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    (work / "parent.py").write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, 'grandchild.py'], close_fds=True)\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    cmd = f'"{Path(sys.executable).as_posix()}" parent.py'
    script = [use("Bash", {"command": cmd, "timeout": 2}), say("TREE_KILLED")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "kill grandchild tree", "--mode", "bypassPermissions", timeout=20.0)
    assert res.ok, res.describe()
    assert "timed out" in res.tool_results("Bash")[0]["content"].lower()
    assert pid_file.exists(), "grandchild never started"
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    # Give OS a short beat to reap the killed tree. On POSIX under bwrap --unshare-pid,
    # os.getpid() is namespace-local, so verify via kernel-released flock on the shared workspace inode.
    deadline = time.monotonic() + 3.0
    if sys.platform == "win32":
        while _pid_alive(grandchild_pid) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _pid_alive(grandchild_pid), f"Grandchild PID {grandchild_pid} leaked alive after Bash timeout!"
    else:
        while _lock_held(lock_file) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert not _lock_held(lock_file), f"Grandchild PID {grandchild_pid} leaked alive after Bash timeout!"


def test_bash_foreground_lingering_descendant_stopped_without_hanging(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    pid_file = work / "lingering.pid"
    lock_file = work / "lingering.lock"
    (work / "lingering_child.py").write_text(
        "import os, pathlib, sys, time\n"
        "_lock = None\n"
        "if sys.platform != 'win32':\n"
        "    import fcntl\n"
        "    _lock = open('lingering.lock', 'w', encoding='utf-8')\n"
        "    fcntl.flock(_lock.fileno(), fcntl.LOCK_EX)\n"
        "pathlib.Path('lingering.pid').write_text(str(os.getpid()), encoding='utf-8')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    (work / "lingering_parent.py").write_text(
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, 'lingering_child.py'], close_fds=True)\n"
        "print('PARENT_DONE', flush=True)\n",
        encoding="utf-8",
    )
    # Parent spawns a background sleeper inheriting stdout pipe, then parent exits immediately.
    cmd = f'"{Path(sys.executable).as_posix()}" lingering_parent.py'
    script = [use("Bash", {"command": cmd, "timeout": 10}), say("LINGERING_STOPPED")]
    t0 = time.perf_counter()
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "stop lingering child", "--mode", "bypassPermissions", timeout=20.0)
    elapsed = time.perf_counter() - t0
    assert res.ok, res.describe()
    assert elapsed < 12.0, f"Lingering descendant hung Bash for {elapsed:.2f}s"
    assert "PARENT_DONE" in res.tool_results("Bash")[0]["content"]
    if pid_file.exists():
        gpid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 3.0
        if sys.platform == "win32":
            while _pid_alive(gpid) and time.monotonic() < deadline:
                time.sleep(0.1)
            assert not _pid_alive(gpid), f"Lingering descendant PID {gpid} survived foreground Bash end!"
        else:
            while _lock_held(lock_file) and time.monotonic() < deadline:
                time.sleep(0.1)
            assert not _lock_held(lock_file), f"Lingering descendant PID {gpid} survived foreground Bash end!"


@pytest.mark.parametrize("bad_cmd", [
    "definitely_nonexistent_cmd_xyz_998877",
    "__no_such_binary__ --flag",
])
def test_bash_invalid_command_returns_error_cleanly(tmp_path: Path, bad_cmd: str):
    work = tmp_path / "work"
    script = [use("Bash", {"command": bad_cmd}), say("BAD_CMD_HANDLED")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "run invalid cmd", "--mode", "bypassPermissions", timeout=20.0)
    assert res.ok, res.describe()
    _assert_no_traceback(res)
    tr = res.tool_results("Bash")[0]
    assert tr.get("is_error") is True


@pytest.mark.parametrize("label,code,expected", [
    ("quotes_and_angles", "print(\"'single' \\\"double\\\" <tag> & | ;\")", "<tag>"),
    ("unicode_emoji_out", "print('測試輸出 🚀✨')", "測試輸出 🚀✨"),
    ("pipe_chain", "print('line1\\nNEEDLE_42\\nline3')", "NEEDLE_42"),
    ("spaces_in_path", "import pathlib; pathlib.Path('has space.txt').write_text('ok'); print('SPACED_OK')", "SPACED_OK"),
    ("backslash_payload", "print(chr(92).join(['C:', 'temp', 'foo', 'bar']))", r"C:\temp\foo\bar"),
])
def test_bash_shell_metacharacters_and_unicode(tmp_path: Path, label: str, code: str, expected: str):
    work = tmp_path / "work"
    script = [use("Bash", {"command": _py_cmd(code)}), say(f"META_{label}_OK")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, f"meta {label}", "--mode", "bypassPermissions", timeout=20.0)
    assert res.ok, res.describe()
    assert expected in res.tool_results("Bash")[0]["content"]


def test_bash_large_output_spills_to_context_pointer_and_is_readable(tmp_path: Path):
    work = tmp_path / "work"
    # Print > 35,000 chars (exceeding TOOL_MAX_OUTPUT=30,000) with a middle needle.
    cmd = _py_cmd(
        "for i in range(600): "
        "print(f'ROW_{i:04d}_' + ('M' * 60) + ('_MIDDLE_NEEDLE_777' if i == 300 else ''))"
    )
    script = [use("Bash", {"command": cmd}), say("SPILLED_OK")]
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "large bash output", "--mode", "bypassPermissions", timeout=20.0)
    assert res.ok, res.describe()
    tool_msg = message_text(server.requests[1].messages_of("tool")[0])
    assert '<context-pointer path="' in tool_msg
    assert 'kind="tool_output"' in tool_msg
    # Extract spilled path and verify the real file on disk contains the omitted middle needle!
    start = tool_msg.index('<context-pointer path="') + len('<context-pointer path="')
    end = tool_msg.index('"', start)
    spilled_path = Path(tool_msg[start:end])
    if not spilled_path.is_absolute():
        spilled_path = work / spilled_path
    assert spilled_path.is_file(), f"Spilled output file missing: {spilled_path}"
    assert "MIDDLE_NEEDLE_777" in spilled_path.read_text(encoding="utf-8")


def test_bash_background_job_in_print_mode_is_cleaned_up_on_exit(tmp_path: Path):
    work = tmp_path / "work"
    work.mkdir()
    cmd = _py_cmd("import time; time.sleep(30)")
    script = [use("Bash", {"command": cmd, "run_in_background": True}), say("BG_STARTED_DONE")]
    t0 = time.perf_counter()
    with ScriptedModelServer(script) as server:
        res = run_penna(work, server, "start bg job", "--mode", "bypassPermissions", timeout=20.0)
    elapsed = time.perf_counter() - t0
    assert res.ok, res.describe()
    assert elapsed < 12.0, f"-p hung waiting on background job ({elapsed:.2f}s)"
    assert any("background job" in str(e.get("text") or "").lower() for e in res.events_of("notice"))


# ====================================================================================================================
# 5. CLI Flag Combinations & Negative Argument Matrices
# ====================================================================================================================

def test_cli_version_flag_exits_0_and_prints_version(tmp_path: Path):
    proc = _run_cli(tmp_path / "work", tmp_path / "home", "--version")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().startswith("penna ")


def test_cli_help_flag_exits_0(tmp_path: Path):
    proc = _run_cli(tmp_path / "work", tmp_path / "home", "--help")
    assert proc.returncode == 0, proc.stderr
    assert "penna" in proc.stdout


def test_cli_init_creates_settings_and_env_files(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    proc = _run_cli(work, home, "--init")
    assert proc.returncode == 0, proc.stderr
    assert (home / ".penna" / "settings.json").is_file()
    assert (home / ".penna" / ".env").is_file()
    json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))


def test_cli_setup_alias_writes_base_url_model_and_api_key(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    proc = _run_cli(
        work, home, "setup",
        "--base-url", "http://127.0.0.1:9999/v1",
        "--model", "local-test-model",
        "--api-key", "sk-setup-test-key-1234",
    )
    assert proc.returncode == 0, proc.stderr
    settings = json.loads((home / ".penna" / "settings.json").read_text(encoding="utf-8"))
    env_text = (home / ".penna" / ".env").read_text(encoding="utf-8")
    assert "sk-setup-test-key-1234" not in json.dumps(settings)
    assert "sk-setup-test-key-1234" in env_text


def test_cli_init_rejects_password_embedded_in_base_url(tmp_path: Path):
    work = tmp_path / "work"
    home = tmp_path / "home"
    proc = _run_cli(work, home, "--init", "--base-url", "http://admin:supersecret@127.0.0.1:8080/v1")
    assert proc.returncode == 1, f"Expected exit 1, got {proc.returncode}: {proc.stdout}"
    _assert_no_traceback(proc)


@pytest.mark.parametrize("subcmd", [["config", "list"], ["plugin", "list"], ["skills"]])
@pytest.mark.parametrize("placement", ["before", "after", "equals_after"])
def test_cli_workdir_flag_before_and_after_subcommands(tmp_path: Path, subcmd: list[str], placement: str):
    work = tmp_path / "work"
    home = tmp_path / "home"
    work.mkdir(parents=True, exist_ok=True)
    if placement == "before":
        argv = ["--workdir", str(work), *subcmd]
    elif placement == "after":
        argv = [*subcmd, "--workdir", str(work)]
    else:
        argv = [*subcmd, f"--workdir={work}"]
    proc = _run_cli(tmp_path, home, *argv)
    assert proc.returncode == 0, f"argv={argv}\nstdout={proc.stdout}\nstderr={proc.stderr}"
    _assert_no_traceback(proc)


@pytest.mark.parametrize("bad_mode", ["godmode", "", "PLAN", "admin"])
def test_cli_invalid_mode_rejected_with_exit_2(tmp_path: Path, bad_mode: str):
    proc = _run_cli(tmp_path / "work", tmp_path / "home", "--mode", bad_mode, "-p", "hi")
    assert proc.returncode == 2
    _assert_no_traceback(proc)


@pytest.mark.parametrize("valid_mode", ["default", "acceptEdits", "plan", "bypassPermissions", "dontAsk", "auto", "bypass"])
def test_cli_all_valid_modes_accepted_in_print_mode(tmp_path: Path, valid_mode: str):
    work = tmp_path / "work"
    with ScriptedModelServer([say(f"MODE_{valid_mode}_OK")]) as server:
        res = run_penna(work, server, "say ok", "--mode", valid_mode, timeout=20.0)
    assert res.ok, res.describe()
    assert f"MODE_{valid_mode}_OK" in res.final_text


@pytest.mark.parametrize("bad_fmt", ["xml", "yaml", "jsonl", ""])
def test_cli_invalid_output_format_rejected_with_exit_2(tmp_path: Path, bad_fmt: str):
    proc = _run_cli(tmp_path / "work", tmp_path / "home", "--output-format", bad_fmt, "-p", "hi")
    assert proc.returncode == 2
    _assert_no_traceback(proc)


@pytest.mark.parametrize("slash_cmd", [
    "/compact",
    "/clear",
    "/help",
    "/model",
    "/mode",
    "/exit",
    "/status",
    "/rewind",
])
def test_cli_builtin_slash_commands_rejected_in_print_mode(tmp_path: Path, slash_cmd: str):
    work = tmp_path / "work"
    with ScriptedModelServer([]) as server:
        res = run_penna(work, server, slash_cmd, timeout=15.0)
    assert res.returncode == 2, res.describe()
    _assert_no_traceback(res)
    assert server.requests == []


@pytest.mark.parametrize("bad_flag", ["--nonexistent-flag-xyz", "-Z"])
def test_cli_unknown_flags_rejected_with_exit_2(tmp_path: Path, bad_flag: str):
    proc = _run_cli(tmp_path / "work", tmp_path / "home", bad_flag)
    assert proc.returncode == 2
    _assert_no_traceback(proc)
