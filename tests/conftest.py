from __future__ import annotations

import pytest

from penna.context.settings import managed_settings_path as REAL_MANAGED_SETTINGS_PATH

# tests/fixtures/ 放的是資料與給別的程式跑的小專案（bench_repo 刻意帶一個失敗的測試）：不是這個專案的測試，不收集
collect_ignore = ["fixtures"]


@pytest.fixture(autouse=True)
def _no_machine_managed_settings(tmp_path_factory, monkeypatch):
    """開發機上若真的有管理員設定檔，不讓它影響測試；要測時由測試自己指向檔案。"""
    missing = tmp_path_factory.getbasetemp() / "no-managed-settings.json"
    monkeypatch.setattr("penna.context.settings.managed_settings_path", lambda: missing)
    monkeypatch.setattr("penna.context.settings.legacy_managed_settings_path",
                        lambda: tmp_path_factory.getbasetemp() / "no-legacy-managed-settings.json")


@pytest.fixture(autouse=True)
def _isolated_penna_home(tmp_path_factory, monkeypatch):
    """信任清單與 ~/.penna/.env 都放在使用者層：測試一律指向每個測試自己的暫存資料夾，
    不讀也不寫開發機真正的 ~/.penna。要測別的位置的測試自己再 setenv / delenv。"""
    monkeypatch.setenv("PENNA_HOME", str(tmp_path_factory.mktemp("penna-home")))


@pytest.fixture(autouse=True)
def _default_theme(monkeypatch):
    """PENNA_THEME 是使用者自己的設定：測試看到的一律是預設主題（子行程也是），測試裡用 /theme 或 set_theme
    換掉的主題，測試結束就還原。要測別的主題的測試自己 set_theme 或給子行程 PENNA_THEME。"""
    from penna.cli import theme
    monkeypatch.delenv("PENNA_THEME", raising=False)
    monkeypatch.setattr(theme, "_active", theme.THEMES[theme.DEFAULT_THEME])
