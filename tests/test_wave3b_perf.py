from __future__ import annotations

import asyncio
import inspect
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from penna.context.memory.store import content_sha256
from penna.context.session import Session
from penna.permission import engine as perm_engine
from penna.permission import read_filters as perm_read_filters
from penna.permission.engine import CheckScope, PermissionEngine, _system_dirs
from penna.task.store import TaskStore
from penna.tools.base import ToolContext
from penna.tools.files import edit as files_edit
from penna.tools.files import read as files_read
from penna.tools.files import search as files_search
from penna.tools.mcp.client import MCPClient, MCPHttpClient
from penna.tools.tasks import task_reminder_hook


def test_walk_files_skips_realpath_for_regular_files_and_blocks_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sub = tmp_path / "pkg" / "nested"
    sub.mkdir(parents=True)
    target_a = sub / "a.py"
    target_b = sub / "b.txt"
    target_a.write_text("print('a')\n", encoding="utf-8")
    target_b.write_text("hello\n", encoding="utf-8")
    outside = tmp_path.parent / f"{tmp_path.name}_outside.py"
    outside.write_text("secret\n", encoding="utf-8")
    try:
        link_created = False
        try:
            (sub / "escape.py").symlink_to(outside)
            link_created = True
        except (OSError, NotImplementedError):
            link_created = False

        calls: list[str] = []
        orig_realpath = os.path.realpath

        def spy_realpath(path: str | os.PathLike[str], strict: bool = False) -> str:
            calls.append(os.fspath(path))
            return orig_realpath(path, strict=strict)

        monkeypatch.setattr(os.path, "realpath", spy_realpath)

        found = [
            Path(e.path).name
            for e in files_search.walk_files(
                tmp_path,
                frozenset(),
                file_filter=lambda e: e.name.endswith(".py"),
            )
        ]
        assert found == ["a.py"]
        assert not any(c.endswith("a.py") or c.endswith("b.txt") for c in calls)
        if link_created:
            assert "escape.py" not in found
    finally:
        outside.unlink(missing_ok=True)


def test_read_ledger_bounded_and_single_sha256_on_read_and_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = Session.create(tmp_path)
    ctx = ToolContext(workdir=tmp_path, agent_name="lead", jobs=None, session=session, tool_call_id="call-0")

    for i in range(files_read._READ_LEDGER_MAX_ENTRIES + 10):
        f = tmp_path / f"f{i:03d}.txt"
        f.write_text("\n".join(f"line {k} " + ("x" * 20) for k in range(40)) + "\n", encoding="utf-8")
        ctx.tool_call_id = f"call-{i}"
        out = files_read.read_file({"file_path": f.name}, ctx)
        assert isinstance(out, str) and "line 0" in out

    ledger = session.read_ledger
    assert len(ledger) == files_read._READ_LEDGER_MAX_ENTRIES
    oldest_key = (str((tmp_path / "f000.txt").resolve()), 1, 2000)
    assert oldest_key not in ledger
    for entry in ledger.values():
        assert len(entry["body"]) <= files_read._READ_LEDGER_BODY_PROBE_CHARS
        assert entry["body_len"] > files_read._READ_LEDGER_BODY_PROBE_CHARS

    probe = tmp_path / "probe.txt"
    probe.write_bytes(b"alpha\nbeta\ngamma\n")
    read_bytes_calls = 0
    orig_read_bytes = Path.read_bytes

    def spy_read_bytes(self: Path) -> bytes:
        nonlocal read_bytes_calls
        if self.name == "probe.txt":
            read_bytes_calls += 1
        return orig_read_bytes(self)

    sha_calls = 0
    orig_sha = files_read.content_sha256

    def spy_sha(data: bytes) -> str:
        nonlocal sha_calls
        sha_calls += 1
        return orig_sha(data)

    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)
    monkeypatch.setattr(files_read, "content_sha256", spy_sha)
    monkeypatch.setattr(files_edit, "content_sha256", spy_sha)

    out = files_read.read_file({"file_path": "probe.txt"}, ctx)
    assert isinstance(out, str) and "alpha" in out
    assert read_bytes_calls == 1
    assert sha_calls == 1
    expected_digest = content_sha256(b"alpha\nbeta\ngamma\n")
    assert session.read_file_digests[probe.resolve()] == expected_digest

    read_bytes_calls = 0
    sha_calls = 0
    edit_out = files_edit.edit_file(
        {"file_path": "probe.txt", "old_string": "beta", "new_string": "BETA"},
        ctx,
    )
    assert edit_out.startswith("Edited probe.txt")
    assert read_bytes_calls == 1
    assert sha_calls == 2
    assert session.read_file_digests[probe.resolve()] == content_sha256(b"alpha\nBETA\ngamma\n")


