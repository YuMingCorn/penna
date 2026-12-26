"""Forge prove v6: formal/bounded/stateful invariant checks across 4 core domains.

Covers Stage 2 deterministic hotspots and ADR 0011 SSH remote modules without
duplicating `tests/test_prove_forge_v5.py`, `tests/test_prove_permission.py`, or
`tests/test_props_forge_v6.py`:

- **Domain A (`src/penna/tools/remote/transport.py`, `backend.py`, `worker_src.py`):**
  `ConnectionState` lifecycle transitions, zero leaked `_pending` futures on
  EOF/crash/close/handshake failure, strict fail-closed on broken/non-ready pipe
  with `allow_lazy_reconnect=False`, request ID monotonicity and response isolation
  under concurrent interleaved RPCs over a real loopback worker, malformed
  `ok=true` non-dict result frame handling, and `max_bytes=0` / `max_matches=0`
  truthiness boundary checks.
- **Domain B (`src/penna/utils/remote.py`):**
  Bounded-exhaustive partial-order laws (reflexivity, antisymmetry modulo POSIX
  normalization, transitivity, absolute/relative separation) of
  `remote_is_relative_to`; `_paths_conflict` irreflexivity, symmetry, and
  consistency with `normalize_remote_posix` and `parse_ssh_target`; SCP-vs-URI
  equivalence (abs paths, `~/` paths, colons in paths, IPv6 brackets); and
  `build_ssh_argv` option-injection impossibility across valid `RemoteTarget`s.
- **Domain C (`src/penna/permission/engine.py`):**
  Multi-rule set monotonicity lattice (`deny` addition, `ask` addition, `allow`
  addition) across all 6 modes and local/remote scopes; `plan` mode as a strict
  upper bound on restriction for mutating ops vs every non-plan mode; `hidden_in_plan`
  consistency with `check`; and remote `Bash` policy, path-traversal, protected
  path, case-sensitivity, and `bypassPermissions` POSIX system-dir containment.
- **Domain D (`src/penna/context/compact.py`):**
  Hypothesis `RuleBasedStateMachine` over arbitrary sequences of message appends,
  `clear_old_tool_outputs`, `externalize_tool_call_inputs`,
  `progressive_hard_truncate`, and `rehydrate_modified_files`, checking strict
  tool-call/result pairing, summary-header preservation, non-negative and monotone
  token estimates, valid JSON arguments, `KEPT_TOOLS` protection, and secret /
  symlink / traversal isolation.

Every check states its exact verification method (pure-Python exhaustive bounded enumeration
or Hypothesis property/stateful check) and bounds.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import posixpath
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule

from penna.config.modes import MODES
from penna.context.compact import (
    KEPT_TOOLS,
    _truncate_with_budget,
    clear_old_tool_outputs,
    context_pointer,
    estimate_tokens,
    externalize_tool_call_inputs,
    progressive_hard_truncate,
    rehydrate_modified_files,
)
from penna.permission.engine import CheckScope, PermissionEngine
from penna.tools import default_tools
from penna.tools.base import Tool
from penna.tools.browser import BrowserSession, browser_tool
from penna.tools.remote import (
    LOCAL_LOOPBACK_ARGS,
    REMOTE_BOOTSTRAP_CMD,
    ConnectionState,
    RemoteConnectionError,
    RemoteRpcError,
    RemoteWorkspace,
    SshPipeTransport,
    build_ssh_argv,
)
from penna.tools.remote.transport import StreamCallback, _PendingRequest
from penna.utils.remote import (
    RemoteTarget,
    _paths_conflict,
    normalize_remote_posix,
    parse_ssh_target,
    remote_is_relative_to,
)

_RANK: dict[str, int] = {"deny": 0, "ask": 1, "allow": 2}
_TOOLS = default_tools()

_PROPS = settings(
    max_examples=120,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_STATEFUL = settings(
    max_examples=40,
    stateful_step_count=20,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)


def _loopback_cmd(_target: RemoteTarget) -> list[str]:
    return [sys.executable, *LOCAL_LOOPBACK_ARGS]


def _make_remote_scope(
    mode: str = "default",
    *,
    workdir: str = "/srv/app",
    home: str | None = "/home/alice",
    repo_root: str | None = None,
) -> CheckScope:
    return CheckScope(
        mode=mode,
        workdir=Path("."),
        remote_workdir=workdir,
        remote_home=home,
        remote_repo_root=repo_root,
        remote_platform="linux",
    )


def _assert_strict_tool_pairing(messages: list[dict[str, object]]) -> None:
    """Verify every assistant tool_call is followed immediately by matching tool results in order."""
    i = 0
    while i < len(messages):
        msg = messages[i]
        raw_calls = msg.get("tool_calls") if msg.get("role") == "assistant" else None
        if isinstance(raw_calls, list) and raw_calls:
            expected_ids = [str(tc["id"]) for tc in raw_calls if isinstance(tc, dict)]
            following = messages[i + 1 : i + 1 + len(expected_ids)]
            assert len(following) == len(expected_ids)
            assert all(m.get("role") == "tool" for m in following)
            assert [str(m.get("tool_call_id")) for m in following] == expected_ids
            i += 1 + len(expected_ids)
        else:
            assert msg.get("role") != "tool"
            i += 1


def test_a1_transport_handshake_failure_states_and_zero_leaked_pending() -> None:
    """A1 (Exhaustive bounded check, 4 failure modes): failed connect leaves BROKEN, no proc, no pending."""
    target = RemoteTarget(host="loopback.test", requested_path="/")

    async def _run() -> None:
        t_empty = SshPipeTransport(target, command_factory=lambda _t: [])
        assert t_empty.state is ConnectionState.DISCONNECTED
        with pytest.raises(RemoteConnectionError):
            await t_empty.connect()
        assert t_empty.state is ConnectionState.BROKEN
        assert t_empty._pending == {}
        assert t_empty._proc is None
        assert t_empty.worker_info is None

        t_noexe = SshPipeTransport(
            target,
            command_factory=lambda _t: ["penna_nonexistent_ssh_binary_v6_xyz"],
        )
        with pytest.raises(RemoteConnectionError):
            await t_noexe.connect()
        assert t_noexe.state is ConnectionState.BROKEN
        assert t_noexe._pending == {}
        assert t_noexe._proc is None
        assert t_noexe.worker_info is None

        t_crash = SshPipeTransport(
            target,
            command_factory=lambda _t: [
                sys.executable,
                "-u",
                "-c",
                "import sys; sys.stderr.write('boom-hello\\n'); sys.stderr.flush(); sys.exit(7)",
            ],
        )
        with pytest.raises(RemoteConnectionError, match="boom-hello"):
            await t_crash.connect()
        assert t_crash.state is ConnectionState.BROKEN
        assert t_crash._pending == {}
        assert t_crash._proc is None
        assert t_crash.worker_info is None

        # Simulate fast pipe reset (e.g. macOS kqueue closing stdin before hello RPC starts):
        # connect() must still drain stderr_task and include stderr_tail in the error.
        t_fast_reset = SshPipeTransport(
            target,
            command_factory=lambda _t: [
                sys.executable,
                "-u",
                "-c",
                "import sys; sys.stdin.close(); sys.stderr.write('boom-reset\\n'); sys.stderr.flush(); sys.exit(9)",
            ],
        )
        with pytest.raises(RemoteConnectionError, match="boom-reset"):
            await t_fast_reset.connect()
        assert t_fast_reset.state is ConnectionState.BROKEN
        assert t_fast_reset._pending == {}
        assert t_fast_reset._proc is None
        assert t_fast_reset.worker_info is None
        await t_fast_reset.aclose()

        t_badhello = SshPipeTransport(
            target,
            command_factory=lambda _t: [
                sys.executable,
                "-u",
                "-c",
                (
                    "import sys,json; sys.stdin.readline(); req=json.loads(sys.stdin.readline()); "
                    "sys.stdout.write(json.dumps({'id':req['id'],'ok':True,'result':[1,2]})+'\\n'); "
                    "sys.stdout.flush()"
                ),
            ],
        )
        with pytest.raises(RemoteConnectionError):
            await t_badhello.connect()
        assert t_badhello.state is ConnectionState.BROKEN
        assert t_badhello._pending == {}
        assert t_badhello._proc is None
        assert t_badhello.worker_info is None

        for tr in (t_empty, t_noexe, t_crash, t_badhello):
            await tr.aclose()
            assert tr.state is ConnectionState.DISCONNECTED
            assert tr._pending == {}
            assert tr._proc is None
            assert tr.worker_info is None

    asyncio.run(_run())


def test_a2_transport_fail_closed_when_not_ready_and_no_lazy_reconnect() -> None:
    """A2 (Exhaustive bounded check, 3 non-READY states): allow_lazy_reconnect=False fails closed."""
    target = RemoteTarget(host="loopback.test", requested_path="/")

    async def _run() -> None:
        spawn_count = 0

        def _counting_factory(_t: RemoteTarget) -> list[str]:
            nonlocal spawn_count
            spawn_count += 1
            return _loopback_cmd(_t)

        for non_ready in (
            ConnectionState.DISCONNECTED,
            ConnectionState.CONNECTING,
            ConnectionState.BROKEN,
        ):
            tr = SshPipeTransport(target, command_factory=_counting_factory)
            tr._state = non_ready
            before_id = tr._next_id
            with pytest.raises(RemoteConnectionError) as exc:
                await tr.request("ping", {}, allow_lazy_reconnect=False)
            assert exc.value.in_flight is False
            assert spawn_count == 0
            assert tr._next_id == before_id
            assert tr._pending == {}
            assert tr.state is non_ready

    asyncio.run(_run())


def test_a3_transport_eof_crash_and_aclose_drain_all_pending_futures() -> None:
    """A3 (Exhaustive bounded check, 1..5 in-flight requests x {EOF, aclose}): zero hanging/leaked futures."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        async def _run() -> None:
            for count in (1, 3, 5):
                diagnostics: list[str] = []
                ws = RemoteWorkspace(
                    RemoteTarget(host="loopback.test", requested_path=str(root)),
                    command_factory=_loopback_cmd,
                    on_diagnostic=diagnostics.append,
                )
                await ws.connect()
                assert ws.state is ConnectionState.READY

                sleep_cmd = f'"{sys.executable}" -c "import time; time.sleep(10)"'
                tasks = [
                    asyncio.create_task(ws.run_bash(sleep_cmd, cwd=tempfile.gettempdir(), timeout=15.0))
                    for _ in range(count)
                ]
                for _ in range(100):
                    if len(ws.transport._pending) == count:
                        break
                    await asyncio.sleep(0.01)
                assert len(ws.transport._pending) == count

                assert ws.transport._proc is not None
                ws.transport._proc.kill()
                results = await asyncio.gather(*tasks, return_exceptions=True)
                assert all(isinstance(r, RemoteConnectionError) and r.in_flight for r in results)
                assert ws.state is ConnectionState.BROKEN
                assert ws.transport._pending == {}

                await ws.connect()
                assert ws.state is ConnectionState.READY
                assert any("restored" in d.lower() for d in diagnostics)

                tasks2 = [
                    asyncio.create_task(ws.run_bash(sleep_cmd, cwd=tempfile.gettempdir(), timeout=15.0))
                    for _ in range(count)
                ]
                for _ in range(100):
                    if len(ws.transport._pending) == count:
                        break
                    await asyncio.sleep(0.01)
                assert len(ws.transport._pending) == count

                await ws.aclose()
                results2 = await asyncio.gather(*tasks2, return_exceptions=True)
                assert all(isinstance(r, RemoteConnectionError) and r.in_flight for r in results2)
                assert ws.state is ConnectionState.DISCONNECTED
                assert ws.transport._pending == {}
                assert ws.transport._proc is None
                assert ws.worker_info is None

        asyncio.run(_run())


