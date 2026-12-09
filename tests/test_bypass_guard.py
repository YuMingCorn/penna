"""bypassPermissions 也要問的寫入（B3）：penna 的控制檔，和 Bash 刪改關鍵路徑。其餘受保護路徑照 Claude Code 放行。"""
from __future__ import annotations

import pytest

from penna.permission.engine import CheckScope, PermissionEngine
from penna.tools import default_tools


@pytest.fixture
def home_cfg(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("PENNA_HOME", str(cfg))
    work = tmp_path / "work"
    work.mkdir()
    return work, cfg.as_posix()


def _check(work, name, args, mode="bypassPermissions", **rules):
    return PermissionEngine.from_strings(**rules).check(CheckScope(mode, work), default_tools().get(name), args)


@pytest.mark.parametrize("name, arg", [
    ("Write", "{cfg}/settings.json"),
    ("Write", "{cfg}/trust.json"),
    ("Write", "{work}/.penna/settings.json"),
    ("Bash", "echo x > \"{cfg}/settings.json\""),
    ("Bash", "echo x > .penna/settings.local.json"),
    ("Bash", "mv \"{cfg}/trust.json\" /tmp/t"),
    ("Bash", "rm -rf ~"),
    ("Bash", "rm -rf ~/*"),
    ("Bash", "rm -rf $HOME/"),
    ("Bash", "rm -rf ."),
    ("Bash", "rm -rf .git"),
    ("Bash", "rm -rf .penna"),
    ("Bash", "rm -rf \"{cfg}\""),
])
def test_bypass_still_asks_for_control_files_and_critical_removals(home_cfg, name, arg):
    work, cfg = home_cfg
    text = arg.format(cfg=cfg, work=work.as_posix())
    d = _check(work, name, {"file_path": text, "content": ""} if name == "Write" else {"command": text})
    assert (d.verdict, d.source) == ("ask", "guard"), d.reason


@pytest.mark.parametrize("name, arg", [
    ("Write", "{work}/.git/config"),
    ("Write", "{cfg}/projects/p/memory/a.md"),
    ("Write", "{work}/a.py"),
    ("Bash", "echo x >> .git/config"),
    ("Bash", "echo hi >> \"{cfg}/projects/p/memory/a.md\""),
    ("Bash", "rm -rf build"),
    ("Bash", "rm -rf src/*.pyc"),
    ("Bash", "pytest -q"),
])
def test_bypass_allows_other_protected_paths_like_claude_code(home_cfg, name, arg):
    work, cfg = home_cfg
    text = arg.format(cfg=cfg, work=work.as_posix())
    d = _check(work, name, {"file_path": text, "content": ""} if name == "Write" else {"command": text})
    assert d.verdict == "allow", d.reason


def test_dont_ask_denies_and_an_allow_rule_lifts_a_critical_removal(home_cfg):
    work, _ = home_cfg
    assert _check(work, "Bash", {"command": "rm -rf ~"}, mode="dontAsk").verdict == "deny"
    assert _check(work, "Bash", {"command": "rm -rf ~"}, allow=["Bash(rm:*)"]).verdict == "allow"
