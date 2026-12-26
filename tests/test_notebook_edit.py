from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

from penna.context.session import Session
from penna.permission.engine import CheckScope, PermissionEngine
from penna.runtime.agent.agent import Agent, RuntimeServices
from penna.runtime.agent.config import RunConfig
from penna.runtime.core.hooks import HookDispatcher
from penna.tools import default_tools
from penna.tools.base import ToolContext, ToolOutput
from penna.tools.bash import JobManager
from penna.tools.files.read import read_file
from penna.tools.notebook import notebook_tools
from penna.tools.remote import LOCAL_LOOPBACK_ARGS, RemoteWorkspace
from penna.tools.remote.backend import RemoteWriteResult
from penna.utils.remote import RemoteTarget


def _loopback_cmd(_target: RemoteTarget) -> list[str]:
    return [sys.executable, *LOCAL_LOOPBACK_ARGS]


def _make_local_ctx(
    workdir: Path,
    *,
    session: Session | None = None,
    tool_call_id: str = "call_1",
) -> ToolContext:
    return ToolContext(
        workdir=workdir,
        agent_name="lead",
        jobs=JobManager(),
        session=session,
        tool_call_id=tool_call_id,
    )


def _make_remote_agent(local_dir: Path, remote_root: Path) -> tuple[Agent, RemoteWorkspace]:
    ws = RemoteWorkspace(
        RemoteTarget(host="loopback.test", requested_path=str(remote_root)),
        command_factory=_loopback_cmd,
    )
    services = RuntimeServices(
        permissions=PermissionEngine.from_strings(),
        hooks=HookDispatcher(local_dir),
        model_pool=RuntimeServices.minimal(local_dir).model_pool,
        remote=ws,
    )
    session = Session(local_dir / "session.jsonl", persist=False, workdir=local_dir)
    agent = Agent.create(
        local_dir,
        model=None,
        session=session,
        config=RunConfig(mode="bypassPermissions"),
        services=services,
        tools=default_tools(is_remote=True, remote_shell_label="bash"),
    )
    return agent, ws


def _make_remote_ctx(agent: Agent, *, tool_call_id: str = "call_1") -> ToolContext:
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


def _nb45_dict() -> dict[str, object]:
    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {"name": "python3", "display_name": "Python 3"},
            "language_info": {"name": "python", "version": "3.12"},
            "custom_tag": "preserve-me-中文",
        },
        "cells": [
            {
                "id": "md-00001",
                "cell_type": "markdown",
                "metadata": {"collapsed": False},
                "source": ["# Title\n", "Intro text"],
            },
            {
                "id": "cd-00002",
                "cell_type": "code",
                "metadata": {"tags": ["important"]},
                "execution_count": 7,
                "outputs": [
                    {"output_type": "stream", "name": "stdout", "text": ["old output\n"]},
                ],
                "source": ["x = 1\n", "print(x)"],
            },
        ],
    }


def _nb44_dict(*, with_id: bool = False) -> dict[str, object]:
    cell: dict[str, object] = {
        "cell_type": "code",
        "metadata": {},
        "execution_count": 3,
        "outputs": [{"output_type": "stream", "name": "stdout", "text": ["legacy\n"]}],
        "source": ["a = 10"],
    }
    if with_id:
        cell["id"] = "legacy01"
    return {
        "nbformat": 4,
        "nbformat_minor": 4,
        "metadata": {"kernelspec": {"name": "python3"}},
        "cells": [cell],
    }


def _write_nb(
    path: Path,
    payload: dict[str, object],
    *,
    indent: int | str | None = 2,
    trailing_newline: bool = True,
) -> bytes:
    raw = json.dumps(payload, indent=indent, ensure_ascii=False)
    if trailing_newline:
        raw += "\n"
    data = raw.encode("utf-8")
    path.write_bytes(data)
    return data