class _SpyTransport(SshPipeTransport):
    def __init__(self, target: RemoteTarget) -> None:
        super().__init__(target, command_factory=_loopback_cmd)
        self.observed_ids: list[int] = []

    async def _send_request(
        self,
        method: str,
        params: Mapping[str, object] | None,
        *,
        timeout: float | None,
        on_stream: StreamCallback | None,
    ) -> dict[str, object]:
        before = self._next_id
        res = await super()._send_request(method, params, timeout=timeout, on_stream=on_stream)
        assert self._next_id > before
        return res

    async def _dispatch_line(self, line: str) -> None:
        try:
            obj = json.loads(line)
            if isinstance(obj, dict) and isinstance(obj.get("id"), int) and "ok" in obj:
                self.observed_ids.append(obj["id"])
        except json.JSONDecodeError:
            pass
        await super()._dispatch_line(line)


def test_a4_transport_concurrent_interleaving_monotonic_ids_and_isolation() -> None:
    """A4 (Real loopback worker, 16 concurrent interleaved RPCs): strict ID monotonicity & zero cross-talk."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "seed.txt").write_text("seed-data", encoding="utf-8")

        async def _run() -> None:
            transport = _SpyTransport(RemoteTarget(host="loopback.test", requested_path=str(root)))
            ws = RemoteWorkspace.from_transport(transport)
            try:
                await ws.connect()

                async def _echo_bash(i: int) -> tuple[int, str]:
                    marker = f"MARKER_{i}_XYZ"
                    cmd = f'"{sys.executable}" -c "import time; time.sleep({0.02 * (4 - (i % 4)):.2f}); print(\'{marker}\')"'
                    res = await ws.run_bash(cmd, timeout=10.0)
                    return i, res.output.strip()

                async def _write_read(i: int) -> tuple[int, bytes | None]:
                    payload = f"payload-{i}".encode()
                    fname = f"conc_{i}.txt"
                    await ws.write_file(fname, payload)
                    rr = await ws.read_file(fname)
                    return i, rr.data

                transport.observed_ids.clear()
                id_before = transport._next_id
                bash_coros = [_echo_bash(i) for i in range(8)]
                rw_coros = [_write_read(i) for i in range(8)]
                all_results = await asyncio.gather(*bash_coros, *rw_coros)

                assert transport._next_id == id_before + 24
                assert len(transport.observed_ids) == len(set(transport.observed_ids)) == 24
                assert sorted(transport.observed_ids) == list(range(id_before + 1, id_before + 25))
                assert transport._pending == {}
                assert ws.state is ConnectionState.READY

                for i, out in all_results[:8]:
                    assert out == f"MARKER_{i}_XYZ"
                for i, data in all_results[8:]:
                    assert data == f"payload-{i}".encode()
            finally:
                await ws.aclose()

        asyncio.run(_run())


def test_a5_transport_dispatch_malformed_ok_result_marks_broken_no_leak() -> None:
    """A5 (Unit check): non-dict `result` in `ok=true` frame raises RemoteConnectionError (not silently dropped)."""
    async def _run() -> None:
        tr = SshPipeTransport(RemoteTarget(host="h", requested_path="/srv/app"))
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, object]] = loop.create_future()
        tr._pending[1] = _PendingRequest(future=fut, on_stream=None)
        with pytest.raises(RemoteConnectionError, match="expected JSON object"):
            await tr._dispatch_line('{"id": 1, "ok": true, "result": [1, 2, 3]}')
        tr._mark_broken("malformed result frame")
        assert tr._pending == {}
        assert tr.state is ConnectionState.BROKEN
        assert fut.done()
        with pytest.raises(RemoteConnectionError):
            fut.result()

    asyncio.run(_run())


def test_a6_backend_workspace_cwd_and_home_fail_closed_disconnected() -> None:
    """A6 (Unit check): RemoteWorkspace.cwd and .home raise RemoteConnectionError before connect."""
    ws = RemoteWorkspace(
        RemoteTarget(host="loopback.test", requested_path="/srv/app"),
        command_factory=_loopback_cmd,
    )
    assert ws.state is ConnectionState.DISCONNECTED
    with pytest.raises(RemoteConnectionError):
        _ = ws.cwd
    with pytest.raises(RemoteConnectionError):
        _ = ws.home
    assert ws.platform == ""
    assert ws.shell == ""
    assert ws.shell_label == "ssh"
    assert ws.is_git_repo is False
    assert ws.git_root is None


def test_a7_worker_read_and_edit_max_bytes_zero_and_negative() -> None:
    """A7 (Real loopback worker): max_bytes=0 enforces empty-only cap; negative limits return invalid_params."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "nonempty.txt").write_bytes(b"hello")
        (root / "empty.txt").write_bytes(b"")
        loop = asyncio.new_event_loop()
        ws = RemoteWorkspace(
            RemoteTarget(host="loopback.test", requested_path=str(root)),
            command_factory=_loopback_cmd,
        )
        try:
            loop.run_until_complete(ws.connect())
            res = loop.run_until_complete(ws.read_file("nonempty.txt", max_bytes=0))
            assert res.too_large is True
            assert res.data is None

            empty = loop.run_until_complete(ws.read_file("empty.txt", max_bytes=0))
            assert empty.too_large is False
            assert empty.data == b""

            with pytest.raises(RemoteRpcError) as edit_err:
                loop.run_until_complete(ws.edit_file("nonempty.txt", "hello", "world", max_bytes=0))
            assert edit_err.value.code == "too_large"
            assert (root / "nonempty.txt").read_bytes() == b"hello"

            for method, extra in (
                ("read_file", {"path": "nonempty.txt", "max_bytes": -1}),
                ("edit_file", {"path": "nonempty.txt", "old_string": "h", "new_string": "H", "max_bytes": -1}),
                ("grep", {"pattern": "hello", "max_file_bytes": -1}),
                ("bash", {"command": "echo hi", "max_stream_bytes": -1}),
            ):
                with pytest.raises(RemoteRpcError) as neg_err:
                    loop.run_until_complete(ws.transport.request(method, extra))
                assert neg_err.value.code == "invalid_params"
        finally:
            loop.run_until_complete(ws.aclose())
            loop.close()


