"""giga admin check：只讀管理員設定檔這一層，顯示實際生效的值與會讓 giga 拒絕啟動的問題。"""

from __future__ import annotations

import io
import json
import os
import re

import pytest
from rich.console import Console

from agent_harness.cli import main as cli_main
from agent_harness.cli.admin import check, main


def run(path) -> tuple[int, str]:
    out = io.StringIO()
    code = check(path, Console(file=out, width=200, highlight=False))
    return code, out.getvalue()


@pytest.fixture
def read_only(monkeypatch):
    """測試環境的檔案一定寫得進去；假裝管理員設定檔是唯讀的，其他路徑照常。"""
    real = os.access

    def access(path, mode):
        if str(path).endswith("managed-settings.json") and mode == os.W_OK:
            return False
        return real(path, mode)
    monkeypatch.setattr("agent_harness.cli.admin.os.access", access)


def write(tmp_path, data) -> object:
    path = tmp_path / "managed-settings.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_effective_values_are_shown_and_secrets_masked(tmp_path, read_only):
    path = write(tmp_path, {
        "model": {"base_url": "http://10.0.0.1:8080/v1", "name": "qwen-corp", "api_key": "sk-supersecret",
                  "context_tokens": 256000},
        "config": {"profile": "office", "future_key": 1},
        "permissions": {"disableBypassPermissionsMode": True, "deny": ["Bash", "WebFetch"],
                        "allowManagedPermissionRulesOnly": True},
        "allowManagedHooksOnly": True,
        "auditLog": {"path": str(tmp_path / "audit" / "giga-{user}.jsonl"), "required": True},
    })
    code, out = run(path)
    assert code == 0, out
    assert "profile" in out and "office" in out and "qwen-corp" in out
    assert "sk-supersecret" not in out and "***（已設定）" in out and "256000" in out
    assert "bypassPermissions" in out and "Bash、WebFetch" in out
    assert re.search(r"只用管理員的 allow／ask 規則\s+是", out) and re.search(r"只執行管理員的 hook\s+是", out)
    assert "giga-" in out and "（必要）" in out and "未知設定鍵 future_key" in out
    assert "✓ giga 會照上面的設定啟動" in out


def test_a_broken_file_is_reported_as_a_startup_refusal(tmp_path):
    code, out = run(write(tmp_path, {"auditLog": {"path": "a.log", "required": "true"}}))
    assert code == 1 and "giga 會拒絕啟動" in out and "required" in out


def test_missing_file(tmp_path):
    code, out = run(tmp_path / "nope.json")
    assert code == 1 and "找不到管理員設定檔" in out


def test_a_file_users_can_edit_and_an_unwritable_audit_folder_are_problems(tmp_path, monkeypatch):
    path = write(tmp_path, {"auditLog": {"path": str(tmp_path / "audit" / "x.jsonl"), "required": True}})
    real = os.access
    monkeypatch.setattr("agent_harness.cli.admin.os.access",
                        lambda p, mode: False if str(p).startswith(str(tmp_path)) and "audit" not in str(p)
                        and str(p) != str(path) else real(p, mode))
    code, out = run(path)
    assert code == 1
    assert "目前帳號可以修改這個檔案" in out and "寫不進稽核紀錄的資料夾：giga 會拒絕啟動" in out


def test_usage_and_subcommand(tmp_path, capsys):
    assert main([], Console(file=io.StringIO())) == 2
    with pytest.raises(SystemExit) as stop:
        cli_main(["admin", "check", str(tmp_path / "nope.json")])
    assert stop.value.code == 1 and "找不到管理員設定檔" in capsys.readouterr().out
