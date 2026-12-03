"""giga admin check：只讀管理員設定檔這一層，顯示實際生效的值與會讓 giga 拒絕啟動的問題。"""

from __future__ import annotations

import io
import json
import os
import re
import stat

import pytest
from rich.console import Console

from agent_harness.cli import main as cli_main
from agent_harness.cli.admin import check, main


def run(path) -> tuple[int, str]:
    out = io.StringIO()
    code = check(path, Console(file=out, width=200, highlight=False))
    return code, out.getvalue()


@pytest.fixture(autouse=True)
def normal_user(monkeypatch):
    """測試可能在系統管理員帳號下跑；寫入檢查要照一般使用者的情況判斷。"""
    monkeypatch.setattr("agent_harness.cli.admin._elevated", lambda: False)


def write(tmp_path, data, locked: bool = True) -> object:
    """locked：照 IT 該做的把檔案設成唯讀（真的寫不進去，不是假裝）。"""
    path = tmp_path / "managed-settings.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    if locked:
        path.chmod(stat.S_IREAD)
    return path


@pytest.fixture(autouse=True)
def unlock(tmp_path):
    yield
    for p in tmp_path.rglob("*"):
        os.chmod(p, stat.S_IWRITE | stat.S_IREAD)


def test_effective_values_are_shown_and_secrets_masked(tmp_path):
    path = write(tmp_path, {
        "model": {"base_url": "https://svc:PASS@LEAK@10.0.0.1:8080/v1", "name": "qwen-corp",
                  "api_key": "sk-supersecret", "context_tokens": 256000},
        "config": {"profile": "office", "future_key": 1},
        "permissions": {"disableBypassPermissionsMode": True, "deny": ["Bash", "WebFetch", "Read(src/[abc]/**)"],
                        "ask": ["Read([/red])"], "allowManagedPermissionRulesOnly": True},
        "allowManagedHooksOnly": True,
        "auditLog": {"path": str(tmp_path / "audit" / "giga-{user}.jsonl"), "required": True},
    })
    code, out = run(path)
    assert code == 0, out
    assert "profile" in out and "office" in out and "qwen-corp" in out
    assert "sk-supersecret" not in out and "***（已設定）" in out and "256000" in out
    assert "PASS" not in out and "LEAK" not in out and "https://svc:***@10.0.0.1:8080/v1" in out
    assert "bypassPermissions" in out and "Bash、WebFetch、Read(src/[abc]/**)" in out and "Read([/red])" in out
    assert re.search(r"只用管理員的 allow／ask 規則\s+是", out) and re.search(r"只執行管理員的 hook\s+是", out)
    assert "giga-" in out and "（必要）" in out and "未知設定鍵 future_key" in out
    assert "✓ giga 會照上面的設定啟動" in out


def test_a_broken_file_is_reported_as_a_startup_refusal(tmp_path):
    code, out = run(write(tmp_path, {"auditLog": {"path": "a.log", "required": "true"}}))
    assert code == 1 and "giga 會拒絕啟動" in out and "required" in out


def test_a_deeply_nested_file_is_a_startup_refusal_not_a_crash(tmp_path):
    path = tmp_path / "managed-settings.json"
    path.write_text("[" * 100_000, encoding="utf-8")
    code, out = run(path)
    assert code == 1 and "巢狀層數太深" in out


def test_missing_file(tmp_path):
    code, out = run(tmp_path / "nope.json")
    assert code == 1 and "找不到管理員設定檔" in out


def test_a_file_users_can_edit_and_an_unwritable_audit_folder_are_problems(tmp_path):
    (tmp_path / "not-a-folder").write_text("x")   # 稽核紀錄的「資料夾」其實是檔案：真的建不了檔
    path = write(tmp_path, {"auditLog": {"path": str(tmp_path / "not-a-folder" / "x.jsonl"), "required": True}},
                 locked=False)
    code, out = run(path)
    assert code == 1
    assert "目前帳號可以修改這個檔案" in out and "寫不進稽核紀錄的資料夾：giga 會拒絕啟動" in out


def test_an_elevated_run_says_it_cannot_judge_user_rights(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_harness.cli.admin._elevated", lambda: True)
    code, out = run(write(tmp_path, {"auditLog": {"path": str(tmp_path / "a.jsonl")}}, locked=False))
    assert code == 0 and "系統管理員身分執行" in out and "目前帳號可以修改" not in out


def test_usage_and_subcommand(tmp_path, capsys):
    assert main([], Console(file=io.StringIO())) == 2
    with pytest.raises(SystemExit) as stop:
        cli_main(["admin", "check", str(tmp_path / "nope.json")])
    assert stop.value.code == 1 and "找不到管理員設定檔" in capsys.readouterr().out