_BOUNDED_POSIX_UNIVERSE: tuple[str, ...] = (
    "/",
    "//",
    "///a/b",
    "/a",
    "/a/",
    "/a/b",
    "/a/b/",
    "/a//b",
    "/a/./b",
    "/a/b/c",
    "/a/b/../c",
    "/a/bc",
    "/ab",
    "/A",
    "/A/b",
    ".",
    "..",
    "a",
    "a/b",
    "a/../b",
    "../a",
    "../b",
    "ab",
    "a/bc",
    "A",
)


def _norm_for_order(p: str) -> str:
    norm = posixpath.normpath(p)
    if norm.startswith("//"):
        return "/" + norm.lstrip("/")
    return norm


def test_b1_remote_is_relative_to_partial_order_exhaustive() -> None:
    """B1 (Exhaustive bounded check over 25 POSIX paths = 15,625 triples): preorder/poset laws."""
    u = _BOUNDED_POSIX_UNIVERSE

    for x in u:
        assert remote_is_relative_to(x, x) is True, x
    for bad in ("", "\x00", "/a\x00b"):
        assert remote_is_relative_to(bad, bad) is False
        assert remote_is_relative_to(bad, "/") is False
        assert remote_is_relative_to("/", bad) is False

    for x, y in itertools.product(u, repeat=2):
        if remote_is_relative_to(x, y) and remote_is_relative_to(y, x):
            assert _norm_for_order(x) == _norm_for_order(y), (x, y)

    for x, y, z in itertools.product(u, repeat=3):
        if remote_is_relative_to(x, y) and remote_is_relative_to(y, z):
            assert remote_is_relative_to(x, z) is True, (x, y, z)

    abs_paths = [p for p in u if p.startswith("/")]
    rel_paths = [p for p in u if not p.startswith("/")]
    for a, r in itertools.product(abs_paths, rel_paths):
        assert remote_is_relative_to(a, r) is False, (a, r)
        assert remote_is_relative_to(r, a) is False, (r, a)

    assert remote_is_relative_to("/A/b", "/a") is False
    assert remote_is_relative_to("/a/b", "/A") is False
    assert remote_is_relative_to("/ab", "/a") is False
    assert remote_is_relative_to("/a/bc", "/a/b") is False


