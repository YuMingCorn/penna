"""Real local-loopback subprocess tests for the remote SSH worker, transport, and backend."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from penna.tools.remote import (
    LOCAL_LOOPBACK_ARGS,
    REMOTE_BOOTSTRAP_CMD,
    WORKER_BOOTSTRAP_LINE,
    WORKER_SOURCE,
    ConnectionState,
    RemoteConnectionError,
    RemoteRpcError,
    RemoteWorkspace,
    SshPipeTransport,
    build_ssh_argv,
)
from penna.utils.remote import RemoteTarget, parse_ssh_target


def _loopback_cmd(_target: RemoteTarget) -> list[str]:
    return [sys.executable, *LOCAL_LOOPBACK_ARGS]


def _make_workspace(
    work_dir: Path,
    *,
    on_diagnostic: list[str] | None = None,
) -> RemoteWorkspace:
    target = RemoteTarget(host="loopback.test", requested_path=str(work_dir))
    cb = on_diagnostic.append if on_diagnostic is not None else None
    return RemoteWorkspace(target, command_factory=_loopback_cmd, on_diagnostic=cb)


def _py_cmd(code: str) -> str:
    """Build a cross-platform shell command that runs inline Python code via base64."""
    b64 = base64.b64encode(code.encode("utf-8")).decode("ascii")
    exe = f'"{sys.executable}"'
    return f'{exe} -u -c "import base64;exec(base64.b64decode(\'{b64}\'))"'


def test_worker_source_compiles_and_bootstrap_round_trips() -> None:
    compile(WORKER_SOURCE, "<remote_worker>", "exec")
    assert WORKER_BOOTSTRAP_LINE.endswith("\n")
    decoded = base64.b64decode(WORKER_BOOTSTRAP_LINE.strip().encode("ascii")).decode("utf-8")
    assert decoded == WORKER_SOURCE


def test_build_ssh_argv_formats_native_openssh_flags() -> None:
    t1 = parse_ssh_target("alice@prod.example.com:/srv/app")
    assert build_ssh_argv(t1) == [
        "ssh",
        "-T",
        "--",
        "alice@prod.example.com",
        REMOTE_BOOTSTRAP_CMD,
    ]

    t2 = parse_ssh_target("ssh://bob@10.0.0.5:2222/home/bob/repo")
    assert build_ssh_argv(t2, ssh_bin="/usr/bin/ssh") == [
        "/usr/bin/ssh",
        "-T",
        "-p",
        "2222",
        "--",
        "bob@10.0.0.5",
        REMOTE_BOOTSTRAP_CMD,
    ]

    t3 = parse_ssh_target("devbox")
    assert build_ssh_argv(t3) == ["ssh", "-T", "--", "devbox", REMOTE_BOOTSTRAP_CMD]


@pytest.mark.asyncio
async def test_hello_handshake_stat_and_listdir(tmp_path: Path) -> None:
    (tmp_path / "subdir").mkdir()
    (tmp_path / "Beta.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "alpha.txt").write_text("world", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1", encoding="utf-8")
    (tmp_path / ".env.local").write_text("SECRET=2", encoding="utf-8")
    (tmp_path / ".env.example").write_text("KEY=placeholder", encoding="utf-8")

    ws = _make_workspace(tmp_path)
    try:
        assert ws.state is ConnectionState.DISCONNECTED
        info = await ws.connect()
        assert ws.state is ConnectionState.READY
        assert info.pid > 0
        assert info.cwd.startswith("/")
        assert info.home.startswith("/")
        assert info.platform == sys.platform
        assert ws.cwd == info.cwd
        assert ws.home == info.home
        assert ws.shell == info.shell
        assert ws.shell_label != ""
        assert ws.canonical_uri.startswith("ssh://loopback.test/")

        # Re-connecting when READY returns the same worker without respawning
        info_again = await ws.connect()
        assert info_again.pid == info.pid

        st_file = await ws.stat("alpha.txt")
        assert st_file.exists is True
        assert st_file.is_file is True
        assert st_file.is_dir is False
        assert st_file.size == 5

        st_dir = await ws.stat("subdir")
        assert st_dir.exists is True
        assert st_dir.is_dir is True
        assert st_dir.is_file is False

        st_missing = await ws.stat("does-not-exist.txt")
        assert st_missing.exists is False
        assert st_missing.is_file is False
        assert st_missing.is_dir is False

        entries = await ws.listdir(".")
        names = [e.name for e in entries]
        # Dirs first, then case-insensitive files; secret .env files excluded, .env.example kept
        assert entries[0].name == "subdir" and entries[0].is_dir is True
        assert ".env" not in names
        assert ".env.local" not in names
        assert ".env.example" in names
        assert names == ["subdir", ".env.example", "alpha.txt", "Beta.txt"]
    finally:
        await ws.aclose()
        assert ws.state is ConnectionState.DISCONNECTED


@pytest.mark.asyncio
async def test_hello_rejects_missing_and_file_paths(tmp_path: Path) -> None:
    missing_ws = _make_workspace(tmp_path / "no_such_dir")
    try:
        with pytest.raises(RemoteRpcError) as exc_info:
            await missing_ws.connect()
        assert exc_info.value.code == "not_found"
        assert missing_ws.state is ConnectionState.BROKEN
    finally:
        await missing_ws.aclose()

    f = tmp_path / "plain.txt"
    f.write_text("hi", encoding="utf-8")
    file_ws = _make_workspace(f)
    try:
        with pytest.raises(RemoteRpcError) as exc_info:
            await file_ws.connect()
        assert exc_info.value.code == "not_a_directory"
    finally:
        await file_ws.aclose()


@pytest.mark.asyncio
async def test_read_write_staleness_and_edit_file(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    try:
        await ws.connect()

        # Write with nested parent creation
        content = b"line one\nalpha beta\nalpha gamma\n"
        wres = await ws.write_file("nested/dir/sample.txt", content, create_parents=True)
        assert wres.size == len(content)
        assert wres.sha256 == hashlib.sha256(content).hexdigest()
        assert (tmp_path / "nested" / "dir" / "sample.txt").read_bytes() == content

        # Read file back
        rres = await ws.read_file("nested/dir/sample.txt")
        assert rres.is_dir is False
        assert rres.too_large is False
        assert rres.data == content
        assert rres.sha256 == wres.sha256

        # Read with tight max_bytes triggers too_large while preserving sha256
        small_read = await ws.read_file("nested/dir/sample.txt", max_bytes=4)
        assert small_read.too_large is True
        assert small_read.data is None
        assert small_read.size == len(content)
        assert small_read.sha256 == wres.sha256

        # Read directory via read_file
        dir_read = await ws.read_file("nested/dir")
        assert dir_read.is_dir is True
        assert [e.name for e in dir_read.entries] == ["sample.txt"]

        # Staleness rejection via sha256 and mtime
        with pytest.raises(RemoteRpcError) as stale_sha:
            await ws.write_file(
                "nested/dir/sample.txt",
                b"overwrite",
                expected_sha256="0" * 64,
            )
        assert stale_sha.value.code == "stale_file"

        with pytest.raises(RemoteRpcError) as stale_mtime:
            await ws.write_file(
                "nested/dir/sample.txt",
                b"overwrite",
                expected_mtime=wres.mtime - 120.0,
            )
        assert stale_mtime.value.code == "stale_file"

        # create_parents=False rejects missing parent
        with pytest.raises(RemoteRpcError) as no_parent:
            await ws.write_file("missing_parent/a.txt", b"x", create_parents=False)
        assert no_parent.value.code == "not_found"

        # edit_file: ambiguous match rejected when replace_all=False
        with pytest.raises(RemoteRpcError) as ambig:
            await ws.edit_file("nested/dir/sample.txt", "alpha", "omega")
        assert ambig.value.code == "ambiguous_match"

        # edit_file: not_found_match
        with pytest.raises(RemoteRpcError) as no_match:
            await ws.edit_file("nested/dir/sample.txt", "nonexistent", "omega")
        assert no_match.value.code == "not_found_match"

        # edit_file: exact single replacement with staleness guard
        eres = await ws.edit_file(
            "nested/dir/sample.txt",
            "alpha beta",
            "ALPHA BETA",
            expected_sha256=wres.sha256,
        )
        assert eres.replacements == 1
        assert eres.before_bytes == content
        assert eres.after_bytes == b"line one\nALPHA BETA\nalpha gamma\n"
        assert (tmp_path / "nested" / "dir" / "sample.txt").read_bytes() == eres.after_bytes

        # edit_file: replace_all
        await ws.write_file("multi.txt", "foo 1 foo 2 foo 3")
        eres_all = await ws.edit_file("multi.txt", "foo", "bar", replace_all=True)
        assert eres_all.replacements == 3
        assert eres_all.after_bytes == b"bar 1 bar 2 bar 3"
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_glob_pruning_and_mtime_order(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("ignored_dir/\n", encoding="utf-8")
    (tmp_path / "ignored_dir").mkdir()
    (tmp_path / "ignored_dir" / "skip.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "pkg.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / ".penna" / "traces").mkdir(parents=True)
    (tmp_path / ".penna" / "settings.local.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".penna" / "traces" / "t.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET=1\n", encoding="utf-8")

    older = tmp_path / "src" / "older.py"
    newer = tmp_path / "src" / "newer.py"
    older.parent.mkdir()
    older.write_text("old = 1\n", encoding="utf-8")
    newer.write_text("new = 2\n", encoding="utf-8")
    now = time.time()
    os.utime(older, (now - 60, now - 60))
    os.utime(newer, (now, now))

    ws = _make_workspace(tmp_path)
    try:
        await ws.connect()
        gres = await ws.glob(".", "**/*.py", max_matches=10)
        assert gres.matches == ("src/newer.py", "src/older.py")
        assert gres.total == 2
        assert gres.truncated is False

        trunc = await ws.glob(".", "**/*.py", max_matches=1)
        assert trunc.matches == ("src/newer.py",)
        assert trunc.total == 2
        assert trunc.truncated is True

        all_files = await ws.glob(".", "**/*", max_matches=50)
        assert ".env" not in all_files.matches
        assert ".penna/settings.local.json" not in all_files.matches
        assert ".penna/traces/t.json" not in all_files.matches
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_grep_modes_context_case_and_secret_exclusion(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("line1\nNeedleOne\nline3\nneedleTwo\nline5\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("NeedleInTxt\n", encoding="utf-8")
    (tmp_path / ".env").write_text("NeedleSecret=1\n", encoding="utf-8")
    (tmp_path / ".penna").mkdir()
    (tmp_path / ".penna" / "settings.local.json").write_text('{"k":"NeedleLocal"}', encoding="utf-8")

    ws = _make_workspace(tmp_path)
    try:
        await ws.connect()

        # Case-sensitive content mode
        res = await ws.grep(".", "Needle", output_mode="content")
        assert res.total == 2
        assert any("a.py:2:NeedleOne" in ln for ln in res.lines)
        assert any("b.txt:1:NeedleInTxt" in ln for ln in res.lines)
        assert not any(".env" in ln for ln in res.lines)
        assert not any("settings.local.json" in ln for ln in res.lines)

        # Case-insensitive + count
        res_ci = await ws.grep(".", "needle", output_mode="count", case_insensitive=True)
        assert "a.py:2" in res_ci.lines
        assert "b.txt:1" in res_ci.lines

        # files_with_matches + glob filter
        res_files = await ws.grep(
            ".",
            "needle",
            glob="*.py",
            output_mode="files_with_matches",
            case_insensitive=True,
        )
        assert res_files.lines == ("a.py",)

        # Context lines + pagination
        res_ctx = await ws.grep(".", "NeedleOne", output_mode="content", context=1)
        assert "a.py-1-line1" in res_ctx.lines
        assert "a.py:2:NeedleOne" in res_ctx.lines
        assert "a.py-3-line3" in res_ctx.lines

        res_page = await ws.grep(
            ".",
            "needle",
            output_mode="content",
            case_insensitive=True,
            offset=1,
            head_limit=1,
        )
        assert len(res_page.lines) == 1
        assert res_page.total == 3
        assert res_page.truncated is True
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_bash_streaming_exit_code_timeout_truncation_and_cancel(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    try:
        await ws.connect()

        # Streaming chunks + exit code 0
        received: list[str] = []
        cmd = _py_cmd(
            "import sys, time\n"
            "sys.stdout.write('chunk-1\\n'); sys.stdout.flush()\n"
            "time.sleep(0.05)\n"
            "sys.stdout.write('chunk-2\\n'); sys.stdout.flush()\n"
        )
        res = await ws.run_bash(cmd, on_chunk=received.append)
        assert res.exit_code == 0
        assert res.timed_out is False
        assert res.cancelled is False
        assert "chunk-1" in res.output
        assert "chunk-2" in res.output
        assert "".join(received) == res.output

        # Non-zero exit code
        fail_res = await ws.run_bash(_py_cmd("import sys; sys.stderr.write('boom\\n'); sys.exit(7)"))
        assert fail_res.exit_code == 7
        assert "boom" in fail_res.output

        # Output truncation
        trunc_res = await ws.run_bash(
            _py_cmd("print('A' * 4000)"),
            max_stream_bytes=256,
        )
        assert trunc_res.exit_code == 0
        assert trunc_res.output_truncated is True
        assert len(trunc_res.output.encode("utf-8")) <= 256
        assert trunc_res.bytes_read >= 4000

        # Timeout
        t_start = time.monotonic()
        to_res = await ws.run_bash(_py_cmd("import time; time.sleep(30)"), timeout=0.4)
        elapsed = time.monotonic() - t_start
        assert to_res.timed_out is True
        assert elapsed < 8.0

        # Task cancellation sends best-effort cancel RPC and keeps pipe healthy
        long_task = asyncio.create_task(
            ws.run_bash(_py_cmd("import sys, time; print('started', flush=True); time.sleep(30)"), timeout=30.0)
        )
        await asyncio.sleep(0.25)
        long_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await long_task

        # Pipe remains usable immediately after cancellation
        ping_res = await ws.transport.request("ping", {})
        assert ping_res == {"ok": True}
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_concurrent_read_rpcs_multiplex_with_streaming_bash(tmp_path: Path) -> None:
    for idx in range(5):
        (tmp_path / f"f{idx}.txt").write_text(f"payload-{idx}", encoding="utf-8")

    ws = _make_workspace(tmp_path)
    try:
        await ws.connect()

        bash_cmd = _py_cmd(
            "import sys, time\n"
            "for i in range(6):\n"
            "    sys.stdout.write(f'tick-{i}\\n')\n"
            "    sys.stdout.flush()\n"
            "    time.sleep(0.03)\n"
        )
        bash_task = asyncio.create_task(ws.run_bash(bash_cmd))
        read_tasks = [asyncio.create_task(ws.read_file(f"f{idx}.txt")) for idx in range(5)]
        stat_tasks = [asyncio.create_task(ws.stat(f"f{idx}.txt")) for idx in range(5)]

        bash_res = await bash_task
        reads = await asyncio.gather(*read_tasks)
        stats = await asyncio.gather(*stat_tasks)

        assert bash_res.exit_code == 0
        for i in range(6):
            assert f"tick-{i}" in bash_res.output
        for idx, rres in enumerate(reads):
            assert rres.data == f"payload-{idx}".encode("utf-8")
        for idx, sres in enumerate(stats):
            assert sres.exists is True
            assert sres.size == len(f"payload-{idx}")
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_connection_drop_fails_in_flight_explicitly_and_reconnects_lazily(
    tmp_path: Path,
) -> None:
    (tmp_path / "hello.txt").write_text("after-reconnect", encoding="utf-8")
    diagnostics: list[str] = []
    ws = _make_workspace(tmp_path, on_diagnostic=diagnostics)
    try:
        info1 = await ws.connect()
        old_pid = info1.pid
        assert diagnostics == []

        started = asyncio.Event()

        def _on_chunk(chunk: str) -> None:
            if "READY" in chunk:
                started.set()

        in_flight = asyncio.create_task(
            ws.run_bash(
                _py_cmd("import time; print('READY', flush=True); time.sleep(30)"),
                timeout=30.0,
                on_chunk=_on_chunk,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)

        # Terminate the real worker process mid-flight via its public PID
        os.kill(old_pid, signal.SIGTERM)

        with pytest.raises(RemoteConnectionError) as drop_err:
            await in_flight
        assert drop_err.value.in_flight is True
        assert ws.state is ConnectionState.BROKEN
        assert diagnostics == []

        # Explicit allow_lazy_reconnect=False fails while BROKEN
        with pytest.raises(RemoteConnectionError) as no_reconn:
            await ws.transport.request("ping", {}, allow_lazy_reconnect=False)
        assert no_reconn.value.in_flight is False

        # Next normal call lazily reconnects to a fresh worker and emits diagnostic warning
        rres = await ws.read_file("hello.txt")
        assert rres.data == b"after-reconnect"
        assert ws.state is ConnectionState.READY
        assert ws.worker_info is not None
        assert ws.worker_info.pid != old_pid
        assert len(diagnostics) == 1
        assert "loopback.test" in diagnostics[0]
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_read_instruction_files_and_from_transport(tmp_path: Path) -> None:
    (tmp_path / ".penna").mkdir()
    (tmp_path / ".penna" / "AGENTS.md").write_text("Project penna rules\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("Root agent rules\n", encoding="utf-8")

    transport = SshPipeTransport(
        RemoteTarget(host="loopback.test", requested_path=str(tmp_path)),
        command_factory=_loopback_cmd,
    )
    ws = RemoteWorkspace.from_transport(transport)
    try:
        instructions = await ws.read_instruction_files()
        assert len(instructions) == 2
        texts = [text for _, text in instructions]
        assert texts == ["Project penna rules", "Root agent rules"]
        assert all(path.endswith("AGENTS.md") for path, _ in instructions)
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_hello_detects_git_repo(tmp_path: Path) -> None:
    proc = subprocess.run(
        ["git", "init"],
        cwd=str(tmp_path),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip("git not available in test environment")

    sub = tmp_path / "nested"
    sub.mkdir()
    ws = _make_workspace(sub)
    try:
        info = await ws.connect()
        assert info.has_git is True
        assert info.is_git_repo is True
        assert info.git_root is not None
        assert info.git_root.startswith("/")
        assert ws.is_git_repo is True
        assert ws.git_root == info.git_root
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_cancel_rpc_unknown_id_and_task_cancellation(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    try:
        await ws.connect()

        miss = await ws.transport.request("cancel", {"target_id": 999999})
        assert miss == {"cancelled": False}

        started = asyncio.Event()

        def _on_chunk(chunk: str) -> None:
            if "RUNNING" in chunk:
                started.set()

        bash_task = asyncio.create_task(
            ws.run_bash(
                _py_cmd("import time; print('RUNNING', flush=True); time.sleep(30)"),
                timeout=30.0,
                on_chunk=_on_chunk,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)

        bash_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bash_task

        pong = await ws.transport.request("ping", {})
        assert pong == {"ok": True}
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_grep_python_fallback_without_rg_on_path(tmp_path: Path) -> None:
    (tmp_path / "mod.py").write_text("alpha\nTargetLine\nbeta\n", encoding="utf-8")
    (tmp_path / "notes.md").write_text("TargetLine in markdown\n", encoding="utf-8")
    (tmp_path / ".env").write_text("TargetLine=secret\n", encoding="utf-8")

    no_rg_expr = (
        "import base64,os,sys;os.environ['PATH']='';"
        "exec(base64.b64decode(sys.stdin.readline()))"
    )

    def _no_rg_cmd(_target: RemoteTarget) -> list[str]:
        return [sys.executable, "-u", "-c", no_rg_expr]

    ws = RemoteWorkspace(
        RemoteTarget(host="loopback.test", requested_path=str(tmp_path)),
        command_factory=_no_rg_cmd,
    )
    try:
        info = await ws.connect()
        assert info.has_rg is False

        res = await ws.grep(".", "TargetLine", file_type="py", context=1)
        assert res.used_rg is False
        assert res.lines == ("mod.py-1-alpha", "mod.py:2:TargetLine", "mod.py-3-beta")

        res_files = await ws.grep(".", "targetline", case_insensitive=True, output_mode="files_with_matches")
        assert res_files.used_rg is False
        assert res_files.lines == ("mod.py", "notes.md")
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_connect_surfaces_stderr_tail_on_immediate_exit(tmp_path: Path) -> None:
    def _failing_ssh(_target: RemoteTarget) -> list[str]:
        return [
            sys.executable,
            "-u",
            "-c",
            "import sys; sys.stderr.write('ssh: Could not resolve hostname badhost\\n'); sys.exit(255)",
        ]

    ws = RemoteWorkspace(
        RemoteTarget(host="badhost", requested_path=str(tmp_path)),
        command_factory=_failing_ssh,
    )
    try:
        with pytest.raises(RemoteConnectionError) as exc_info:
            await ws.connect()
        assert "Could not resolve hostname badhost" in exc_info.value.message
        assert ws.state is ConnectionState.BROKEN
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_concurrent_lazy_reconnect_after_worker_death(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta", encoding="utf-8")
    ws = _make_workspace(tmp_path)
    try:
        info1 = await ws.connect()
        os.kill(info1.pid, signal.SIGTERM)

        deadline = time.monotonic() + 5.0
        while ws.state is not ConnectionState.BROKEN and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert ws.state is ConnectionState.BROKEN

        res_a, res_b = await asyncio.gather(
            ws.read_file("a.txt"),
            ws.read_file("b.txt"),
        )
        assert res_a.data == b"alpha"
        assert res_b.data == b"beta"
        assert ws.state is ConnectionState.READY
        assert ws.worker_info is not None
        assert ws.worker_info.pid != info1.pid
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_non_dict_json_banner_lines_ignored_without_breaking_transport(tmp_path: Path) -> None:
    (tmp_path / "ok.txt").write_text("alive", encoding="utf-8")
    banner_expr = (
        "import base64,sys;"
        "sys.stdout.write('Welcome to remote host\\n123\\n[\"motd\"]\\n\"banner\"\\ntrue\\nnull\\n');"
        "sys.stdout.flush();"
        "exec(base64.b64decode(sys.stdin.readline()))"
    )

    def _banner_cmd(_target: RemoteTarget) -> list[str]:
        return [sys.executable, "-u", "-c", banner_expr]

    ws = RemoteWorkspace(
        RemoteTarget(host="loopback.test", requested_path=str(tmp_path)),
        command_factory=_banner_cmd,
    )
    try:
        await ws.connect()
        assert ws.state is ConnectionState.READY
        assert await ws.transport.request("ping", {}) == {"ok": True}
        rres = await ws.read_file("ok.txt")
        assert rres.data == b"alive"
        assert ws.state is ConnectionState.READY
    finally:
        await ws.aclose()


@pytest.mark.asyncio
async def test_edit_file_rejects_oversized_before_mutating_disk_and_keeps_transport_ready(
    tmp_path: Path,
) -> None:
    big_file = tmp_path / "big.txt"
    big_original = "A" * 512
    big_file.write_text(big_original, encoding="utf-8")

    grow_file = tmp_path / "grow.txt"
    grow_original = "hello TARGET world\n"
    grow_file.write_text(grow_original, encoding="utf-8")

    ws = _make_workspace(tmp_path)
    try:
        info = await ws.connect()

        # Existing file already exceeds max_bytes -> rejected without mutating disk
        with pytest.raises(RemoteRpcError) as exc_before:
            await ws.edit_file("big.txt", "AAAA", "BBBB", max_bytes=128)
        assert exc_before.value.code == "too_large"
        assert big_file.read_text(encoding="utf-8") == big_original
        assert ws.state is ConnectionState.READY

        # Replacement would push edited file over max_bytes -> rejected BEFORE writing disk
        with pytest.raises(RemoteRpcError) as exc_after:
            await ws.edit_file("grow.txt", "TARGET", "Z" * 256, max_bytes=128)
        assert exc_after.value.code == "too_large"
        assert grow_file.read_text(encoding="utf-8") == grow_original
        assert ws.state is ConnectionState.READY

        # Transport stayed READY on the same worker process
        assert await ws.transport.request("ping", {}) == {"ok": True}
        assert ws.worker_info is not None
        assert ws.worker_info.pid == info.pid
    finally:
        await ws.aclose()
