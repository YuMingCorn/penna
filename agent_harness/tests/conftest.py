from __future__ import annotations

import pytest

from agent_harness.context.settings import managed_settings_path as REAL_MANAGED_SETTINGS_PATH


@pytest.fixture(autouse=True)
def _no_machine_managed_settings(tmp_path_factory, monkeypatch):
    """開發機上若真的有管理員設定檔，不讓它影響測試；要測時由測試自己指向檔案。"""
    missing = tmp_path_factory.getbasetemp() / "no-managed-settings.json"
    monkeypatch.setattr("agent_harness.context.settings.managed_settings_path", lambda: missing)


@pytest.fixture(autouse=True)
def _isolated_giga_home(tmp_path_factory, monkeypatch):
    """信任清單與 ~/.giga/.env 都放在使用者層：測試一律指向每個測試自己的暫存資料夾，
    不讀也不寫開發機真正的 ~/.giga。要測別的位置的測試自己再 setenv / delenv。"""
    monkeypatch.setenv("GIGA_HOME", str(tmp_path_factory.mktemp("giga-home")))
