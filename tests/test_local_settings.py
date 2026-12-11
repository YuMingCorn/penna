"""面向 local 端模型的設定（settings.json IP / API key、/settings 指令）與共用主模型分類器測試。"""

from __future__ import annotations

import io
import json

import pytest
from rich.console import Console

from penna.cli.app import build
from penna.cli.args import parse_args
from penna.cli.commands import App, dispatch
from penna.context.config import Config
from penna.model.client import OpenAIModel
from penna.cli.render import Renderer
from penna.context.session import Session
from penna.context.settings import load_settings, local_settings_path, save_local_model_settings
from penna.context.config import LoadedEnv

from .fake import FakeModel
from .agent_factory import make_agent, scoped_engine


def test_load_settings_parses_local_ip_port_and_api_key(tmp_path):
    home = tmp_path / "home"
    work = tmp_path / "repo"
    (work / ".penna").mkdir(parents=True)
    (work / ".penna" / "settings.local.json").write_text(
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


def _settings_with_model(tmp_path, block: dict):
    work = tmp_path / "repo"
    (work / ".penna").mkdir(parents=True)
    (work / ".penna" / "settings.local.json").write_text(json.dumps({"model": block}), encoding="utf-8")
    return load_settings(work, home=tmp_path / "home")


@pytest.mark.parametrize("base_url, expected", [
    ("http://192.0.2.10", "http://192.0.2.10:8080/v1"),
    ("https://llm.example.com/v1", "https://llm.example.com:8080/v1"),
    ("http://[::1]", "http://[::1]:8080/v1"),
    ("http://user:pw@192.0.2.10", "http://user:pw@192.0.2.10:8080/v1"),
    ("192.0.2.10/openai", "http://192.0.2.10:8080/openai"),
])
def test_a_port_is_applied_to_a_base_url_that_has_none(tmp_path, base_url, expected):
    s = _settings_with_model(tmp_path, {"base_url": base_url, "port": 8080})
    assert s.model.base_url == expected and not s.errors


def test_a_port_that_agrees_with_the_one_in_base_url_is_fine(tmp_path):
    s = _settings_with_model(tmp_path, {"base_url": "http://192.0.2.10:8080", "port": "8080"})
    assert s.model.base_url == "http://192.0.2.10:8080/v1" and not s.errors


def test_a_port_that_is_not_a_number_is_a_settings_error_and_the_url_is_unchanged(tmp_path):
    s = _settings_with_model(tmp_path, {"base_url": "http://192.0.2.10", "port": "eighty"})
    assert s.model.base_url == "http://192.0.2.10/v1" and len(s.errors) == 1 and "eighty" in s.errors[0]


@pytest.mark.parametrize("base_url", ["http://192.0.2.10:9000", "192.0.2.10:9000"])
def test_a_port_that_differs_from_the_one_in_base_url_is_a_settings_error_and_the_url_wins(tmp_path, base_url):
    s = _settings_with_model(tmp_path, {"base_url": base_url, "port": 8080})
    assert s.model.base_url == "http://192.0.2.10:9000/v1"
    assert len(s.errors) == 1 and "8080" in s.errors[0] and "9000" in s.errors[0] and "port" in s.errors[0]


def test_save_local_model_settings_preserves_permissions(tmp_path):
    path = local_settings_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"permissions": {"allow": ["Bash(git status:*)"]}}), encoding="utf-8")

    assert save_local_model_settings(path, base_url="127.0.0.1:11434", model="qwen3")
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["permissions"]["allow"] == ["Bash(git status:*)"]
    assert saved["model"]["base_url"] == "http://127.0.0.1:11434/v1"
    assert "api_key" not in saved["model"]                      # Q21：金鑰不進 JSON，這個函式也不再收 api_key
    assert saved["model"]["name"] == "qwen3"


def test_build_uses_settings_and_attaches_self_model_classifier(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.delenv("AGENT_CLASSIFIER_MODEL", raising=False)
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))

    path = local_settings_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"models": {"nodes": {"default": {"base_url": "10.0.0.8:8080", "api_key": "local-secret", "model": "qwen-self"}}}}),
                    encoding="utf-8")                           # 手寫的設定檔仍然讀得進來

    console = Console(file=io.StringIO(), force_terminal=False)
    ctx, cfg = build(parse_args(["--workdir", str(tmp_path)]), console)

    assert cfg.base_url == "http://10.0.0.8:8080/v1"
    assert cfg.api_key == "local-secret"
    assert cfg.model == "qwen-self"
    # 即使啟動在 default 模式，分類器也已掛載且直接共用主模型本身
    assert ctx.services.permissions.classifier is not None
    assert ctx.services.permissions.classifier.model is ctx.scope.model


def test_build_cli_flags_override_local_settings(tmp_path, monkeypatch):
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    path = local_settings_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"model": {"base_url": "10.0.0.8:8080", "api_key": "from-file", "name": "from-file-model"}}),
                    encoding="utf-8")

    console = Console(file=io.StringIO(), force_terminal=False)
    _ctx, cfg = build(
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
    perms = scoped_engine(tmp_path)
    perms.engine.local_settings = local_settings_path(tmp_path)
    from penna.model.classifier import PermissionClassifier
    perms.engine.classifier = PermissionClassifier(model)
    ctx = make_agent(tmp_path, model, permissions=perms, session=Session.create(tmp_path))
    session = ctx.scope.session
    cfg = Config(base_url="http://127.0.0.1:8080/v1", api_key="local", model="qwen-init",
                 temperature=0.0, mode="default", workdir=tmp_path, context_tokens=256000,
                 max_turns=20, max_concurrent_model_calls=2)
    app = App(console=console, agent=ctx, renderer=Renderer(console), cfg=cfg)

    await dispatch("/settings ip 192.168.1.50:8080 --scope local", app)
    await dispatch("/settings api-key sk-supersecret1234 --scope local", app)
    await dispatch("/settings model qwen-new --scope local", app)
    await dispatch("/settings", app)

    out = buf.getvalue()
    assert cfg.base_url == "http://192.168.1.50:8080/v1"
    assert model.base_url == "http://192.168.1.50:8080/v1"
    assert model.api_key == "sk-supersecret1234"
    assert model.name == "qwen-new"
    # 分類器與主模型是同一個實例，跟著熱切換
    assert perms.engine.classifier.model is model
    assert "sk-...1234" in out
    assert "sk-supersecret1234" not in out
    assert "self（共用主模型）" in out

    saved = load_settings(tmp_path, home=tmp_path / "empty_home")
    assert saved.model.base_url == "http://192.168.1.50:8080/v1"
    assert saved.model.api_key == "sk-supersecret1234"                  # 讀自 api_key_env 指的變數（Q21），不在設定檔裡
    assert "sk-supersecret1234" not in local_settings_path(tmp_path).read_text(encoding="utf-8")
    assert saved.model.model == "qwen-new"
