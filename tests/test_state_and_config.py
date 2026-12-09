"""Renderer 寫進 UI 狀態（AppStateStore）與可調整設定（CONFIG_SPECS、多範圍設定檔、/config）測試。"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from penna.cli.tui_state import AppStateStore
from penna.cli.render import Renderer
from penna.context.config import CONFIG_SPECS, Config
from penna.context.settings import load_settings, reset_setting, save_setting
from penna.context.config import LoadedEnv


from .helpers.state_and_config import make_app, run

SECRET = "sk-supersecret1234"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """每個測試用獨立的家目錄與乾淨的 AGENT_*／OPENAI_* 環境變數。"""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("PENNA_HOME", raising=False)          # 使用者設定資料夾回到預設的 ~/.penna
    for var in list(os.environ):
        if var.startswith(("AGENT_", "OPENAI_")):
            monkeypatch.delenv(var)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    yield home


@pytest.fixture
def work(tmp_path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    return path


# ---------------------------------------------------------------------------
# Renderer 把事件寫進 AppStateStore
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Config：CONFIG_SPECS、轉型、套用
# ---------------------------------------------------------------------------


def test_config_spec_format_masks_secrets():
    api = CONFIG_SPECS["api_key"]
    assert api.format(SECRET) == "sk-...1234"
    assert api.format("short") == "****"
    assert api.format("local") == "local" and api.format("") == "(未設定)"
    assert CONFIG_SPECS["browser"].format(True) == "true"
    assert CONFIG_SPECS["model"].format("") == "(未設定)"
    assert CONFIG_SPECS["max_turns"].format(5) == "5"


# ---------------------------------------------------------------------------
# 多範圍設定檔：save_setting / reset_setting / load_settings
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# /config 指令
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_config_list_and_bare_command_show_every_key_masked(work):
    app = make_app(work, api_key=SECRET)
    save_setting("temperature", 0.2, "project", workdir=work)
    out = await run(app, "/config list")
    for key in CONFIG_SPECS:
        assert key in out
    assert "sk-...1234" in out and "supersecret" not in out
    assert "project" in out and "/config set" in out
    bare = await run(app, "/config")
    assert "模型與端點設定" in bare and "可調整的設定" in bare and "supersecret" not in bare


# ---------------------------------------------------------------------------
# 舊用法 /settings ip|api-key|model 相容性
# ---------------------------------------------------------------------------