@pytest.mark.asyncio
async def test_registration_tool_search_and_edit_permission_inheritance(tmp_path: Path) -> None:
    for is_remote in (False, True):
        reg = default_tools(is_remote=is_remote)
        nb_tool = reg.get("NotebookEdit")
        assert nb_tool is not None
        assert nb_tool.defer is True
        assert nb_tool.kind == "edit"
        assert nb_tool.read_only is False
        assert nb_tool.path_arg == "notebook_path"
        assert "NotebookEdit" in reg.edit_names()

        initial_names = {s["function"]["name"] for s in reg.schemas(include_deferred=False)}
        assert "NotebookEdit" not in initial_names

        search = reg.get("ToolSearch")
        assert search is not None
        res = await search.run({"query": "notebook"}, _make_local_ctx(tmp_path))
        assert not _is_err(res)
        assert "NotebookEdit" in _text_of(res)

        after_names = {s["function"]["name"] for s in reg.schemas(include_deferred=False)}
        assert "NotebookEdit" in after_names

    nb_tool = notebook_tools(defer=True)[0]
    engine = PermissionEngine.from_strings(
        allow=("Edit(notebooks/**)",),
        deny=("Edit(notebooks/locked.ipynb)",),
    )

    allow_scope = CheckScope(workdir=tmp_path, mode="default")
    d_allow = engine.check(
        allow_scope,
        nb_tool,
        {"notebook_path": "notebooks/exp.ipynb", "cell_number": 0, "new_source": "x = 1"},
    )
    assert d_allow.verdict == "allow"

    d_deny = engine.check(
        allow_scope,
        nb_tool,
        {"notebook_path": "notebooks/locked.ipynb", "cell_number": 0, "new_source": "x = 1"},
    )
    assert d_deny.verdict == "deny"

    d_ask = engine.check(
        allow_scope,
        nb_tool,
        {"notebook_path": "other/exp.ipynb", "cell_number": 0, "new_source": "x = 1"},
    )
    assert d_ask.verdict == "ask"

    d_accept = engine.check(
        CheckScope(workdir=tmp_path, mode="acceptEdits"),
        nb_tool,
        {"notebook_path": "other/exp.ipynb", "cell_number": 0, "new_source": "x = 1"},
    )
    assert d_accept.verdict == "allow"

    assert PermissionEngine.hidden_in_plan(nb_tool) is True
    d_plan = engine.check(
        CheckScope(workdir=tmp_path, mode="plan"),
        nb_tool,
        {"notebook_path": "notebooks/exp.ipynb", "cell_number": 0, "new_source": "x = 1"},
    )
    assert d_plan.verdict == "deny"

    remote_scope = CheckScope(
        workdir=tmp_path,
        mode="default",
        remote_workdir="/srv/proj",
        remote_home="/home/dev",
    )
    assert engine.check(
        remote_scope,
        nb_tool,
        {"notebook_path": "notebooks/exp.ipynb", "cell_number": 0, "new_source": "x = 1"},
    ).verdict == "allow"
    assert engine.check(
        remote_scope,
        nb_tool,
        {"notebook_path": "notebooks/locked.ipynb", "cell_number": 0, "new_source": "x = 1"},
    ).verdict == "deny"


@pytest.mark.asyncio
async def test_local_replace_by_id_and_number_clears_outputs_and_switches_cell_type(tmp_path: Path) -> None:
    nb_path = tmp_path / "analysis.ipynb"
    _write_nb(nb_path, _nb45_dict(), indent=2, trailing_newline=True)

    session = Session(tmp_path / "session.jsonl", persist=False, workdir=tmp_path)
    ctx = _make_local_ctx(tmp_path, session=session)
    assert not _is_err(read_file({"file_path": "analysis.ipynb"}, ctx))

    nb_tool = notebook_tools(defer=True)[0]

    res1 = await nb_tool.run(
        {
            "notebook_path": "analysis.ipynb",
            "cell_id": "cd-00002",
            "new_source": "y = 42\r\nprint(y)",
        },
        ctx,
    )
    assert not _is_err(res1)

    data1 = json.loads(nb_path.read_text(encoding="utf-8"))
    assert data1["metadata"]["custom_tag"] == "preserve-me-中文"
    cell1 = data1["cells"][1]
    assert cell1["id"] == "cd-00002"
    assert cell1["cell_type"] == "code"
    assert cell1["source"] == ["y = 42\n", "print(y)"]
    assert cell1["outputs"] == []
    assert cell1["execution_count"] is None
    assert cell1["metadata"] == {"tags": ["important"]}

    res2 = await nb_tool.run(
        {
            "notebook_path": "analysis.ipynb",
            "cell_number": 0,
            "cell_type": "code",
            "new_source": "print('now code')",
            "edit_mode": "replace",
        },
        ctx,
    )
    assert not _is_err(res2)

    data2 = json.loads(nb_path.read_text(encoding="utf-8"))
    cell0 = data2["cells"][0]
    assert cell0["id"] == "md-00001"
    assert cell0["cell_type"] == "code"
    assert cell0["source"] == ["print('now code')"]
    assert cell0["outputs"] == []
    assert cell0["execution_count"] is None

    res3 = await nb_tool.run(
        {
            "notebook_path": "analysis.ipynb",
            "cell_id": "cd-00002",
            "cell_type": "markdown",
            "new_source": "",
        },
        ctx,
    )
    assert not _is_err(res3)
    data3 = json.loads(nb_path.read_text(encoding="utf-8"))
    cell1_md = data3["cells"][1]
    assert cell1_md["cell_type"] == "markdown"
    assert cell1_md["source"] == []
    assert "outputs" not in cell1_md
    assert "execution_count" not in cell1_md

    res_both_ok = await nb_tool.run(
        {
            "notebook_path": "analysis.ipynb",
            "cell_id": "cd-00002",
            "cell_number": 0,
            "new_source": "## Updated via id",
        },
        ctx,
    )
    assert not _is_err(res_both_ok)
    data4 = json.loads(nb_path.read_text(encoding="utf-8"))
    assert data4["cells"][1]["source"] == ["## Updated via id"]
    assert data4["cells"][0]["source"] == ["print('now code')"]

    res_both_missing = await nb_tool.run(
        {
            "notebook_path": "analysis.ipynb",
            "cell_id": "does-not-exist",
            "cell_number": 0,
            "new_source": "should not apply",
        },
        ctx,
    )
    assert _is_err(res_both_missing)
    assert "not found" in _text_of(res_both_missing)


