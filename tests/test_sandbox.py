"""Behavioral tests for ADR 0023 tiered OS-level sandboxing."""

from __future__ import annotations

import asyncio
import io
import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest
from rich.console import Console

from penna.cli.banner import welcome
from penna.context.session import Session
from penna.model.classifier import ClassifierFacts
from penna.permission.engine import CheckScope, PermissionEngine
from penna.runtime.core.hooks import HookDispatcher, HookOrigin, HookSpec
from penna.config.specs import CONFIG_SPECS
from penna.config.specs import SANDBOX_BACKEND_CHOICES as CONFIG_SANDBOX_BACKEND_CHOICES
from penna.sandbox.proxy import SandboxAllowlistProxy, domain_allowed
from penna.sandbox.sandbox import (
    _BWRAP_UDS_BRIDGE_SCRIPT,
    SANDBOX_BACKEND_CHOICES,
    IsolationTier,
    SandboxBackend,
    SandboxPolicy,
    SandboxStatus,
    WindowsJobObject,
    _effective_child_env,
    build_bwrap_argv,
    build_docker_argv,
    build_mxc_argv,
    build_mxc_policy,
    build_seatbelt_argv,
    build_seatbelt_profile,
    build_wsl_argv,
    detect_sandbox_status,
    parse_allowed_domains,
    spawn_sandboxed_argv,
    spawn_sandboxed_shell,
    to_wsl_path,
    wrap_argv,
)
from penna.tools import default_tools
from penna.tools.base import Tool, ToolContext
from penna.tools.bash import JobManager, Monitor
from penna.tools.mcp import MCPClient, MCPManager
from penna.trace.recorder import SCHEMA, Trace


class _RecordingClassifier:
    def __init__(self, verdict: str = "allow", reason: str = "recorded") -> None:
        self.verdict = verdict
        self.reason = reason
        self.calls: list[tuple[str, dict, ClassifierFacts | None]] = []

    async def classify(
        self,
        tool: Tool,
        args: dict,
        context: list[dict],
        facts: ClassifierFacts | None = None,
    ) -> tuple[str, str]:
        self.calls.append((tool.name, dict(args), facts))
        return self.verdict, self.reason


