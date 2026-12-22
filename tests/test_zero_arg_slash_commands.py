"""Behavioral tests for zero-arg interactive slash command pickers and Tier 2 hint cleanup."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console

from penna.cli import clipboard
from penna.cli.commands import COMMANDS, App, cmd_copy, cmd_diff, cmd_mcp, cmd_trust
from penna.cli.render import Renderer
from penna.permission.trust import TrustStore


class _FakeInputLayer:
    def __init__(self, answer: str, *, interactive: bool = True) -> None:
        self.is_interactive_tty = interactive
        self._answer = answer
        self.calls: list[tuple[str, list[tuple[str, str]]]] = []

    async def ask_choice(self, prompt: str, choices, **kwargs) -> str:
        self.calls.append((prompt, [(c.key, c.label) for c in choices]))
        return self._answer


def _make_app(tmp_path: Path, *, input_layer=None, messages=None, mcp=None, agent_defs=None):
    buf = io.StringIO()
    con = Console(file=buf, force_terminal=False, width=120)
    session = SimpleNamespace(messages=list(messages or []))
    tools = SimpleNamespace(names=lambda: [])
    scope = SimpleNamespace(workdir=tmp_path, session=session, tools=tools)
    services = SimpleNamespace(
        project=None,
        mcp=mcp,
        agent_defs=agent_defs,
        agent_registry=None,
        jobs=None,
    )
    agent = SimpleNamespace(scope=scope, services=services, reconfigure=lambda **kw: None)
    cfg = SimpleNamespace(restrict_project=True)
    app = App(console=con, agent=agent, renderer=Renderer(con), cfg=cfg, input_layer=input_layer)
    return app, buf


def test_tier1_and_tier2_commands_have_empty_args_metadata():
    zero_arg_names = {
        "/trust",
        "/agents",
        "/copy",
        "/diff",
        "/mcp",
        "/context",
        "/model",
        "/plugins",
        "/memory",
        "/rewind",
        "/effort",
        "/language",
        "/mode",
        "/resume",
        "/sessions",
        "/permissions",
        "/build",
        "/pager",
    }
    by_name = {c.name: c for c in COMMANDS}
    for name in zero_arg_names:
        cmd = by_name[name]
        assert cmd.args == "", f"{name} should have empty args metadata, got {cmd.args!r}"
        for forbidden in ("--all", "/trust add", "/trust remove", "/agents list", "/copy code", "/diff stat", "/mcp reconnect"):
            assert forbidden not in cmd.desc, f"{name}.desc leaked {forbidden!r}"


@pytest.mark.asyncio
async def test_cmd_trust_zero_arg_interactive_picker_and_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    trust_file = tmp_path / "trust.json"
    store = TrustStore(trust_file)
    monkeypatch.setattr(TrustStore, "load", classmethod(lambda cls: store))

    workdir = tmp_path / "repo"
    workdir.mkdir()

    # Cancel leaves trust untouched
    layer_cancel = _FakeInputLayer("cancel")
    app_c, buf_c = _make_app(workdir, input_layer=layer_cancel)
    res_c = await cmd_trust(app_c, "")
    assert res_c is not None and not res_c.error
    assert len(layer_cancel.calls) == 1
    assert "未信任" in layer_cancel.calls[0][0]
    labels = [lbl for _, lbl in layer_cancel.calls[0][1]]
    assert labels == ["信任此工作區", "撤銷信任", "取消"]
    assert not store.is_trusted(workdir)
    assert "/trust add" not in buf_c.getvalue()

    # Choosing trust writes trust record
    layer_add = _FakeInputLayer("add")
    app_a, buf_a = _make_app(workdir, input_layer=layer_add)
    res_a = await cmd_trust(app_a, "")
    assert res_a is not None and not res_a.error
    assert store.is_trusted(workdir)
    assert "已信任" in buf_a.getvalue()

    # Non-interactive empty args prints status without /trust add/remove usage hint
    app_ni, buf_ni = _make_app(workdir, input_layer=None)
    await cmd_trust(app_ni, "")
    out_ni = buf_ni.getvalue()
    assert "已信任" in out_ni
    assert "/trust add" not in out_ni
    assert "/trust remove" not in out_ni

    # Explicit remove still works silently for scripts/tests
    app_rm, _ = _make_app(workdir, input_layer=None)
    await cmd_trust(app_rm, "remove")
    assert not store.is_trusted(workdir)


@pytest.mark.asyncio
async def test_cmd_copy_zero_arg_interactive_picker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    copied: list[str] = []
    monkeypatch.setattr(clipboard, "copy_text", lambda text, stream=None: (copied.append(text), (True, "fake"))[1])
    msgs = [{"role": "assistant", "content": "Hello\n```python\nprint(42)\n```"}]

    layer_code = _FakeInputLayer("code")
    app, buf = _make_app(tmp_path, input_layer=layer_code, messages=msgs)
    res = await cmd_copy(app, "")
    assert res is not None and not res.error
    assert [lbl for _, lbl in layer_code.calls[0][1]] == ["複製最後回覆", "複製最後程式碼區塊"]
    assert copied == ["print(42)"]
    assert "已複製最後一段程式碼區塊" in buf.getvalue()

    # Explicit arg still works without prompting
    layer_unused = _FakeInputLayer("code")
    app2, _ = _make_app(tmp_path, input_layer=layer_unused, messages=msgs)
    await cmd_copy(app2, "last")
    assert layer_unused.calls == []
    assert copied[-1] == "Hello\n```python\nprint(42)\n```"


@pytest.mark.asyncio
async def test_cmd_diff_zero_arg_interactive_picker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    seen_cmds: list[list[str]] = []

    def _fake_run(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        out = "a.py | 2 +-\n" if "--stat" in cmd else ("+line\n" * 205)
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    layer_stat = _FakeInputLayer("stat")
    app, buf = _make_app(tmp_path, input_layer=layer_stat)
    await cmd_diff(app, "")
    assert [lbl for _, lbl in layer_stat.calls[0][1]] == ["完整 diff", "變更摘要 (stat)"]
    assert seen_cmds[-1] == ["git", "diff", "--stat"]
    assert "git diff --stat" in buf.getvalue()

    layer_full = _FakeInputLayer("full")
    app_f, buf_f = _make_app(tmp_path, input_layer=layer_full)
    await cmd_diff(app_f, "")
    assert seen_cmds[-1] == ["git", "diff"]
    assert "use /diff stat" not in buf_f.getvalue()


@pytest.mark.asyncio
async def test_cmd_mcp_zero_arg_interactive_picker(tmp_path: Path):
    reconnected: list[str | None] = []

    class _FakeMCP:
        configs = {"fs": {}, "gh": {}}

        def status_list(self):
            return [
                SimpleNamespace(name="fs", connected=True, tool_count=3, error=""),
                SimpleNamespace(name="gh", connected=False, tool_count=0, error="timeout"),
            ]

        async def reconnect(self, tools, name=None):
            reconnected.append(name)
            return [SimpleNamespace(name=name or "fs", connected=True, tool_count=2, error="")]

    layer = _FakeInputLayer("reconnect:gh")
    app, buf = _make_app(tmp_path, input_layer=layer, mcp=_FakeMCP())
    await cmd_mcp(app, "")
    labels = [lbl for _, lbl in layer.calls[0][1]]
    assert labels == ["查看伺服器狀態", "全部重載", "重連 fs", "重連 gh"]
    assert reconnected == ["gh"]
    assert "已重新連線" in buf.getvalue()

    layer_status = _FakeInputLayer("status")
    app_s, buf_s = _make_app(tmp_path, input_layer=layer_status, mcp=_FakeMCP())
    await cmd_mcp(app_s, "")
    assert "MCP 伺服器狀態" in buf_s.getvalue()
    assert "用法：/mcp" not in buf_s.getvalue()

    # reload option reconnects all (name=None)
    layer_reload = _FakeInputLayer("reload")
    app_r, _ = _make_app(tmp_path, input_layer=layer_reload, mcp=_FakeMCP())
    await cmd_mcp(app_r, "")
    assert reconnected[-1] is None
