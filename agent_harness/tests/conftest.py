from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_machine_managed_settings(tmp_path_factory, monkeypatch):
    """開發機上若真的有管理員設定檔，不讓它影響測試；要測時由測試自己指向檔案。"""
    missing = tmp_path_factory.getbasetemp() / "no-managed-settings.json"
    monkeypatch.setattr("agent_harness.context.settings.managed_settings_path", lambda: missing)
