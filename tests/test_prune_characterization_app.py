"""Pins what app.build prints for each kind of settings problem and how run_session handles a slash
command (prune-l2 B8 and B9). app.py is weakly covered, so these lock the exact text first."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli import app as cli_app
from penna.cli.app import build, parse_args
from penna.context.config import LoadedEnv


@pytest.fixture
def work(tmp_path, monkeypatch) -> Path:
    """Own home folder, clean AGENT_* and OPENAI_* variables, no .env loading; returns the project folder."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    for var in list(os.environ):
        if var.startswith(("AGENT_", "OPENAI_", "PENNA_")):
            monkeypatch.delenv(var)
    monkeypatch.setenv("PENNA_HOME", str(home / "penna-home"))
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    folder = tmp_path / "repo"
    folder.mkdir()
    return folder


def _settings(work: Path, data: dict) -> None:
    (work / ".agent").mkdir(exist_ok=True)
    (work / ".agent" / "settings.json").write_text(json.dumps(data), encoding="utf-8")


def _printed(work: Path, mutate=None) -> list[str]:
    """What build() prints to the console; backslashes and the work folder are normalised for any platform."""
    real = cli_app.load_settings

    def patched(*a, **k):
        loaded = real(*a, **k)
        if mutate:
            mutate(loaded)
        return loaded

    cli_app.load_settings = patched
    try:
        console = Console(file=io.StringIO(), force_terminal=False, width=400)
        build(parse_args(["--workdir", str(work)]), console)
    finally:
        cli_app.load_settings = real
    text = console.file.getvalue().replace(str(work), "<WORK>").replace("\\", "/")
    return text.splitlines()


def test_a_clean_build_prints_nothing(work):
    assert _printed(work) == []


def test_loop_1_settings_reader_errors_are_red_lines(work):
    _settings(work, {"config": {"bogus_key": 1}})
    assert _printed(work) == ["設定檔讀取失敗：<WORK>/.agent/settings.json: 未知設定鍵 bogus_key"]
    _settings(work, {"config": {"max_turns": "x"}})
    assert _printed(work) == ["設定檔讀取失敗：<WORK>/.agent/settings.json: max_turns 需要整數，收到 'x'"]


def test_loop_2_config_override_errors_use_the_same_prefix(work):
    # a real settings file never reaches this loop (the reader already filters), so feed it directly
    assert _printed(work, lambda s: s.config.update({"bogus_cfg": 1})) == ["設定檔讀取失敗：未知設定鍵 bogus_cfg"]


def test_loop_3_managed_override_errors_have_their_own_prefix(work):
    assert _printed(work, lambda s: s.managed_values.update({"bogus_pin": 1})) == [
        "管理員設定檔讀取失敗：未知設定鍵 bogus_pin"]
    assert _printed(work, lambda s: s.managed_values.update({"max_turns": "x"})) == [
        "管理員設定檔讀取失敗：max_turns 需要整數，收到 'x'"]


def test_loop_4_node_and_pool_errors_use_the_settings_prefix(work):
    _settings(work, {"models": {"nodes": {"default": {"engine": "bogus"}}}})
    assert _printed(work) == [
        "設定檔讀取失敗：models.nodes.default：引擎必須是 auto、vllm、sglang、llamacpp、ollama、generic 之一，收到 'bogus'"]
    _settings(work, {"models": {"sampling": {"nolead": {}}}})
    assert _printed(work) == ["設定檔讀取失敗：models.sampling：未知角色 nolead；可用 lead, subagent, classifier, compact"]


def test_pool_warning_is_printed_as_is(work):
    _settings(work, {"models": {"nodes": {"gpu": {"base_url": "127.0.0.1:9", "api_key_env": "NOPE_KEY_X"}}}})
    assert _printed(work) == ["節點 gpu 的 API key 要從環境變數 NOPE_KEY_X 讀取，但這個變數沒有設定（或是空的）。"
                              "請設定 NOPE_KEY_X 之後重新啟動 penna。"]


def test_loop_5_skill_problems_have_a_skill_prefix(work):
    folder = work / ".agent" / "skills" / "bad"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: bad\n---\nbody", encoding="utf-8")
    assert _printed(work) == ["Skill 讀取問題：<WORK>/.agent/skills/bad/SKILL.md: frontmatter 缺少 description，已略過"]