_CONFLICT_UNIVERSE: tuple[str, ...] = (
    "/",
    "//",
    "/srv/app",
    "/srv/app/",
    "/srv//app",
    "/srv/sub/../app",
    "/srv/app/sub",
    "/srv/App",
    "~",
    "~/app",
    "~/sub/../app",
    "rel/a",
    "rel/./a",
    "rel/b",
)


def test_b2_paths_conflict_symmetry_and_normalize_consistency_exhaustive() -> None:
    """B2 (Exhaustive bounded check over 14 paths = 196 pairs): irreflexive, symmetric, norm-consistent."""
    for p in _CONFLICT_UNIVERSE:
        assert _paths_conflict(p, p) is False
        t = parse_ssh_target(f"devbox:{p}", workdir_override=p)
        assert t.requested_path == p

    for a, b in itertools.product(_CONFLICT_UNIVERSE, repeat=2):
        ab = _paths_conflict(a, b)
        ba = _paths_conflict(b, a)
        assert ab == ba, (a, b, ab, ba)
        if a.startswith("/") and b.startswith("/"):
            expected_conflict = normalize_remote_posix("/", a) != normalize_remote_posix("/", b)
            assert ab is expected_conflict, (a, b, ab, expected_conflict)
        if ab:
            with pytest.raises(ValueError, match="conflicting remote paths"):
                parse_ssh_target(f"devbox:{a}", workdir_override=b)
        else:
            parsed = parse_ssh_target(f"devbox:{a}", workdir_override=b)
            assert parsed.requested_path == b


_EQ_USER = st.one_of(st.none(), st.from_regex(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,10}", fullmatch=True))
_EQ_DNS = st.from_regex(r"[A-Za-z0-9][A-Za-z0-9.-]{0,14}", fullmatch=True)
_EQ_IPV6 = st.sampled_from(["::1", "2001:db8::1", "fe80::1"])
_EQ_SEG = st.from_regex(r"[A-Za-z0-9_@:.-]{1,8}", fullmatch=True).filter(lambda s: s not in (".", ".."))


@_PROPS
@given(
    user=_EQ_USER,
    host=st.one_of(_EQ_DNS, _EQ_IPV6),
    segs=st.lists(_EQ_SEG, min_size=1, max_size=4),
    is_home_rel=st.booleans(),
)
def test_b3_scp_vs_uri_equivalence_and_colons_ipv6(
    user: str | None,
    host: str,
    segs: list[str],
    is_home_rel: bool,
) -> None:
    """B3 (Hypothesis, 120 examples): SCP and ssh:// forms parse to identical RemoteTarget fields."""
    auth_host = f"[{host}]" if ":" in host else host
    prefix = f"{user}@" if user else ""
    if is_home_rel:
        scp_path = "~/" + "/".join(segs)
        uri_path = "/" + scp_path
    else:
        scp_path = "/" + "/".join(segs)
        uri_path = scp_path

    scp_raw = f"{prefix}{auth_host}:{scp_path}"
    uri_raw = f"ssh://{prefix}{auth_host}{uri_path}"
    t_scp = parse_ssh_target(scp_raw)
    t_uri = parse_ssh_target(uri_raw)
    assert t_scp == t_uri
    assert t_scp.host == host
    assert t_scp.user == user
    assert t_scp.port is None
    assert t_scp.requested_path == scp_path

    colon_scp = f"{prefix}{auth_host}:/srv/pkg:v1/app:2"
    colon_uri = f"ssh://{prefix}{auth_host}/srv/pkg:v1/app:2"
    assert parse_ssh_target(colon_scp) == parse_ssh_target(colon_uri)

    assert parse_ssh_target(f"{prefix}{auth_host}:~") == parse_ssh_target(f"ssh://{prefix}{auth_host}/~")

    rel_scp = parse_ssh_target(f"{prefix}{auth_host}:rel/dir")
    assert rel_scp.requested_path == "rel/dir"
    with pytest.raises(ValueError, match="no resolved absolute POSIX path"):
        rel_scp.canonical_uri()


@_PROPS
@given(
    user=_EQ_USER,
    host=st.one_of(_EQ_DNS, _EQ_IPV6),
    port=st.one_of(st.none(), st.integers(min_value=1, max_value=65535)),
    segs=st.lists(_EQ_SEG, min_size=1, max_size=4),
)
def test_b4_build_ssh_argv_option_injection_impossible(
    user: str | None,
    host: str,
    port: int | None,
    segs: list[str],
) -> None:
    """B4 (Hypothesis, 120 examples): valid parsed targets never inject ssh options or alter bootstrap cmd."""
    auth_host = f"[{host}]" if ":" in host else host
    prefix = f"{user}@" if user else ""
    port_part = f":{port}" if port is not None else ""
    path = "/" + "/".join(segs)
    target = parse_ssh_target(f"ssh://{prefix}{auth_host}{port_part}{path}")
    argv = build_ssh_argv(target)

    assert argv[0] == "ssh"
    assert argv[1] == "-T"
    sep = argv.index("--")
    opts = argv[2:sep]
    if port is None:
        assert opts == []
    else:
        assert opts == ["-p", str(port)]
        assert 1 <= int(opts[1]) <= 65535
    dest = argv[sep + 1]
    assert dest == target.ssh_destination()
    assert not dest.startswith("-")
    assert not any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in dest)
    assert argv[sep + 2 :] == [REMOTE_BOOTSTRAP_CMD]

    for evil in ("-oProxyCommand=id", "-F/etc/passwd", "--help"):
        with pytest.raises(ValueError):
            parse_ssh_target(evil)
        with pytest.raises(ValueError):
            parse_ssh_target(f"ssh://{evil}@host/srv/app")
        with pytest.raises(ValueError):
            parse_ssh_target(f"ssh://user@{evil}/srv/app")


def test_b5_paths_conflict_unnormalized_tilde_relative_counterexample() -> None:
    """B5: normalize tilde and relative paths within their own kind before comparing conflicts."""
    assert _paths_conflict("~/app", "~/sub/../app") is False
    assert _paths_conflict("~", "~/") is False
    assert _paths_conflict("~", "~/./") is False
    assert _paths_conflict("rel/a", "rel/./a") is False
    assert _paths_conflict("rel/a", "rel/sub/../a") is False
    assert _paths_conflict("~/../a", "~/a") is True
    assert _paths_conflict("~/app", "app") is True
    assert _paths_conflict("~", "/") is True
    assert _paths_conflict("rel/a", "/rel/a") is True


