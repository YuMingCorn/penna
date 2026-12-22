"""Forge v6 property-based tests for permission, compaction, and SSH remote boundaries.

Covers distinct bug classes and new boundary invariants across:
- ADR 0011 (`b67aaba1`..`cc2f19da`, `src/penna/utils/remote.py`):
  `parse_ssh_target` / `canonicalize_remote_uri` round-trip & idempotence, option-injection
  and control-character rejection, `is_remote_uri` consistency, `build_ssh_argv` `--` fence,
  POSIX containment / `remote_rel_path` round-trip, and case-sensitive secret env matching.
- ADR 0011 (`b67aaba1`, `src/penna/tools/remote/`):
  NDJSON transport `_dispatch_line` framing/malformed/non-dict resilience, `_parse_worker_info`
  strict type validation, `_decode_b64` round-trip, `_parse_dir_entries` secret filtering,
  and real local-loopback worker properties for write/read round-trip, bounded read,
  atomic edit (ambiguous/missing/oversized non-mutation), glob secret hiding, and NUL safety.
- Stage 2 hotspot (`4eb071c5`, `5ba3b0cd`, `b74286bb`, `src/penna/permission/engine.py`):
  `read_deny_filter` vs `read_deny_filter_remote` parity & case-sensitivity, deny > ask > allow
  order independence across all modes & remote POSIX paths, remote secret-path guard blocking
  `session_allow`, Plan Mode strict read-only preservation across remote tools, and
  `read_deny_filter_remote` oracle consistency with `PermissionEngine.check`.
- Stage 2 hotspot (`44c167ae`, `7c3dd22c`, `f967622a`, `src/penna/context/compact.py`):
  `clear_old_tool_outputs` pairing/keep/idempotence/token-monotonicity with reused call IDs,
  `externalize_tool_call_inputs` valid-JSON & idempotence, `progressive_hard_truncate` budget
  monotonicity & header protection, Context Pointer / `sanitize_summary_tags` / threshold /
  `text_quarters` invariants, and `rehydrate_modified_files` budget bounding, secret blocking,
  tag escaping, and graceful `outline_pointer` fallback.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import HealthCheck, assume, given, settings
from hypothesis import strategies as st

from penna.config.modes import MODES
from penna.context.compact import (
    KEPT_TOOLS,
    clear_old_tool_outputs,
    cleared_placeholder,
    compute_compaction_thresholds,
    context_pointer,
    estimate_text,
    estimate_tokens,
    externalize_tool_call_inputs,
    is_cleared,
    progressive_hard_truncate,
    read_cleared_placeholder,
    rehydrate_modified_files,
    render_rehydrated_files,
    sanitize_summary_tags,
    text_quarters,
)
from penna.permission.engine import CheckScope, PermissionEngine
from penna.tools import default_tools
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
from penna.tools.remote.backend import _decode_b64, _parse_dir_entries
from penna.tools.remote.transport import _parse_worker_info
from penna.utils.remote import (
    RemoteTarget,
    canonicalize_remote_uri,
    is_remote_secret_env_name,
    is_remote_uri,
    normalize_remote_posix,
    parse_ssh_target,
    remote_is_relative_to,
    remote_rel_path,
)

_PROPS = settings(
    max_examples=80,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_PROPS_IPC = settings(
    max_examples=25,
    deadline=None,
    derandomize=True,
    database=None,
    suppress_health_check=[HealthCheck.too_slow],
)

_TOOLS = default_tools()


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
    """Verify every assistant tool_call is followed by matching tool messages in order."""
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


# ---------------------------------------------------------------------------
# 1. SSH Remote URI & POSIX path boundary (src/penna/utils/remote.py)
# ---------------------------------------------------------------------------

_SAFE_USER = st.from_regex(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,12}", fullmatch=True)
_SAFE_DNS_HOST = st.from_regex(r"[A-Za-z0-9][A-Za-z0-9.-]{0,18}", fullmatch=True)
_SAFE_IPV6_HOST = st.sampled_from(["::1", "2001:db8::1", "fe80::1", "fd00:1234::abcd"])
_SAFE_HOST = st.one_of(_SAFE_DNS_HOST, _SAFE_IPV6_HOST)
_POSIX_SEG = st.one_of(
    st.from_regex(r"[A-Za-z0-9_@:.-]{1,10}", fullmatch=True).filter(lambda s: s not in (".", "..")),
    st.sampled_from(["con", "nul", "aux", "App", "app", "pkg:v1", "@scope", "trail.", "trail "]),
)
_POSIX_ABS_PATH = st.lists(_POSIX_SEG, min_size=1, max_size=5).map(lambda segs: "/" + "/".join(segs))


@_PROPS
@given(
    user=st.one_of(st.none(), _SAFE_USER),
    host=_SAFE_HOST,
    port=st.one_of(st.none(), st.integers(min_value=1, max_value=65535)),
    path=_POSIX_ABS_PATH,
    extra_slashes=st.sampled_from(["", "/", "//"]),
    add_dotdot=st.booleans(),
)
def test_prop_remote_target_canonical_uri_roundtrip_and_idempotence(
    user: str | None,
    host: str,
    port: int | None,
    path: str,
    extra_slashes: str,
    add_dotdot: bool,
) -> None:
    """canonical_uri round-trips parse_ssh_target, is idempotent, preserves case, and fences ssh argv with '--'."""
    messy_path = (extra_slashes + path + ("/sub/.." if add_dotdot else "") + extra_slashes)
    target = RemoteTarget(host=host, user=user, port=port, requested_path=messy_path)
    canonical = target.canonical_uri()

    assert is_remote_uri(canonical) is True
    assert is_remote_uri(Path(canonical)) is False
    assert "\\" not in canonical
    # Trailing whitespace in the POSIX path tail is a known round-trip bug tracked by the xfail test below;
    # interior trailing-space segments (e.g. "/trail /sub") remain covered here.
    assume(not canonical.endswith((" ", "\t")))
    assert canonicalize_remote_uri(canonical) == canonical

    reparsed = parse_ssh_target(canonical)
    assert reparsed.host == host
    assert reparsed.user == user
    assert reparsed.port == port
    assert reparsed.requested_path == normalize_remote_posix("/", messy_path)
    assert reparsed.canonical_uri() == canonical

    argv = build_ssh_argv(reparsed)
    sep_idx = argv.index("--")
    assert argv[sep_idx + 1] == reparsed.ssh_destination()
    assert argv[sep_idx + 2] == REMOTE_BOOTSTRAP_CMD


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Real bug in src/penna/utils/remote.py:270: parse_ssh_target rejects "
        "trailing whitespace in valid POSIX path tails from workdir_override/canonical_uri"
    ),
)
def test_remote_target_canonical_uri_trailing_space_roundtrip_bug() -> None:
    """Valid POSIX paths ending with a space should round-trip canonical_uri/canonicalize_remote_uri."""
    target = parse_ssh_target("devbox", workdir_override="/srv/trail ")
    uri = target.canonical_uri()
    assert canonicalize_remote_uri(uri) == uri


_CTRL_CHAR = st.integers(min_value=0, max_value=31).map(chr) | st.just("\x7f")
_WHITESPACE_CHAR = st.sampled_from([" ", "\t", "\n", "\r", "\v", "\f"])


@_PROPS
@given(
    prefix=st.from_regex(r"-{1,2}[a-zA-Z0-9=]{0,10}", fullmatch=True),
    host=_SAFE_DNS_HOST,
    user=_SAFE_USER,
    ctrl=st.one_of(_CTRL_CHAR, _WHITESPACE_CHAR),
    bad_port=st.one_of(
        st.integers(max_value=0).map(str),
        st.integers(min_value=65536, max_value=999999).map(str),
        st.sampled_from(["abc", "²²", ""]),
    ),
)
def test_prop_parse_ssh_target_rejects_option_injection_control_chars_and_bad_ports(
    prefix: str,
    host: str,
    user: str,
    ctrl: str,
    bad_port: str,
) -> None:
    """Option-like leading dashes, whitespace/control chars, and out-of-range ports always raise ValueError."""
    bad_inputs = [
        prefix,
        f"{prefix}:/srv/app",
        f"{prefix}@{host}",
        f"{user}@{prefix}",
        f"ssh://{prefix}/srv/app",
        f"ssh://{prefix}@{host}/srv/app",
        f"ssh://{user}@{prefix}/srv/app",
        f"{ctrl}{host}",
        f"{host}{ctrl}",
        f"{user}{ctrl}@{host}",
        f"{host}:/srv/{ctrl}app",
        f"ssh://{host}:{bad_port}/srv/app",
    ]
    for raw in bad_inputs:
        with pytest.raises(ValueError):
            parse_ssh_target(raw)

    base = parse_ssh_target(host)
    with pytest.raises(ValueError):
        base.with_resolved_path("/srv/\x00app")
    with pytest.raises(ValueError):
        parse_ssh_target(host, workdir_override="/srv/\x00app")


_SAFE_REL_SEG = st.from_regex(r"[A-Za-z0-9_-]{1,8}", fullmatch=True)


@_PROPS
@given(
    base_parts=st.lists(_SAFE_REL_SEG, min_size=1, max_size=3),
    child_parts=st.lists(_SAFE_REL_SEG, min_size=1, max_size=3),
    escape_depth=st.integers(min_value=1, max_value=4),
)
def test_prop_remote_posix_containment_and_rel_path_invariants(
    base_parts: list[str],
    child_parts: list[str],
    escape_depth: int,
) -> None:
    """normalize_remote_posix is idempotent; containment rejects siblings/case/traversal/NUL; rel_path round-trips."""
    base = "/" + "/".join(base_parts)
    child = base + "/" + "/".join(child_parts)
    rel_input = "/".join(child_parts)

    norm = normalize_remote_posix(base, rel_input)
    assert norm == child
    assert norm.startswith("/") and not norm.startswith("//")
    assert normalize_remote_posix(base, norm) == norm

    # Containment invariants
    assert remote_is_relative_to(base, base) is True
    assert remote_is_relative_to(child, base) is True
    assert remote_is_relative_to(base + "2/" + child_parts[0], base) is False
    assert remote_is_relative_to(child + "\x00", base) is False
    assert remote_is_relative_to(rel_input, base) is False

    # Strict POSIX case sensitivity
    swapped_base = "/" + "/".join(p.swapcase() if p.isalpha() else p for p in base_parts)
    if swapped_base != base:
        assert remote_is_relative_to(swapped_base + "/" + child_parts[0], base) is False

    # Traversal escaping base is rejected
    ups = "/".join([".."] * (len(base_parts) + escape_depth - 1))
    escaping = f"{base}/{ups}/escaped"
    assert remote_is_relative_to(escaping, base) is False

    # remote_rel_path round-trip
    rel = remote_rel_path(base, child)
    assert not rel.startswith("/") and not rel.startswith("..")
    assert normalize_remote_posix(base, rel) == child
    assert remote_rel_path(base, base) == "."

    sibling = base + "2/other"
    assert remote_rel_path(base, sibling) == sibling

    # '~' without home fails closed
    with pytest.raises(ValueError):
        normalize_remote_posix(base, "~/secret", home=None)


@_PROPS
@given(
    suffix=st.from_regex(r"[a-z0-9_]{1,10}", fullmatch=True),
    parent=st.sampled_from(["", "/srv/app/", "sub/"]),
)
def test_prop_remote_secret_env_name_case_sensitive_posix(suffix: str, parent: str) -> None:
    """POSIX secret env matching is case-sensitive, exempts templates, and ignores Windows ADS/trailing spaces."""
    assert is_remote_secret_env_name(f"{parent}.env") is True
    expected = suffix not in ("example", "sample", "template")
    assert is_remote_secret_env_name(f"{parent}.env.{suffix}") is expected
    assert is_remote_secret_env_name(f"{parent}.ENV") is False
    assert is_remote_secret_env_name(f"{parent}.Env.{suffix}") is False
    assert is_remote_secret_env_name(f"{parent}.env:stream") is False
    assert is_remote_secret_env_name(f"{parent}.env ") is False


# ---------------------------------------------------------------------------
# 2. Remote worker / NDJSON transport (src/penna/tools/remote/)
# ---------------------------------------------------------------------------

_MALFORMED_LINE = st.one_of(
    st.just(""),
    st.just("   "),
    st.just("Welcome to Ubuntu 24.04"),
    st.just("{broken json"),
    st.just("123"),
    st.just('"banner"'),
    st.just("true"),
    st.just("null"),
    st.just("[1, 2, 3]"),
    st.just('{"id": true, "ok": true, "result": {}}'),
    st.just('{"id": 999, "ok": true, "result": {"leak": 1}}'),
    st.text(alphabet="{}[]:,\"abc123\t ", max_size=24),
)


@_PROPS
@given(noise=st.lists(_MALFORMED_LINE, min_size=1, max_size=12))
def test_prop_transport_dispatch_line_ignores_malformed_and_unrelated_frames(
    noise: list[str],
) -> None:
    """Malformed, non-dict, bool-id, and unknown-id lines never crash or disturb pending requests."""
    async def _run() -> None:
        transport = SshPipeTransport(RemoteTarget(host="h", requested_path="/srv/app"))
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, object]] = loop.create_future()
        from penna.tools.remote.transport import _PendingRequest

        transport._pending[7] = _PendingRequest(future=fut, on_stream=None)
        for line in noise:
            await transport._dispatch_line(line)
        assert not fut.done()

    asyncio.run(_run())


@_PROPS
@given(
    payload=st.dictionaries(
        st.from_regex(r"[a-z_]{1,8}", fullmatch=True),
        st.one_of(st.none(), st.booleans(), st.integers(-1000, 1000), st.text(max_size=20)),
        max_size=6,
    ),
    stream_chunks=st.lists(st.text(max_size=20), max_size=5),
    err_code=st.from_regex(r"[a-z_]{1,12}", fullmatch=True),
    err_msg=st.text(min_size=1, max_size=30),
)
def test_prop_transport_dispatch_line_roundtrip_stream_ok_and_error(
    payload: dict[str, object],
    stream_chunks: list[str],
    err_code: str,
    err_msg: str,
) -> None:
    """Valid NDJSON stream, ok, and error frames round-trip exact values including Unicode and control chars."""
    async def _run() -> None:
        from penna.tools.remote.transport import _PendingRequest

        transport = SshPipeTransport(RemoteTarget(host="h", requested_path="/srv/app"))
        loop = asyncio.get_running_loop()

        seen_chunks: list[str] = []
        ok_fut: asyncio.Future[dict[str, object]] = loop.create_future()
        transport._pending[1] = _PendingRequest(
            future=ok_fut,
            on_stream=lambda _s, d: seen_chunks.append(d),
        )
        for chunk in stream_chunks:
            frame = json.dumps({"id": 1, "stream": "stdout", "data": chunk}, ensure_ascii=False)
            await transport._dispatch_line(frame)
        assert seen_chunks == stream_chunks
        assert not ok_fut.done()

        ok_frame = json.dumps({"id": 1, "ok": True, "result": payload}, ensure_ascii=False)
        await transport._dispatch_line(ok_frame)
        assert ok_fut.result() == payload

        err_fut: asyncio.Future[dict[str, object]] = loop.create_future()
        transport._pending[2] = _PendingRequest(future=err_fut, on_stream=None)
        err_frame = json.dumps(
            {"id": 2, "ok": False, "error": {"code": err_code, "message": err_msg}},
            ensure_ascii=False,
        )
        await transport._dispatch_line(err_frame)
        with pytest.raises(RemoteRpcError) as exc_info:
            err_fut.result()
        assert exc_info.value.code == err_code
        assert exc_info.value.message == err_msg

    asyncio.run(_run())


_WORKER_INFO_FIELDS = (
    "cwd",
    "home",
    "platform",
    "shell",
    "python_version",
    "has_rg",
    "has_git",
    "is_git_repo",
    "git_root",
    "pid",
)


@_PROPS
@given(bad_field=st.sampled_from(_WORKER_INFO_FIELDS))
def test_prop_transport_parse_worker_info_rejects_wrong_types_and_bool_as_int(
    bad_field: str,
) -> None:
    """_parse_worker_info enforces strict field types (including rejecting bool for pid)."""
    valid: dict[str, object] = {
        "cwd": "/srv/app",
        "home": "/home/alice",
        "platform": "linux",
        "shell": "/bin/bash",
        "python_version": "3.12.3",
        "has_rg": True,
        "has_git": True,
        "is_git_repo": False,
        "git_root": None,
        "pid": 42,
    }
    info = _parse_worker_info(valid)
    assert info.pid == 42

    mutated = dict(valid)
    if bad_field == "pid":
        mutated[bad_field] = True
    elif bad_field in ("has_rg", "has_git", "is_git_repo"):
        mutated[bad_field] = 1
    else:
        mutated[bad_field] = 123
    with pytest.raises(RemoteConnectionError):
        _parse_worker_info(mutated)


@_PROPS
@given(data=st.binary(max_size=256))
def test_prop_backend_decode_b64_roundtrip_and_rejects_invalid(data: bytes) -> None:
    """_decode_b64 round-trips arbitrary binary payloads and rejects non-ASCII/corrupt inputs."""
    encoded = base64.b64encode(data).decode("ascii")
    assert _decode_b64(encoded, "ctx") == data
    with pytest.raises(RemoteConnectionError):
        _decode_b64("café", "ctx")
    with pytest.raises(RemoteConnectionError):
        _decode_b64("!!!not-base64!!!", "ctx")


@_PROPS
@given(
    normal_names=st.lists(
        st.from_regex(r"[a-zA-Z0-9_]{1,10}\.py", fullmatch=True),
        min_size=1,
        max_size=5,
        unique=True,
    ),
    secret_suffix=st.from_regex(r"[a-z]{1,8}", fullmatch=True).filter(
        lambda s: s not in ("example", "sample", "template")
    ),
)
def test_prop_backend_parse_dir_entries_drops_remote_secrets(
    normal_names: list[str],
    secret_suffix: str,
) -> None:
    """_parse_dir_entries always strips POSIX .env secrets while preserving templates and ordinary files."""
    raw_entries: list[dict[str, object]] = [
        {"name": n, "is_dir": False} for n in normal_names
    ] + [
        {"name": ".env", "is_dir": False},
        {"name": f".env.{secret_suffix}", "is_dir": False},
        {"name": ".env.example", "is_dir": False},
    ]
    parsed = _parse_dir_entries({"entries": raw_entries}, "entries", "listdir")
    names = [e.name for e in parsed]
    assert ".env" not in names
    assert f".env.{secret_suffix}" not in names
    assert ".env.example" in names
    for n in normal_names:
        assert n in names

    with pytest.raises(RemoteConnectionError):
        _parse_dir_entries({"entries": ["bad"]}, "entries", "listdir")


def test_prop_remote_worker_write_read_roundtrip_and_bounded_read() -> None:
    """Real loopback worker preserves arbitrary bytes/sha256 and enforces max_bytes read bounds."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        loop = asyncio.new_event_loop()
        ws = RemoteWorkspace(
            RemoteTarget(host="loopback.test", requested_path=str(root)),
            command_factory=_loopback_cmd,
        )
        try:
            loop.run_until_complete(ws.connect())

            @_PROPS_IPC
            @given(
                name=st.from_regex(r"f_[a-z0-9]{1,8}\.bin", fullmatch=True),
                data=st.binary(max_size=1024),
                max_bytes=st.integers(min_value=1, max_value=1024),
            )
            def _check(name: str, data: bytes, max_bytes: int) -> None:
                expected_sha = hashlib.sha256(data).hexdigest()
                wres = loop.run_until_complete(ws.write_file(name, data))
                assert wres.size == len(data)
                assert wres.sha256 == expected_sha

                full = loop.run_until_complete(ws.read_file(name))
                assert full.too_large is False
                assert full.data == data
                assert full.sha256 == expected_sha

                bounded = loop.run_until_complete(ws.read_file(name, max_bytes=max_bytes))
                assert bounded.size == len(data)
                assert bounded.sha256 == expected_sha
                if len(data) > max_bytes:
                    assert bounded.too_large is True
                    assert bounded.data is None
                else:
                    assert bounded.too_large is False
                    assert bounded.data == data

            _check()
        finally:
            loop.run_until_complete(ws.aclose())
            loop.close()


