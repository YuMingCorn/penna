"""Behavior-level regression tests for P2 tool/platform robustness fixes (Finding #15)."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from penna.runtime.core.loop import query
from penna.task.store import TaskStore
from penna.tools import ToolContext
from penna.tools.bash import JobManager
from penna.tools.files import file_tools
from penna.tools.schema import validate_args
from penna.tools.tasks import task_tools
from penna.tools.web import _web_fetch
from penna.utils import events as ev
from penna.utils import shell as shell_mod
from penna.utils.redact import redact
from tests.agent_factory import make_agent
from tests.fake import FakeModel, call, text

# ---------------------------------------------------------------------------
# 1. schema.validate_args rejects None for non-nullable types
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind",
    ["string", "integer", "number", "boolean", "array", "object"],
)
def test_p2_schema_rejects_none_for_non_nullable_types(kind: str) -> None:
    schema = {"type": "object", "properties": {"value": {"type": kind}}, "required": ["value"]}
    _fitted, problems = validate_args(schema, {"value": None})
    assert problems == [f"value: expected {kind}, received null"]


def test_p2_schema_rejects_none_for_optional_and_array_items_but_allows_nullable() -> None:
    schema = {
        "type": "object",
        "properties": {
            "opt": {"type": "string"},
            "items": {"type": "array", "items": {"type": "string"}},
            "empty": {"type": "null"},
            "either": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        },
    }
    _fitted, problems = validate_args(
        schema,
        {"opt": None, "items": ["ok", None], "empty": None, "either": None},
    )
    assert problems == [
        "opt: expected string, received null",
        "items[1]: expected string, received null",
    ]


@pytest.mark.asyncio
async def test_p2_glob_with_null_pattern_returns_validation_error_not_crash(tmp_path: Path) -> None:
    model = FakeModel(call("Glob", '{"pattern": null}', "tc_glob_null"), text("done"))
    agent = make_agent(tmp_path, model, tools=file_tools(), mode="bypassPermissions")
    events = [e async for e in query("find files", agent)]
    results = [e for e in events if isinstance(e, ev.ToolResult) and e.tool_call_id == "tc_glob_null"]
    assert len(results) == 1
    assert results[0].is_error
    assert "expected string" in results[0].content
    assert "AttributeError" not in results[0].content


# ---------------------------------------------------------------------------
# 2. _web_fetch catches httpx.InvalidURL cleanly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://example.com:99999/path",
        "http://[::1/bad",
        "http://example.com/\r\nbad",
    ],
)
def test_p2_web_fetch_returns_error_output_on_invalid_url(tmp_path: Path, bad_url: str) -> None:
    out = asyncio.run(_web_fetch({"url": bad_url}, ToolContext(tmp_path, "lead", JobManager())))
    assert out.is_error
    assert out.content.startswith("Error:")


def test_p2_web_fetch_returns_error_output_on_invalid_redirect_location(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://[::1/bad"})

    real_async_client = httpx.AsyncClient

    def mock_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(fake_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    out = asyncio.run(_web_fetch({"url": "http://example.com/start"}, ToolContext(tmp_path, "lead", JobManager())))
    assert out.is_error
    assert out.content.startswith("Error:")


# ---------------------------------------------------------------------------
# 3. anchored_program resolves relative path with separator against cwd
# ---------------------------------------------------------------------------


def test_p2_anchored_program_resolves_relative_program_against_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shell_mod, "IS_WINDOWS", True)
    other = tmp_path / "other"
    other.mkdir()
    rel = os.path.join("sub", "hi.cmd")
    resolved = shell_mod.anchored_program(rel, cwd=other)
    assert resolved == str((other / "sub" / "hi.cmd").resolve())

    # Without cwd, falls back to os.getcwd()
    monkeypatch.chdir(tmp_path)
    assert shell_mod.anchored_program(rel) == str((tmp_path / "sub" / "hi.cmd").resolve())

    # Bare command name (no directory separator) is left untouched for PATH lookup
    assert shell_mod.anchored_program("python.exe", cwd=other) == "python.exe"


@pytest.mark.asyncio
async def test_p2_spawn_tree_passes_cwd_to_anchored_program(tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    if sys.platform == "win32":
        script = sub / "hi.cmd"
        script.write_text("@echo HELLO_FROM_SUB\r\n", encoding="utf-8")
        rel = r"sub\hi.cmd"
    else:
        script = sub / "hi.sh"
        script.write_text("#!/bin/sh\necho HELLO_FROM_SUB\n", encoding="utf-8")
        script.chmod(0o755)
        rel = "sub/hi.sh"

    proc, tree = await shell_mod.spawn_tree(
        rel,
        cwd=str(tmp_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        stdin=asyncio.subprocess.DEVNULL,
    )
    collected = await shell_mod.collect(proc, tree, timeout=10.0)
    assert collected.returncode == 0
    assert b"HELLO_FROM_SUB" in collected.stdout


# ---------------------------------------------------------------------------
# 4. TaskUpdate validates all target IDs atomically before mutating disk
# ---------------------------------------------------------------------------


def test_p2_task_update_with_invalid_add_blocks_leaves_task_unmutated(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks")
    tools = {t.name: t for t in task_tools(store)}
    ctx = ToolContext(tmp_path, "lead", JobManager())

    assert not asyncio.run(tools["TaskCreate"].run({"subject": "first"}, ctx)).is_error
    assert not asyncio.run(tools["TaskCreate"].run({"subject": "second"}, ctx)).is_error
    before_1 = json.loads((store.root / "1.json").read_text(encoding="utf-8"))
    before_2 = json.loads((store.root / "2.json").read_text(encoding="utf-8"))

    # One valid target ("2") + one missing target ("999"): neither #1 nor #2 should change.
    res = asyncio.run(
        tools["TaskUpdate"].run(
            {"taskId": "1", "status": "in_progress", "owner": "worker-1", "addBlocks": ["2", "999"]},
            ctx,
        )
    )
    assert res.is_error
    assert "999" in res.content
    assert json.loads((store.root / "1.json").read_text(encoding="utf-8")) == before_1
    assert json.loads((store.root / "2.json").read_text(encoding="utf-8")) == before_2


def test_p2_task_update_with_in_progress_add_blocks_target_leaves_source_unmutated(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks")
    tools = {t.name: t for t in task_tools(store)}
    ctx = ToolContext(tmp_path, "lead", JobManager())

    assert not asyncio.run(tools["TaskCreate"].run({"subject": "source"}, ctx)).is_error
    assert not asyncio.run(tools["TaskCreate"].run({"subject": "active"}, ctx)).is_error
    assert not asyncio.run(tools["TaskUpdate"].run({"taskId": "2", "status": "in_progress"}, ctx)).is_error
    before_1 = json.loads((store.root / "1.json").read_text(encoding="utf-8"))
    before_2 = json.loads((store.root / "2.json").read_text(encoding="utf-8"))

    res = asyncio.run(
        tools["TaskUpdate"].run(
            {"taskId": "1", "status": "in_progress", "owner": "worker-1", "addBlocks": ["2"]},
            ctx,
        )
    )
    assert res.is_error
    assert json.loads((store.root / "1.json").read_text(encoding="utf-8")) == before_1
    assert json.loads((store.root / "2.json").read_text(encoding="utf-8")) == before_2


def test_p2_task_update_with_cyclic_add_blocks_leaves_tasks_unmutated(tmp_path: Path) -> None:
    store = TaskStore(tmp_path / "tasks")
    tools = {t.name: t for t in task_tools(store)}
    ctx = ToolContext(tmp_path, "lead", JobManager())

    assert not asyncio.run(tools["TaskCreate"].run({"subject": "a"}, ctx)).is_error
    assert not asyncio.run(tools["TaskCreate"].run({"subject": "b", "blockedBy": ["1"]}, ctx)).is_error
    before_1 = json.loads((store.root / "1.json").read_text(encoding="utf-8"))
    before_2 = json.loads((store.root / "2.json").read_text(encoding="utf-8"))

    # #2 is blocked by #1, so making #2 block #1 creates a cycle.
    res = asyncio.run(
        tools["TaskUpdate"].run(
            {"taskId": "2", "subject": "changed", "addBlocks": ["1"]},
            ctx,
        )
    )
    assert res.is_error
    assert json.loads((store.root / "1.json").read_text(encoding="utf-8")) == before_1
    assert json.loads((store.root / "2.json").read_text(encoding="utf-8")) == before_2


# ---------------------------------------------------------------------------
# 5. redact._PASSWORD_FLAGS matches uppercase Windows executables case-insensitively
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command, secret, expected",
    [
        (
            "CURL.EXE -u admin:SuperSecret99 https://example.com",
            "SuperSecret99",
            "CURL.EXE -u admin:*** https://example.com",
        ),
        (
            r"C:\Tools\CURL.EXE --user admin:SuperSecret99 https://example.com",
            "SuperSecret99",
            r"C:\Tools\CURL.EXE --user admin:*** https://example.com",
        ),
        (
            "DOCKER.EXE login -u user -p SuperSecret99",
            "SuperSecret99",
            "DOCKER.EXE login -u user -p ***",
        ),
        (
            "DOCKER LOGIN -u user -p SuperSecret99",
            "SuperSecret99",
            "DOCKER LOGIN -u user -p ***",
        ),
        (
            "REDIS-CLI.EXE -h localhost -a SuperSecret99",
            "SuperSecret99",
            "REDIS-CLI.EXE -h localhost -a ***",
        ),
        (
            "MySQL.Exe -u root -pSuperSecret99 db",
            "SuperSecret99",
            "MySQL.Exe -u root -p*** db",
        ),
        (
            "SQLCMD.EXE -S srv -U sa -P SuperSecret99",
            "SuperSecret99",
            "SQLCMD.EXE -S srv -U sa -P ***",
        ),
    ],
)
def test_p2_redact_hides_secrets_for_uppercase_commands(command: str, secret: str, expected: str) -> None:
    out = redact(command)
    assert secret not in out
    assert out == expected


@pytest.mark.parametrize(
    "command",
    [
        "MYSQL.EXE -P 3306 db",
        "UNZIP.EXE -p archive.zip",
        "cat notes.CURL -u admin:KeepMe",
    ],
)
def test_p2_redact_preserves_flag_case_and_filename_boundaries(command: str) -> None:
    assert redact(command) == command