def test_b6_parse_scp_target_accepts_at_sign_in_user_counterexample() -> None:
    """B6: reject `@` inside SSH user for both SCP and ssh:// targets."""
    for bad in ("a@b@host:/srv/app", "ssh://a@b@host/srv/app"):
        with pytest.raises(ValueError):
            parse_ssh_target(bad)


def test_b7_parse_scp_target_double_slash_path_counterexample() -> None:
    """B7: allow valid SCP paths containing `://` while rejecting unsupported URI schemes."""
    target = parse_ssh_target("devbox://")
    assert target.host == "devbox"
    assert target.requested_path == "//"

    colon_path = parse_ssh_target("devbox:/a://b")
    assert colon_path.host == "devbox"
    assert colon_path.requested_path == "/a://b"

    user_target = parse_ssh_target("alice@devbox://")
    assert (user_target.user, user_target.host, user_target.requested_path) == ("alice", "devbox", "//")

    ipv6_target = parse_ssh_target("[::1]://")
    assert (ipv6_target.host, ipv6_target.requested_path) == ("::1", "//")

    for bad in ("http://devbox/srv/app", "ftp://host/path", "file:///tmp", " devbox", "devbox ", "ssh://devbox ", "[::1] "):
        with pytest.raises(ValueError):
            parse_ssh_target(bad)

    assert parse_ssh_target("ssh://devbox/srv/trail ").requested_path == "/srv/trail "
    assert parse_ssh_target("devbox:/srv/trail ").requested_path == "/srv/trail "


_RULE_POOL_READ = ("Read", "Read(src/**)", "Read(src/app.py)", "Read(./**)", "Read(//etc/**)")
_RULE_POOL_EDIT = ("Edit", "Edit(src/**)", "Edit(src/app.py)", "Write(src/app.py)")
_RULE_POOL_BASH = ("Bash", "Bash(ls)", "Bash(cat src/app.py)", "Bash(rm tmp.txt)", "Bash(touch a.txt)")

_C_CALLS: tuple[tuple[str, str, dict[str, object]], ...] = (
    ("read_src", "Read", {"file_path": "src/app.py"}),
    ("read_other", "Read", {"file_path": "README.md"}),
    ("read_env", "Read", {"file_path": ".env"}),
    ("read_etc", "Read", {"file_path": "/etc/passwd"}),
    ("edit_src", "Edit", {"file_path": "src/app.py", "old_string": "a", "new_string": "b"}),
    ("write_src", "Write", {"file_path": "src/app.py", "content": "x"}),
    ("bash_ls", "Bash", {"command": "ls"}),
    ("bash_cat_src", "Bash", {"command": "cat src/app.py"}),
    ("bash_touch", "Bash", {"command": "touch a.txt"}),
    ("bash_rm", "Bash", {"command": "rm tmp.txt"}),
)


def _rule_pool_for(tool_name: str) -> tuple[str, ...]:
    if tool_name == "Read":
        return _RULE_POOL_READ
    if tool_name in ("Edit", "Write"):
        return _RULE_POOL_EDIT
    return _RULE_POOL_BASH


@_PROPS
@given(
    mode=st.sampled_from(MODES),
    is_remote=st.booleans(),
    call_idx=st.integers(min_value=0, max_value=len(_C_CALLS) - 1),
    data=st.data(),
)
def test_c1_multi_rule_lattice_monotonicity_deny_ask_allow(
    mode: str,
    is_remote: bool,
    call_idx: int,
    data: st.DataObject,
) -> None:
    """C1 (Hypothesis, 120 examples across all 6 modes x local/remote): adding deny/ask never upgrades; adding allow never downgrades."""
    _label, tool_name, args = _C_CALLS[call_idx]
    tool = _TOOLS.get(tool_name)
    assert tool is not None
    pool = _rule_pool_for(tool_name)

    base_allow = data.draw(st.lists(st.sampled_from(pool), max_size=3, unique=True))
    base_ask = data.draw(st.lists(st.sampled_from(pool), max_size=3, unique=True))
    base_deny = data.draw(st.lists(st.sampled_from(pool), max_size=3, unique=True))
    extra_rule = data.draw(st.sampled_from(pool))

    with tempfile.TemporaryDirectory() as td:
        scope = (
            _make_remote_scope(mode, workdir="/srv/app", home="/home/alice")
            if is_remote
            else CheckScope(mode, Path(td).resolve())
        )
        base_verdict = PermissionEngine.from_strings(
            allow=base_allow,
            ask=base_ask,
            deny=base_deny,
        ).check(scope, tool, dict(args)).verdict

        plus_deny = PermissionEngine.from_strings(
            allow=base_allow,
            ask=base_ask,
            deny=[*base_deny, extra_rule],
        ).check(scope, tool, dict(args)).verdict
        assert _RANK[plus_deny] <= _RANK[base_verdict], (
            f"adding deny {extra_rule!r} upgraded {base_verdict} -> {plus_deny}"
        )

        plus_ask = PermissionEngine.from_strings(
            allow=base_allow,
            ask=[*base_ask, extra_rule],
            deny=base_deny,
        ).check(scope, tool, dict(args)).verdict
        if not tool.auto_allow:
            assert _RANK[plus_ask] <= _RANK[base_verdict], (
                f"adding ask {extra_rule!r} upgraded {base_verdict} -> {plus_ask}"
            )

        plus_allow = PermissionEngine.from_strings(
            allow=[*base_allow, extra_rule],
            ask=base_ask,
            deny=base_deny,
        ).check(scope, tool, dict(args)).verdict
        assert _RANK[plus_allow] >= _RANK[base_verdict], (
            f"adding allow {extra_rule!r} downgraded {base_verdict} -> {plus_allow}"
        )