def test_prop_remote_worker_atomic_edit_and_oversized_non_mutation() -> None:
    """Real loopback edit_file rejects missing/ambiguous/oversized edits without mutating disk."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        loop = asyncio.new_event_loop()
        ws = RemoteWorkspace(
            RemoteTarget(host="loopback.test", requested_path=str(root)),
            command_factory=_loopback_cmd,
        )
        try:
            loop.run_until_complete(ws.connect())

            @_PROPS_IPC
            @given(
                count=st.integers(min_value=0, max_value=4),
                token=st.from_regex(r"TOK_[A-Z0-9]{3,6}", fullmatch=True),
                replacement=st.from_regex(r"REP_[a-z0-9]{3,16}", fullmatch=True),
                replace_all=st.booleans(),
                tight_cap=st.booleans(),
            )
            def _check(
                count: int,
                token: str,
                replacement: str,
                replace_all: bool,
                tight_cap: bool,
            ) -> None:
                text = " | ".join([token] * count) if count > 0 else "no match here"
                path = root / "edit_target.txt"
                loop.run_until_complete(ws.write_file("edit_target.txt", text))
                before_bytes = text.encode("utf-8")
                expected_after = (
                    text.replace(token, replacement)
                    if replace_all
                    else text.replace(token, replacement, 1)
                ).encode("utf-8")
                max_bytes = 4 if tight_cap else max(len(before_bytes), len(expected_after)) + 64

                if len(before_bytes) > max_bytes:
                    with pytest.raises(RemoteRpcError) as exc:
                        loop.run_until_complete(
                            ws.edit_file("edit_target.txt", token, replacement, replace_all=replace_all, max_bytes=max_bytes)
                        )
                    assert exc.value.code == "too_large"
                    assert path.read_bytes() == before_bytes
                elif count == 0:
                    with pytest.raises(RemoteRpcError) as exc:
                        loop.run_until_complete(
                            ws.edit_file("edit_target.txt", token, replacement, replace_all=replace_all, max_bytes=max_bytes)
                        )
                    assert exc.value.code == "not_found_match"
                    assert path.read_bytes() == before_bytes
                elif count > 1 and not replace_all:
                    with pytest.raises(RemoteRpcError) as exc:
                        loop.run_until_complete(
                            ws.edit_file("edit_target.txt", token, replacement, replace_all=False, max_bytes=max_bytes)
                        )
                    assert exc.value.code == "ambiguous_match"
                    assert path.read_bytes() == before_bytes
                else:
                    eres = loop.run_until_complete(
                        ws.edit_file("edit_target.txt", token, replacement, replace_all=replace_all, max_bytes=max_bytes)
                    )
                    assert eres.replacements == (count if replace_all else 1)
                    assert eres.before_bytes == before_bytes
                    assert eres.after_bytes == expected_after
                    assert eres.sha256 == hashlib.sha256(expected_after).hexdigest()
                    assert path.read_bytes() == expected_after

                assert ws.state is ConnectionState.READY

            _check()
        finally:
            loop.run_until_complete(ws.aclose())
            loop.close()


def test_prop_remote_worker_staleness_and_nul_path_keep_pipe_ready() -> None:
    """Stale sha256 never overwrites disk; embedded NUL paths return invalid_params without killing worker."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        loop = asyncio.new_event_loop()
        ws = RemoteWorkspace(
            RemoteTarget(host="loopback.test", requested_path=str(root)),
            command_factory=_loopback_cmd,
        )
        try:
            loop.run_until_complete(ws.connect())
            initial = b"initial-content\n"
            loop.run_until_complete(ws.write_file("guard.txt", initial))

            @_PROPS_IPC
            @given(
                wrong_sha=st.from_regex(r"[0-9a-f]{64}", fullmatch=True).filter(
                    lambda s: s != hashlib.sha256(initial).hexdigest()
                ),
                prefix=st.from_regex(r"[a-z]{1,6}", fullmatch=True),
                suffix=st.from_regex(r"[a-z]{1,6}", fullmatch=True),
            )
            def _check(wrong_sha: str, prefix: str, suffix: str) -> None:
                with pytest.raises(RemoteRpcError) as stale:
                    loop.run_until_complete(
                        ws.write_file("guard.txt", b"overwrite", expected_sha256=wrong_sha)
                    )
                assert stale.value.code == "stale_file"
                assert (root / "guard.txt").read_bytes() == initial

                bad_path = f"{prefix}\x00{suffix}"
                for coro in (
                    ws.stat(bad_path),
                    ws.read_file(bad_path),
                    ws.write_file(bad_path, b"x"),
                ):
                    with pytest.raises(RemoteRpcError) as nul_err:
                        loop.run_until_complete(coro)
                    assert nul_err.value.code == "invalid_params"

                assert ws.state is ConnectionState.READY

            _check()
            assert loop.run_until_complete(ws.transport.request("ping", {})) == {"ok": True}
        finally:
            loop.run_until_complete(ws.aclose())
            loop.close()


