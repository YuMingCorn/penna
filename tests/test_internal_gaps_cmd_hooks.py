"""internal/ 記錄的已知缺口：/language 引號、指令分隔空白、Skill 大小寫重複、/mcp 說明、
@~/ 匯入沒有 home、hook timeout 0 與格式錯誤的群組、WebFetch 的 User-Agent。"""
from __future__ import annotations

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

import penna
from penna.cli.commands import COMMANDS, all_slash_commands
from penna.context.project import expand_imports
from penna.runtime.hooks import HookDispatcher
from penna.tools import ToolContext, default_tools
from penna.tools.bash import JobManager

from .helpers.commands import make_app, out, run


# ---- /language ----------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("arg", ["''", '""', "  ''  "])
async def test_language_with_empty_quotes_turns_the_override_off(tmp_path, arg):
    app, _ = make_app(tmp_path)
    await run(app, "/language English")
    assert app.agent.config.language == "English"
    await run(app, f"/language {arg}")
    assert app.agent.config.language == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("arg, expected", [
    ('"Traditional Chinese"', "Traditional Chinese"),
    ("'日本語'", "日本語"),
    ("English", "English"),
    ("'English", "'English"),        # 只有一邊有引號：不是成對引號，照原樣存
])
async def test_language_strips_only_matching_surrounding_quotes(tmp_path, arg, expected):
    app, console = make_app(tmp_path)
    await run(app, f"/language {arg}")
    assert app.agent.config.language == expected
    assert expected in out(console)


# ---- dispatch：指令名稱用任何空白分隔 ---------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("line", ["/language\tEnglish", "/language   English", "  /language English  "])
async def test_dispatch_splits_the_command_name_on_any_whitespace(tmp_path, line):
    app, console = make_app(tmp_path)
    await run(app, line)
    assert app.agent.config.language == "English"
    assert "未知指令" not in out(console)


@pytest.mark.asyncio
async def test_dispatch_of_an_empty_line_reports_an_unknown_command_without_crashing(tmp_path):
    app, console = make_app(tmp_path)
    await run(app, "   ")
    assert "未知指令" in out(console)


# ---- 補全清單：Skill 大小寫重複只列一次 -------------------------------------------

def _project(*names: str) -> SimpleNamespace:
    return SimpleNamespace(skills={n: SimpleNamespace(description=f"desc of {n}") for n in names})


def test_skills_that_differ_only_in_case_are_listed_once():
    listed = [name for name, desc in all_slash_commands(_project("Deploy", "deploy", "DEPLOY", "lint"))
              if desc.startswith("[skill]")]
    assert [n.lower() for n in listed] == ["/deploy", "/lint"]


def test_a_skill_named_like_a_builtin_in_another_case_is_still_hidden():
    listed = {name.lower() for name, desc in all_slash_commands(_project("HELP", "Mcp")) if desc.startswith("[skill]")}
    assert listed == set()


# ---- /mcp 說明列出 reload / restart ------------------------------------------------

@pytest.mark.asyncio
async def test_mcp_help_mentions_every_accepted_reconnect_word(tmp_path):
    mcp = next(c for c in COMMANDS if c.name == "/mcp")
    assert all(word in mcp.args for word in ("reconnect", "reload", "restart"))
    app, console = make_app(tmp_path)
    await run(app, "/help")
    assert "reload" in out(console) and "restart" in out(console)


# ---- expand_imports：home 為 None -----------------------------------------------

def test_tilde_import_without_home_falls_back_to_the_user_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "shared.md").write_text("SHARED RULES", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    text = expand_imports("見 @~/shared.md", tmp_path, None, set())
    assert "SHARED RULES" in text


def test_tilde_import_is_left_as_is_when_no_home_can_be_found(tmp_path, monkeypatch):
    def no_home(cls):
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", classmethod(no_home))
    (tmp_path / "local.md").write_text("LOCAL", encoding="utf-8")
    text = expand_imports("見 @~/shared.md 和 @local.md", tmp_path, None, set())
    assert "@~/shared.md" in text and "LOCAL" in text


# ---- hooks：timeout 0 與格式錯誤的設定 -------------------------------------------

def test_hook_timeout_zero_is_rejected_not_turned_into_the_default(tmp_path):
    d = HookDispatcher(tmp_path)
    entry = {"type": "command", "command": "x", "timeout": 0}
    with pytest.raises(ValueError, match="timeout"):
        d.add_hook("on_stop", entry)
    d.load_settings([("s.json", {"on_stop": [{"hooks": [entry]}]})])
    assert d.count() == 0 and len(d.errors) == 1 and "timeout" in d.errors[0]


def test_hook_event_value_that_is_not_a_list_is_reported(tmp_path):
    d = HookDispatcher(tmp_path)
    d.load_settings([("c.json", {"on_stop": "nope",
                                 "after_tool": [{"hooks": [{"type": "command", "command": "ok"}]}]})])
    assert d.count() == 1 and d.specs[0].event == "after_tool"
    assert len(d.errors) == 1 and "c.json" in d.errors[0] and "on_stop" in d.errors[0]


def test_hook_group_that_is_not_an_object_is_reported(tmp_path):
    d = HookDispatcher(tmp_path)
    d.load_settings([("g.json", {"on_stop": ["bad-group", {"hooks": [{"type": "command", "command": "ok"}]}]})])
    assert d.count() == 1
    assert len(d.errors) == 1 and "g.json" in d.errors[0] and "bad-group" in d.errors[0]


# ---- WebFetch 的 User-Agent ------------------------------------------------------

def test_web_fetch_sends_a_penna_user_agent(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    seen: list[str] = []

    class Echo(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("User-Agent", ""))
            body = b"<p>ok</p>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/"
        tool = default_tools().get("WebFetch")
        asyncio.run(tool.run({"url": url}, ToolContext(tmp_path, "lead", JobManager())))
    finally:
        server.shutdown()
        server.server_close()
    assert seen == [f"penna/{penna.__version__}"]