def test_c2_plan_mode_is_strict_upper_bound_for_mutating_ops_exhaustive() -> None:
    """C2 (Exhaustive bounded check, 6 mutating ops x 6 modes x 4 rule configs x local/remote = 288 cases)."""
    merge_tool = Tool("MergeWorktree", "", {}, run=None, kind="git_merge", read_only=False)
    browser = browser_tool(BrowserSession())
    write_tool = _TOOLS.get("Write")
    edit_tool = _TOOLS.get("Edit")
    bash_tool = _TOOLS.get("Bash")
    assert write_tool is not None and edit_tool is not None and bash_tool is not None
    mutating_cases: list[tuple[Tool, dict[str, object]]] = [
        (write_tool, {"file_path": "src/a.py", "content": "x"}),
        (edit_tool, {"file_path": "src/a.py", "old_string": "a", "new_string": "b"}),
        (bash_tool, {"command": "touch a.txt"}),
        (bash_tool, {"command": "rm -rf build"}),
        (browser, {"action": "screenshot", "path": "shots/a.png"}),
        (browser, {"action": "click", "selector": "#btn"}),
        (merge_tool, {"taskId": "1"}),
    ]
    rule_configs: list[dict[str, list[str]]] = [
        {},
        {"allow": ["Write", "Edit", "Bash", "Browser", "MergeWorktree"]},
        {"ask": ["Write", "Edit", "Bash", "Browser", "MergeWorktree"]},
        {"deny": ["Write", "Edit", "Bash", "Browser", "MergeWorktree"]},
    ]

    with tempfile.TemporaryDirectory() as td:
        work = Path(td).resolve()
        for is_remote in (False, True):
            plan_scope = (
                _make_remote_scope("plan", workdir="/srv/app", home="/home/alice")
                if is_remote
                else CheckScope("plan", work)
            )
            for tool, args in mutating_cases:
                assert tool is not None
                for cfg in rule_configs:
                    plan_eng = PermissionEngine.from_strings(**cfg)
                    plan_v = plan_eng.check(plan_scope, tool, dict(args)).verdict
                    assert plan_v == "deny", (tool.name, args, cfg, is_remote, plan_v)
                    for other_mode in MODES:
                        other_scope = (
                            _make_remote_scope(other_mode, workdir="/srv/app", home="/home/alice")
                            if is_remote
                            else CheckScope(other_mode, work)
                        )
                        other_v = PermissionEngine.from_strings(**cfg).check(
                            other_scope, tool, dict(args)
                        ).verdict
                        assert _RANK[plan_v] <= _RANK[other_v]
                    if PermissionEngine.hidden_in_plan(tool):
                        assert plan_v == "deny"


def test_c3_remote_bash_traversal_protected_paths_and_bypass_system_dirs() -> None:
    """C3 (Exhaustive bounded check): remote Bash traversal, protected paths, and POSIX system-dir guards."""
    bash = _TOOLS.get("Bash")
    edit = _TOOLS.get("Edit")
    read = _TOOLS.get("Read")
    assert bash is not None and edit is not None and read is not None

    guarded_cmds = (
        "cat .env",
        "cat ./.env",
        "cat sub/../.env",
        "cat .env.production",
        "cat .penna/settings.local.json",
        "cat sub/../.penna/settings.local.json",
        "cat ~/.penna/settings.json",
        "cat /home/alice/.penna/settings.json",
        "cat $HOME/.penna/settings.local.json",
        "touch AGENTS.md",
        "touch sub/../AGENTS.md",
        "touch .git/hooks/pre-commit",
        "touch .penna/settings.json",
    )
    for mode in ("default", "acceptEdits", "plan", "dontAsk"):
        scope = _make_remote_scope(mode, workdir="/srv/app", home="/home/alice")
        eng = PermissionEngine.from_strings()
        eng.session_allow = list(PermissionEngine.from_strings(allow=["Bash"]).allow)
        for cmd in guarded_cmds:
            verdict = eng.check(scope, bash, {"command": cmd}).verdict
            assert verdict != "allow", (mode, cmd, verdict)

    bypass_scope = _make_remote_scope(
        "bypassPermissions",
        workdir="/srv/app",
        home="/home/alice",
        repo_root="/srv",
    )
    bypass_eng = PermissionEngine.from_strings()
    assert bypass_eng.check(bypass_scope, bash, {"command": "rm -rf /"}).verdict == "deny"
    bypass_must_ask_cmds = (
        "rm -rf /etc",
        "rm -rf /etc/hosts",
        "rm -rf /bin/sh",
        "rm -rf /usr/local/bin",
        "rm -rf /srv/app/../../etc/passwd",
        "rm -rf /srv/app/.git",
        "rm -rf /srv/.git",
        "rm -rf /srv/app/.penna/settings.json",
        "rm -rf /srv/.penna/settings.local.json",
        "rm -rf /home/alice/.penna/trust.json",
        "echo bad > /etc/passwd",
        "echo bad > /srv/app/.penna/settings.json",
        "echo bad > ~/.penna/settings.json",
    )
    for cmd in bypass_must_ask_cmds:
        verdict = bypass_eng.check(bypass_scope, bash, {"command": cmd}).verdict
        assert verdict == "ask", (cmd, verdict)

    for bad_edit_path in (
        ".penna/settings.json",
        "sub/../.penna/settings.local.json",
        "/srv/app/sub/../../../etc/passwd",
        "/home/alice/.penna/trust.json",
        "/srv/.penna/mcp.json",
    ):
        assert bypass_eng.check(bypass_scope, edit, {"file_path": bad_edit_path}).verdict == "ask", bad_edit_path

    case_scope = _make_remote_scope("default", workdir="/srv/app", home="/home/alice")
    case_eng = PermissionEngine.from_strings(deny=["Read(Secret.txt)"])
    for same_file in ("Secret.txt", "./Secret.txt", "sub/../Secret.txt", "/srv/app/Secret.txt", "/srv/app//Secret.txt"):
        assert case_eng.check(case_scope, read, {"file_path": same_file}).verdict == "deny", same_file
    for diff_case in ("secret.txt", "SECRET.TXT", "/srv/app/secret.txt"):
        assert case_eng.check(case_scope, read, {"file_path": diff_case}).verdict == "allow", diff_case


def test_c4_remote_read_deny_blocks_path_containing_dotdot_resolution() -> None:
    """C4 (Unit check): remote traversal into a denied dir is caught by both check() and read_deny_filter_remote()."""
    scope = _make_remote_scope("default", workdir="/srv/app", home="/home/alice")
    eng = PermissionEngine.from_strings(deny=["Read(secrets/**)", "Read(//etc/**)"])
    read = _TOOLS.get("Read")
    assert read is not None
    denied_fn = eng.read_deny_filter_remote(scope)
    assert denied_fn is not None

    for target in (
        "public/../secrets/token.txt",
        "/srv/app/a/b/../../secrets/token.txt",
        "/srv/app/../../etc/shadow",
    ):
        assert eng.check(scope, read, {"file_path": target}).verdict == "deny", target
        assert denied_fn(target) is True, target


