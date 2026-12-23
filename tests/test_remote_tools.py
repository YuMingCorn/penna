"""Real local-loopback integration tests for remote SSH tools and runtime wiring (ADR 0011)."""

from __future__ import annotations

import asyncio
import base64
import struct
import sys
import textwrap
import zlib
from pathlib import Path

import pytest

from penna.context.compact import CompactionConfig
from penna.context.session import Session
from penna.permission.checkpoint import CheckpointManager
from penna.permission.engine import PermissionEngine
from penna.runtime.agent.agent import Agent, RuntimeServices
from penna.runtime.agent.config import RunConfig
from penna.runtime.core.compaction import _compute_rehydration
from penna.runtime.core.executor import StreamingToolExecutor, ToolCallState
from penna.runtime.core.hooks import HookDispatcher
from penna.runtime.subagent.runner import _bg_tool_context, _prepare_subagent_worktree
from penna.task.store import TaskStore
from penna.tools import default_tools
from penna.tools.base import ToolContext, ToolOutput
from penna.tools.files.edit import _REMOTE_EDIT_MAX_BYTES
from penna.tools.files.read import READ_DEDUP_PREFIX
from penna.tools.remote import (
    LOCAL_LOOPBACK_ARGS,
    ConnectionState,
    RemoteWorkspace,
)
from penna.tools.symbols import RepoMap, SymbolOutline
from penna.tools.tasks import task_tools
from penna.utils.remote import RemoteTarget


def _loopback_cmd(_target: RemoteTarget) -> list[str]:
    return [sys.executable, *LOCAL_LOOPBACK_ARGS]


def _make_workspace(work_dir: Path) -> RemoteWorkspace:
    target = RemoteTarget(host="loopback.test", requested_path=str(work_dir))
    return RemoteWorkspace(target, command_factory=_loopback_cmd)


def _py_cmd(code: str) -> str:
    b64 = base64.b64encode(code.encode("utf-8")).decode("ascii")
    exe = f'"{sys.executable}"'
    return f'{exe} -u -c "import base64;exec(base64.b64decode(\'{b64}\'))"'


def _make_png_1x1() -> bytes:
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\x00\x00")
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_agent(
    local_dir: Path,
    ws: RemoteWorkspace,
    *,
    deny: tuple[str, ...] = (),
    mode: str = "bypassPermissions",
) -> Agent:
    perms = PermissionEngine.from_strings(deny=deny)
    services = RuntimeServices(
        permissions=perms,
        hooks=HookDispatcher(local_dir),
        model_pool=RuntimeServices.minimal(local_dir).model_pool,
        remote=ws,
    )
    session = Session(local_dir / "session.jsonl", persist=False, workdir=local_dir)
    return Agent.create(
        local_dir,
        model=None,
        session=session,
        config=RunConfig(mode=mode),
        services=services,
        tools=default_tools(),
    )


def _make_ctx(agent: Agent, *, tool_call_id: str = "call_1") -> ToolContext:
    return ToolContext(
        workdir=agent.scope.workdir,
        agent_name=agent.scope.name,
        jobs=agent.services.jobs,
        agent=agent,
        session=agent.scope.session,
        tool_call_id=tool_call_id,
        remote=agent.services.remote,
        remote_mtimes=agent.scope.remote_mtimes,
    )


def _text_of(res: str | ToolOutput) -> str:
    return res.content if isinstance(res, ToolOutput) else res


def _is_err(res: str | ToolOutput) -> bool:
    if isinstance(res, ToolOutput):
        return res.is_error
    return res.startswith("Error")