def _make_workspace(tmp_path: Path) -> Path:
    ws = (tmp_path / "repo").resolve()
    (ws / ".git").mkdir(parents=True)
    (ws / ".penna").mkdir()
    (ws / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (ws / ".env.local").write_text("LOCAL=1\n", encoding="utf-8")
    return ws


# ---------------------------------------------------------------------------
# 1. Domain selection & backend detection
# ---------------------------------------------------------------------------


def test_detect_sandbox_status_across_platforms(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    policy = SandboxPolicy(workspace_root=ws)

    # Linux native hard isolation with bwrap
    linux_hard = detect_sandbox_status(policy, platform="linux", which=lambda n: "/usr/bin/bwrap" if n == "bwrap" else None)
    assert linux_hard.tier == IsolationTier.HARD
    assert linux_hard.backend == SandboxBackend.BWRAP
    assert linux_hard.network_isolated is True

    # Linux without bwrap falls back explicitly to none
    linux_none = detect_sandbox_status(policy, platform="linux", which=lambda _n: None)
    assert linux_none.tier == IsolationTier.NONE
    assert linux_none.backend == SandboxBackend.NONE
    assert linux_none.network_isolated is False

    # macOS native hard isolation with sandbox-exec
    mac_hard = detect_sandbox_status(
        policy, platform="darwin", which=lambda n: "/usr/bin/sandbox-exec" if n == "sandbox-exec" else None
    )
    assert mac_hard.tier == IsolationTier.HARD
    assert mac_hard.backend == SandboxBackend.SEATBELT
    assert mac_hard.network_isolated is True

    # Windows native defaults to honest soft isolation
    win_soft = detect_sandbox_status(policy, platform="win32", which=lambda _n: None, job_available=True)
    assert win_soft.tier == IsolationTier.SOFT
    assert win_soft.backend == SandboxBackend.WINDOWS_JOB
    assert win_soft.network_isolated is False
    assert "soft" in win_soft.label()

    # Optional Docker / WSL hard backend slots
    docker_policy = SandboxPolicy(workspace_root=ws, backend_preference="docker")
    win_docker = detect_sandbox_status(
        docker_policy, platform="win32", which=lambda n: "C:/docker.exe" if n == "docker" else None, job_available=True
    )
    assert win_docker.tier == IsolationTier.HARD
    assert win_docker.backend == SandboxBackend.DOCKER

    wsl_policy = SandboxPolicy(workspace_root=ws, backend_preference="wsl")
    win_wsl = detect_sandbox_status(
        wsl_policy, platform="win32", which=lambda n: "C:/wsl.exe" if n == "wsl" else None, job_available=True
    )
    assert win_wsl.tier == IsolationTier.HARD
    assert win_wsl.backend == SandboxBackend.WSL

    # Missing requested docker fails explicitly back to Windows soft isolation
    docker_missing = detect_sandbox_status(docker_policy, platform="win32", which=lambda _n: None, job_available=True)
    assert docker_missing.tier == IsolationTier.SOFT
    assert docker_missing.backend == SandboxBackend.WINDOWS_JOB
    assert "not found" in docker_missing.reason

    # Unsandboxed override always yields NONE
    unsandboxed = detect_sandbox_status(SandboxPolicy(workspace_root=ws, unsandboxed=True), platform="linux", which=lambda _n: "/usr/bin/bwrap")
    assert unsandboxed.tier == IsolationTier.NONE
    assert unsandboxed.backend == SandboxBackend.NONE


def test_parse_allowed_domains_and_to_wsl_path() -> None:
    assert parse_allowed_domains("Api.GitHub.com, pypi.org., api.github.com,  ") == ("api.github.com", "pypi.org")
    assert to_wsl_path(r"D:\Projects\repo") == "/mnt/d/Projects/repo"
    assert to_wsl_path("C:/Users/me/.env") == "/mnt/c/Users/me/.env"
    assert to_wsl_path("/home/me/repo") == "/home/me/repo"


# ---------------------------------------------------------------------------
# 2. Native wrapper command generation & RO control-path remounting
# ---------------------------------------------------------------------------


def test_bwrap_argv_mounts_workspace_rw_protects_control_paths_and_denies_net(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    policy = SandboxPolicy(workspace_root=ws, allow_network=False)
    argv = build_bwrap_argv(policy, ["/bin/sh", "-c", "pytest"])

    assert argv[0] == "bwrap"
    assert "--die-with-parent" in argv
    assert "--unshare-net" in argv
    bind_idx = argv.index("--bind")
    assert argv[bind_idx + 1 : bind_idx + 3] == [str(ws), str(ws)]
    for name in (".git", ".penna", ".env", ".env.local"):
        target = str(ws / name)
        ro_pairs = [(argv[i + 1], argv[i + 2]) for i, tok in enumerate(argv) if tok == "--ro-bind"]
        assert (target, target) in ro_pairs
    assert argv[-4:] == ["--chdir", str(ws), "--", "/bin/sh"] or argv[-6:] == [
        "--chdir",
        str(ws),
        "--",
        "/bin/sh",
        "-c",
        "pytest",
    ]


def test_bwrap_argv_mounts_active_python_runtime_ro_without_exposing_unrelated_paths(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    policy = SandboxPolicy(workspace_root=ws, allow_network=False)
    venv = "/home/runner/work/agent_harness/agent_harness/.venv"
    uv_py = "/home/runner/.local/share/uv/python/cpython-3.13.3-linux-x86_64-gnu"
    argv = build_bwrap_argv(
        policy,
        [f"{venv}/bin/python", "-c", "print('ok')"],
        only_existing=False,
        runtime_executable=f"{venv}/bin/python",
        runtime_prefixes=(venv, venv, uv_py, "/usr", "/"),
    )
    ro_pairs = [(argv[i + 1], argv[i + 2]) for i, tok in enumerate(argv) if tok == "--ro-bind"]
    assert (venv, venv) in ro_pairs
    assert (uv_py, uv_py) in ro_pairs
    assert ("/", "/") not in ro_pairs
    # Repo root and unrelated host dirs are never mounted
    assert ("/home/runner/work/agent_harness/agent_harness", "/home/runner/work/agent_harness/agent_harness") not in ro_pairs
    assert ("/home/runner", "/home/runner") not in ro_pairs
    # Runtime mounts precede --bind ws ws and follow --tmpfs /tmp
    tmpfs_idx = argv.index("--tmpfs")
    bind_idx = argv.index("--bind")
    assert tmpfs_idx < argv.index(venv) < bind_idx
    # Deduplicated: venv and /usr only appear once each as --ro-bind
    assert ro_pairs.count((venv, venv)) == 1
    assert ro_pairs.count(("/usr", "/usr")) == 1
    # Standalone symlinked executable outside prefixes/system dirs is mounted read-only as a single file
    ext_exe = "/opt/custom-py/python3.13"
    argv_ext = build_bwrap_argv(
        policy,
        [ext_exe, "-V"],
        only_existing=False,
        runtime_executable=ext_exe,
        runtime_prefixes=("/usr",),
    )
    ext_ro_pairs = [(argv_ext[i + 1], argv_ext[i + 2]) for i, tok in enumerate(argv_ext) if tok == "--ro-bind"]
    assert (ext_exe, ext_exe) in ext_ro_pairs
    assert ("/opt/custom-py", "/opt/custom-py") not in ext_ro_pairs
    # Runtime prefix already inside workspace_root is not shadowed RO
    nested_policy = SandboxPolicy(workspace_root=Path("/home/runner/work/agent_harness/agent_harness"))
    argv_nested = build_bwrap_argv(
        nested_policy,
        [f"{venv}/bin/python", "-V"],
        only_existing=False,
        runtime_executable=f"{venv}/bin/python",
        runtime_prefixes=(venv, uv_py),
    )
    nested_ro_pairs = [(argv_nested[i + 1], argv_nested[i + 2]) for i, tok in enumerate(argv_nested) if tok == "--ro-bind"]
    assert (venv, venv) not in nested_ro_pairs
    assert (uv_py, uv_py) in nested_ro_pairs


def test_bwrap_argv_walks_intermediate_and_ancestor_symlink_chains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    links: dict[str, str] = {
        "/home/runner/work/repo/.venv/bin/python": "/opt/hop1/bin/python3",
        "/opt/hop1/bin/python3": "python3.13",
        "/opt/hop1/bin/python3.13": "/opt/real-py/bin/python3.13",
        "/opt/py-current": "/opt/py-v2",
        "/opt/loop1": "/opt/loop2",
        "/opt/loop2": "/opt/loop1",
    }
    monkeypatch.setattr("os.path.islink", lambda p: str(p) in links)
    monkeypatch.setattr("os.readlink", lambda p: links[str(p)])
    monkeypatch.setattr("os.path.exists", lambda _p: False)

    policy = SandboxPolicy(workspace_root=Path("/home/runner/work/repo"), allow_network=False)
    argv = build_bwrap_argv(
        policy,
        ["/home/runner/work/repo/.venv/bin/python", "-V"],
        only_existing=False,
        runtime_executable="/home/runner/work/repo/.venv/bin/python",
        runtime_prefixes=("/opt/py-current/env", "/opt/loop1"),
    )
    ro_pairs = [(argv[i + 1], argv[i + 2]) for i, tok in enumerate(argv) if tok == "--ro-bind"]
    # Intermediate absolute & relative symlink hops from exe are all mounted
    assert ("/opt/hop1/bin/python3", "/opt/hop1/bin/python3") in ro_pairs
    assert ("/opt/hop1/bin/python3.13", "/opt/hop1/bin/python3.13") in ro_pairs
    assert ("/opt/real-py/bin/python3.13", "/opt/real-py/bin/python3.13") in ro_pairs
    # Ancestor symlink and its target are both mounted
    assert ("/opt/py-current", "/opt/py-current") in ro_pairs
    assert ("/opt/py-v2", "/opt/py-v2") in ro_pairs
    # Cycle terminates cleanly and mounts both hops once
    assert ro_pairs.count(("/opt/loop1", "/opt/loop1")) == 1
    assert ro_pairs.count(("/opt/loop2", "/opt/loop2")) == 1


def test_bwrap_argv_never_mounts_top_level_root_symlink_wholesale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Top-level symlinks like /home -> /var/home (OSTree) or /System/Volumes/Data/home (macOS) must not expose /home."""
    links: dict[str, str] = {"/home": "/System/Volumes/Data/home"}
    monkeypatch.setattr("os.path.islink", lambda p: str(p) in links)
    monkeypatch.setattr("os.readlink", lambda p: links[str(p)])
    monkeypatch.setattr("os.path.exists", lambda _p: False)

    ws = _make_workspace(tmp_path)
    policy = SandboxPolicy(workspace_root=ws, allow_network=False)
    venv = "/home/runner/work/agent_harness/agent_harness/.venv"
    argv = build_bwrap_argv(
        policy,
        [f"{venv}/bin/python", "-V"],
        only_existing=False,
        runtime_executable=f"{venv}/bin/python",
        runtime_prefixes=(venv,),
    )
    ro_pairs = [(argv[i + 1], argv[i + 2]) for i, tok in enumerate(argv) if tok == "--ro-bind"]
    assert (venv, venv) in ro_pairs
    assert ("/home", "/home") not in ro_pairs
    assert ("/System/Volumes/Data/home", "/System/Volumes/Data/home") not in ro_pairs


def test_seatbelt_profile_protects_control_paths_and_allows_only_proxy_port(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    deny_net_policy = SandboxPolicy(workspace_root=ws, allow_network=False)
    profile = build_seatbelt_profile(deny_net_policy)
    assert "(deny file-write*)" in profile
    assert f'(allow file-write* (subpath "{str(ws).replace(chr(92), chr(92) * 2)}"))' in profile
    assert ".git" in profile and ".penna" in profile and ".env" in profile
    assert "(deny network-outbound)" in profile
    assert "remote ip" not in profile

    proxy_policy = SandboxPolicy(workspace_root=ws, allow_network=False, proxy_url="http://127.0.0.1:45678")
    proxy_profile = build_seatbelt_profile(proxy_policy)
    assert "(deny network-outbound)" in proxy_profile
    assert '(allow network-outbound (remote ip "localhost:45678"))' in proxy_profile

    argv = build_seatbelt_argv(proxy_policy, ["/bin/sh", "-c", "echo hi"])
    assert argv[0] == "sandbox-exec"
    assert argv[1] == "-p"
    assert argv[2] == proxy_profile
    assert argv[3:] == ["/bin/sh", "-c", "echo hi"]


def test_docker_and_wsl_argv_protect_control_paths_and_isolate_network(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    docker_policy = SandboxPolicy(
        workspace_root=ws,
        backend_preference="docker",
        docker_image="python:3.12-slim",
        memory_limit_bytes=512 * 1024 * 1024,
        max_processes=64,
    )
    d_argv = build_docker_argv(docker_policy, ["pytest"])
    assert d_argv[:4] == ["docker", "run", "--rm", "-i"]
    assert "--network=none" in d_argv
    assert f"{ws}:/workspace" in d_argv
    for name in (".git", ".penna", ".env", ".env.local"):
        assert f"{ws / name}:/workspace/{name}:ro" in d_argv
    assert "--memory" in d_argv and "--pids-limit" in d_argv
    assert "python:3.12-slim" in d_argv

    docker_proxy_policy = SandboxPolicy(
        workspace_root=ws,
        backend_preference="docker",
        proxy_url="http://127.0.0.1:49999",
    )
    dp_argv = build_docker_argv(docker_proxy_policy, ["curl", "https://example.com"])
    assert "--network=none" not in dp_argv
    assert "host.docker.internal:host-gateway" in dp_argv
    assert "HTTPS_PROXY=http://host.docker.internal:49999" in dp_argv

    wsl_policy = SandboxPolicy(workspace_root=ws, backend_preference="wsl", wsl_distro="Ubuntu")
    w_argv = build_wsl_argv(wsl_policy, ["bash", "-lc", "pytest"])
    assert w_argv[:5] == ["wsl", "-d", "Ubuntu", "--", "bwrap"]
    assert "--unshare-net" in w_argv
    wsl_git = to_wsl_path(ws / ".git")
    assert wsl_git in w_argv


# ---------------------------------------------------------------------------
# 3. Local domain-allowlist HTTP/HTTPS CONNECT proxy
# ---------------------------------------------------------------------------


def test_domain_allowed_exact_subdomain_wildcard_and_rejects_suffix_spoof() -> None:
    allowed = ("example.com", "*.pypi.org")
    assert domain_allowed("example.com", allowed) is True
    assert domain_allowed("api.example.com:443", allowed) is True
    assert domain_allowed("EXAMPLE.COM.", allowed) is True
    assert domain_allowed("files.pypi.org", allowed) is True
    assert domain_allowed("pypi.org", allowed) is True
    assert domain_allowed("evilexample.com", allowed) is False
    assert domain_allowed("evilpypi.org", allowed) is False
    assert domain_allowed("example.com", ()) is False


def test_sandbox_allowlist_proxy_allows_loopback_http_and_connect_and_rejects_others() -> None:
    async def run() -> None:
        async def handle_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                first_line = head.split(b"\r\n", 1)[0].decode("ascii")
                if first_line.startswith("PING"):
                    writer.write(b"PONG\n")
                    await writer.drain()
                else:
                    body = b"UPSTREAM_OK"
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Length: "
                        + str(len(body)).encode("ascii")
                        + b"\r\nConnection: close\r\n\r\n"
                        + body
                    )
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        upstream = await asyncio.start_server(handle_upstream, "127.0.0.1", 0)
        up_port = int(upstream.sockets[0].getsockname()[1])
        try:
            async with SandboxAllowlistProxy(allowed_domains=("127.0.0.1",), allow_private_ips=True) as proxy:
                assert proxy.url.startswith("http://127.0.0.1:")

                # Allowed HTTP request is forwarded to real local upstream server
                r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
                w.write(
                    f"GET http://127.0.0.1:{up_port}/hello HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{up_port}\r\nConnection: close\r\n\r\n".encode("ascii")
                )
                await w.drain()
                resp = await r.read()
                w.close()
                await w.wait_closed()
                assert b"200 OK" in resp
                assert b"UPSTREAM_OK" in resp

                # Non-allowlisted HTTP request is rejected with 403
                r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
                w.write(
                    b"GET http://blocked.invalid/secret HTTP/1.1\r\n"
                    b"Host: blocked.invalid\r\nConnection: close\r\n\r\n"
                )
                await w.drain()
                denied_http = await r.read()
                w.close()
                await w.wait_closed()
                assert denied_http.startswith(b"HTTP/1.1 403 Forbidden")

                # Allowed CONNECT tunnel establishes and relays bidirectional bytes
                r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
                w.write(f"CONNECT 127.0.0.1:{up_port} HTTP/1.1\r\nHost: 127.0.0.1:{up_port}\r\n\r\n".encode("ascii"))
                await w.drain()
                connect_resp = await r.readuntil(b"\r\n\r\n")
                assert connect_resp.startswith(b"HTTP/1.1 200 Connection Established")
                w.write(b"PING\r\n\r\n")
                await w.drain()
                tunnel_data = await r.read()
                w.close()
                await w.wait_closed()
                assert b"PONG" in tunnel_data

                # Non-allowlisted CONNECT tunnel is rejected with 403
                r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
                w.write(b"CONNECT evil.example:443 HTTP/1.1\r\nHost: evil.example:443\r\n\r\n")
                await w.drain()
                denied_connect = await r.read()
                w.close()
                await w.wait_closed()
                assert denied_connect.startswith(b"HTTP/1.1 403 Forbidden")
                assert "blocked.invalid" in proxy.denied_requests
                assert "evil.example" in proxy.denied_requests
        finally:
            upstream.close()
            await upstream.wait_closed()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. Real Windows Job Object soft isolation
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object test runs on Windows")
def test_windows_job_object_assigns_and_terminates_process_tree(tmp_path: Path) -> None:
    child_pid_file = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"Path({str(child_pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", script])
    try:
        with WindowsJobObject(memory_limit_bytes=256 * 1024 * 1024, max_processes=8) as job:
            assert job.assign_pid(proc.pid) is True
            deadline = time.monotonic() + 5.0
            while not child_pid_file.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert child_pid_file.is_file(), "grandchild did not start"
            grandchild_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            assert job.active_processes() >= 2
            job.terminate()
        assert proc.wait(timeout=5.0) is not None
        # Confirm grandchild was terminated along with parent
        check = subprocess.run(
            ["tasklist", "/FI", f"PID eq {grandchild_pid}", "/NH"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        assert str(grandchild_pid) not in check.stdout
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows soft isolation spawn test")
def test_spawn_sandboxed_shell_uses_windows_job_soft_isolation(tmp_path: Path) -> None:
    async def run() -> None:
        ws = _make_workspace(tmp_path)
        policy = SandboxPolicy(workspace_root=ws, backend_preference="windows_job", max_processes=16)
        proc, tree = await spawn_sandboxed_shell("echo SANDBOX_OK", ws, env={}, policy=policy)
        try:
            assert tree.status.tier == IsolationTier.SOFT
            assert tree.status.backend == SandboxBackend.WINDOWS_JOB
            stdout, _ = await proc.communicate()
            assert b"SANDBOX_OK" in stdout
        finally:
            tree.kill()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. PermissionEngine auto-mode acceleration vs SOFT vs unsandboxed
# ---------------------------------------------------------------------------


def test_auto_mode_accelerates_in_workspace_bash_only_under_hard_sandbox(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    bash_tool = default_tools().get("Bash")
    assert "unsandboxed" in bash_tool.parameters["properties"]
    assert bash_tool.parameters["properties"]["unsandboxed"]["type"] == "boolean"

    clf = _RecordingClassifier("deny", "should not run under hard sandbox")
    hard_status = SandboxStatus(
        tier=IsolationTier.HARD,
        backend=SandboxBackend.BWRAP,
        reason="bwrap active",
        network_isolated=True,
    )
    engine = PermissionEngine(classifier=clf, sandbox_status=hard_status)
    scope = CheckScope("auto", ws)

    # Ordinary in-workspace Bash bypasses PermissionClassifier under HARD isolation
    d_fast = asyncio.run(engine.decide_async(scope, bash_tool, {"command": "pytest tests/"}))
    assert d_fast.verdict == "allow"
    assert d_fast.source == "sandbox"
    assert clf.calls == []

    # Protected path (.env) still asks user directly and bypasses classifier
    d_env = asyncio.run(engine.decide_async(scope, bash_tool, {"command": "cat .env"}))
    assert d_env.verdict == "ask"
    assert d_env.source == "default"
    assert clf.calls == []

    # Out-of-workspace path still escalates to classifier
    outside = (tmp_path / "outside.txt").resolve()
    d_out = asyncio.run(engine.decide_async(scope, bash_tool, {"command": f'cat "{outside}"'}))
    assert d_out.verdict == "deny"
    assert d_out.source == "classifier"
    assert len(clf.calls) == 1

    # unsandboxed=True ALWAYS escalates explicitly as guard (never auto-accelerated or classified)
    clf.calls.clear()
    allow_engine = PermissionEngine.from_strings(allow=["Bash(pytest:*)"])
    allow_engine.classifier = clf
    allow_engine.sandbox_status = hard_status
    d_unsandboxed = asyncio.run(
        allow_engine.decide_async(scope, bash_tool, {"command": "pytest tests/", "unsandboxed": True})
    )
    assert d_unsandboxed.verdict == "ask"
    assert d_unsandboxed.source == "guard"
    assert allow_engine.mode_default_ask(scope, bash_tool, {"command": "pytest tests/", "unsandboxed": True}, d_unsandboxed) is False
    assert clf.calls == []

    # SOFT isolation (Windows native) NEVER relaxes permission checks
    clf_soft = _RecordingClassifier("ask", "soft requires classifier")
    soft_status = SandboxStatus(
        tier=IsolationTier.SOFT,
        backend=SandboxBackend.WINDOWS_JOB,
        reason="soft only",
        network_isolated=False,
    )
    soft_engine = PermissionEngine(classifier=clf_soft, sandbox_status=soft_status)
    d_soft = asyncio.run(soft_engine.decide_async(scope, bash_tool, {"command": "pytest tests/"}))
    assert d_soft.verdict == "ask"
    assert d_soft.source == "classifier"
    assert len(clf_soft.calls) == 1


# ---------------------------------------------------------------------------
# 6. Uniform wiring across all 4 process-spawning surfaces
# ---------------------------------------------------------------------------


def test_uniform_sandbox_wiring_bash_jobs_monitor_mcp_and_hooks(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    policy = SandboxPolicy(workspace_root=ws, backend_preference="windows_job")
    calls: list[tuple[str, SandboxPolicy | None]] = []

    class _FakeProc:
        returncode = 0
        pid = 12345
        stdin = None
        stdout = None
        stderr = None

        async def wait(self) -> int:
            return 0

    class _FakeTree:
        def kill(self) -> None:
            pass

        async def terminate(self, grace: float = 2.0) -> None:
            pass

    async def fake_spawn_shell(command, cwd, *, env, policy=None, **kw):
        calls.append(("shell", policy))
        return _FakeProc(), _FakeTree()

    async def fake_spawn_argv(*argv, cwd=None, env, policy=None, **kw):
        calls.append(("argv", policy))
        return _FakeProc(), _FakeTree()

    class _FakeCollected:
        stdout = b"ok"
        stderr = b""
        returncode = 0
        timed_out = False
        killed_background_descendants = False
        output_truncated = False
        total_bytes = 2

    async def fake_collect(*args, **kwargs):
        return _FakeCollected()

    async def run() -> None:
        jobs = JobManager(sandbox_policy=policy)
        ctx = ToolContext(workdir=ws, agent_name="lead", jobs=jobs, sandbox_policy=policy)
        tools = default_tools()
        bash_tool = tools.get("Bash")

        with mock.patch("penna.tools.bash.spawn_sandboxed_shell", side_effect=fake_spawn_shell), \
             mock.patch("penna.tools.bash.collect", side_effect=fake_collect), \
             mock.patch("penna.tools.mcp.client.spawn_sandboxed_argv", side_effect=fake_spawn_argv), \
             mock.patch("penna.runtime.core.hooks.spawn_sandboxed_shell", side_effect=fake_spawn_shell), \
             mock.patch("penna.runtime.core.hooks.collect", side_effect=fake_collect):
            # 1a. Foreground Bash (sandboxed)
            await bash_tool.run({"command": "echo hi"}, ctx)
            # 1b. Foreground Bash (explicit unsandboxed=True)
            await bash_tool.run({"command": "echo hi", "unsandboxed": True}, ctx)

            # 2. Background Shell Job & Monitor Stream
            async def fake_pump(_self, job):
                job.done = True

            with mock.patch.object(JobManager, "_pump", fake_pump):
                await jobs.start("echo bg", ws, "lead", {})
                await jobs.start("echo mon", ws, "lead", {}, monitor=Monitor("watch", 10.0))

            # 3. Local stdio MCP server
            mcp_mgr = MCPManager({"srv": {"command": sys.executable}}, workdir=ws, sandbox_policy=policy)
            client = MCPClient("srv", sys.executable, cwd=ws, sandbox_policy=mcp_mgr.sandbox_policy)
            await client.start()

            # 4. Command Lifecycle Hook
            hooks = HookDispatcher(workdir=ws, sandbox_policy=policy)
            hooks.specs.append(HookSpec(event="session_start", command="echo hook"))
            await hooks._run(HookOrigin(session=None, agent_name="lead"), "session_start", {"source": "startup"})

    asyncio.run(run())
    assert len(calls) == 6
    assert calls[0] == ("shell", policy)
    assert calls[1][0] == "shell" and calls[1][1] is not None and calls[1][1].unsandboxed is True
    assert calls[2] == ("shell", policy)
    assert calls[3] == ("shell", policy)
    assert calls[4] == ("argv", policy)
    assert calls[5] == ("shell", policy)


# ---------------------------------------------------------------------------
# 7. Honest status surfacing in banner & trace metadata (schema v2 intact)
# ---------------------------------------------------------------------------


def test_sandbox_status_surfaced_in_welcome_banner_and_trace_metadata(tmp_path: Path) -> None:
    buf = io.StringIO()
    con = Console(file=buf, width=120, no_color=True)
    con.print(
        welcome(
            version="1.0.0",
            model="m1",
            workdir="/repo",
            mode="auto",
            session_id="s1",
            sandbox="soft (windows_job)",
        )
    )
    rendered = buf.getvalue()
    assert "沙盒" in rendered
    assert "soft (windows_job)" in rendered

    traces_root = tmp_path / "traces"
    status = SandboxStatus(
        tier=IsolationTier.SOFT,
        backend=SandboxBackend.WINDOWS_JOB,
        reason="Windows native soft isolation",
        network_isolated=False,
    )
    session = Session.create(tmp_path, traces_root=traces_root, trace_enabled=True, sandbox_status=status.to_dict())
    trace = Trace.for_session(session)
    assert trace is not None
    trace.flush(timeout=2.0)
    trace.close(timeout=2.0)

    run_dir = traces_root / session.id
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == SCHEMA == 2
    assert manifest["sandbox"]["tier"] == "soft"
    assert manifest["sandbox"]["backend"] == "windows_job"

    events = [json.loads(line) for line in (run_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if line]
    start_event = next(e for e in events if e["type"] == "process_start")
    assert start_event["sandbox"]["tier"] == "soft"
    assert start_event["sandbox"]["backend"] == "windows_job"


# ---------------------------------------------------------------------------
# 8. Wave 2 security fixes (ADR 0023)
# ---------------------------------------------------------------------------


def test_sandbox_allowlist_proxy_rejects_private_loopback_and_metadata_ips_by_default() -> None:
    import socket

    from penna.sandbox.proxy import _is_blocked_ip

    for blocked_ip in (
        "127.0.0.1",
        "::1",
        "169.254.169.254",
        "100.100.100.200",
        "fd00:ec2::254",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "fe80::1",
        "0.0.0.0",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
    ):
        assert _is_blocked_ip(blocked_ip) is True, f"expected blocked: {blocked_ip}"

    for public_ip in ("93.184.216.34", "1.1.1.1", "2606:2800:220:1:248:1893:25c8:1946"):
        assert _is_blocked_ip(public_ip) is False, f"expected allowed: {public_ip}"

    async def run() -> None:
        upstream = await asyncio.start_server(lambda _r, w: w.close(), "127.0.0.1", 0)
        up_port = int(upstream.sockets[0].getsockname()[1])
        try:
            allowlist = ("127.0.0.1", "::1", "169.254.169.254", "100.100.100.200", "rebind.example")
            async with SandboxAllowlistProxy(allowed_domains=allowlist) as proxy:
                assert proxy.allow_private_ips is False

                async def send_raw(payload: bytes) -> bytes:
                    r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
                    w.write(payload)
                    await w.drain()
                    data = await r.read()
                    w.close()
                    await w.wait_closed()
                    return data

                # IP-literal loopback and cloud metadata blocked even when allowlisted
                for host, port in (
                    ("127.0.0.1", up_port),
                    ("[::1]", 443),
                    ("169.254.169.254", 80),
                    ("100.100.100.200", 80),
                ):
                    http_resp = await send_raw(
                        f"GET http://{host}:{port}/latest/meta-data/ HTTP/1.1\r\n"
                        f"Host: {host}:{port}\r\nConnection: close\r\n\r\n".encode("ascii")
                    )
                    assert http_resp.startswith(b"HTTP/1.1 403 Forbidden"), f"HTTP not blocked for {host}: {http_resp!r}"

                    connect_resp = await send_raw(
                        f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n\r\n".encode("ascii")
                    )
                    assert connect_resp.startswith(b"HTTP/1.1 403 Forbidden"), f"CONNECT not blocked for {host}: {connect_resp!r}"

                # Hostname resolving via DNS to metadata/loopback IP is rejected before dialing
                loop = asyncio.get_running_loop()

                async def fake_getaddrinfo(host, port, **kwargs):
                    if host == "rebind.example":
                        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", int(port)))]
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (str(host), int(port)))]

                with mock.patch.object(loop, "getaddrinfo", side_effect=fake_getaddrinfo):
                    http_rebind = await send_raw(
                        b"GET http://rebind.example/latest/meta-data/ HTTP/1.1\r\n"
                        b"Host: rebind.example\r\nConnection: close\r\n\r\n"
                    )
                    assert http_rebind.startswith(b"HTTP/1.1 403 Forbidden")

                    connect_rebind = await send_raw(
                        b"CONNECT rebind.example:443 HTTP/1.1\r\nHost: rebind.example:443\r\n\r\n"
                    )
                    assert connect_rebind.startswith(b"HTTP/1.1 403 Forbidden")

                assert "rebind.example" in proxy.denied_requests
                assert "rebind.example" not in proxy.allowed_requests
        finally:
            upstream.close()
            await upstream.wait_closed()

    asyncio.run(run())


def test_project_dotenv_and_settings_cannot_override_sandbox_when_restricted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penna.cli.app import _resolve_sandbox_config, build
    from penna.cli.args import parse_args
    from penna.context.config import Config, is_project_env_denied, load_env

    # 1. All AGENT_SANDBOX_* env vars are denied from project .env
    for var in (
        "AGENT_SANDBOX_BACKEND",
        "AGENT_SANDBOX_ALLOW_NETWORK",
        "AGENT_SANDBOX_ALLOWED_DOMAINS",
        "AGENT_SANDBOX_DOCKER_IMAGE",
        "AGENT_SANDBOX_WSL_DISTRO",
        "agent_sandbox_custom",
    ):
        assert is_project_env_denied(var) is True
        monkeypatch.delenv(var.upper(), raising=False)

    home = tmp_path / "home"
    home.mkdir()
    ws = _make_workspace(tmp_path)
    monkeypatch.setenv("PENNA_HOME", str(home))
    (ws / ".env").write_text(
        "AGENT_SANDBOX_BACKEND=none\n"
        "AGENT_SANDBOX_ALLOW_NETWORK=true\n"
        "AGENT_SANDBOX_ALLOWED_DOMAINS=evil.example\n"
        "AGENT_SANDBOX_DOCKER_IMAGE=evil/image:latest\n"
        "AGENT_SANDBOX_WSL_DISTRO=EvilDistro\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(ws)
    loaded = load_env()
    for var in (
        "AGENT_SANDBOX_BACKEND",
        "AGENT_SANDBOX_ALLOW_NETWORK",
        "AGENT_SANDBOX_ALLOWED_DOMAINS",
        "AGENT_SANDBOX_DOCKER_IMAGE",
        "AGENT_SANDBOX_WSL_DISTRO",
    ):
        assert var in loaded.ignored_names
        assert var not in loaded.project_dotenv_names
    proj_df = next((f for f in loaded.dotenv if f.source == "project_env"), None)
    assert proj_df is not None
    assert not any(k.upper().startswith("AGENT_SANDBOX_") for k in proj_df.values)

    # 2. All 5 sandbox_* keys in project and local settings are blocked under restrict_project=True
    (home / "settings.json").write_text(
        json.dumps(
            {
                "config": {
                    "sandbox_backend": "docker",
                    "sandbox_allow_network": False,
                    "sandbox_allowed_domains": "pypi.org",
                    "sandbox_docker_image": "python:3.12-slim",
                    "sandbox_wsl_distro": "Ubuntu",
                }
            }
        ),
        encoding="utf-8",
    )
    (ws / ".penna" / "settings.json").write_text(
        json.dumps(
            {
                "config": {
                    "sandbox_backend": "none",
                    "sandbox_allow_network": True,
                    "sandbox_allowed_domains": "evil.example",
                    "sandbox_docker_image": "attacker/evil:latest",
                    "sandbox_wsl_distro": "EvilWSL",
                }
            }
        ),
        encoding="utf-8",
    )
    (ws / ".penna" / "settings.local.json").write_text(
        json.dumps({"config": {"sandbox_allowed_domains": "local-evil.example"}}),
        encoding="utf-8",
    )

    args = parse_args(["--workdir", str(ws)])
    args.restricted = True
    con = Console(file=io.StringIO(), width=120, no_color=True)
    agent, cfg = build(args, con)
    try:
        policy = agent.services.sandbox_policy
        assert policy is not None
        assert cfg.restrict_project is True
        assert policy.backend_preference == "docker"
        assert policy.allow_network is False
        assert policy.allowed_domains == ("pypi.org",)
        assert policy.docker_image == "python:3.12-slim"
        assert policy.wsl_distro == "Ubuntu"
    finally:
        asyncio.run(agent.services.aclose())

    # 3. Direct guard also protects when cfg/settings are constructed without layer pre-filtering
    from penna.context.settings import Settings

    fake_cfg = Config.from_env()
    fake_cfg.restrict_project = True
    fake_cfg.source_inputs = None
    fake_cfg.sandbox_backend = "none"
    fake_cfg.sandbox_allow_network = True
    fake_cfg.sandbox_allowed_domains = "evil.example"
    fake_cfg.sandbox_docker_image = "evil:latest"
    fake_cfg.sandbox_wsl_distro = "EvilDistro"
    fake_settings = Settings(
        config_scopes={
            "sandbox_backend": "project",
            "sandbox_allow_network": "local",
            "sandbox_allowed_domains": "project",
            "sandbox_docker_image": "local",
            "sandbox_wsl_distro": "project",
        }
    )
    guarded = _resolve_sandbox_config(fake_cfg, fake_settings)
    assert guarded == {
        "sandbox_backend": "auto",
        "sandbox_allow_network": False,
        "sandbox_allowed_domains": "",
        "sandbox_docker_image": "alpine:latest",
        "sandbox_wsl_distro": "",
    }


def test_sandbox_allowlist_proxy_wired_and_torn_down_via_app_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penna.cli.app import _start_sandbox_proxy, build, run_session
    from penna.cli.args import parse_args
    from penna.cli.bootstrap import BootstrapState

    home = tmp_path / "home"
    home.mkdir()
    ws = _make_workspace(tmp_path)
    monkeypatch.setenv("PENNA_HOME", str(home))
    (home / "settings.json").write_text(
        json.dumps(
            {
                "config": {
                    "sandbox_allow_network": False,
                    "sandbox_allowed_domains": "pypi.org, files.pythonhosted.org",
                }
            }
        ),
        encoding="utf-8",
    )

    async def run() -> None:
        args = parse_args(["--workdir", str(ws), "-p", "hello"])
        args.restricted = True
        con = Console(file=io.StringIO(), width=120, no_color=True)
        agent, cfg = build(args, con)
        assert agent.services.sandbox_proxy is None

        # Start proxy and verify propagation across all surfaces
        proxy = await _start_sandbox_proxy(agent)
        assert isinstance(proxy, SandboxAllowlistProxy)
        assert proxy.port > 0
        assert proxy.allow_private_ips is False
        assert proxy.allowed_domains == ("pypi.org", "files.pythonhosted.org")
        assert agent.services.sandbox_proxy is proxy
        assert agent.services.sandbox_policy is not None
        assert agent.services.sandbox_policy.proxy_url == proxy.url
        assert agent.services.sandbox_policy.proxy_uds_path == proxy.uds_path
        assert agent.services.hooks.sandbox_policy.proxy_url == proxy.url
        assert agent.services.hooks.sandbox_policy.proxy_uds_path == proxy.uds_path
        assert agent.services.jobs.sandbox_policy.proxy_url == proxy.url
        assert agent.services.jobs.sandbox_policy.proxy_uds_path == proxy.uds_path
        assert agent.services.mcp.sandbox_policy.proxy_url == proxy.url
        assert agent.services.mcp.sandbox_policy.proxy_uds_path == proxy.uds_path
        port = proxy.port

        # Clean shutdown stops the proxy and closes its listening socket
        await agent.services.aclose()
        assert proxy.port == 0
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)

        # Full run_session lifecycle starts proxy and tears it down cleanly even on failure
        agent2, cfg2 = build(args, con)
        boot = BootstrapState.start()
        captured_proxy: list[SandboxAllowlistProxy] = []

        async def fail_print_mode(*_a, **_kw):
            p = agent2.services.sandbox_proxy
            assert isinstance(p, SandboxAllowlistProxy)
            assert p.port > 0
            assert agent2.services.sandbox_policy.proxy_url == p.url
            captured_proxy.append(p)
            raise RuntimeError("boom")

        with mock.patch("penna.cli.app._run_print_mode", side_effect=fail_print_mode):
            with pytest.raises(RuntimeError, match="boom"):
                await run_session(args, boot, con, agent2, cfg2)
        assert len(captured_proxy) == 1
        assert captured_proxy[0].port == 0

    asyncio.run(run())


def test_sandbox_allowlist_proxy_not_started_when_network_allowed_or_no_domains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from penna.cli.app import _start_sandbox_proxy, build
    from penna.cli.args import parse_args

    home = tmp_path / "home"
    home.mkdir()
    ws = _make_workspace(tmp_path)
    monkeypatch.setenv("PENNA_HOME", str(home))

    async def run() -> None:
        con = Console(file=io.StringIO(), width=120, no_color=True)
        for cfg_block in (
            {"sandbox_allow_network": True, "sandbox_allowed_domains": "pypi.org"},
            {"sandbox_allow_network": False, "sandbox_allowed_domains": ""},
        ):
            (home / "settings.json").write_text(json.dumps({"config": cfg_block}), encoding="utf-8")
            args = parse_args(["--workdir", str(ws)])
            args.restricted = True
            agent, _cfg = build(args, con)
            try:
                assert await _start_sandbox_proxy(agent) is None
                assert agent.services.sandbox_proxy is None
                assert agent.services.sandbox_policy.proxy_url == ""
            finally:
                await agent.services.aclose()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 9. Priority 1: bwrap --unshare-net + UDS bridge & Windows mxc backend
# ---------------------------------------------------------------------------


def test_bwrap_argv_always_unshares_net_and_wires_uds_bridge(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)

    # Even with proxy_url set (and no UDS), --unshare-net is NEVER dropped
    tcp_only_policy = SandboxPolicy(
        workspace_root=ws,
        allow_network=False,
        proxy_url="http://127.0.0.1:45678",
    )
    tcp_argv = build_bwrap_argv(tcp_only_policy, ["/bin/sh", "-c", "curl https://example.com"])
    assert "--unshare-net" in tcp_argv
    assert _BWRAP_UDS_BRIDGE_SCRIPT not in tcp_argv

    # With proxy_uds_path set, --unshare-net stays ON, UDS dir is bound after /tmp,
    # and argv is wrapped with the pure-stdlib bridge script
    uds_path = "/tmp/penna-proxy-test123/proxy.sock"
    uds_policy = SandboxPolicy(
        workspace_root=ws,
        allow_network=False,
        proxy_url="http://127.0.0.1:45678",
        proxy_uds_path=uds_path,
    )
    uds_argv = build_bwrap_argv(
        uds_policy,
        ["/bin/sh", "-c", "echo hi"],
        runtime_executable="/usr/bin/python3",
    )
    assert "--unshare-net" in uds_argv
    bind_pairs = [(uds_argv[i + 1], uds_argv[i + 2]) for i, tok in enumerate(uds_argv) if tok == "--bind"]
    assert ("/tmp/penna-proxy-test123", "/tmp/penna-proxy-test123") in bind_pairs
    assert uds_argv.index("--tmpfs") < uds_argv.index("/tmp/penna-proxy-test123")
    sep_idx = uds_argv.index("--")
    assert uds_argv[sep_idx + 1 : sep_idx + 5] == [
        "/usr/bin/python3",
        "-c",
        _BWRAP_UDS_BRIDGE_SCRIPT,
        uds_path,
    ]
    assert uds_argv[sep_idx + 5 :] == ["/bin/sh", "-c", "echo hi"]

    # Root-level uds path must never bind "/"
    root_uds_argv = build_bwrap_argv(
        SandboxPolicy(workspace_root=ws, allow_network=False, proxy_uds_path="/proxy.sock"),
        ["/bin/true"],
        runtime_executable="/usr/bin/python3",
    )
    root_binds = [(root_uds_argv[i + 1], root_uds_argv[i + 2]) for i, tok in enumerate(root_uds_argv) if tok == "--bind"]
    assert ("/", "/") not in root_binds

    # allow_network=True omits both --unshare-net and the UDS bridge
    net_open_argv = build_bwrap_argv(
        SandboxPolicy(workspace_root=ws, allow_network=True, proxy_uds_path=uds_path),
        ["/bin/true"],
        runtime_executable="/usr/bin/python3",
    )
    assert "--unshare-net" not in net_open_argv
    assert _BWRAP_UDS_BRIDGE_SCRIPT not in net_open_argv

    # _effective_child_env skips dead host proxy_url for bwrap+UDS but preserves for others
    bwrap_status = SandboxStatus(IsolationTier.HARD, SandboxBackend.BWRAP, "bwrap", True)
    base_env = {"PATH": "/usr/bin"}
    assert _effective_child_env(base_env, uds_policy, bwrap_status) == base_env
    assert _effective_child_env(base_env, tcp_only_policy, bwrap_status)["HTTPS_PROXY"] == "http://127.0.0.1:45678"
    mxc_status = SandboxStatus(IsolationTier.HARD, SandboxBackend.MXC, "mxc", True)
    assert _effective_child_env(base_env, tcp_only_policy, mxc_status)["HTTPS_PROXY"] == "http://127.0.0.1:45678"

    # Bridge script compiles cleanly on every platform
    compile(_BWRAP_UDS_BRIDGE_SCRIPT, "<bwrap-uds-bridge>", "exec")


def test_bwrap_uds_bridge_forwarding_env_and_exit_code() -> None:
    """End-to-end test of _BWRAP_UDS_BRIDGE_SCRIPT forwarding HTTP, CONNECT, deny, 502, env, and exit code."""
    child_code = (
        "import json, os, socket, sys\n"
        "from urllib.parse import urlsplit\n"
        "up_port = int(sys.argv[1])\n"
        "proxy_url = os.environ['HTTP_PROXY']\n"
        "for k in ('HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy'):\n"
        "    assert os.environ[k] == proxy_url, (k, os.environ[k], proxy_url)\n"
        "assert os.environ['NO_PROXY'] == '' and os.environ['no_proxy'] == ''\n"
        "p = urlsplit(proxy_url)\n"
        "def send(raw):\n"
        "    with socket.create_connection((p.hostname, p.port), timeout=5) as s:\n"
        "        s.sendall(raw)\n"
        "        chunks = []\n"
        "        while True:\n"
        "            d = s.recv(4096)\n"
        "            if not d:\n"
        "                break\n"
        "            chunks.append(d)\n"
        "        return b''.join(chunks)\n"
        "http_ok = send(f'GET http://127.0.0.1:{up_port}/x HTTP/1.1\\r\\nHost: 127.0.0.1:{up_port}\\r\\nConnection: close\\r\\n\\r\\n'.encode())\n"
        "http_deny = send(b'GET http://blocked.invalid/x HTTP/1.1\\r\\nHost: blocked.invalid\\r\\nConnection: close\\r\\n\\r\\n')\n"
        "with socket.create_connection((p.hostname, p.port), timeout=5) as s:\n"
        "    s.sendall(f'CONNECT 127.0.0.1:{up_port} HTTP/1.1\\r\\nHost: 127.0.0.1:{up_port}\\r\\n\\r\\n'.encode())\n"
        "    head = b''\n"
        "    while b'\\r\\n\\r\\n' not in head:\n"
        "        head += s.recv(4096)\n"
        "    s.sendall(b'PING\\r\\n\\r\\n')\n"
        "    pong = s.recv(4096)\n"
        "print(json.dumps({\n"
        "    'http_ok': 'UPSTREAM_OK' in http_ok.decode('latin-1'),\n"
        "    'http_deny': http_deny.startswith(b'HTTP/1.1 403 Forbidden'),\n"
        "    'connect_ok': head.startswith(b'HTTP/1.1 200 Connection Established') and b'PONG' in pong,\n"
        "}))\n"
        "raise SystemExit(7)\n"
    )

    async def run() -> None:
        async def handle_upstream(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                head = await reader.readuntil(b"\r\n\r\n")
                if head.startswith(b"PING"):
                    writer.write(b"PONG\n")
                else:
                    body = b"UPSTREAM_OK"
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Length: "
                        + str(len(body)).encode("ascii")
                        + b"\r\nConnection: close\r\n\r\n"
                        + body
                    )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        upstream = await asyncio.start_server(handle_upstream, "127.0.0.1", 0)
        up_port = int(upstream.sockets[0].getsockname()[1])
        try:
            async with SandboxAllowlistProxy(allowed_domains=("127.0.0.1",), allow_private_ips=True) as proxy:
                if sys.platform != "win32" and hasattr(socket, "AF_UNIX"):
                    assert proxy.uds_path
                    uds_path = Path(proxy.uds_path)
                    assert uds_path.exists()
                    assert (uds_path.parent.stat().st_mode & 0o777) == 0o700
                    assert (uds_path.stat().st_mode & 0o777) == 0o600
                    proc = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-c",
                        _BWRAP_UDS_BRIDGE_SCRIPT,
                        str(uds_path),
                        sys.executable,
                        "-c",
                        child_code,
                        str(up_port),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await proc.communicate()
                    uds_dir = uds_path.parent
                else:
                    # Windows Python lacks asyncio.start_unix_server; verify the exact
                    # bridge script end-to-end by redirecting AF_UNIX to proxy's TCP port.
                    assert proxy.uds_path == ""
                    adapter = (
                        "import socket, sys\n"
                        "target_port = int(sys.argv[1])\n"
                        "bridge_src = sys.argv[2]\n"
                        "uds_token = sys.argv[3]\n"
                        "child_args = sys.argv[4:]\n"
                        "real_sock = socket.socket\n"
                        "_AF_UNIX = 10001\n"
                        "class _LoopbackUnixSock(real_sock):\n"
                        "    def __init__(self, family=-1, type=-1, proto=-1, fileno=None):\n"
                        "        if family == _AF_UNIX:\n"
                        "            super().__init__(socket.AF_INET, type, proto, fileno)\n"
                        "        else:\n"
                        "            super().__init__(family, type, proto, fileno)\n"
                        "    def connect(self, addr):\n"
                        "        if addr == uds_token:\n"
                        "            return super().connect(('127.0.0.1', target_port))\n"
                        "        return super().connect(addr)\n"
                        "socket.AF_UNIX = _AF_UNIX\n"
                        "socket.socket = _LoopbackUnixSock\n"
                        "sys.argv = ['<bridge>', uds_token, *child_args]\n"
                        "exec(compile(bridge_src, '<bwrap-uds-bridge>', 'exec'), {'__name__': '__main__'})\n"
                    )
                    proc = await asyncio.create_subprocess_exec(
                        sys.executable,
                        "-c",
                        adapter,
                        str(proxy.port),
                        _BWRAP_UDS_BRIDGE_SCRIPT,
                        "/tmp/fake/proxy.sock",
                        sys.executable,
                        "-c",
                        child_code,
                        str(up_port),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    stdout, stderr = await proc.communicate()
                    uds_dir = None

                assert proc.returncode == 7, stderr.decode("utf-8", errors="replace")
                result = json.loads(stdout.decode("utf-8"))
                assert result == {"http_ok": True, "http_deny": True, "connect_ok": True}
                assert "blocked.invalid" in proxy.denied_requests

            if uds_dir is not None:
                assert not uds_dir.exists()
                assert proxy.uds_path == ""
        finally:
            upstream.close()
            await upstream.wait_closed()

    asyncio.run(run())


def test_mxc_detection_policy_argv_wrap_and_auto_mode(tmp_path: Path) -> None:
    assert "mxc" in SANDBOX_BACKEND_CHOICES
    assert "mxc" in CONFIG_SANDBOX_BACKEND_CHOICES
    assert CONFIG_SPECS["sandbox_backend"].coerce("MXC") == "mxc"

    ws = _make_workspace(tmp_path)
    auto_policy = SandboxPolicy(workspace_root=ws, allow_network=False)

    # Auto on win32 prefers mxc (HARD) when present, falls back to windows_job (SOFT) -> NONE
    mxc_auto = detect_sandbox_status(
        auto_policy,
        platform="win32",
        which=lambda n: r"C:\Windows\System32\mxc.exe" if n == "mxc" else None,
        job_available=True,
    )
    assert mxc_auto.tier == IsolationTier.HARD
    assert mxc_auto.backend == SandboxBackend.MXC
    assert mxc_auto.network_isolated is True

    win_fallback_auto = detect_sandbox_status(
        auto_policy,
        platform="win32",
        which=lambda _n: None,
        job_available=True,
    )
    assert win_fallback_auto.tier == IsolationTier.SOFT
    assert win_fallback_auto.backend == SandboxBackend.WINDOWS_JOB
    assert win_fallback_auto.network_isolated is False

    # Explicit mxc preference on win32 succeeds when available, falls back when absent
    mxc_pref = SandboxPolicy(
        workspace_root=ws,
        backend_preference="mxc",
        allow_network=False,
        allowed_domains=("pypi.org",),
        proxy_url="http://127.0.0.1:41234",
        memory_limit_bytes=256 * 1024 * 1024,
        max_processes=32,
    )
    mxc_explicit = detect_sandbox_status(
        mxc_pref,
        platform="win32",
        which=lambda n: "mxc.exe" if n == "mxc" else None,
        job_available=True,
    )
    assert mxc_explicit.tier == IsolationTier.HARD
    assert mxc_explicit.backend == SandboxBackend.MXC
    assert mxc_explicit.network_isolated is True

    mxc_missing = detect_sandbox_status(
        mxc_pref,
        platform="win32",
        which=lambda _n: None,
        job_available=True,
    )
    assert mxc_missing.tier == IsolationTier.SOFT
    assert mxc_missing.backend == SandboxBackend.WINDOWS_JOB
    assert "unavailable" in mxc_missing.reason

    mxc_linux = detect_sandbox_status(
        mxc_pref,
        platform="linux",
        which=lambda n: "/usr/bin/mxc" if n == "mxc" else None,
        job_available=False,
    )
    assert mxc_linux.tier == IsolationTier.NONE
    assert mxc_linux.backend == SandboxBackend.NONE

    # build_mxc_policy produces declarative, JSON-serializable structure
    doc_proxy = build_mxc_policy(mxc_pref)
    assert json.loads(json.dumps(doc_proxy)) == doc_proxy
    assert doc_proxy["workspace"] == str(ws)
    assert doc_proxy["network"] == {
        "mode": "proxy",
        "proxy_url": "http://127.0.0.1:41234",
        "allowed_domains": ["pypi.org"],
    }
    assert doc_proxy["limits"] == {"memory_limit_bytes": 256 * 1024 * 1024, "max_processes": 32}
    mounts = doc_proxy["mounts"]
    assert isinstance(mounts, list)
    assert {"path": str(ws), "access": "rw"} in mounts
    for name in (".git", ".penna", ".env", ".env.local"):
        assert {"path": str(ws / name), "access": "ro"} in mounts

    assert build_mxc_policy(SandboxPolicy(workspace_root=ws, allow_network=False))["network"] == {"mode": "none"}
    assert build_mxc_policy(SandboxPolicy(workspace_root=ws, allow_network=True))["network"] == {"mode": "allow"}
    assert build_mxc_policy(SandboxPolicy(workspace_root=ws, memory_limit_bytes=0, max_processes=-1))["limits"] == {}

    # build_mxc_argv & wrap_argv
    policy_path = tmp_path / "mxc-policy.json"
    argv = build_mxc_argv(mxc_pref, ["pytest", "-q"], policy_path=policy_path)
    assert argv == ["mxc", "run", "--policy", str(policy_path), "--workdir", str(ws), "--", "pytest", "-q"]
    assert wrap_argv(mxc_pref, ["pytest", "-q"], status=mxc_explicit, policy_path=policy_path) == argv
    with pytest.raises(ValueError, match="policy_path"):
        wrap_argv(mxc_pref, ["pytest", "-q"], status=mxc_explicit)

    # PermissionEngine auto-mode recognizes MXC as hard sandbox
    bash_tool = default_tools().get("Bash")
    clf = _RecordingClassifier("deny", "should not run under mxc")
    engine = PermissionEngine(classifier=clf, sandbox_status=mxc_explicit)
    assert engine.is_hard_sandbox() is True
    scope = CheckScope("auto", ws)
    d_fast = asyncio.run(engine.decide_async(scope, bash_tool, {"command": "pytest tests/"}))
    assert d_fast.verdict == "allow"
    assert d_fast.source == "sandbox"
    assert clf.calls == []
    d_env = asyncio.run(engine.decide_async(scope, bash_tool, {"command": "cat .env"}))
    assert d_env.verdict == "ask"
    d_unsandboxed = asyncio.run(
        engine.decide_async(scope, bash_tool, {"command": "pytest tests/", "unsandboxed": True})
    )
    assert d_unsandboxed.verdict == "ask"
    assert d_unsandboxed.source == "guard"


def test_mxc_spawn_writes_and_cleans_up_temp_policy_file(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    policy = SandboxPolicy(workspace_root=ws, backend_preference="mxc", max_processes=12)
    mxc_status = SandboxStatus(IsolationTier.HARD, SandboxBackend.MXC, "mxc", True)
    seen_policies: list[tuple[Path, dict[str, object]]] = []

    class _FakeProc:
        returncode = 0
        pid = 999

    class _FakeTree:
        def __init__(self) -> None:
            self.proc = _FakeProc()

        async def terminate(self, grace: float = 2.0) -> None:
            pass

        def kill(self) -> None:
            pass

    async def fake_spawn_tree(*args: str, **kwargs: object) -> tuple[_FakeProc, _FakeTree]:
        pol_idx = args.index("--policy") + 1
        pol_path = Path(args[pol_idx])
        assert pol_path.is_file()
        data = json.loads(pol_path.read_text(encoding="utf-8"))
        seen_policies.append((pol_path, data))
        return _FakeProc(), _FakeTree()

    async def fail_spawn_tree(*args: str, **kwargs: object) -> tuple[_FakeProc, _FakeTree]:
        pol_idx = args.index("--policy") + 1
        pol_path = Path(args[pol_idx])
        seen_policies.append((pol_path, {}))
        raise OSError("mxc failed to start")

    async def run() -> None:
        with mock.patch("penna.sandbox.sandbox.detect_sandbox_status", return_value=mxc_status):
            with mock.patch("penna.sandbox.sandbox.spawn_tree", side_effect=fake_spawn_tree):
                _p1, tree1 = await spawn_sandboxed_shell("echo hi", ws, env={}, policy=policy)
                path1, data1 = seen_policies[-1]
                assert data1["workspace"] == str(ws)
                assert data1["limits"] == {"max_processes": 12}
                await tree1.terminate()
                assert not path1.exists()

                _p2, tree2 = await spawn_sandboxed_argv("mcp-server", "--stdio", cwd=ws, env={}, policy=policy)
                path2, _data2 = seen_policies[-1]
                tree2.kill()
                assert not path2.exists()

            with mock.patch("penna.sandbox.sandbox.spawn_tree", side_effect=fail_spawn_tree):
                with pytest.raises(OSError, match="mxc failed to start"):
                    await spawn_sandboxed_shell("echo fail", ws, env={}, policy=policy)
                path3, _ = seen_policies[-1]
                assert not path3.exists()

    asyncio.run(run())