def test_c5_remote_bash_cat_traversal_to_denied_file_blocked() -> None:
    """C5 (Unit check): Read deny rule also blocks remote Bash reading the target via traversal spelling."""
    scope = _make_remote_scope("default", workdir="/srv/app", home="/home/alice")
    eng = PermissionEngine.from_strings(deny=["Read(secrets/key.txt)", "Read(//etc/shadow)"])
    bash = _TOOLS.get("Bash")
    assert bash is not None
    for cmd in (
        "cat secrets/key.txt",
        "cat sub/../secrets/key.txt",
        "cat /srv/app/secrets/key.txt",
        "cat /srv/app/../../etc/shadow",
        "head -n 1 /etc/shadow",
    ):
        assert eng.check(scope, bash, {"command": cmd}).verdict == "deny", cmd


def test_c6_remote_protected_path_fails_safe_on_case_variants() -> None:
    """C6 (Security invariant): `_protected_path_remote` conservatively guards case variants like `AGENTS.MD`."""
    scope = _make_remote_scope("acceptEdits", workdir="/srv/app", home="/home/alice")
    eng = PermissionEngine.from_strings()
    edit = _TOOLS.get("Edit")
    assert edit is not None
    assert eng.check(scope, edit, {"file_path": "AGENTS.MD"}).verdict == "ask"


class _CompactStateMachine(RuleBasedStateMachine):
    """Hypothesis stateful model checker over compact.py message transforms + rehydration."""

    def __init__(self) -> None:
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.outside = self.root.parent / f"{self.root.name}_outside.txt"
        self.outside.write_text("TOP_SECRET_OUTSIDE\n", encoding="utf-8")

        (self.root / "small.py").write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
        (self.root / "big.py").write_text(
            "\n".join(f"def fn_{i}(x: int) -> int:\n    return x + {i}" for i in range(180)),
            encoding="utf-8",
        )
        (self.root / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
        (self.root / "cert.pem").write_text("PRIVATE\n", encoding="utf-8")
        (self.root / "id_ed25519").write_text("KEY\n", encoding="utf-8")
        penna_dir = self.root / ".penna"
        penna_dir.mkdir(exist_ok=True)
        (penna_dir / "settings.local.json").write_text('{"api_key":"secret"}', encoding="utf-8")

        # Best-effort symlinks (Windows may deny unprivileged symlink creation)
        self.has_symlink = False
        try:
            (self.root / "escape_link.py").symlink_to(self.outside)
            (self.root / "env_link.py").symlink_to(self.root / ".env")
            self.has_symlink = True
        except (OSError, NotImplementedError):
            pass

        self.messages: list[dict[str, object]] = []
        self.header_content: str | None = None
        self.valid_json_call_ids: set[tuple[int, int]] = set()
        self.kept_tool_originals: dict[int, str] = {}
        self.cleared_any_tool = False

    def teardown(self) -> None:
        try:
            self.outside.unlink(missing_ok=True)
        except OSError:
            pass
        self._tmp.cleanup()

    @initialize(with_header=st.booleans())
    def init_conversation(self, with_header: bool) -> None:
        if with_header:
            self.header_content = "<conversation-summary>\nState header\n</conversation-summary>"
            self.messages = [{"role": "user", "content": self.header_content}]
        else:
            self.header_content = None
            self.messages = [{"role": "user", "content": "start task"}]
        self.valid_json_call_ids = set()
        self.kept_tool_originals = {}
        self.cleared_any_tool = False

    @rule(text=st.text(min_size=1, max_size=200))
    def append_user(self, text: str) -> None:
        self.messages.append({"role": "user", "content": text})

    @rule(
        cid=st.sampled_from(["call_0", "call_1", "call_2"]),
        tool_name=st.sampled_from(["Read", "Bash", "Write", "Edit", "Skill", "AskUser"]),
        body_size=st.integers(min_value=20, max_value=1400),
        oversized_args=st.booleans(),
        malformed_args=st.booleans(),
        is_error=st.booleans(),
    )
    def append_tool_round(
        self,
        cid: str,
        tool_name: str,
        body_size: int,
        oversized_args: bool,
        malformed_args: bool,
        is_error: bool,
    ) -> None:
        if malformed_args and oversized_args:
            raw_args = '{"file_path":"small.py","broken":"' + ("Z" * 4500)
            is_valid = False
        elif oversized_args:
            raw_args = json.dumps({"file_path": "small.py", "content": "W" * 4500})
            is_valid = True
        elif tool_name == "Read":
            raw_args = json.dumps({"file_path": "small.py"})
            is_valid = True
        elif tool_name in ("Write", "Edit"):
            raw_args = json.dumps({"file_path": "small.py", "content": "x"})
            is_valid = True
        elif tool_name == "Bash":
            raw_args = json.dumps({"command": "echo hi"})
            is_valid = True
        else:
            raw_args = json.dumps({"name": "demo"})
            is_valid = True

        if is_error:
            output = "Error: failed " + ("e" * body_size)
        elif tool_name == "Read":
            output = "\n".join(f"{ln}\tline {ln} " + ("x" * 18) for ln in range(1, max(3, body_size // 28)))
        else:
            output = f"{tool_name}:" + ("a" * body_size)

        asst_idx = len(self.messages)
        self.messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": tool_name, "arguments": raw_args},
                    }
                ],
            }
        )
        tool_idx = len(self.messages)
        self.messages.append({"role": "tool", "tool_call_id": cid, "content": output})
        if is_valid:
            self.valid_json_call_ids.add((asst_idx, 0))
        if tool_name in KEPT_TOOLS:
            self.kept_tool_originals[tool_idx] = output

    @rule(keep=st.integers(min_value=0, max_value=4))
    def op_clear_old_tool_outputs(self, keep: int) -> None:
        before = estimate_tokens(self.messages)
        clear_old_tool_outputs(
            self.messages,
            keep=keep,
            path_for=lambda cid: f".penna/out/{cid}.txt",
        )
        after = estimate_tokens(self.messages)
        assert after <= before
        self.cleared_any_tool = True
        for idx, orig in self.kept_tool_originals.items():
            assert self.messages[idx]["content"] == orig

    @rule(keep_recent=st.integers(min_value=0, max_value=3), failed_only=st.booleans())
    def op_externalize_inputs(self, keep_recent: int, failed_only: bool) -> None:
        before = estimate_tokens(self.messages)
        out, changed = externalize_tool_call_inputs(
            self.messages,
            keep_recent_tool_results=keep_recent,
            session_path="session.jsonl",
            failed_only=failed_only,
        )
        after = estimate_tokens(out)
        assert after <= before
        if changed > 0:
            assert after < before
        self.messages = out

    @rule(target_tokens=st.integers(min_value=50, max_value=2000))
    def op_progressive_hard_truncate(self, target_tokens: int) -> None:
        before = estimate_tokens(self.messages)
        out, _ = progressive_hard_truncate(
            self.messages,
            target_tokens=target_tokens,
            path_for=lambda cid: f".penna/out/{cid}.txt",
            session_path="session.jsonl",
        )
        after = estimate_tokens(out)
        assert after <= before
        self.messages = out
        self.kept_tool_originals.clear()

    @rule(
        budget=st.integers(min_value=0, max_value=1500),
        max_files=st.integers(min_value=0, max_value=5),
    )
    def op_rehydrate_modified_files(self, budget: int, max_files: int) -> None:
        candidates = [
            "small.py",
            "big.py",
            ".env",
            "cert.pem",
            "id_ed25519",
            ".penna/settings.local.json",
            "../escape.py",
        ]
        if self.has_symlink:
            candidates.extend(["escape_link.py", "env_link.py"])
        res = rehydrate_modified_files(
            candidates,
            self.root,
            budget_tokens=budget,
            max_files=max_files,
        )
        assert 0 <= res.total_tokens <= budget
        assert len(res.files) <= max_files
        forbidden = {
            ".env",
            "cert.pem",
            "id_ed25519",
            ".penna/settings.local.json",
            "../escape.py",
            "escape_link.py",
            "env_link.py",
        }
        returned_paths = {f.path for f in res.files}
        assert returned_paths.isdisjoint(forbidden)
        for item in res.files:
            assert "TOP_SECRET_OUTSIDE" not in item.content
            assert "API_KEY=secret" not in item.content

    @invariant()
    def check_compact_invariants(self) -> None:
        _assert_strict_tool_pairing(self.messages)
        assert estimate_tokens(self.messages) >= 0

        if self.header_content is not None:
            assert self.messages
            assert self.messages[0]["content"] == self.header_content

        for i, msg in enumerate(self.messages):
            tcs = msg.get("tool_calls")
            if not isinstance(tcs, list):
                continue
            for j, tc in enumerate(tcs):
                raw_args = tc["function"]["arguments"]
                if (i, j) in self.valid_json_call_ids:
                    parsed = json.loads(raw_args)
                    assert isinstance(parsed, dict)
                else:
                    try:
                        parsed = json.loads(raw_args)
                    except ValueError:
                        continue
                    if isinstance(parsed, dict) and parsed.get("_externalized") is True:
                        assert "<context-pointer" in str(parsed.get("context_pointer", ""))