@pytest.mark.asyncio
async def test_remote_read_file_dir_pagination_dedup_image_and_binary(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote"
    local_root = tmp_path / "local"
    remote_root.mkdir()
    local_root.mkdir()

    (remote_root / "sub").mkdir()
    (remote_root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (remote_root / ".env.example").write_text("KEY=example\n", encoding="utf-8")
    big_lines = [f"line {i:03d}: " + ("x" * 30) for i in range(1, 41)]
    (remote_root / "notes.txt").write_text("\n".join(big_lines) + "\n", encoding="utf-8")
    (remote_root / "pixel.png").write_bytes(_make_png_1x1())
    (remote_root / "blob.bin").write_bytes(b"\x7fELF\x00\x01\x02\x03\x00\x00\x00\x00")

    ws = _make_workspace(remote_root)
    await ws.connect()
    agent = _make_agent(local_root, ws)
    read_tool = agent.scope.tools.get("Read")
    assert read_tool is not None

    try:
        # Directory listing: trailing slash on dirs, excludes .env, keeps .env.example
        dir_out = _text_of(await read_tool.run({"file_path": "."}, _make_ctx(agent)))
        assert "sub/" in dir_out
        assert ".env.example" in dir_out
        assert "\n.env\n" not in f"\n{dir_out}\n"

        # File read with offset & limit
        page = _text_of(await read_tool.run({"file_path": "notes.txt", "offset": 5, "limit": 3}, _make_ctx(agent)))
        assert "     5\tline 005:" in page
        assert "     7\tline 007:" in page
        assert "     8\t" not in page
        assert "continue with offset=8" in page

        # Full read records mtime + sha256 digest and deduplicates on repeat read when visible in session
        ctx1 = _make_ctx(agent, tool_call_id="read_full_1")
        full_out = _text_of(await read_tool.run({"file_path": "notes.txt"}, ctx1))
        assert len(full_out) >= 500
        assert any(k.endswith("/notes.txt") for k in agent.scope.remote_mtimes)
        digests = getattr(agent.scope.session, "remote_read_digests", {})
        assert any(k.endswith("/notes.txt") for k in digests)

        agent.scope.session.messages.append({
            "role": "tool",
            "tool_call_id": "read_full_1",
            "content": full_out,
        })
        ctx2 = _make_ctx(agent, tool_call_id="read_full_2")
        dedup_out = _text_of(await read_tool.run({"file_path": "notes.txt"}, ctx2))
        assert dedup_out.startswith(READ_DEDUP_PREFIX)

        # Pure-Python image sniff from remote bytes without touching local disk
        img_res = await read_tool.run({"file_path": "pixel.png"}, _make_ctx(agent))
        assert isinstance(img_res, ToolOutput)
        assert not img_res.is_error
        assert len(img_res.images) == 1
        assert img_res.images[0].media_type == "image/png"
        assert img_res.images[0].width == 1
        assert img_res.images[0].height == 1

        # Binary file rejected cleanly
        bin_res = await read_tool.run({"file_path": "blob.bin"}, _make_ctx(agent))
        assert _is_err(bin_res)
        assert "binary file" in _text_of(bin_res)
    finally:
        await agent.services.aclose()


@pytest.mark.asyncio
async def test_remote_write_atomic_stale_delete_and_syntax_diag(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote"
    local_root = tmp_path / "local"
    remote_root.mkdir()
    local_root.mkdir()

    ws = _make_workspace(remote_root)
    await ws.connect()
    agent = _make_agent(local_root, ws)
    read_tool = agent.scope.tools.get("Read")
    write_tool = agent.scope.tools.get("Write")
    assert read_tool is not None and write_tool is not None

    try:
        # Atomic write with nested directory creation
        ctx = _make_ctx(agent)
        res = await write_tool.run({"file_path": "pkg/mod.py", "content": "x = 1\n"}, ctx)
        assert not _is_err(res)
        assert "Wrote 6 chars to pkg/mod.py" in _text_of(res)
        assert (remote_root / "pkg" / "mod.py").read_text(encoding="utf-8") == "x = 1\n"
        assert not (local_root / "pkg" / "mod.py").exists()

        # Syntax diagnostic on broken Python
        diag_res = await write_tool.run({"file_path": "pkg/bad.py", "content": "def broken(:\n"}, ctx)
        assert "[diagnostic] Python SyntaxError" in _text_of(diag_res)

        # Read then externally mutate -> Write rejects stale conflict
        await read_tool.run({"file_path": "pkg/mod.py"}, ctx)
        (remote_root / "pkg" / "mod.py").write_text("x = 999\n", encoding="utf-8")
        stale_res = await write_tool.run({"file_path": "pkg/mod.py", "content": "x = 2\n"}, ctx)
        assert _is_err(stale_res)
        assert "modified externally" in _text_of(stale_res)
        assert (remote_root / "pkg" / "mod.py").read_text(encoding="utf-8") == "x = 999\n"

        # delete=true rejected in v1
        del_res = await write_tool.run({"file_path": "MEMORY.md", "delete": True}, ctx)
        assert _is_err(del_res)
        assert "not supported on remote SSH targets" in _text_of(del_res)

        # Document extension refused
        pdf_res = await write_tool.run({"file_path": "report.pdf", "content": "nope"}, ctx)
        assert _is_err(pdf_res)
        assert "binary document format" in _text_of(pdf_res)
    finally:
        await agent.services.aclose()


@pytest.mark.asyncio
async def test_remote_edit_exact_resilient_and_ambiguous(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote"
    local_root = tmp_path / "local"
    remote_root.mkdir()
    local_root.mkdir()

    (remote_root / "app.py").write_text(
        "def greet():\n    msg = 'hello'\n    return msg\n",
        encoding="utf-8",
    )
    (remote_root / "dup.txt").write_text("repeat\nrepeat\n", encoding="utf-8")

    ws = _make_workspace(remote_root)
    await ws.connect()
    agent = _make_agent(local_root, ws)
    read_tool = agent.scope.tools.get("Read")
    edit_tool = agent.scope.tools.get("Edit")
    assert read_tool is not None and edit_tool is not None

    try:
        ctx = _make_ctx(agent)
        await read_tool.run({"file_path": "app.py"}, ctx)

        # Exact 1-RPC edit returns unified diff
        exact_res = await edit_tool.run(
            {"file_path": "app.py", "old_string": "msg = 'hello'", "new_string": "msg = 'world'"},
            ctx,
        )
        assert not _is_err(exact_res)
        exact_text = _text_of(exact_res)
        assert "Edited app.py (1 replacement(s))" in exact_text
        assert "-    msg = 'hello'" in exact_text
        assert "+    msg = 'world'" in exact_text
        assert "world" in (remote_root / "app.py").read_text(encoding="utf-8")

        # Resilient fallback: indentation-shifted old_string re-indents new_string
        resilient_res = await edit_tool.run(
            {"file_path": "app.py", "old_string": "msg = 'world'\nreturn msg", "new_string": "msg = 'hi'\nreturn msg"},
            ctx,
        )
        assert not _is_err(resilient_res)
        assert "adjusting indentation" in _text_of(resilient_res)
        assert (remote_root / "app.py").read_text(encoding="utf-8") == "def greet():\n    msg = 'hi'\n    return msg\n"

        # Ambiguous match without replace_all errors cleanly
        ambig_res = await edit_tool.run(
            {"file_path": "dup.txt", "old_string": "repeat", "new_string": "once"},
            ctx,
        )
        assert _is_err(ambig_res)
        assert "2 times" in _text_of(ambig_res) or "ambiguous" in _text_of(ambig_res).lower()
    finally:
        await agent.services.aclose()


@pytest.mark.asyncio
async def test_remote_glob_and_grep_with_read_deny_filter(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote"
    local_root = tmp_path / "local"
    remote_root.mkdir()
    local_root.mkdir()

    (remote_root / "src").mkdir()
    (remote_root / "secrets").mkdir()
    (remote_root / "src" / "main.py").write_text("TOKEN = 'needle_public'\n", encoding="utf-8")
    (remote_root / "src" / "util.py").write_text("VALUE = 'needle_util'\n", encoding="utf-8")
    (remote_root / "secrets" / "keys.py").write_text("KEY = 'needle_secret'\n", encoding="utf-8")

    ws = _make_workspace(remote_root)
    await ws.connect()
    agent = _make_agent(local_root, ws, deny=("Read(secrets/**)",))
    glob_tool = agent.scope.tools.get("Glob")
    grep_tool = agent.scope.tools.get("Grep")
    assert glob_tool is not None and grep_tool is not None

    try:
        ctx = _make_ctx(agent)

        # Glob filters denied files and rejects absolute patterns
        glob_out = _text_of(await glob_tool.run({"pattern": "**/*.py"}, ctx))
        assert "src/main.py" in glob_out
        assert "src/util.py" in glob_out
        assert "secrets/keys.py" not in glob_out

        abs_err = await glob_tool.run({"pattern": "/etc/*.conf"}, ctx)
        assert _is_err(abs_err)
        assert "must be relative" in _text_of(abs_err)

        # Grep content mode filters denied files
        grep_content = _text_of(await grep_tool.run({"pattern": "needle_"}, ctx))
        assert "needle_public" in grep_content
        assert "needle_util" in grep_content
        assert "needle_secret" not in grep_content
        assert "secrets/keys.py" not in grep_content

        # Grep files_with_matches mode filters denied files
        grep_files = _text_of(
            await grep_tool.run({"pattern": "needle_", "output_mode": "files_with_matches"}, ctx)
        )
        assert "src/main.py" in grep_files
        assert "src/util.py" in grep_files
        assert "secrets/keys.py" not in grep_files
    finally:
        await agent.services.aclose()


@pytest.mark.asyncio
async def test_remote_bash_foreground_exit_timeout_and_v1_bg_degradations(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote"
    local_root = tmp_path / "local"
    remote_root.mkdir()
    local_root.mkdir()

    ws = _make_workspace(remote_root)
    await ws.connect()
    agent = _make_agent(local_root, ws)
    bash_tool = agent.scope.tools.get("Bash")
    bash_out_tool = agent.scope.tools.get("BashOutput")
    monitor_tool = agent.scope.tools.get("Monitor")
    kill_tool = agent.scope.tools.get("KillShell")
    assert bash_tool and bash_out_tool and monitor_tool and kill_tool

    try:
        ctx = _make_ctx(agent)

        # Foreground success
        ok_res = await bash_tool.run({"command": _py_cmd("print('hello_remote')")}, ctx)
        assert isinstance(ok_res, ToolOutput)
        assert not ok_res.is_error
        assert ok_res.exit_code == 0
        assert "hello_remote" in ok_res.content

        # Non-zero exit code
        fail_res = await bash_tool.run({"command": _py_cmd("import sys; print('boom'); sys.exit(7)")}, ctx)
        assert isinstance(fail_res, ToolOutput)
        assert fail_res.is_error
        assert fail_res.exit_code == 7
        assert "[exit code 7]" in fail_res.content
        assert "boom" in fail_res.content

        # Timeout
        timeout_res = await bash_tool.run(
            {"command": _py_cmd("import time; time.sleep(10)"), "timeout": 1},
            ctx,
        )
        assert isinstance(timeout_res, ToolOutput)
        assert timeout_res.is_error
        assert "timed out" in timeout_res.content

        # Background bash rejected explicitly in v1
        bg_res = await bash_tool.run({"command": "echo hi", "run_in_background": True}, ctx)
        assert isinstance(bg_res, ToolOutput)
        assert bg_res.is_error
        assert "not supported on remote SSH targets" in bg_res.content

        # BashOutput, Monitor, KillShell rejected explicitly in v1
        for tool, args in (
            (bash_out_tool, {"job_id": "bg_1"}),
            (monitor_tool, {"command": "echo hi", "description": "watch"}),
            (kill_tool, {"job_id": "bg_1"}),
        ):
            res = await tool.run(args, ctx)
            assert isinstance(res, ToolOutput)
            assert res.is_error
            assert "not supported on remote SSH targets" in res.content
    finally:
        await agent.services.aclose()


@pytest.mark.asyncio
async def test_connection_drop_during_bash_and_write_no_blind_retry_then_lazy_reconnect(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote"
    local_root = tmp_path / "local"
    remote_root.mkdir()
    local_root.mkdir()
    (remote_root / "probe.txt").write_text("still here\n", encoding="utf-8")

    ws = _make_workspace(remote_root)
    info1 = await ws.connect()
    agent = _make_agent(local_root, ws)
    bash_tool = agent.scope.tools.get("Bash")
    read_tool = agent.scope.tools.get("Read")
    assert bash_tool is not None and read_tool is not None

    try:
        ctx = _make_ctx(agent)

        # Drop connection mid-flight during Bash -> fails explicitly (no blind retry)
        bash_task = asyncio.create_task(
            bash_tool.run({"command": _py_cmd("import time; time.sleep(10)")}, ctx)
        )
        await asyncio.sleep(0.25)
        proc = ws.transport._proc
        assert proc is not None
        proc.kill()
        bash_res = await bash_task
        assert isinstance(bash_res, ToolOutput)
        assert bash_res.is_error
        assert ws.state is ConnectionState.BROKEN

        # Next Read lazily reconnects to a fresh worker process and succeeds
        read_res = await read_tool.run({"file_path": "probe.txt"}, ctx)
        assert not _is_err(read_res)
        assert "still here" in _text_of(read_res)
        assert ws.state is ConnectionState.READY
        assert ws.worker_info is not None
        assert ws.worker_info.pid != info1.pid
    finally:
        await agent.services.aclose()

    # Deterministic in-flight drop during Write via a real subprocess wrapper (zero mocks)
    flag_file = tmp_path / "drop_once.flag"
    flag_file.write_text("1", encoding="utf-8")
    wrapper_py = tmp_path / "drop_write_wrapper.py"
    wrapper_py.write_text(
        textwrap.dedent(
            f"""\
            import json, os, subprocess, sys, threading
            flag = {str(flag_file)!r}
            child = subprocess.Popen(
                [sys.executable, "-u", "-c", "import base64,sys;exec(base64.b64decode(sys.stdin.readline()))"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=sys.stderr,
            )
            def _pump_out():
                while True:
                    line = child.stdout.readline()
                    if not line:
                        break
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()
            threading.Thread(target=_pump_out, daemon=True).start()
            bootstrap = sys.stdin.buffer.readline()
            child.stdin.write(bootstrap)
            child.stdin.flush()
            for raw in sys.stdin.buffer:
                try:
                    msg = json.loads(raw.decode("utf-8"))
                except Exception:
                    msg = {{}}
                if msg.get("method") == "write_file" and os.path.exists(flag):
                    os.unlink(flag)
                    child.kill()
                    os._exit(99)
                child.stdin.write(raw)
                child.stdin.flush()
            child.wait()
            """
        ),
        encoding="utf-8",
    )

    ws2 = RemoteWorkspace(
        RemoteTarget(host="loopback.test", requested_path=str(remote_root)),
        command_factory=lambda _t: [sys.executable, "-u", str(wrapper_py)],
    )
    await ws2.connect()
    agent2 = _make_agent(local_root, ws2)
    write_tool = agent2.scope.tools.get("Write")
    read_tool2 = agent2.scope.tools.get("Read")
    assert write_tool is not None and read_tool2 is not None

    try:
        ctx2 = _make_ctx(agent2)
        write_res = await write_tool.run({"file_path": "dropped.txt", "content": "lost"}, ctx2)
        assert _is_err(write_res)
        assert not (remote_root / "dropped.txt").exists()
        assert ws2.state is ConnectionState.BROKEN

        # Subsequent Read lazily reconnects and reads cleanly
        read_after = await read_tool2.run({"file_path": "probe.txt"}, ctx2)
        assert not _is_err(read_after)
        assert "still here" in _text_of(read_after)
        assert ws2.state is ConnectionState.READY
    finally:
        await agent2.services.aclose()


@pytest.mark.asyncio
async def test_agent_scope_prompt_executor_aclose_and_subagent_worktree(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote"
    local_root = tmp_path / "local"
    remote_root.mkdir()
    local_root.mkdir()
    (remote_root / "hello.txt").write_text("from remote\n", encoding="utf-8")

    ws = _make_workspace(remote_root)
    info = await ws.connect()
    agent = _make_agent(local_root, ws)

    try:
        # Agent properties and CheckScope remote fields
        assert agent.is_remote is True
        assert agent.remote is ws
        scope = agent.check_scope()
        assert scope.is_remote is True
        assert scope.remote_workdir == info.cwd
        assert scope.remote_home == info.home
        assert scope.remote_repo_root == info.git_root
        assert scope.remote_platform == (info.platform or "linux")

        # System prompt stays machine-static; remote URI and workdir move into <system-reminder>
        prompt = agent.system_prompt()
        assert f"Platform: {info.platform or 'linux'}" in prompt
        assert "Remote target:" not in prompt
        assert "Working directory:" not in prompt
        reminder = agent.take_system_reminder()
        assert f"Remote target: {ws.canonical_uri}" in reminder
        assert f"Working directory: {info.cwd}" in reminder

        # StreamingToolExecutor wires remote + remote_mtimes and routes through remote handler
        executor = StreamingToolExecutor(agent.scope.tools, agent, agent.services.hooks)
        assert executor.tctx.remote is ws
        assert executor.tctx.remote_mtimes is agent.scope.remote_mtimes

        call = ToolCallState(id="tc_1", name="Read", raw_args='{"file_path": "hello.txt"}', index=0)
        events = [ev async for ev in executor.finish([call])]
        assert call.result is not None
        assert not call.result.is_error
        assert "from remote" in call.result.content
        assert any(k.endswith("/hello.txt") for k in agent.scope.remote_mtimes)
        assert events

        # Child agent inherits services.remote and derives empty remote_mtimes
        child = agent.spawn_child("worker1")
        assert child.services.remote is ws
        assert child.scope.remote_mtimes == {}
        assert child.scope.remote_mtimes is not agent.scope.remote_mtimes

        # _bg_tool_context propagates remote and remote_mtimes
        bg_ctx = _bg_tool_context(agent, "bg_call_1")
        assert bg_ctx.remote is ws
        assert bg_ctx.remote_mtimes is agent.scope.remote_mtimes

        # Subagent worktree isolation degrades cleanly on remote
        tctx = _make_ctx(agent)
        wt_err = await _prepare_subagent_worktree(
            agent, tctx, name="sub1", iso_mode="worktree", worktree_disallowed=False, note=""
        )
        assert isinstance(wt_err, ToolOutput)
        assert wt_err.is_error
        assert "not supported on remote SSH targets" in wt_err.content

        wt_auto = await _prepare_subagent_worktree(
            agent, tctx, name="sub2", iso_mode="auto", worktree_disallowed=False, note="initial"
        )
        assert not isinstance(wt_auto, ToolOutput)
        wt_mgr, wt, wt_id, out_note = wt_auto
        assert wt_mgr is None and wt is None and wt_id == "" and out_note == "initial"
    finally:
        await agent.services.aclose()

    # RuntimeServices.aclose() shut down the remote worker
    assert ws.state is ConnectionState.DISCONNECTED


@pytest.mark.asyncio
async def test_remote_symbol_tools_guarded_and_omitted_from_default_tools(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote"
    local_root = tmp_path / "local"
    remote_root.mkdir()
    local_root.mkdir()
    (local_root / "local_secret.py").write_text("def local_only_fn() -> int:\n    return 42\n", encoding="utf-8")

    local_reg = default_tools()
    assert local_reg.get("SymbolOutline") is not None
    assert local_reg.get("RepoMap") is not None

    remote_reg = default_tools(is_remote=True, remote_shell_label="bash")
    assert remote_reg.get("SymbolOutline") is None
    assert remote_reg.get("RepoMap") is None

    ws = _make_workspace(remote_root)
    await ws.connect()
    agent = _make_agent(local_root, ws)
    try:
        ctx = _make_ctx(agent)
        outline_res = await SymbolOutline.run({"file_path": "local_secret.py"}, ctx)
        assert _is_err(outline_res)
        assert "not supported on remote SSH targets in v1" in _text_of(outline_res)
        assert "local_only_fn" not in _text_of(outline_res)

        map_res = await RepoMap.run({}, ctx)
        assert _is_err(map_res)
        assert "not supported on remote SSH targets in v1" in _text_of(map_res)
        assert "local_only_fn" not in _text_of(map_res)
    finally:
        await agent.services.aclose()


def test_remote_default_tools_bash_description_avoids_local_shell_and_bg_guidance() -> None:
    reg = default_tools(is_remote=True, remote_shell_label="bash")
    bash_tool = reg.get("Bash")
    assert bash_tool is not None
    desc = bash_tool.description
    assert "remote POSIX shell is bash" in desc
    assert "disabled on remote SSH targets in v1" in desc
    assert "PowerShell" not in desc
    assert "Git Bash" not in desc
    assert "Select-String" not in desc
    assert "run_in_background=true" not in desc
    assert reg.get("BashOutput") is not None
    assert reg.get("Monitor") is not None
    assert reg.get("KillShell") is not None


@pytest.mark.asyncio
async def test_remote_task_create_worktree_rejected_and_edit_too_large_guard(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote"
    local_root = tmp_path / "local"
    remote_root.mkdir()
    local_root.mkdir()
    target_file = remote_root / "small.txt"
    target_file.write_text("MARKER\n", encoding="utf-8")

    ws = _make_workspace(remote_root)
    await ws.connect()
    agent = _make_agent(local_root, ws)
    edit_tool = agent.scope.tools.get("Edit")
    assert edit_tool is not None

    try:
        ctx = _make_ctx(agent)

        # TaskCreate(isolation="worktree") returns explicit v1 error on remote context
        store = TaskStore(local_root / "tasks")
        t_tools = {t.name: t for t in task_tools(store)}
        wt_res = await t_tools["TaskCreate"].run(
            {"subject": "Run isolated", "isolation": "worktree"},
            ctx,
        )
        assert isinstance(wt_res, ToolOutput)
        assert wt_res.is_error
        assert "Worktree isolation is not supported on remote SSH targets in v1" in wt_res.content
        assert store.list() == []

        ok_task = await t_tools["TaskCreate"].run({"subject": "Normal task"}, ctx)
        assert isinstance(ok_task, ToolOutput)
        assert not ok_task.is_error
        assert len(store.list()) == 1

        # Edit tool rejects replacement that would exceed _REMOTE_EDIT_MAX_BYTES without mutating disk
        oversized_new = "X" * (_REMOTE_EDIT_MAX_BYTES + 128)
        edit_res = await edit_tool.run(
            {"file_path": "small.txt", "old_string": "MARKER", "new_string": oversized_new},
            ctx,
        )
        assert _is_err(edit_res)
        assert "exceeds" in _text_of(edit_res) or "size limit" in _text_of(edit_res)
        assert target_file.read_text(encoding="utf-8") == "MARKER\n"
        assert ws.state is ConnectionState.READY

        # Compaction rehydration returns empty result on remote agent without reading local disk
        (local_root / "local_mod.py").write_text("SECRET = 1\n", encoding="utf-8")
        originals = [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "c1",
                        "function": {"name": "Write", "arguments": '{"file_path": "local_mod.py", "content": "x=1"}'},
                    }
                ],
            }
        ]
        rehyd = await _compute_rehydration(
            agent,
            originals,
            [],
            CompactionConfig(summarize_at=20_000, clear_at=10_000),
            overflow=False,
        )
        assert rehyd.files == ()
        assert rehyd.total_tokens == 0

        # CheckpointManager exposes public disabled_reason property
        cp_mgr = CheckpointManager(local_root, disabled_reason="remote SSH disabled in v1")
        assert cp_mgr.disabled_reason == "remote SSH disabled in v1"
    finally:
        await agent.services.aclose()
