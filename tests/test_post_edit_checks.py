"""編輯後檢查（roadmap E）：Write / Edit 之後跑 postEditChecks，失敗的輸出附在工具結果後面給模型。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from penna.context.session import Session
from penna.context.settings import load_settings
from penna.permission.engine import PermissionEngine
from penna.runtime.checks import EditCheck, edit_check_hook, parse_checks
from penna.runtime.loop import AgentContext, query
from penna.tools.shell import current_shell

from .fake import FakeModel, call, text


def _cmd(tmp_path: Path, body: str) -> str:
    """一個 Python 檢查腳本；第一個參數是 {file}。回傳任何 shell 都能執行的指令。"""
    p = tmp_path / f"check_{abs(hash(body))}.py"
    p.write_text("import sys\n" + body, encoding="utf-8")
    cmd = f'"{sys.executable}" "{p}" {{file}}'
    return "& " + cmd if current_shell().kind == "powershell" else cmd


async def _write_with_checks(tmp_path: Path, checks: list[EditCheck], file_path: str, content: str) -> str:
    model = FakeModel(call("Write", {"file_path": file_path, "content": content}), text("好"))
    ctx = AgentContext(workdir=tmp_path, model=model,
                       permissions=PermissionEngine.from_strings(tmp_path, "bypassPermissions"))
    ctx.hooks.add("after_edit", edit_check_hook(checks, tmp_path))
    async for _ in query("寫檔", ctx=ctx, session=Session.create(tmp_path, persist=False)):
        pass
    return next(m["content"] for m in model.requests[1] if m.get("role") == "tool")


@pytest.mark.asyncio
async def test_failing_check_output_reaches_the_model(tmp_path):
    fail = _cmd(tmp_path, "print('lint: bad name in', sys.argv[1]); sys.exit(3)")
    ok = _cmd(tmp_path, "sys.exit(0)")
    result = await _write_with_checks(tmp_path, [EditCheck("*.py", fail), EditCheck("*.py", ok),
                                                 EditCheck("*.md", fail)], "src/a.py", "x = 1\n")
    assert "Wrote" in result and "<after-tool-hook>" in result
    assert "失敗（exit 3）" in result and "lint: bad name in ./src/a.py" in result
    assert result.count("[check]") == 1   # 通過的與不符合 glob 的不輸出


@pytest.mark.asyncio
async def test_passing_checks_add_nothing(tmp_path):
    ok = _cmd(tmp_path, "sys.exit(0)")
    result = await _write_with_checks(tmp_path, [EditCheck("*.py", ok)], "a.py", "x = 1\n")
    assert "<after-tool-hook>" not in result


@pytest.mark.asyncio
async def test_check_timeout_is_reported(tmp_path):
    slow = _cmd(tmp_path, "import time; time.sleep(30)")
    result = await _write_with_checks(tmp_path, [EditCheck("*.py", slow, timeout=0.3)], "a.py", "x = 1\n")
    assert "超過 0.3 秒" in result


@pytest.mark.asyncio
async def test_hook_ignores_files_outside_the_workdir_and_calls_without_a_file(tmp_path):
    hook = edit_check_hook([EditCheck("*", "exit 1")], tmp_path)
    assert await hook({"tool_input": {"file_path": str(tmp_path.parent / "x.py")}}) is None
    assert await hook({"tool_input": {}}) is None


@pytest.mark.asyncio
async def test_a_failed_edit_never_runs_the_checks(tmp_path):
    """after_edit 只在改檔成功後跑：Edit 找不到字串時失敗，檢查指令一次都不能執行。"""
    ran = tmp_path / "ran"
    check = _cmd(tmp_path, f"open(r'{ran}', 'w').write('x')\nprint('lint failed'); sys.exit(1)")
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    model = FakeModel(call("Edit", {"file_path": "a.py", "old_string": "nope", "new_string": "y"}), text("好"))
    ctx = AgentContext(workdir=tmp_path, model=model,
                       permissions=PermissionEngine.from_strings(tmp_path, "bypassPermissions"))
    ctx.hooks.add("after_edit", edit_check_hook([EditCheck("*.py", check)], tmp_path))
    async for _ in query("改檔", ctx=ctx, session=Session.create(tmp_path, persist=False)):
        pass
    result = next(m["content"] for m in model.requests[1] if m.get("role") == "tool")
    assert "lint failed" not in result and not ran.exists()


def test_glob_matches_relative_path_or_file_name():
    assert EditCheck("*.py", "x").applies_to("pkg/mod.py")
    assert EditCheck("src/*.ts", "x").applies_to("src/a.ts")
    assert not EditCheck("*.ts", "x").applies_to("pkg/mod.py")


def test_parse_checks_from_settings(tmp_path):
    (tmp_path / ".agent").mkdir()
    (tmp_path / ".agent" / "settings.json").write_text(json.dumps({"postEditChecks": [
        {"glob": "*.py", "command": "ruff check {file}", "timeout": 20},
        {"command": "mypy ."},
        {"glob": "*.py"},
        {"command": "x", "timeout": 0},
        "nope",
    ]}), encoding="utf-8")
    (tmp_path / ".agent" / "settings.local.json").write_text(json.dumps({"postEditChecks": "ruff"}),
                                                             encoding="utf-8")
    checks, errors = parse_checks(load_settings(tmp_path, home=tmp_path / "home").post_edit_checks)
    assert checks == [EditCheck("*.py", "ruff check {file}", 20), EditCheck("*", "mypy .", 60)]
    assert len(errors) == 4 and any("必須是清單" in e for e in errors)


@pytest.mark.asyncio
async def test_file_names_with_shell_metacharacters_never_reach_the_shell(tmp_path):
    marker = tmp_path / "pwned"
    hook = edit_check_hook([EditCheck("*.py", "exit 1 {file}")], tmp_path)
    for name in ("a$(touch pwned).py", "b`touch pwned`.py", 'c".py', "d%PATH%.py", "e”; touch pwned; “.py",
                 "f'x'.py", "g;touch pwned.py"):
        out = await hook({"tool_input": {"file_path": name}})
        assert "略過" in out and "shell 特殊字元" in out
    assert not marker.exists()
    # 指令裡沒有 {file} 時檔名不會進 shell，照常執行
    whole_project = edit_check_hook([EditCheck("*.py", "exit 0")], tmp_path)
    assert await whole_project({"tool_input": {"file_path": "x$y.py"}}) is None


def test_safe_path_allowlist_accepts_ordinary_names():
    from penna.runtime.checks import SAFE_PATH_RX

    for ok in ("src/a.py", "docs/說明 檔.md", "-rf.py", "pkg/[id]/page.tsx", "a+b@2.0 (copy).txt"):
        assert SAFE_PATH_RX.fullmatch(ok), ok