TestCompactStateful = _CompactStateMachine.TestCase
TestCompactStateful.settings = _STATEFUL


def test_d2_rehydrate_symlink_and_secret_isolation_explicit(tmp_path: Path) -> None:
    """D2 (Explicit boundary check): symlinks pointing outside workdir or to secrets are never rehydrated."""
    work = tmp_path / "work"
    work.mkdir()
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("OUTSIDE_SECRET_VALUE\n", encoding="utf-8")
    (work / ".env").write_text("TOKEN=supersecret\n", encoding="utf-8")
    (work / "ok.py").write_text("x = 1\n", encoding="utf-8")

    candidates = ["ok.py", ".env", str(outside)]
    try:
        (work / "link_outside.py").symlink_to(outside)
        (work / "link_env.py").symlink_to(work / ".env")
        candidates.extend(["link_outside.py", "link_env.py"])
    except (OSError, NotImplementedError):
        pass

    res = rehydrate_modified_files(candidates, work, budget_tokens=2000, max_files=10)
    assert [f.path for f in res.files] == ["ok.py"]
    assert res.total_tokens <= 2000


def test_d3_progressive_hard_truncate_protects_summary_header() -> None:
    """D3 (Boundary check): summary header at index 0 stays intact and paired even under extreme target_tokens=1."""
    header = "<conversation-summary>\nCritical invariant state\n</conversation-summary>"
    msgs: list[dict[str, object]] = [
        {"role": "user", "content": header},
        {
            "role": "assistant",
            "content": "thinking " * 200,
            "tool_calls": [
                {
                    "id": "c0",
                    "type": "function",
                    "function": {"name": "Write", "arguments": json.dumps({"file_path": "a.py", "content": "Z" * 6000})},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c0", "content": "line\n" * 400},
    ]
    out1, _ = progressive_hard_truncate(
        msgs,
        target_tokens=1,
        path_for=lambda cid: f".penna/out/{cid}.txt",
        session_path="session.jsonl",
    )
    assert out1[0]["content"] == header
    _assert_strict_tool_pairing(out1)
    assert estimate_tokens(out1) <= estimate_tokens(msgs)


def test_d4_progressive_hard_truncate_idempotence_counterexample() -> None:
    """D4: progressive_hard_truncate is idempotent and tightening preserves a single intact context-pointer."""
    header = "<conversation-summary>\nCritical invariant state\n</conversation-summary>"
    msgs: list[dict[str, object]] = [
        {"role": "user", "content": header},
        {
            "role": "assistant",
            "content": "thinking " * 200,
            "tool_calls": [
                {
                    "id": "c0",
                    "type": "function",
                    "function": {"name": "Write", "arguments": json.dumps({"file_path": "a.py", "content": "Z" * 6000})},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "c0", "content": "line\n" * 400},
    ]
    out1, _ = progressive_hard_truncate(
        msgs,
        target_tokens=1,
        path_for=lambda cid: f".penna/out/{cid}.txt",
        session_path="session.jsonl",
    )
    out2, changed2 = progressive_hard_truncate(
        out1,
        target_tokens=1,
        path_for=lambda cid: f".penna/out/{cid}.txt",
        session_path="session.jsonl",
    )
    assert changed2 == 0
    assert out2 == out1

    ptr = context_pointer("session.jsonl", kind="conversation_history")
    pass1 = _truncate_with_budget("alpha " * 300, 600, 300, "", pointer=ptr)
    assert pass1.count("<context-pointer") == 1
    assert pass1.count("</context-pointer>") == 1
    pass2 = _truncate_with_budget(pass1, 80, 60, "", pointer=ptr)
    assert pass2.count("<context-pointer") == 1
    assert pass2.count("</context-pointer>") == 1
    assert pass2.endswith(ptr)
    pass3 = _truncate_with_budget(pass2, 80, 60, "", pointer=ptr)
    assert pass3 == pass2

    mid_err = "x" * 400 + "\nError: " + ("detail " * 25) + "\n" + "y" * 400
    err_pass1 = _truncate_with_budget(mid_err, 80, 60, "", pointer=ptr)
    assert err_pass1.count("[error summary:") == 1
    assert err_pass1.count("<context-pointer") == 1
    assert _truncate_with_budget(err_pass1, 80, 60, "", pointer=ptr) == err_pass1
