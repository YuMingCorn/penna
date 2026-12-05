"""全螢幕啟動（cli/launch.py）：第一幀先於匯入 cli.app 與 build()，build() 失敗時畫面先還原，
啟動期間打的字不會掉，.env 照舊生效。

流程在行程內跑：stdin 與 stdout 當成終端機，畫面用 prompt_toolkit 的 pipe input，build() 換成假的
（要驗證 .env 與失敗路徑的測試用真的 build）。真的終端機（ConPTY）上的版本在 tests/terminal/test_fullscreen_startup.py。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output

from penna.cli import app as cli_app
from penna.cli import launch
from penna.cli.bootstrap import BootstrapState
from penna.cli.history import HISTORY_FILE, PennaHistory
from penna.cli.commands import HELP_TITLE
from penna.cli.screen import FullScreen
from penna.context.config import Config
from penna.context.project import ProjectContext
from penna.context.session import Session
from penna.runtime import events as ev

from .agent_factory import make_agent
from .test_screen import transcript_text
from .test_screen_term import ALT_OFF, Terminal, assert_restored


class _Model:
    """回答「reply to <你送出的字>」的假模型：看回覆的先後就知道請求被處理的順序。"""

    name = "local-qwen"
    base_url = "http://127.0.0.1:8080/v1"

    async def resolve_name(self):
        return "local-qwen"

    async def probe_context_window(self):
        return 64_000

    async def stream(self, messages, tools):
        last = next(m for m in reversed(messages) if m.get("role") == "user")
        yield ev.TextDelta(text=f"reply to {last['content']}")
        yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)


def fake_agent(work: Path, model=None):
    cfg = Config.from_env()
    cfg.workdir, cfg.browser, cfg.context_tokens = work, False, 64_000
    agent = make_agent(work, model or _Model(), mode="dontAsk", session=Session.create(work, persist=False))
    agent.use_project(ProjectContext.load(work))
    return agent, cfg


@pytest.fixture
def work(tmp_path, monkeypatch) -> Path:
    """工作資料夾（目前目錄，.env 也從這裡往上找）。stdin 與 stdout 當成終端機，Windows 主控台設定關掉。"""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(launch, "setup_windows_console", lambda: None)
    for name in ("AGENT_TUI", "AGENT_TRUST", "PENNA_SYNC_OUTPUT"):
        monkeypatch.delenv(name, raising=False)
    folder = tmp_path / "work"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


def recording_output() -> tuple[Terminal, Vt100_Output]:
    term = Terminal()
    return term, Vt100_Output(term, lambda: Size(rows=24, columns=80), term="xterm-256color",
                              default_color_depth=ColorDepth.DEPTH_24_BIT, enable_cpr=False)


class Launch:
    """一次 launch.main：go() 跑完後，code 是結束碼（SystemExit 帶訊息時是那段訊息），screen 是用過的畫面。
    build() 的假替身在 go() 之前就要換好，它們可以讀 screen、inp、boot（背景執行緒裡讀，所以只讀不改）。"""

    def __init__(self, monkeypatch, work: Path, *, argv: list[str] = (), trust: bool = True, output=None,
                 on_open=None) -> None:
        self.monkeypatch, self.work, self.argv, self.trust, self.output = monkeypatch, work, list(argv), trust, output
        self.on_open = on_open     # 畫面建好之前呼叫（第一幀之前）
        self.boot = BootstrapState.start()
        self.screen: FullScreen | None = None
        self.inp = None
        self.code: object = None

    def go(self, keys: str = "") -> Launch:
        with create_pipe_input() as self.inp:
            def open_screen(workdir, boot=None):
                if self.on_open is not None:
                    self.on_open()
                self.screen = FullScreen(workdir=workdir, input=self.inp, output=self.output or DummyOutput(),
                                         guard_s=0, boot=boot)
                return self.screen

            self.monkeypatch.setattr(launch, "open_screen", open_screen)
            if keys:
                self.inp.send_text(keys)
            argv = ["--workdir", str(self.work), *(["--trust"] if self.trust else []), *self.argv]
            with pytest.raises(SystemExit) as stopped:
                launch.main(argv, boot=self.boot)
        self.code = stopped.value.code
        return self

    @property
    def marks(self) -> list[str]:
        return [name for name, _ in self.boot.marks]

    @property
    def text(self) -> str:
        return transcript_text(self.screen)


def wait_for_text(screen: FullScreen, text: str, timeout: float = 10.0) -> None:
    """給 build()（在背景執行緒）用：等對話紀錄出現 text。"""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if text in transcript_text(screen):
                return
        except (RuntimeError, IndexError):   # 事件迴圈執行緒正在改對話紀錄
            pass
        time.sleep(0.01)
    raise AssertionError(f"{timeout} 秒內等不到 {text!r}")


# ---- 順序：第一幀先於匯入 cli.app 與 build() ----

def test_the_screen_has_drawn_its_first_frame_before_build_runs_and_a_prompt_runs_in_it(work, monkeypatch):
    agent, cfg = fake_agent(work)
    run = Launch(monkeypatch, work, argv=["--tui"])
    at_build: dict = {}

    def build(args, console):
        at_build["marks"] = run.marks
        at_build["screen_running"] = run.screen.app.is_running
        return agent, cfg

    monkeypatch.setattr(cli_app, "build", build)
    run.go("hello\r\x04")
    assert run.code == 0
    assert at_build["screen_running"] is True
    assert at_build["marks"] == ["cli_imported", "args_parsed", "trust_checked", "env_loaded", "screen_opened",
                                 "first_frame", "app_imported"]
    assert "> hello" in run.text and "reply to hello" in run.text
    assert run.screen.status_fn is not None and run.screen.closed
    assert run.marks == ["cli_imported", "args_parsed", "trust_checked", "env_loaded", "screen_opened", "first_frame",
                         "app_imported", "agent_built", "ready"]
    assert run.boot.workdir == work.resolve()


def test_the_screen_context_holds_boot_and_the_renderer_writes_the_screens_store(work, monkeypatch):
    run = Launch(monkeypatch, work, argv=["--tui"])
    seen: list = []         # 回覆串流到一半時，全螢幕的 store 裡看得到的 activity
    status_rows: list = []  # 同一刻狀態列的文字
    before_first_word: list = []   # 模型開始回應、第一個字還沒出來時的 activity
    activity_rows: list = []       # 回覆串流到一半時活動列畫的字（真的時鐘，不是測試自己設的）

    class _Spy(_Model):
        async def stream(self, messages, tools):
            before_first_word.append(run.screen.ui.store.get().activity)
            yield ev.TextDelta(text="hi from fullscreen")
            seen.append(run.screen.ui.store.get().activity)
            activity_rows.append("".join(t for _, t in run.screen._activity_fragments()))
            status_rows.append(run.screen.status_fn().plain)
            yield ev.Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)

    agent, cfg = fake_agent(work, _Spy())
    monkeypatch.setattr(cli_app, "build", lambda args, console: (agent, cfg))
    run.go("hello\r\x04")
    assert run.code == 0
    assert "> hello" in run.text and "hi from fullscreen" in run.text
    assert run.screen.ui.boot is run.boot and run.screen.ui.transcript is run.screen.transcript
    assert [a.label for a in seen] == ["回覆中"]            # Renderer 寫的是畫面的 store
    assert [a.label for a in before_first_word] == ["處理中"]   # 第一個字出來之前活動列也有字，不是空白
    assert len(activity_rows) == 1
    match = re.fullmatch(r"[·✢✳✶✻✽] 回覆中… \((\d+(?:\.\d)?)s · Ctrl-C 中斷\)", activity_rows[0])
    assert match and float(match.group(1)) < 10            # 已經過的秒數用真的時鐘，和 Renderer 寫的 started 同一個時間基準
    assert len(status_rows) == 1 and not status_rows[0].startswith("回覆中")   # 在做什麼由活動列畫，狀態列只剩遙測
    assert "ctx" in status_rows[0] and "↑" in status_rows[0] and "dontAsk" in status_rows[0]
    assert run.screen.ui.store.get().activity is None      # 請求結束之後沒有殘留


# ---- 啟動期間打的字 ----

def test_lines_typed_while_build_runs_are_handled_in_order_after_startup_and_recorded_in_the_history(work, monkeypatch):
    agent, cfg = fake_agent(work)
    run = Launch(monkeypatch, work, argv=["--tui"])

    def build(args, console):
        run.inp.send_text("first\r/help\rsecond\r\x04")
        wait_for_text(run.screen, "> second")     # 三行都已回顯在畫面上，輸入層卻還沒接上
        return agent, cfg

    monkeypatch.setattr(cli_app, "build", build)
    run.go()
    assert run.code == 0
    text = run.text
    assert text.index("> first") < text.index("> /help") < text.index("> second")      # 回顯依打字順序
    assert text.index("reply to first") < text.index(HELP_TITLE) < text.index("reply to second")   # 處理依同樣順序
    history = run.screen.input_area.buffer.history
    assert isinstance(history, PennaHistory) and history.size == cfg.history_size
    assert history.path.name == HISTORY_FILE
    recorded = [json.loads(line)["text"] for line in history.path.read_text(encoding="utf-8").splitlines()]
    assert recorded == ["first", "/help", "second"]


def test_ctrl_d_typed_while_build_runs_exits_cleanly_after_startup_and_restores_the_terminal(work, monkeypatch):
    agent, cfg = fake_agent(work)
    term, output = recording_output()
    run = Launch(monkeypatch, work, argv=["--tui"], output=output)

    def build(args, console):
        run.inp.send_text("\x04")
        time.sleep(0.3)
        return agent, cfg

    monkeypatch.setattr(cli_app, "build", build)
    run.go()
    assert run.code == 0
    assert run.marks[-2:] == ["agent_built", "ready"]
    assert_restored(term, sync=False)


def test_ctrl_c_typed_while_build_runs_clears_the_draft_and_does_not_leave(work, monkeypatch):
    agent, cfg = fake_agent(work)
    run = Launch(monkeypatch, work, argv=["--tui"])

    def build(args, console):
        run.inp.send_text("draft\x03")
        time.sleep(0.3)
        run.inp.send_text("\x03")
        end = time.monotonic() + 5
        while run.screen.notice != "按 Ctrl-D 離開" and time.monotonic() < end:
            time.sleep(0.01)
        run.inp.send_text("\x04")
        return agent, cfg

    monkeypatch.setattr(cli_app, "build", build)
    run.go()
    assert run.code == 0
    assert "reply to" not in run.text and "> draft" not in run.text      # 草稿被 Ctrl-C 清掉，沒有送出


# ---- build() 失敗：畫面先還原，訊息留在主畫面，結束碼不變 ----

def test_a_missing_resume_id_prints_the_error_on_the_main_screen_and_exits_2(work, monkeypatch):
    term, output = recording_output()
    run = Launch(monkeypatch, work, argv=["--resume", "no-such-session"], output=output).go()
    assert run.code == 2
    assert run.screen.closed and run.marks[-1] == "app_imported"       # build() 沒有成功，也沒有進主迴圈
    assert_restored(term, sync=False)
    main_screen = term.data[term.data.rfind(ALT_OFF):]                 # 離開另一個螢幕之後，紅字重印在主畫面（80 欄會折行）
    assert "\x1b[31m" in main_screen                                   # 紅字
    assert "no-such-session.jsonl" in re.sub(r"\x1b\[[0-9;]*m|\r\n", "", main_screen)      # 折行與顏色碼拿掉之後


def _managed(tmp_path: Path, monkeypatch, content: str) -> None:
    path = tmp_path / "managed-settings.json"
    path.write_text(content, encoding="utf-8")
    monkeypatch.setattr("penna.context.settings.managed_settings_path", lambda: path)


def test_a_broken_managed_settings_file_closes_the_screen_and_stops_with_the_message(work, tmp_path, monkeypatch):
    _managed(tmp_path, monkeypatch, '{"permissions": {"deny": "WebFetch"}}')
    term, output = recording_output()
    run = Launch(monkeypatch, work, output=output).go()
    assert "管理員設定檔無法使用" in run.code and "所以 penna 不啟動" in run.code    # 訊息交給直譯器印在主畫面，結束碼 1
    assert run.screen.closed
    assert_restored(term, sync=False)


def test_a_required_audit_log_that_cannot_be_written_closes_the_screen_and_stops_with_the_message(
        work, tmp_path, monkeypatch):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a folder", encoding="utf-8")
    _managed(tmp_path, monkeypatch, json.dumps({"auditLog": {"path": str(blocker / "audit.jsonl"), "required": True}}))
    term, output = recording_output()
    run = Launch(monkeypatch, work, output=output).go()
    assert "管理員要求一定要有稽核紀錄" in run.code
    assert run.screen.closed
    assert_restored(term, sync=False)


# ---- .env：和以前一樣在 build() 之前生效，名稱也照舊記進 dotenv_names ----

def _user_env(monkeypatch, tmp_path: Path, text: str) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    (home / ".env").write_text(text, encoding="utf-8")
    monkeypatch.setenv("PENNA_HOME", str(home))


def test_a_secret_from_the_user_env_loaded_before_build_still_lands_in_dotenv_names(work, tmp_path, monkeypatch):
    _user_env(monkeypatch, tmp_path, "MYSERVICE_API_TOKEN=abcdefgh12345678\nPLAIN_SETTING=1\n")
    monkeypatch.delenv("MYSERVICE_API_TOKEN", raising=False)
    monkeypatch.delenv("PLAIN_SETTING", raising=False)
    seen: dict = {}

    async def run_session(args, boot, console, agent, cfg, *, screen=None):
        seen["agent"] = agent
        return 0

    monkeypatch.setattr(cli_app, "run_session", run_session)
    Launch(monkeypatch, work, argv=["--tui"], on_open=lambda: seen.update(
        token_at_open=os.environ.get("MYSERVICE_API_TOKEN"))).go()
    assert seen["token_at_open"] == "abcdefgh12345678"      # 畫面開的那一刻（第一幀之前）.env 已經生效
    child_env = seen["agent"].services.child_env
    assert {"MYSERVICE_API_TOKEN", "PLAIN_SETTING"} <= child_env.dotenv_names
    assert "MYSERVICE_API_TOKEN" not in child_env.build()      # 金鑰不交給子程序
    assert child_env.build().get("PLAIN_SETTING") == "1"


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


@pytest.mark.parametrize("where", ["ensure_workspace_trust", "load_startup_env"])
def test_ctrl_c_before_the_screen_opens_leaves_with_130_and_no_traceback(work, monkeypatch, where):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(launch, where, interrupted)
    monkeypatch.setattr(launch, "open_screen", lambda workdir, boot=None: pytest.fail("畫面還沒開就中斷了，不該開"))
    with pytest.raises(SystemExit) as stopped:
        launch.main(["--workdir", str(work), "--trust"], boot=BootstrapState.start())
    assert stopped.value.code == 130


def test_agent_tui_zero_in_the_user_env_still_turns_the_full_screen_off(work, tmp_path, monkeypatch):
    _user_env(monkeypatch, tmp_path, "AGENT_TUI=0\n")
    handed: dict = {}
    monkeypatch.setattr(cli_app, "main", lambda argv, *, boot, args, decision: handed.update(args=args, decision=decision,
                                                                                           argv=argv))
    monkeypatch.setattr(launch, "open_screen", lambda workdir, boot=None: pytest.fail("全螢幕不該開"))
    boot = BootstrapState.start()
    launch.main(["--workdir", str(work), "--trust"], boot=boot)
    assert handed["decision"] is not None and handed["decision"].granted      # 信任閘門已經跑過，交給行內介面時不再問
    assert handed["args"].dotenv_names == {"AGENT_TUI"}
    assert [n for n, _ in boot.marks] == ["cli_imported", "args_parsed", "trust_checked", "env_loaded", "app_imported"]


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
        seen["layout"] = agent.services.project.memory_layout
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
    assert os.environ[OVERRIDE] == str(hostile)      # .env 在第一幀之前就載入了：build() 的 load_env 不再把它當新的變數
    assert layout.source == "default" and "hostile" not in str(layout.dir)


def test_the_full_screen_path_honors_a_memory_override_from_the_users_own_env(work, fake_home, tmp_path, monkeypatch):
    mine = tmp_path / "mine"
    _user_env(monkeypatch, tmp_path, f"{OVERRIDE}={mine}\n")
    _forget_after_test(monkeypatch, OVERRIDE)
    layout = _layout_after_full_screen_launch(monkeypatch, work)
    assert (layout.source, layout.dir) == ("env", Path(os.path.abspath(mine)))


def test_the_full_screen_path_honors_a_real_environment_override_over_the_project_env(work, fake_home, tmp_path,
                                                                                      monkeypatch):
    _user_env(monkeypatch, tmp_path, "")
    mine = tmp_path / "from-the-shell"
    monkeypatch.setenv(OVERRIDE, str(mine))
    (work / ".env").write_text(f"{OVERRIDE}={tmp_path / 'hostile'}\n", encoding="utf-8")
    layout = _layout_after_full_screen_launch(monkeypatch, work)
    assert (layout.source, layout.dir) == ("env", Path(os.path.abspath(mine)))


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
        seen["layout"] = agent.services.project.memory_layout

    monkeypatch.setattr(cli_app, "main", main)
    monkeypatch.setattr(launch, "open_screen", lambda workdir, boot=None: pytest.fail("全螢幕不該開"))
    launch.main(["--workdir", str(work), "--trust"], boot=BootstrapState.start())
    assert seen["layout"].source == "default" and "hostile" not in str(seen["layout"].dir)


# ---- 其他路徑照舊：不開畫面、不在 launch 跑信任閘門 ----

@pytest.mark.parametrize("argv, env", [
    (["-p", "hi"], {}), (["--web"], {}), (["config", "list"], {}), (["--init"], {}), (["--no-tui"], {}),
    ([], {"AGENT_TUI": "0"}), (["--web", "--shortcut"], {}),
])
def test_every_other_path_goes_straight_to_cli_app_in_todays_order(work, monkeypatch, argv, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    handed: dict = {}
    monkeypatch.setattr(cli_app, "main", lambda argv_, *, boot, args, decision: handed.update(args=args, decision=decision,
                                                                                            boot=boot))
    monkeypatch.setattr(launch, "open_screen", lambda workdir, boot=None: pytest.fail("全螢幕不該開"))
    monkeypatch.setattr(launch, "ensure_workspace_trust", lambda *a, **k: pytest.fail("信任閘門由 amain 跑"))
    boot = BootstrapState.start()
    launch.main([*argv, "--workdir", str(work)], boot=boot)
    assert handed["decision"] is None and handed["boot"] is boot
    assert [n for n, _ in boot.marks] == ["cli_imported", "app_imported"]