@pytest.mark.asyncio
async def test_local_insert_and_delete_for_nb45_and_legacy_nb44(tmp_path: Path) -> None:
    nb_tool = notebook_tools(defer=True)[0]
    session = Session(tmp_path / "session.jsonl", persist=False, workdir=tmp_path)
    ctx = _make_local_ctx(tmp_path, session=session)

    p45 = tmp_path / "modern.ipynb"
    _write_nb(p45, _nb45_dict())
    assert not _is_err(read_file({"file_path": "modern.ipynb"}, ctx))

    r_top = await nb_tool.run(
        {
            "notebook_path": "modern.ipynb",
            "edit_mode": "insert",
            "cell_type": "markdown",
            "new_source": "# Top Banner",
        },
        ctx,
    )
    assert not _is_err(r_top)
    d = json.loads(p45.read_text(encoding="utf-8"))
    assert len(d["cells"]) == 3
    assert d["cells"][0]["cell_type"] == "markdown"
    assert d["cells"][0]["source"] == ["# Top Banner"]
    assert "outputs" not in d["cells"][0]
    assert re.fullmatch(r"[0-9a-f]{8}", d["cells"][0]["id"]) is not None

    r_after_id = await nb_tool.run(
        {
            "notebook_path": "modern.ipynb",
            "edit_mode": "insert",
            "cell_id": "md-00001",
            "cell_type": "code",
            "new_source": "z = 99\nz + 1",
        },
        ctx,
    )
    assert not _is_err(r_after_id)
    d = json.loads(p45.read_text(encoding="utf-8"))
    assert len(d["cells"]) == 4
    inserted = d["cells"][2]
    assert inserted["cell_type"] == "code"
    assert inserted["source"] == ["z = 99\n", "z + 1"]
    assert inserted["outputs"] == []
    assert inserted["execution_count"] is None
    assert inserted["metadata"] == {}
    assert re.fullmatch(r"[0-9a-f]{8}", inserted["id"]) is not None
    ids = [c["id"] for c in d["cells"]]
    assert len(set(ids)) == 4

    r_after_num = await nb_tool.run(
        {
            "notebook_path": "modern.ipynb",
            "edit_mode": "insert",
            "cell_number": 3,
            "cell_type": "markdown",
            "new_source": "Footer",
        },
        ctx,
    )
    assert not _is_err(r_after_num)
    d = json.loads(p45.read_text(encoding="utf-8"))
    assert len(d["cells"]) == 5
    assert d["cells"][4]["source"] == ["Footer"]

    r_del_id = await nb_tool.run(
        {
            "notebook_path": "modern.ipynb",
            "edit_mode": "delete",
            "cell_id": "cd-00002",
        },
        ctx,
    )
    assert not _is_err(r_del_id)
    d = json.loads(p45.read_text(encoding="utf-8"))
    assert len(d["cells"]) == 4
    assert all(c["id"] != "cd-00002" for c in d["cells"])

    r_del_num = await nb_tool.run(
        {
            "notebook_path": "modern.ipynb",
            "edit_mode": "delete",
            "cell_number": 0,
        },
        ctx,
    )
    assert not _is_err(r_del_num)
    d = json.loads(p45.read_text(encoding="utf-8"))
    assert len(d["cells"]) == 3
    assert d["cells"][0]["id"] == "md-00001"

    p44 = tmp_path / "legacy44.ipynb"
    _write_nb(p44, _nb44_dict(with_id=False))
    assert not _is_err(read_file({"file_path": "legacy44.ipynb"}, ctx))
    r_44 = await nb_tool.run(
        {
            "notebook_path": "legacy44.ipynb",
            "edit_mode": "insert",
            "cell_number": 0,
            "cell_type": "code",
            "new_source": "b = 20",
        },
        ctx,
    )
    assert not _is_err(r_44)
    d44 = json.loads(p44.read_text(encoding="utf-8"))
    assert len(d44["cells"]) == 2
    assert "id" not in d44["cells"][1]

    p44_ids = tmp_path / "legacy44_ids.ipynb"
    _write_nb(p44_ids, _nb44_dict(with_id=True))
    assert not _is_err(read_file({"file_path": "legacy44_ids.ipynb"}, ctx))
    r_44_id = await nb_tool.run(
        {
            "notebook_path": "legacy44_ids.ipynb",
            "edit_mode": "insert",
            "cell_type": "markdown",
            "new_source": "Has id",
        },
        ctx,
    )
    assert not _is_err(r_44_id)
    d44_ids = json.loads(p44_ids.read_text(encoding="utf-8"))
    assert re.fullmatch(r"[0-9a-f]{8}", d44_ids["cells"][0]["id"]) is not None

    p_empty = tmp_path / "empty.ipynb"
    _write_nb(p_empty, {"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": []})
    assert not _is_err(read_file({"file_path": "empty.ipynb"}, ctx))
    r_empty = await nb_tool.run(
        {
            "notebook_path": "empty.ipynb",
            "edit_mode": "insert",
            "cell_type": "code",
            "new_source": "first = True",
        },
        ctx,
    )
    assert not _is_err(r_empty)
    d_empty = json.loads(p_empty.read_text(encoding="utf-8"))
    assert len(d_empty["cells"]) == 1
    assert d_empty["cells"][0]["source"] == ["first = True"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("indent", "trailing_newline", "expected_prefix"),
    [
        (2, True, '  "nbformat"'),
        (4, True, '    "nbformat"'),
        (1, False, ' "nbformat"'),
        ("\t", True, '\t"nbformat"'),
        (None, False, '  "nbformat"'),
    ],
)
async def test_preserves_indentation_trailing_newline_and_unicode(
    tmp_path: Path,
    indent: int | str | None,
    trailing_newline: bool,
    expected_prefix: str,
) -> None:
    nb_path = tmp_path / "styled.ipynb"
    _write_nb(nb_path, _nb45_dict(), indent=indent, trailing_newline=trailing_newline)

    ctx = _make_local_ctx(tmp_path)
    assert not _is_err(read_file({"file_path": "styled.ipynb"}, ctx))

    nb_tool = notebook_tools(defer=True)[0]
    res = await nb_tool.run(
        {
            "notebook_path": "styled.ipynb",
            "cell_id": "md-00001",
            "new_source": "# 標題\nUpdated",
        },
        ctx,
    )
    assert not _is_err(res)

    text = nb_path.read_text(encoding="utf-8")
    assert text.endswith("\n") is trailing_newline
    lines = text.splitlines()
    assert lines[1].startswith(expected_prefix)
    assert "preserve-me-中文" in text
    assert "# 標題" in text


