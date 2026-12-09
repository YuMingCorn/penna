"""/skills 細節與狀態、penna config／skills 子指令、分群 /help、Edit diff 上色。"""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli.app import amain
from penna.cli.args import parse_args
from penna.cli.commands import GROUP_LABELS, dispatch, print_help
from penna.cli.render import Renderer
from penna.context.project import ProjectContext
from penna.runtime import events as ev
from penna.context.session import sessions_dir

from .helpers.commands import make_app, out, squash
from .helpers.cov_cli_commands import _sse, _start_stub, isolated_env  # noqa: F811


def _skill(root: Path, name: str, extra: str = "", body: str = "第一行\n第二行") -> None:
    d = root / ".penna" / "skills" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name} 的說明\n{extra}---\n\n{body}",
                                encoding="utf-8")


@pytest.fixture
def skill_app(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    _skill(work, "ok")
    _skill(work, "needs-tool", "requires-tools: NoSuchTool\n")
    app, console = make_app(work)
    app.agent.use_project(ProjectContext.load(work, home))
    return app, console


@pytest.mark.asyncio
async def test_skills_list_marks_unusable_skill(skill_app):
    app, console = skill_app
    await dispatch("/skills", app)
    text = squash(out(console))
    assert "不可用：requires-tools:NoSuchTool" in text
    assert "可用" in text


@pytest.mark.asyncio
async def test_skills_detail_shows_body_and_unknown_name_lists_choices(skill_app):
    app, console = skill_app
    await dispatch("/skills OK", app)
    text = squash(out(console))
    assert "Skill：ok" in text and "第一行第二行" in text and "ok的說明" in text
    await dispatch("/skills nope", app)
    assert "找不到Skillnope；可用：needs-tool,ok" in squash(out(console))


def test_parse_args_routes_subcommands_and_keeps_empty_values():
    assert parse_args(["config", "set", "language", ""]).subcommand == '/config set language ""'
    assert parse_args(["skills", "x"]).subcommand == "/skills x"
    assert parse_args(["-p", "hi"]).subcommand == ""
    ns = parse_args(["config", "set", "max_turns", "5", "--trust", "--workdir", "D:/x", "--scope", "user"])
    assert ns.trust and ns.workdir == "D:/x" and ns.subcommand == "/config set max_turns 5 --scope user"
    assert parse_args(["config", "set", "model", "--model"]).subcommand == "/config set model --model"
    assert parse_args(["config", "set", "temperature", "-1"]).subcommand == "/config set temperature -1"


@pytest.mark.asyncio
@pytest.mark.parametrize("argv", [["config", "set", "bogus", "1"], ["config", "get"], ["skills", "nope"]])
async def test_subcommand_errors_exit_nonzero(tmp_path, monkeypatch, argv):
    monkeypatch.setenv("AGENT_TRUST", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert await amain(argv) == 1


@pytest.mark.asyncio
async def test_penna_config_subcommand_writes_setting_without_model(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_TRUST", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert await amain(["config", "set", "max_turns", "7"]) == 0
    assert await amain(["config", "get", "max_turns"]) == 0
    assert "max_turns = 7" in capsys.readouterr().out
    assert not sessions_dir(tmp_path).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["it's here", "a  b", ""])
async def test_penna_config_set_keeps_value_exactly(tmp_path, monkeypatch, value):
    from penna.context.settings import load_settings

    monkeypatch.setenv("AGENT_TRUST", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    assert await amain(["config", "set", "language", value, "--scope", "local"]) == 0
    assert load_settings(tmp_path).saved_value("language") == value


def test_help_is_grouped():
    buf = io.StringIO()
    print_help(Console(file=buf, width=120))
    text = buf.getvalue()
    positions = [text.index(label) for label in GROUP_LABELS.values()]
    assert positions == sorted(positions)
    assert "/config" in text and "/quit" in text


def test_help_names_the_keys_that_really_interrupt_clear_and_leave():
    # Real behavior (tests/test_screen_keys_m2.py): Esc interrupts; Ctrl-C clears a draft first and interrupts only
    # when the box is empty; Ctrl-D (and Ctrl-C when idle) need a second press in the full-screen TUI.
    buf = io.StringIO()
    print_help(Console(file=buf, width=200))
    lines = buf.getvalue().splitlines()
    esc = next(line for line in lines if line.startswith("Esc"))
    ctrl_c = next(line for line in lines if line.startswith("Ctrl-C"))
    ctrl_d = next(line for line in lines if line.startswith("Ctrl-D"))
    exit_row = next(line for line in lines if "/exit" in line)
    assert "中斷" in esc
    assert "清空" in ctrl_c and "中斷" in ctrl_c and "連按兩次離開" in ctrl_c
    assert "連按兩次" in ctrl_d and "連按兩次" in exit_row


def test_edit_result_shows_whole_diff_without_file_headers():
    buf = io.StringIO()
    r = Renderer(Console(file=buf, width=100, force_terminal=False))
    body = "\n".join(f"+line {i}" for i in range(10))
    r.handle(ev.ToolResult(tool_call_id="1", name="Edit",
                           content=f"Edited a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1,10 @@\n{body}"))
    text = buf.getvalue()
    assert "+line 9" in text and "+++ b/a.py" not in text


def test_non_diff_output_with_plus_lines_is_printed_unchanged():
    buf = io.StringIO()
    r = Renderer(Console(file=buf, width=100, force_terminal=False))
    r.handle(ev.ToolResult(tool_call_id="1", name="Bash", content="a\n--- \n+++ c"))
    assert "+++ c" in buf.getvalue() and "--- " in buf.getvalue()


def test_multi_file_git_diff_hides_every_file_header():
    from penna.cli.render import strip_diff_headers
    lines = ["diff --git a/x b/x", "index 1..2", "--- a/x", "+++ b/x", "@@ -1 +1 @@", "-1", "+2",
             "diff --git a/y b/y", "--- a/y", "+++ b/y", "@@ -1 +1 @@", "--- sql comment"]
    assert strip_diff_headers(lines) == ["diff --git a/x b/x", "@@ -1 +1 @@", "-1", "+2",
                                         "diff --git a/y b/y", "@@ -1 +1 @@", "--- sql comment"]


def test_diff_preview_keeps_removed_lines_that_look_like_headers():
    buf = io.StringIO()
    r = Renderer(Console(file=buf, width=100, force_terminal=False))
    r.handle(ev.ToolResult(tool_call_id="1", name="Edit",
                           content="Edited q.sql\n--- a/q.sql\n+++ b/q.sql\n@@ -1 +1 @@\n--- old comment\n+select 1"))
    text = buf.getvalue()
    assert "--- old comment" in text and "--- a/q.sql" not in text


async def _print_mode(work: Path, fmt: str) -> int:
    routes = {("GET", "/v1/models"): (200, {"data": [{"id": "m"}]}),
              ("POST", "/v1/chat/completions"): (200, _sse("好"))}
    server, url, _hits = await _start_stub(routes)
    try:
        return await amain(["-p", "hi", "--workdir", str(work), "--base-url", url, "--model", "m", "--trust",
                            "--output-format", fmt])
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_print_mode_json_writes_one_result_object(isolated_env, capsys):
    assert await _print_mode(isolated_env, "json") == 0
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    result = json.loads(lines[0])
    assert result["type"] == "result" and result["result"] == "好" and result["stop_reason"] == "end_turn"


@pytest.mark.asyncio
async def test_print_mode_stream_json_writes_one_event_per_line(isolated_env, capsys):
    assert await _print_mode(isolated_env, "stream-json") == 0
    events = [json.loads(ln) for ln in capsys.readouterr().out.strip().splitlines()]
    assert events[-1]["type"] == "done" and events[-1]["final_text"] == "好"
    assert any(e["type"] == "text_delta" for e in events)