def test_prop_remote_worker_glob_hides_secrets_and_internal_penna() -> None:
    """Real loopback glob never exposes .env secrets, .penna/settings.local.json, or .penna/traces/*."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        loop = asyncio.new_event_loop()
        ws = RemoteWorkspace(
            RemoteTarget(host="loopback.test", requested_path=str(root)),
            command_factory=_loopback_cmd,
        )
        try:
            loop.run_until_complete(ws.connect())
            (root / ".penna" / "traces").mkdir(parents=True)
            (root / ".penna" / "settings.local.json").write_text("{}", encoding="utf-8")
            (root / ".penna" / "traces" / "trace.json").write_text("{}", encoding="utf-8")
            (root / ".env").write_text("K=1", encoding="utf-8")
            (root / ".env.example").write_text("K=placeholder", encoding="utf-8")

            @_PROPS_IPC
            @given(
                sub=st.from_regex(r"[a-z]{1,6}", fullmatch=True),
                env_sfx=st.from_regex(r"[a-z]{1,6}", fullmatch=True).filter(
                    lambda s: s not in ("example", "sample", "template")
                ),
            )
            def _check(sub: str, env_sfx: str) -> None:
                d = root / sub
                d.mkdir(exist_ok=True)
                secret_file = d / f".env.{env_sfx}"
                secret_file.write_text("SECRET=1", encoding="utf-8")
                safe_file = d / "ok.txt"
                safe_file.write_text("ok", encoding="utf-8")

                gres = loop.run_until_complete(ws.glob(".", "**/*", max_matches=200))
                assert f"{sub}/.env.{env_sfx}" not in gres.matches
                assert ".env" not in gres.matches
                assert ".penna/settings.local.json" not in gres.matches
                assert ".penna/traces/trace.json" not in gres.matches
                assert ".env.example" in gres.matches
                assert f"{sub}/ok.txt" in gres.matches

            _check()
        finally:
            loop.run_until_complete(ws.aclose())
            loop.close()


# ---------------------------------------------------------------------------
# 3. Permission Engine local + remote (src/penna/permission/engine.py)
# ---------------------------------------------------------------------------

_LC_SEG = st.from_regex(r"[a-z0-9_]{1,8}", fullmatch=True).filter(
    lambda s: s not in ("con", "prn", "aux", "nul")
)


@_PROPS
@given(
    dir_seg=_LC_SEG,
    file_stem=_LC_SEG,
    ext=st.sampled_from([".py", ".txt", ".md"]),
    spec_kind=st.sampled_from(["bare", "rel", "glob", "home", "abs"]),
)
def test_prop_read_deny_filter_local_and_remote_parity(
    dir_seg: str,
    file_stem: str,
    ext: str,
    spec_kind: str,
) -> None:
    """read_deny_filter and read_deny_filter_remote agree on lowercase POSIX-compatible paths across rule shapes."""
    filename = f"{file_stem}{ext}"
    with tempfile.TemporaryDirectory() as td:
        base = Path(td).resolve()
        work = base / "work"
        home = base / "home"
        work.mkdir()
        home.mkdir()

        if spec_kind == "bare":
            spec = filename
            local_target = work / dir_seg / filename
            remote_target = f"/srv/app/{dir_seg}/{filename}"
        elif spec_kind == "rel":
            spec = f"{dir_seg}/{filename}"
            local_target = work / dir_seg / filename
            remote_target = f"/srv/app/{dir_seg}/{filename}"
        elif spec_kind == "glob":
            spec = f"{dir_seg}/**/*{ext}"
            local_target = work / dir_seg / "nested" / filename
            remote_target = f"/srv/app/{dir_seg}/nested/{filename}"
        elif spec_kind == "home":
            spec = f"~/{dir_seg}/*{ext}"
            local_target = home / dir_seg / filename
            remote_target = f"/home/alice/{dir_seg}/{filename}"
        else:
            if os.name == "nt":
                drive = work.drive.rstrip(":").lower()
                spec = f"//{drive}/etc/**"
                local_target = Path(f"{drive.upper()}:/etc/{dir_seg}/{filename}")
                remote_target = f"/{drive}/etc/{dir_seg}/{filename}"
            else:
                spec = "//etc/**"
                local_target = Path(f"/etc/{dir_seg}/{filename}")
                remote_target = f"/etc/{dir_seg}/{filename}"

        engine = PermissionEngine.from_strings(deny=[f"Read({spec})"])
        local_scope = CheckScope("default", work)
        remote_scope = _make_remote_scope("default", workdir="/srv/app", home="/home/alice")

        with mock.patch.dict(os.environ, {"HOME": str(home), "USERPROFILE": str(home)}):
            f_local = engine.read_deny_filter(local_scope)
            f_remote = engine.read_deny_filter_remote(remote_scope)
            assert f_local is not None and f_remote is not None
            assert f_local(local_target) is True
            assert f_remote(remote_target) is True

            # Non-matching sibling file agrees
            other_local = work / "other" / f"{file_stem}.log"
            other_remote = f"/srv/app/other/{file_stem}.log"
            assert f_local(other_local) == f_remote(other_remote)

        # Remote filter fails closed on NUL bytes and unexpandable '~'
        assert f_remote("/srv/app/bad\x00file") is True
        no_home_filter = engine.read_deny_filter_remote(
            _make_remote_scope("default", workdir="/srv/app", home=None)
        )
        if spec_kind == "home":
            assert no_home_filter is None
        else:
            assert no_home_filter is not None
            assert no_home_filter("~/secret") is True


@_PROPS
@given(
    mode=st.sampled_from(MODES),
    perm_idx=st.integers(min_value=0, max_value=5),
    has_deny=st.booleans(),
    has_ask=st.booleans(),
    is_remote=st.booleans(),
    tool_name=st.sampled_from(["Read", "Edit", "Bash"]),
)
def test_prop_permission_rule_precedence_deny_ask_allow_order_independent(
    mode: str,
    perm_idx: int,
    has_deny: bool,
    has_ask: bool,
    is_remote: bool,
    tool_name: str,
) -> None:
    """deny > ask > allow holds in every mode, local or remote, regardless of rule list ordering."""
    if tool_name == "Read":
        base_rules = ["Read", "Read(./**)", "Read(src/app.py)"]
        args = {"file_path": "src/app.py"}
    elif tool_name == "Edit":
        base_rules = ["Edit", "Edit(./**)", "Edit(src/app.py)"]
        args = {"file_path": "src/app.py", "old_string": "a", "new_string": "b"}
    else:
        base_rules = ["Bash", "Bash(cat:*)", "Read(src/app.py)"]
        args = {"command": "cat src/app.py"}

    ordered = list(list(itertools.permutations(base_rules))[perm_idx % 6])
    deny = ordered if has_deny else []
    ask = ordered if has_ask else []
    allow = list(reversed(ordered))
    engine = PermissionEngine.from_strings(allow=allow, ask=ask, deny=deny)
    tool = _TOOLS.get(tool_name)
    assert tool is not None

    with tempfile.TemporaryDirectory() as td:
        scope = (
            _make_remote_scope(mode, workdir="/srv/app", home="/home/alice")
            if is_remote
            else CheckScope(mode, Path(td).resolve())
        )
        verdict = engine.check(scope, tool, args).verdict
        if has_deny:
            assert verdict == "deny"
        elif has_ask and not (mode == "plan" and tool_name == "Edit"):
            assert verdict != "allow"
        elif mode == "plan" and tool_name == "Edit":
            assert verdict == "deny"


@_PROPS
@given(
    secret=st.sampled_from([".env", ".env.local", ".env.production", ".penna/settings.local.json"]),
    mode=st.sampled_from(["default", "acceptEdits", "auto", "dontAsk", "plan"]),
    use_bash=st.booleans(),
)
def test_prop_remote_secret_paths_and_plan_mode_monotonicity(
    secret: str,
    mode: str,
    use_bash: bool,
) -> None:
    """Secret remote files are never allowed via session_allow; Plan Mode denies all mutating remote tools."""
    scope = _make_remote_scope(mode, workdir="/srv/app", home="/home/alice")
    engine = PermissionEngine.from_strings()
    # Populate session_allow broadly: guarded secret paths must still refuse session_allow.
    engine.session_allow = list(PermissionEngine.from_strings(allow=["Read", "Edit", "Bash"]).allow)
    if use_bash:
        tool = _TOOLS.get("Bash")
        args = {"command": f"cat {secret}"}
    else:
        tool = _TOOLS.get("Read")
        args = {"file_path": secret}
    assert tool is not None
    assert engine.check(scope, tool, args).verdict != "allow"

    # Plan Mode denies every strictly mutating tool even with blanket allow + session_allow.
    plan_scope = _make_remote_scope("plan", workdir="/srv/app", home="/home/alice")
    for t in _TOOLS.tools.values():
        if t.kind == "bash":
            sample_args = {"command": "rm -rf target"}
        elif t.kind == "edit":
            sample_args = {"file_path": "src/a.py", "content": "x", "old_string": "a", "new_string": "b"}
        elif t.kind == "browser":
            sample_args = {"action": "click", "selector": "#ok"}
        else:
            sample_args = {}
        if not t.is_read_only(sample_args) and not t.needs_user:
            plan_engine = PermissionEngine.from_strings(allow=[t.name])
            plan_engine.session_allow = list(plan_engine.allow)
            assert plan_engine.check(plan_scope, t, sample_args).verdict == "deny", t.name


@_PROPS
@given(
    target_path=st.sampled_from([
        "/srv/app/Secret.txt",
        "/srv/app/secret.txt",
        "/etc/Shadow",
        "/etc/shadow",
        "/home/alice/keys/id.pem",
        "/home/alice/keys/id.txt",
        "Secret.txt",
        "src/main.py",
    ]),
    rules=st.lists(
        st.sampled_from(["Read(Secret.txt)", "Read(//etc/Shadow)", "Read(~/keys/*.pem)", "Read(src/*.py)"]),
        min_size=1,
        max_size=4,
        unique=True,
    ),
)
def test_prop_remote_read_deny_filter_matches_check_oracle(
    target_path: str,
    rules: list[str],
) -> None:
    """read_deny_filter_remote agrees exactly with PermissionEngine.check(..., Read, ...) for Read deny rules."""
    scope = _make_remote_scope("default", workdir="/srv/app", home="/home/alice")
    engine = PermissionEngine.from_strings(deny=rules)
    denied_fn = engine.read_deny_filter_remote(scope)
    assert denied_fn is not None
    read_tool = _TOOLS.get("Read")
    assert read_tool is not None
    check_denied = engine.check(scope, read_tool, {"file_path": target_path}).verdict == "deny"
    assert denied_fn(target_path) is check_denied


# ---------------------------------------------------------------------------
# 4. Context Compaction (src/penna/context/compact.py)
# ---------------------------------------------------------------------------

def _make_tool_pair(
    call_id: str,
    tool_name: str,
    args: dict[str, object],
    output: str,
) -> list[dict[str, object]]:
    return [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": tool_name, "arguments": json.dumps(args, ensure_ascii=False)},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": output},
    ]


@_PROPS
@given(
    rounds=st.lists(
        st.tuples(
            st.sampled_from(["call_0", "call_1", "call_2"]),
            st.sampled_from(["Read", "Bash", "Write", "Skill", "AskUser"]),
            st.integers(min_value=50, max_value=1500),
        ),
        min_size=2,
        max_size=10,
    ),
    keep=st.integers(min_value=0, max_value=5),
)
def test_prop_clear_old_tool_outputs_pairing_keep_idempotence_and_monotonicity(
    rounds: list[tuple[str, str, int]],
    keep: int,
) -> None:
    """clear_old_tool_outputs preserves pairing (even with reused call_ids), keeps recent & KEPT_TOOLS, is monotonic & idempotent."""
    msgs: list[dict[str, object]] = [{"role": "user", "content": "start task"}]
    for idx, (cid, name, size) in enumerate(rounds):
        if name == "Read":
            body = "\n".join(f"{ln}\tline {ln} " + ("x" * 20) for ln in range(1, max(3, size // 30)))
            args: dict[str, object] = {"file_path": f"src/mod_{idx}.py"}
        elif name == "Write":
            body = "W" * size
            args = {"file_path": f"src/mod_{idx}.py", "content": "c" * (size * 5 if size > 900 else 20)}
        else:
            body = f"{name}-{idx}-" + ("a" * size)
            args = {"command": "echo hi"} if name == "Bash" else {"name": f"s{idx}"}
        msgs.extend(_make_tool_pair(cid, name, args, body))

    before_tokens = estimate_tokens(msgs)
    before_tool_contents = [m["content"] for m in msgs if m.get("role") == "tool"]
    tool_names = [name for _, name, _ in rounds]

    cleared = clear_old_tool_outputs(msgs, keep=keep, path_for=lambda cid: f".penna/out/{cid}.txt")
    _assert_strict_tool_pairing(msgs)

    after_tokens = estimate_tokens(msgs)
    assert after_tokens <= before_tokens

    tool_msgs = [m for m in msgs if m.get("role") == "tool"]
    # Recent `keep` results are untouched (when keep > 0).
    if keep > 0:
        for idx in range(max(0, len(tool_msgs) - keep), len(tool_msgs)):
            assert tool_msgs[idx]["content"] == before_tool_contents[idx]
    # KEPT_TOOLS (Skill, AskUser) are never cleared.
    for idx, name in enumerate(tool_names):
        if name in KEPT_TOOLS:
            assert tool_msgs[idx]["content"] == before_tool_contents[idx]

    # Externalized assistant args remain valid JSON dicts.
    for m in msgs:
        tcs = m.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                parsed = json.loads(tc["function"]["arguments"])
                assert isinstance(parsed, dict)

    # Idempotence: second pass clears nothing and keeps tokens identical.
    second_cleared = clear_old_tool_outputs(msgs, keep=keep, path_for=lambda cid: f".penna/out/{cid}.txt")
    assert second_cleared == []
    assert estimate_tokens(msgs) == after_tokens
    if cleared:
        assert after_tokens < before_tokens


@_PROPS
@given(
    tool_name=st.sampled_from(["Write", "Edit", "MultiEdit", "Bash"]),
    payload_size=st.integers(min_value=4500, max_value=9000),
    malformed=st.booleans(),
    failed=st.booleans(),
    keep_recent=st.integers(min_value=0, max_value=1),
)
def test_prop_externalize_tool_call_inputs_valid_json_idempotent_and_monotonic(
    tool_name: str,
    payload_size: int,
    malformed: bool,
    failed: bool,
    keep_recent: int,
) -> None:
    """externalize_tool_call_inputs rewrites eligible oversized inputs into valid JSON stubs with context pointers."""
    raw_args = (
        '{"file_path":"a.py","broken":"' + ("Z" * payload_size)
        if malformed
        else json.dumps({"file_path": "a.py", "content": "Z" * payload_size})
    )
    result_text = "Error: failed to run" if failed else "ok"
    msgs: list[dict[str, object]] = [
        {"role": "user", "content": "do it"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": tool_name, "arguments": raw_args}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": result_text},
    ]
    before_tokens = estimate_tokens(msgs)
    out, changed = externalize_tool_call_inputs(
        msgs,
        keep_recent_tool_results=keep_recent,
        session_path="session.jsonl",
    )
    _assert_strict_tool_pairing(out)
    after_tokens = estimate_tokens(out)
    assert after_tokens <= before_tokens

    should_rewrite = malformed or failed or keep_recent == 0
    if should_rewrite:
        assert changed == 1
        assert after_tokens < before_tokens
        stub = json.loads(out[1]["tool_calls"][0]["function"]["arguments"])
        assert isinstance(stub, dict)
        assert stub.get("_externalized") is True
        assert "<context-pointer" in str(stub.get("context_pointer", ""))

    # Idempotence
    out2, changed2 = externalize_tool_call_inputs(
        out,
        keep_recent_tool_results=keep_recent,
        session_path="session.jsonl",
    )
    assert changed2 == 0
    assert estimate_tokens(out2) == after_tokens


@_PROPS
@given(
    tool_count=st.integers(min_value=1, max_value=6),
    body_size=st.integers(min_value=400, max_value=2400),
    target_tokens=st.integers(min_value=100, max_value=2000),
    with_header=st.booleans(),
)
def test_prop_progressive_hard_truncate_monotonic_header_safe_and_paired(
    tool_count: int,
    body_size: int,
    target_tokens: int,
    with_header: bool,
) -> None:
    """progressive_hard_truncate never increases tokens, preserves pairing, and protects summary header at index 0."""
    header = "<conversation-summary>\nImportant summary state\n</conversation-summary>"
    msgs: list[dict[str, object]] = [
        {"role": "user", "content": header if with_header else ("user prompt " * 20)}
    ]
    for i in range(tool_count):
        msgs.extend(_make_tool_pair(f"c{i}", "Bash", {"command": "echo x"}, "output line\n" * (body_size // 12)))

    before_tokens = estimate_tokens(msgs)
    out, _ = progressive_hard_truncate(
        msgs,
        target_tokens=target_tokens,
        path_for=lambda cid: f".penna/out/{cid}.txt",
        session_path="session.jsonl",
    )
    after_tokens = estimate_tokens(out)
    assert after_tokens <= before_tokens
    _assert_strict_tool_pairing(out)
    if with_header:
        assert out[0]["content"] == header


@_PROPS
@given(
    a=st.text(max_size=60),
    b=st.text(max_size=60),
    w1=st.integers(min_value=2000, max_value=200_000),
    delta=st.integers(min_value=0, max_value=100_000),
    path=st.from_regex(r"src/[a-z_]{1,8}\.py", fullmatch=True),
    tag_variant=st.sampled_from([
        "<conversation-summary>",
        "</conversation-summary>",
        "<CONVERSATION-SUMMARY>",
        "<end-of-recovery-header/>",
        "<end-of-recovery-header />",
        "<END-OF-RECOVERY-HEADER/>",
    ]),
)
def test_prop_compact_primitives_pointers_tags_thresholds_and_quarters(
    a: str,
    b: str,
    w1: int,
    delta: int,
    path: str,
    tag_variant: str,
) -> None:
    """Context pointers are detected as cleared, sanitize_summary_tags is idempotent, thresholds & text_quarters are monotonic/additive."""
    assert is_cleared(context_pointer(path, kind="file_read", lines="1-10", bytes_count=128)) is True
    assert is_cleared(cleared_placeholder(path)) is True
    assert is_cleared(cleared_placeholder("")) is True
    assert is_cleared(read_cleared_placeholder({"file_path": path}, "1\thello world\n2\tfoo")) is True

    dirty = f"before {tag_variant} middle {tag_variant} after"
    cleaned = sanitize_summary_tags(dirty)
    assert sanitize_summary_tags(cleaned) == cleaned
    assert "<conversation-summary>" not in cleaned.lower()
    assert "</conversation-summary>" not in cleaned.lower()
    assert "end-of-recovery-header" not in cleaned.lower()

    w2 = w1 + delta
    c1, s1 = compute_compaction_thresholds(w1, clear_ratio=0.6, summary_ratio=0.8)
    c2, s2 = compute_compaction_thresholds(w2, clear_ratio=0.6, summary_ratio=0.8)
    assert 1 <= c1 <= s1
    assert 1 <= c2 <= s2
    assert c1 <= c2
    assert s1 <= s2

    assert text_quarters(a + b) == text_quarters(a) + text_quarters(b)
    assert estimate_text(a) <= estimate_text(a + b)


@_PROPS
@given(
    budget=st.integers(min_value=0, max_value=1800),
    max_files=st.integers(min_value=0, max_value=4),
    large_lines=st.integers(min_value=20, max_value=220),
    include_secret=st.booleans(),
)
def test_prop_rehydrate_modified_files_budget_secrets_pointer_and_tag_escape(
    budget: int,
    max_files: int,
    large_lines: int,
    include_secret: bool,
) -> None:
    """rehydrate_modified_files enforces budget/max_files, blocks secrets/traversal, falls back to outline_pointer, and escapes closing tags."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        small = root / "small.py"
        small.write_text('def ok() -> str:\n    return "</rehydrated-file></rehydrated-files>"\n', encoding="utf-8")

        big = root / "big.py"
        big_text = "\n".join(
            f"def func_{i}(x: int) -> int:\n    return x + {i}"
            for i in range(large_lines)
        )
        big.write_text(big_text, encoding="utf-8")

        candidates = ["small.py", "big.py", "../escape.py"]
        if include_secret:
            (root / ".env").write_text("API_KEY=secret\n", encoding="utf-8")
            (root / "id_ed25519").write_text("PRIVATE KEY\n", encoding="utf-8")
            (root / "server.pem").write_text("CERT\n", encoding="utf-8")
            (root / ".penna").mkdir()
            (root / ".penna" / "settings.local.json").write_text('{"k":"v"}', encoding="utf-8")
            candidates.extend([".env", "id_ed25519", "server.pem", ".penna/settings.local.json"])

        res = rehydrate_modified_files(
            candidates,
            root,
            budget_tokens=budget,
            max_files=max_files,
        )
        assert res.total_tokens <= budget
        assert len(res.files) <= max_files

        returned_paths = {f.path for f in res.files}
        assert "../escape.py" not in returned_paths
        assert returned_paths.isdisjoint({".env", "id_ed25519", "server.pem", ".penna/settings.local.json"})

        for item in res.files:
            if item.mode == "outline_pointer":
                assert "<context-pointer" in item.content
                assert f'path="{item.path}"' in item.content

        rendered = render_rehydrated_files(res)
        if res.files:
            assert rendered.startswith("<rehydrated-files>\n")
            assert rendered.endswith("\n</rehydrated-files>")
            # Embedded closing tags in small.py must be escaped so there is only one real closing wrapper.
            assert rendered.count("\n</rehydrated-files>") == 1
        else:
            assert rendered == ""