@pytest.mark.asyncio
async def test_local_read_before_edit_and_stale_read_protection(tmp_path: Path) -> None:
    nb_path = tmp_path / "guarded.ipynb"
    _write_nb(nb_path, _nb45_dict())
    nb_tool = notebook_tools(defer=True)[0]
    session = Session(tmp_path / "session.jsonl", persist=False, workdir=tmp_path)
    ctx = _make_local_ctx(tmp_path, session=session)

    before_read = await nb_tool.run(
        {
            "notebook_path": "guarded.ipynb",
            "cell_id": "cd-00002",
            "new_source": "x = 2",
        },
        ctx,
    )
    assert _is_err(before_read)
    assert "Read" in _text_of(before_read)

    assert not _is_err(read_file({"file_path": "guarded.ipynb"}, ctx))
    orig_stat = nb_path.stat()
    mutated = _nb45_dict()
    cells = mutated["cells"]
    assert isinstance(cells, list) and isinstance(cells[1], dict)
    cells[1]["source"] = ["x = 999"]
    _write_nb(nb_path, mutated)
    os.utime(nb_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    stale_res = await nb_tool.run(
        {
            "notebook_path": "guarded.ipynb",
            "cell_id": "cd-00002",
            "new_source": "x = 2",
        },
        ctx,
    )
    assert _is_err(stale_res)
    assert "modified externally" in _text_of(stale_res)
    assert json.loads(nb_path.read_text(encoding="utf-8"))["cells"][1]["source"] == ["x = 999"]

    assert not _is_err(read_file({"file_path": "guarded.ipynb"}, ctx))
    ok_res = await nb_tool.run(
        {
            "notebook_path": "guarded.ipynb",
            "cell_id": "cd-00002",
            "new_source": "x = 3",
        },
        ctx,
    )
    assert not _is_err(ok_res)
    assert json.loads(nb_path.read_text(encoding="utf-8"))["cells"][1]["source"] == ["x = 3"]


@pytest.mark.asyncio
async def test_validation_and_error_paths(tmp_path: Path) -> None:
    nb_tool = notebook_tools(defer=True)[0]
    ctx = _make_local_ctx(tmp_path)

    upper_nb = tmp_path / "UPPER.IPYNB"
    _write_nb(upper_nb, _nb45_dict())
    assert not _is_err(read_file({"file_path": "UPPER.IPYNB"}, ctx))
    ok_upper = await nb_tool.run(
        {"notebook_path": "UPPER.IPYNB", "cell_number": 0, "new_source": "ok"},
        ctx,
    )
    assert not _is_err(ok_upper)

    bad_cases: list[tuple[dict[str, object], str]] = [
        ({"notebook_path": ""}, "required"),
        ({"notebook_path": "script.py", "cell_number": 0, "new_source": "x"}, ".ipynb"),
        ({"notebook_path": "UPPER.IPYNB", "edit_mode": "append", "cell_number": 0, "new_source": "x"}, "edit_mode"),
        ({"notebook_path": "UPPER.IPYNB", "edit_mode": "replace", "cell_number": 0}, "new_source"),
        ({"notebook_path": "UPPER.IPYNB", "edit_mode": "insert", "new_source": "x"}, "cell_type"),
        ({"notebook_path": "UPPER.IPYNB", "edit_mode": "replace", "new_source": "x"}, "cell_id or cell_number"),
        ({"notebook_path": "UPPER.IPYNB", "edit_mode": "delete"}, "cell_id or cell_number"),
        ({"notebook_path": "UPPER.IPYNB", "cell_number": -1, "new_source": "x"}, ">= 0"),
        ({"notebook_path": "UPPER.IPYNB", "cell_number": True, "new_source": "x"}, "integer"),
        ({"notebook_path": "UPPER.IPYNB", "cell_type": "raw", "cell_number": 0, "new_source": "x"}, "cell_type"),
        ({"notebook_path": "UPPER.IPYNB", "cell_number": 99, "new_source": "x"}, "out of range"),
        ({"notebook_path": "missing.ipynb", "cell_number": 0, "new_source": "x"}, "not found"),
    ]
    for args, expected_substr in bad_cases:
        res = await nb_tool.run(args, ctx)
        assert _is_err(res), f"expected error for {args}"
        assert expected_substr in _text_of(res)

    (tmp_path / "dir.ipynb").mkdir()
    dir_res = await nb_tool.run({"notebook_path": "dir.ipynb", "cell_number": 0, "new_source": "x"}, ctx)
    assert _is_err(dir_res)
    assert "directory" in _text_of(dir_res)


@pytest.mark.asyncio
async def test_remote_ssh_loopback_notebook_edit_parity_and_stale_conflict(tmp_path: Path) -> None:
    remote_root = tmp_path / "remote"
    local_root = tmp_path / "local"
    remote_root.mkdir()
    local_root.mkdir()

    nb_remote = remote_root / "exp.ipynb"
    _write_nb(nb_remote, _nb45_dict(), indent=4, trailing_newline=True)

    agent, ws = _make_remote_agent(local_root, remote_root)
    await ws.connect()
    read_tool = agent.scope.tools.get("Read")
    nb_tool = agent.scope.tools.get("NotebookEdit")
    assert read_tool is not None and nb_tool is not None

    try:
        ctx = _make_remote_ctx(agent)

        pre_read = await nb_tool.run(
            {"notebook_path": "exp.ipynb", "cell_id": "cd-00002", "new_source": "x = 2"},
            ctx,
        )
        assert _is_err(pre_read)
        assert "Read" in _text_of(pre_read)

        r_read = await read_tool.run({"file_path": "exp.ipynb"}, ctx)
        assert not _is_err(r_read)

        r_rep = await nb_tool.run(
            {"notebook_path": "exp.ipynb", "cell_id": "cd-00002", "new_source": "x = 100\nprint(x)"},
            ctx,
        )
        assert not _is_err(r_rep)
        assert not (local_root / "exp.ipynb").exists()

        raw_after = nb_remote.read_text(encoding="utf-8")
        assert raw_after.endswith("\n")
        assert raw_after.splitlines()[1].startswith('    "nbformat"')
        parsed = json.loads(raw_after)
        assert parsed["cells"][1]["source"] == ["x = 100\n", "print(x)"]
        assert parsed["cells"][1]["outputs"] == []
        assert parsed["cells"][1]["execution_count"] is None

        r_ins = await nb_tool.run(
            {
                "notebook_path": "exp.ipynb",
                "edit_mode": "insert",
                "cell_type": "markdown",
                "new_source": "## Remote Top",
            },
            ctx,
        )
        assert not _is_err(r_ins)
        parsed2 = json.loads(nb_remote.read_text(encoding="utf-8"))
        assert len(parsed2["cells"]) == 3
        assert parsed2["cells"][0]["source"] == ["## Remote Top"]
        inserted_id = parsed2["cells"][0]["id"]
        assert re.fullmatch(r"[0-9a-f]{8}", inserted_id) is not None

        r_del = await nb_tool.run(
            {
                "notebook_path": "exp.ipynb",
                "edit_mode": "delete",
                "cell_id": inserted_id,
            },
            ctx,
        )
        assert not _is_err(r_del)
        assert len(json.loads(nb_remote.read_text(encoding="utf-8"))["cells"]) == 2

        ext = json.loads(nb_remote.read_text(encoding="utf-8"))
        ext["cells"][0]["source"] = ["# Modified externally on edge host"]
        _write_nb(nb_remote, ext, indent=4, trailing_newline=True)

        r_stale = await nb_tool.run(
            {"notebook_path": "exp.ipynb", "cell_id": "md-00001", "new_source": "# Stale overwrite"},
            ctx,
        )
        assert _is_err(r_stale)
        assert "modified externally" in _text_of(r_stale)
        assert json.loads(nb_remote.read_text(encoding="utf-8"))["cells"][0]["source"] == [
            "# Modified externally on edge host"
        ]

        assert not _is_err(await read_tool.run({"file_path": "exp.ipynb"}, ctx))

        class _RacingWorkspace(RemoteWorkspace):
            async def write_file(
                self,
                path: str,
                data: bytes | str,
                *,
                create_parents: bool = True,
                expected_mtime: float | None = None,
                expected_sha256: str | None = None,
            ) -> RemoteWriteResult:
                concurrent = json.loads(nb_remote.read_text(encoding="utf-8"))
                concurrent["cells"][0]["source"] = ["# Concurrent edge write"]
                _write_nb(nb_remote, concurrent, indent=4, trailing_newline=True)
                return await super().write_file(
                    path,
                    data,
                    create_parents=create_parents,
                    expected_mtime=expected_mtime,
                    expected_sha256=expected_sha256,
                )

        racing_ws = _RacingWorkspace(ws.target, transport=ws.transport)
        race_ctx = ToolContext(
            workdir=agent.scope.workdir,
            agent_name=agent.scope.name,
            jobs=agent.services.jobs,
            agent=agent,
            session=agent.scope.session,
            tool_call_id="race_1",
            remote=racing_ws,
            remote_mtimes=agent.scope.remote_mtimes,
        )
        r_race = await nb_tool.run(
            {"notebook_path": "exp.ipynb", "cell_id": "md-00001", "new_source": "# Race"},
            race_ctx,
        )
        assert _is_err(r_race)
        assert "modified externally" in _text_of(r_race)
        assert json.loads(nb_remote.read_text(encoding="utf-8"))["cells"][0]["source"] == [
            "# Concurrent edge write"
        ]
    finally:
        await agent.services.aclose()
