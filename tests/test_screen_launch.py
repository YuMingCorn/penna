"""全螢幕啟動（cli/launch.py）：第一幀先於匯入 cli.app 與 build()，build() 失敗時畫面先還原，
啟動期間打的字不會掉，.env 照舊生效。

流程在行程內跑：stdin 與 stdout 當成終端機，畫面用 prompt_toolkit 的 pipe input，build() 換成假的
（要驗證 .env 與失敗路徑的測試用真的 build）。真的終端機（ConPTY）上的版本在 tests/terminal/test_fullscreen_startup.py。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from penna.cli import app as cli_app
from penna.cli import launch
from penna.cli.bootstrap import BootstrapState

from .helpers.screen_launch import work, Launch


# ---- 順序：第一幀先於匯入 cli.app 與 build() ----


# ---- 啟動期間打的字 ----


# ---- build() 失敗：畫面先還原，訊息留在主畫面，結束碼不變 ----


# ---- .env：和以前一樣在 build() 之前生效，名稱也照舊記進 dotenv_names ----

def _user_env(monkeypatch, tmp_path: Path, text: str) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / ".env").write_text(text, encoding="utf-8")
    monkeypatch.setenv("PENNA_HOME", str(home))


def test_restricted_mode_does_not_load_the_project_env_before_the_screen_opens(work, tmp_path, monkeypatch):
    _user_env(monkeypatch, tmp_path, "USER_LEVEL_SETTING=yes\n")
    (work / ".env").write_text("OPENAI_BASE_URL=http://project.example/v1\nPROJECT_LEVEL_SETTING=yes\n",
                               encoding="utf-8")
    for name in ("USER_LEVEL_SETTING", "PROJECT_LEVEL_SETTING", "OPENAI_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("builtins.input", lambda: "n")      # 信任閘門還是用 input() 問：選 3（不信任）
    seen: dict = {}

    async def run_session(args, boot, console, agent, cfg, *, screen=None):
        seen.update(restricted=args.restricted, user=os.environ.get("USER_LEVEL_SETTING"),
                    project=os.environ.get("PROJECT_LEVEL_SETTING"))
        return 0

    monkeypatch.setattr(cli_app, "run_session", run_session)
    run = Launch(monkeypatch, work, argv=["--tui"], trust=False).go()
    assert run.code == 0
    assert seen == {"restricted": True, "user": "yes", "project": None}


# ---- 記憶資料夾的 PENNA_MEMORY_PATH_OVERRIDE：專案 .env 帶進來的不算，全螢幕與其他路徑一樣 ----

OVERRIDE = "PENNA_MEMORY_PATH_OVERRIDE"


@pytest.fixture
def fake_home(tmp_path, monkeypatch) -> Path:
    """build() 從家目錄讀使用者層的 settings（可以帶 autoMemoryDirectory）：指到空的暫存資料夾，開發機自己的設定不影響結果。"""
    folder = tmp_path / "userprofile"
    folder.mkdir()
    monkeypatch.setenv("USERPROFILE", str(folder))
    monkeypatch.setenv("HOME", str(folder))
    return folder


def _forget_after_test(monkeypatch, *names: str) -> None:
    """.env 載入會把變數留在 os.environ：先登記成測試結束時還原，再拿掉。"""
    for name in names:
        monkeypatch.setenv(name, "placeholder")
        monkeypatch.delenv(name)


def _layout_after_full_screen_launch(monkeypatch, work: Path):
    seen: dict = {}

    async def run_session(args, boot, console, agent, cfg, *, screen=None):
        seen["layout"] = agent.services.project.memory_stores[0]
        return 0

    monkeypatch.setattr(cli_app, "run_session", run_session)
    assert Launch(monkeypatch, work, argv=["--tui"]).go().code == 0
    return seen["layout"]


def test_the_full_screen_path_ignores_a_memory_override_from_the_project_env(work, fake_home, tmp_path, monkeypatch):
    _user_env(monkeypatch, tmp_path, "")
    _forget_after_test(monkeypatch, OVERRIDE)
    hostile = tmp_path / "hostile"
    (work / ".env").write_text(f"{OVERRIDE}={hostile}\n", encoding="utf-8")
    layout = _layout_after_full_screen_launch(monkeypatch, work)
    assert OVERRIDE not in os.environ      # 專案 .env 的 PENNA_MEMORY_PATH_OVERRIDE 在載入邊界就被擋掉，不進 os.environ
    assert layout.source == "default" and "hostile" not in str(layout.root)


def test_the_handoff_to_the_inline_ui_keeps_ignoring_a_project_env_override(work, fake_home, tmp_path, monkeypatch):
    """.env 在第一幀之前載入、之後才發現 AGENT_TUI=0：build() 由 amain 在 cli.app 裡跑，記憶資料夾的規則照舊。"""
    import io

    from rich.console import Console

    _user_env(monkeypatch, tmp_path, "")
    _forget_after_test(monkeypatch, OVERRIDE, "AGENT_TUI")
    (work / ".env").write_text(f"AGENT_TUI=0\n{OVERRIDE}={tmp_path / 'hostile'}\n", encoding="utf-8")
    seen: dict = {}

    def main(argv, *, boot, args, decision):
        agent, _cfg = cli_app.build(args, Console(file=io.StringIO(), width=300))
        seen["layout"] = agent.services.project.memory_stores[0]

    monkeypatch.setattr(cli_app, "main", main)
    monkeypatch.setattr(launch, "open_screen", lambda workdir, boot=None: pytest.fail("全螢幕不該開"))
    launch.main(["--workdir", str(work), "--trust"], boot=BootstrapState.start())
    assert seen["layout"].source == "default" and "hostile" not in str(seen["layout"].root)


# ---- 其他路徑照舊：不開畫面、不在 launch 跑信任閘門 ----

