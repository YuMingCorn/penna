"""面向 local 端模型的設定（settings.json IP / API key、/settings 指令）與共用主模型分類器測試。"""

from __future__ import annotations

import io
import json

import pytest
from rich.console import Console

from agent_harness.cli.app import build, parse_args
from agent_harness.cli.commands import App, dispatch
from agent_harness.context.config import Config
from agent_harness.runtime.loop import AgentContext
from agent_harness.model.client import OpenAIModel
from agent_harness.permission.engine import PermissionEngine
from agent_harness.cli.render import Renderer
from agent_harness.context.session import Session
from agent_harness.context.settings import load_settings, local_settings_path, save_local_model_settings

from .fake import FakeModel


def test_load_settings_parses_local_ip_port_and_api_key(tmp_path):
    home = tmp_path / "home"
    work = tmp_path / "repo"
    (work / ".agent").mkdir(parents=True)
    (work / ".agent" / "settings.local.json").write_text(
        json.dumps({
            "model": {
                "ip": "192.0.2.10",
                "port": 8080,
                "api_key": "my-local-key",
                "name": "qwen-local",
                "context_tokens": 131072,
            }
        }),
        encoding="utf-8",
    )
    s = load_settings(work, home=home)
    assert s.model.base_url == "http://192.0.2.10:8080/v1"
    assert s.model.api_key == "my-local-key"
    assert s.model.model == "qwen-local"
    assert s.model.context_tokens == 131072


def test_save_local_model_settings_preserves_permissions(tmp_path):
    path = local_settings_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"permissions": {"allow": ["Bash(git status:*)"]}}), encoding="utf-8")

    assert save_local_model_settings(path, base_url="127.0.0.1:11434", api_key="sk-test-9999", model="qwen3")
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["permissions"]["allow"] == ["Bash(git status:*)"]
    assert saved["model"]["base_url"] == "http://127.0.0.1:11434/v1"
    assert saved["model"]["api_key"] == "sk-test-9999"
    assert saved["model"]["name"] == "qwen3"


def test_build_uses_settings_and_attaches_self_model_classifier(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.delenv("AGENT_CLASSIFIER_MODEL", raising=False)
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])

    path = local_settings_path(tmp_path)
    assert save_local_model_settings(path, base_url="10.0.0.8:8080", api_key="local-secret", model="qwen-self")

    console = Console(file=io.StringIO(), force_terminal=False)
    ctx, _session, cfg = build(parse_args(["--workdir", str(tmp_path)]), console)

    assert cfg.base_url == "http://10.0.0.8:8080/v1"
    assert cfg.api_key == "local-secret"
    assert cfg.model == "qwen-self"
    # 即使啟動在 default 模式，分類器也已掛載且直接共用主模型本身
    assert ctx.permissions.classifier is not None
    assert ctx.permissions.classifier.model is ctx.model


def test_build_cli_flags_override_local_settings(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_harness.cli.app.load_env", lambda: [])
    path = local_settings_path(tmp_path)
    assert save_local_model_settings(path, base_url="10.0.0.8:8080", api_key="from-file", model="from-file-model")

    console = Console(file=io.StringIO(), force_terminal=False)
    _ctx, _session, cfg = build(
        parse_args(["--workdir", str(tmp_path), "--base-url", "127.0.0.1:9000", "--api-key", "from-cli"]),
        console,
    )
    assert cfg.base_url == "http://127.0.0.1:9000/v1"
    assert cfg.api_key == "from-cli"
    assert cfg.model == "from-file-model"


@pytest.mark.asyncio
async def test_settings_command_updates_ip_api_key_and_persists(tmp_path):
    buf = io.StringIO()
    console = Console(file=buf, width=120, force_terminal=False)
    model = OpenAIModel(base_url="http://127.0.0.1:8080/v1", api_key="local", model="qwen-init")
    perms = PermissionEngine(tmp_path)
    perms.local_settings = local_settings_path(tmp_path)
    from agent_harness.model.classifier import PermissionClassifier
    perms.classifier = PermissionClassifier(model)
    ctx = AgentContext(workdir=tmp_path, model=model, permissions=perms)
    session = Session.create(tmp_path)
    cfg = Config(base_url="http://127.0.0.1:8080/v1", api_key="local", model="qwen-init",
                 temperature=0.0, mode="default", workdir=tmp_path, context_tokens=256000,
                 max_turns=20, max_concurrent_model_calls=2, show_thinking=True)
    app = App(console=console, ctx=ctx, session=session, renderer=Renderer(console), cfg=cfg)

    await dispatch("/settings ip 192.168.1.50:8080", app)
    await dispatch("/settings api-key sk-supersecret1234", app)
    await dispatch("/settings model qwen-new", app)
    await dispatch("/settings", app)

    out = buf.getvalue()
    assert cfg.base_url == "http://192.168.1.50:8080/v1"
    assert model.base_url == "http://192.168.1.50:8080/v1"
    assert model.api_key == "sk-supersecret1234"
    assert model.name == "qwen-new"
    # 分類器與主模型是同一個實例，跟著熱切換
    assert perms.classifier.model is model
    assert "sk-...1234" in out
    assert "sk-supersecret1234" not in out
    assert "self（共用主模型）" in out

    saved = load_settings(tmp_path, home=tmp_path / "empty_home")
    assert saved.model.base_url == "http://192.168.1.50:8080/v1"
    assert saved.model.api_key == "sk-supersecret1234"
    assert saved.model.model == "qwen-new"