@pytest.mark.asyncio
async def test_task_store_open_count_cache_invalidation_and_async_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = TaskStore(tmp_path / "tasks")
    hook = task_reminder_hook(store, every=3)
    assert inspect.iscoroutinefunction(hook)

    all_calls = 0
    orig_all = store._all

    def spy_all() -> list[Any]:
        nonlocal all_calls
        all_calls += 1
        return orig_all()

    monkeypatch.setattr(store, "_all", spy_all)

    assert store.open_count() == 0
    assert not (tmp_path / "tasks").exists()
    assert await hook({"depth": 0, "agent": "lead", "turn": 3, "tool_name": "Read"}) is None
    assert all_calls == 0

    task = store.create("Ship Wave 3B")
    all_calls = 0
    assert store.open_count() == 1
    assert all_calls == 1
    assert store.open_count() == 1
    assert all_calls == 1

    store.update(task.id, status="completed")
    all_calls = 0
    assert store.open_count() == 0
    assert all_calls == 1
    assert store.open_count() == 0
    assert all_calls == 1

    task_path = tmp_path / "tasks" / f"{task.id}.json"
    data = json.loads(task_path.read_text(encoding="utf-8"))
    data["status"] = "pending"
    new_raw = json.dumps(data, ensure_ascii=False, indent=2)
    task_path.write_text(new_raw, encoding="utf-8")
    future_ns = time.time_ns() + 1_000_000_000
    os.utime(task_path, ns=(future_ns, future_ns))
    all_calls = 0
    assert store.open_count() == 1
    assert all_calls == 1


def test_permission_engine_caches_guard_root_system_dirs_and_read_deny_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    sub = repo / "src" / "app"
    (repo / ".git").mkdir(parents=True)
    sub.mkdir(parents=True)

    guard_calls = 0
    orig_guard_root = perm_engine.guard_root

    def spy_guard_root(workdir: Path | str, home: Path | str | None = None) -> Path:
        nonlocal guard_calls
        guard_calls += 1
        return orig_guard_root(workdir, home=home)

    monkeypatch.setattr(perm_engine, "guard_root", spy_guard_root)

    engine = PermissionEngine.from_strings(
        deny=["Read(secrets/**)", "Read(**/*.pem)", "Read(//nonexistent-drive-root/**)", "Read(~/.ssh/**)"]
    )
    scope = CheckScope(mode="default", workdir=sub)

    assert engine._guard_root_resolved(scope) == repo.resolve()
    assert engine._guard_root_resolved(scope) == repo.resolve()
    assert engine._guard_root_resolved(CheckScope(mode="default", workdir=sub)) == repo.resolve()
    assert guard_calls == 1

    dirs_first = _system_dirs(scope)
    dirs_second = _system_dirs(scope)
    assert dirs_first is dirs_second

    rel_calls = 0
    orig_rel = perm_read_filters.relative_posix

    def spy_rel(path: Any, base: Any) -> str | None:
        nonlocal rel_calls
        rel_calls += 1
        return orig_rel(path, base)

    monkeypatch.setattr(perm_read_filters, "relative_posix", spy_rel)

    deny_fn = engine.read_deny_filter(scope)
    assert deny_fn is not None
    assert deny_fn(sub / "secrets" / "a.txt") is True
    assert rel_calls == 1
    assert deny_fn(sub / "keys" / "server.pem") is True
    assert deny_fn(sub / "main.py") is False
    assert deny_fn(Path.home() / ".ssh" / "id_rsa") is True

    bare_deny = PermissionEngine.from_strings(deny=["Read"]).read_deny_filter(scope)
    assert bare_deny is not None and bare_deny(sub / "main.py") is True


@pytest.mark.asyncio
async def test_mcp_http_client_runs_concurrent_requests_in_parallel() -> None:
    in_flight = 0
    peak_in_flight = 0
    both_entered = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, peak_in_flight
        body = json.loads(request.content.decode("utf-8"))
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        if in_flight >= 2:
            both_entered.set()
        try:
            await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        finally:
            in_flight -= 1
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body["id"], "result": {"echo": body["params"]["n"]}},
        )

    transport = httpx.MockTransport(handler)
    client = MCPHttpClient("test-http", "https://example.invalid/mcp", transport=transport, timeout=5.0)
    await client.start()
    try:
        r1, r2 = await asyncio.gather(
            client.request("tools/call", {"n": 1}),
            client.request("tools/call", {"n": 2}),
        )
    finally:
        await client.close()

    assert peak_in_flight == 2
    assert r1 == {"echo": 1}
    assert r2 == {"echo": 2}


@pytest.mark.asyncio
async def test_mcp_stdio_client_routes_out_of_order_concurrent_responses() -> None:
    server_script = (
        "import json, sys, threading, time\n"
        "lock = threading.Lock()\n"
        "def reply(rid, delay, val):\n"
        "    time.sleep(delay)\n"
        "    with lock:\n"
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': {'val': val}}) + '\\n')\n"
        "        sys.stdout.flush()\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if msg.get('method') == 'echo':\n"
        "        p = msg['params']\n"
        "        threading.Thread(target=reply, args=(msg['id'], p['delay'], p['val']), daemon=True).start()\n"
    )
    client = MCPClient("test-stdio", sys.executable, ["-u", "-c", server_script], timeout=5.0)
    await client.start()
    try:
        t0 = time.monotonic()
        results = await asyncio.gather(
            client.request("echo", {"delay": 0.25, "val": "slow"}),
            client.request("echo", {"delay": 0.02, "val": "fast"}),
        )
        elapsed = time.monotonic() - t0
    finally:
        await client.close()

    assert results == [{"val": "slow"}, {"val": "fast"}]
    assert elapsed < 0.8