def test_loop_6_hook_and_check_errors_share_one_prefix(work):
    _settings(work, {"hooks": {"NoEvent": []}})
    assert _printed(work) == [
        "hook 設定錯誤：<WORK>/.agent/settings.json: 不支援的 hook 事件 'NoEvent'"
        "（可用：before_tool、after_tool、after_edit、on_stop、on_error、on_permission_denied）"]
    _settings(work, {"postEditChecks": "x"})
    assert _printed(work) == ["hook 設定錯誤：<WORK>/.agent/settings.json: postEditChecks 必須是清單"]


def test_all_kinds_together_come_out_in_loop_order(work):
    _settings(work, {"config": {"bogus_key": 1}, "models": {"sampling": {"nolead": {}}}, "hooks": {"NoEvent": []}})
    folder = work / ".agent" / "skills" / "bad"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: bad\n---\nbody", encoding="utf-8")

    def mutate(s):
        s.config.update({"bogus_cfg": 1})
        s.managed_values.update({"bogus_pin": 1})

    assert [line.split("：")[0] for line in _printed(work, mutate)] == [
        "設定檔讀取失敗", "設定檔讀取失敗", "管理員設定檔讀取失敗", "設定檔讀取失敗", "Skill 讀取問題", "hook 設定錯誤"]


# ---- run_session: the slash-command path of the interactive loop ----------------------------------

def _session(work: Path, monkeypatch, lines: list[str]):
    from penna.cli.input_layer import InputRouter
    from penna.context.config import Config
    from penna.context.project import ProjectContext
    from penna.context.session import Session

    from .agent_factory import make_agent
    from .fake import FakeModel, text

    class Model(FakeModel):
        base_url = "http://127.0.0.1:8080/v1"

        async def resolve_name(self):
            return "fake"

        async def probe_context_window(self):
            return 64_000

    model = Model(text("答覆"))
    cfg = Config.from_env()
    cfg.workdir, cfg.browser, cfg.context_tokens = work, False, 128_000
    agent = make_agent(work, model, mode="default", session=Session.create(work, persist=False))
    agent.use_project(ProjectContext.load(work))
    monkeypatch.setattr(cli_app, "build", lambda args, console: (agent, cfg))
    monkeypatch.setattr(cli_app, "setup_windows_console", lambda: None)
    scripted = iter(lines)

    class Router(InputRouter):
        def start(self):
            self._started = True

        async def next_prompt(self):
            try:
                return next(scripted)
            except StopIteration:
                raise EOFError

    monkeypatch.setattr(cli_app, "InputRouter", Router)
    return agent, model, scripted


def _command_output(capsys) -> list[str]:
    out = capsys.readouterr().out.replace("\r", "")
    after_banner = out.split("┘", 1)[1]
    lines = [line.removeprefix("> ") for line in after_banner.splitlines() if not line.startswith("⏺")]
    return [line for line in lines if line.strip()]


@pytest.mark.asyncio
async def test_run_session_runs_slash_commands_in_order_and_stops_at_exit(work, monkeypatch, capsys):
    agent, model, scripted = _session(work, monkeypatch, ["/nosuch", "/mode plan", "/exit", "never read"])
    rc = await cli_app.amain(["--workdir", str(work), "--trust"])
    assert rc == 0
    assert agent.config.mode == "plan"
    assert next(scripted) == "never read"      # the loop stopped at /exit
    assert model.requests == []                # slash commands never reach the model
    assert _command_output(capsys) == [
        "未知指令 /nosuch，/help 看說明", "權限模式：plan"]


@pytest.mark.asyncio
async def test_run_session_leaves_the_loop_on_end_of_input_and_sends_plain_lines_to_the_model(
        work, monkeypatch, capsys):
    agent, model, _ = _session(work, monkeypatch, ["你好", "/mode acceptEdits"])
    assert await cli_app.amain(["--workdir", str(work), "--trust"]) == 0
    assert len(model.requests) == 1 and agent.config.mode == "acceptEdits"
    assert "答覆" in "\n".join(_command_output(capsys))
