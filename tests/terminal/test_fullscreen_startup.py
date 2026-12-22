"""全螢幕啟動在真的終端機（ConPTY／pty）上的樣子：第一幀先畫，build() 才跑；build() 失敗時畫面先還原、
訊息留在主畫面、結束碼不變；啟動期間打的字不會掉。

每個測試各自啟動一個 penna 行程（預設就是全螢幕）。模型端點是假的（連接埠 9 沒有人聽），所以只會打斜線指令。
原始輸出（TerminalSession.raw）用來驗證「先離開另一個螢幕、之後訊息才印出來」，pyte 不模擬另一個螢幕，看不出順序。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from .driver import TerminalSession
from .keys import CTRL_U
from .penna_app import penna_env

pytestmark = pytest.mark.terminal

ALT_ON, ALT_OFF = "\x1b[?1049h", "\x1b[?1049l"
CHILD = Path(__file__).with_name("startup_failure_child.py")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


@pytest.fixture
def dirs(tmp_path) -> tuple[Path, Path]:
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    return home, work


def start(argv: list[str], home: Path, work: Path, **extra_env: str) -> TerminalSession:
    env = {**penna_env(home), **extra_env}        # penna_env 會先拿掉 PENNA_ 開頭的變數，所以要在它之後加
    return TerminalSession.start([sys.executable, *argv], env, work)


def after_leaving_the_alternate_screen(raw: str) -> str:
    """With early startup paint, build() errors must leave the alternate screen before printing."""
    assert raw.rfind(ALT_ON) != -1 and raw.rfind(ALT_ON) < raw.rfind(ALT_OFF), "畫面開過，也離開了"
    return ANSI.sub("", raw[raw.rfind(ALT_OFF):])


def test_a_missing_resume_id_leaves_the_screen_prints_the_error_on_the_main_screen_and_exits_2(dirs):
    home, work = dirs
    with start(["-m", "penna", "--trust", "--workdir", str(work), "--resume", "no-such-session"], home, work) as term:
        assert term.wait_exit(60) == 2
        tail = after_leaving_the_alternate_screen(term.raw)
        assert "找不到對話存檔" in tail.replace("\r\n", "")      # 訊息在離開另一個螢幕之後才印出來（折行拿掉再比）
        assert "\x1b[?25h" in term.raw[term.raw.rfind(ALT_OFF) - 400:]       # 游標也還原了


def test_a_system_exit_from_build_leaves_the_screen_first_then_prints_the_message_and_exits_1(dirs):
    home, work = dirs
    with start([str(CHILD), "--trust", "--workdir", str(work)], home, work) as term:
        assert term.wait_exit(60) == 1
        tail = after_leaving_the_alternate_screen(term.raw).replace("\r\n", "")
        assert "啟動失敗：測試用的假錯誤" in tail and "所以 penna 不啟動" in tail


def test_a_slash_typed_right_after_spawn_gets_its_command_menu_once_startup_is_done(dirs):
    home, work = dirs
    with start(["-m", "penna", "--trust", "--workdir", str(work)], home, work) as term:
        term.send("/h")                          # 第一幀之前：指令清單還沒有，補全要等 cli.app 匯入之後
        term.wait_for("列出已載入的 hooks", 60)   # /hooks 的說明在選單裡：不必再打一個字，選單就出現
        screen_text = "\n".join(term.screen_lines())
        assert "❯ /h" in screen_text or "> /h" in screen_text
        term.send(CTRL_U)                        # 輸入框有字時 Ctrl-D 不離開：先清掉草稿
        term.send("/exit\r")                    # 用 /exit 正常結束（exit code 0）
        assert term.wait_exit(60) == 0


def test_lines_typed_right_after_spawn_are_handled_after_startup_and_the_checkpoints_follow_the_new_order(dirs):
    home, work = dirs
    with start(["-m", "penna", "--trust", "--workdir", str(work)], home, work, PENNA_PROFILE_STARTUP="1") as term:
        term.send("/help")                       # 第一幀之前就打：輸入還在等 cli.app 匯入與 build()
        # Wait until raw mode is active before sending CR; Linux pty ICRNL otherwise maps \r to \n (Ctrl+J).
        term.wait_until(lambda: any("❯ /help" in r or "> /help" in r for r in term.screen_lines()), 60,
                        "prompt showing /help")
        term.send("\r")
        term.wait_for("輸入框空白時離開", 60)      # /help 輸出的最後一行（Ctrl-D 那行）（標題捲出畫面了）：啟動完成之後照樣被處理
        term.send("/exit\r")                    # 用 /exit 正常結束（exit code 0）
        assert term.wait_exit(60) == 0
        table = ANSI.sub("", term.raw[term.raw.rfind(ALT_OFF):]).replace("\r\n", "\n")
        names = re.findall(r"^([a-z_]+)\s+[\d.]+\s+[\d.]+$", table, re.M)
        assert names == ["cli_imported", "args_parsed", "trust_checked", "early_frame", "screen_opened",
                         "first_frame", "env_loaded", "app_imported", "agent_built", "ready", "exit"]
