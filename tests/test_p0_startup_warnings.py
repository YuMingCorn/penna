"""Unit tests for P0 startup warnings cleanup and placeholder IP support."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.cli.panels.model import PARAM_HELP, NodeDraft, NodeForm
from penna.config.primitives import (
    PLACEHOLDER_LAN_BASE_URL,
    PLACEHOLDER_LOCAL_BASE_URL,
    is_local_or_private_host,
)
from penna.context.frontmatter import AGENT_FOREIGN_KNOWN_FIELDS
from penna.model.pool import ModelNodeConfig, resolve_api_key
from penna.runtime.agent import defs as agent_defs


def _frag_text(frags: list[tuple[str, str]]) -> str:
    return "".join(text for _, text in frags)


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8000/v1",
        "https://sub.localhost/v1",
        "http://localhost./v1",
        "http://gpu-box.local:8080/v1",
        "http://gpu-box.local./v1",
        "http://127.0.0.1:8000/v1",
        "http://127.42.0.1:11434/v1",
        "http://[::1]:8000/v1",
        "::1",
        "http://10.0.0.5:8080/v1",
        "http://172.16.0.1:8000/v1",
        "http://172.31.255.255:8000/v1",
        "http://192.168.1.100:8000/v1",
        "http://169.254.10.20:8000/v1",
        "http://[fe80::1%25eth0]:8000/v1",
        "http://100.64.0.1:8000/v1",
        "http://100.127.255.255:8000/v1",
        "http://0.0.0.0:8000/v1",
        "http://[::]:8000/v1",
        "::",
        "127.0.0.1:8000",
        "localhost:11434/v1",
        "192.168.1.100",
        "mybox.local:8080",
        "[::1]:8000/v1",
        "http://[::ffff:127.0.0.1]:8000/v1",
        "http://[::ffff:192.168.1.10]:8000/v1",
    ],
)
def test_is_local_or_private_host_true(url: str) -> None:
    assert is_local_or_private_host(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "://broken",
        "http://[::1",
        "http://not a url",
        "https://api.anthropic.com/v1",
        "https://api.openai.com/v1",
        "https://fake-localhost.com/v1",
        "http://notlocal/v1",
        "http://8.8.8.8:8000/v1",
        "http://1.1.1.1/v1",
        "http://172.15.255.255:8000/v1",
        "http://172.32.0.1:8000/v1",
        "http://100.63.255.255:8000/v1",
        "http://100.128.0.1:8000/v1",
        "http://203.0.113.10:8000/v1",
        "http://[::ffff:8.8.8.8]:8000/v1",
        "example.com:8080",
    ],
)
def test_is_local_or_private_host_false(url: str) -> None:
    assert is_local_or_private_host(url) is False


@pytest.mark.parametrize(
    "base_url",
    [
        PLACEHOLDER_LOCAL_BASE_URL,
        PLACEHOLDER_LAN_BASE_URL,
        "http://localhost:8080",
        "https://my-claude-proxy.example.com/v1",
        "127.0.0.1:8080/v1",
    ],
)
def test_resolve_api_key_anthropic_custom_or_local_no_warning(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("PENNA_KEY_LOCAL_CLAUDE", raising=False)
    cfg = ModelNodeConfig(
        name="local-claude",
        provider="anthropic",
        base_url=base_url,
        api_key="",
        api_key_env="PENNA_KEY_LOCAL_CLAUDE",
    )
    key, warning = resolve_api_key(cfg)
    assert key == "local"
    assert warning == ""


def test_resolve_api_key_anthropic_custom_keeps_explicit_key_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PENNA_KEY_MY_CLAUDE", "sk-ant-custom-123456")
    cfg = ModelNodeConfig(
        name="my-claude",
        provider="anthropic",
        base_url="http://192.168.1.100:8000/v1",
        api_key_env="PENNA_KEY_MY_CLAUDE",
    )
    key, warning = resolve_api_key(cfg)
    assert key == "sk-ant-custom-123456"
    assert warning == ""


def test_resolve_api_key_anthropic_official_still_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    for base_url in ("", "https://api.anthropic.com/v1", "https://api.anthropic.com/v1/"):
        cfg = ModelNodeConfig(name="claude", provider="anthropic", base_url=base_url, api_key="local")
        key, warning = resolve_api_key(cfg)
        assert key == "local"
        assert "找不到 API key" in warning
        assert "ANTHROPIC_API_KEY" in warning


def test_resolve_api_key_anthropic_custom_ignores_ambient_cloud_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-ambient-secret")
    cfg = ModelNodeConfig(
        name="local-claude",
        provider="anthropic",
        base_url=PLACEHOLDER_LOCAL_BASE_URL,
        api_key="local",
    )
    key, warning = resolve_api_key(cfg)
    assert key == "local"
    assert warning == ""


def test_main_agent_and_subagent_in_foreign_known_fields_zero_warnings(tmp_path: Path) -> None:
    assert "mainAgent" in AGENT_FOREIGN_KNOWN_FIELDS
    assert "subagent" in AGENT_FOREIGN_KNOWN_FIELDS

    home = tmp_path / "home"
    work = tmp_path / "work"
    user_agents = home / ".penna" / "agents"
    user_agents.mkdir(parents=True)
    (user_agents / "helper.md").write_text(
        "---\nname: helper\ndescription: User helper\nmainAgent: true\nsubagent: true\n---\n\nBody.\n",
        encoding="utf-8",
    )

    pack = tmp_path / "packs" / "demo"
    (pack / ".claude-plugin").mkdir(parents=True)
    (pack / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "demo", "version": "1.0.0", "description": "Demo"}),
        encoding="utf-8",
    )
    (pack / "agents").mkdir()
    (pack / "agents" / "worker.md").write_text(
        "---\nname: worker\ndescription: Plugin worker\nmainAgent: false\nsubagent: true\n---\n\nBody.\n",
        encoding="utf-8",
    )

    defs = agent_defs.load_agent_defs(work, home=home, trusted=True, plugin_paths=[pack])
    assert defs.errors == []
    assert defs.warnings == []
    assert defs.get("helper") is not None
    assert defs.get("demo:worker") is not None


def test_unknown_frontmatter_field_goes_to_warnings_not_errors(tmp_path: Path) -> None:
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    agent_dir = work / ".penna" / "agents"
    agent_dir.mkdir(parents=True)
    (agent_dir / "custom.md").write_text(
        "---\nname: custom\ndescription: Has unknown field\nweirdField: 123\n---\n\nBody.\n",
        encoding="utf-8",
    )
    (agent_dir / "broken.md").write_text(
        "---\nname: broken\n---\n\nMissing description.\n",
        encoding="utf-8",
    )

    defs = agent_defs.load_agent_defs(work, home=home, trusted=True, include_plugins=False)
    assert len(defs.warnings) == 1
    assert "weirdField" in defs.warnings[0]
    assert len(defs.errors) == 1
    assert "description" in defs.errors[0]
    assert "weirdField" not in defs.errors[0]


def test_merge_plugin_agents_routes_warning_and_error_notices(tmp_path: Path) -> None:
    from penna.context.plugins import PluginDiscoveryResult, PluginNotice

    defs = agent_defs.default_agent_defs()
    agent_path = tmp_path / "pack" / "agents" / "foo.md"
    discovery = PluginDiscoveryResult(
        notices=[
            PluginNotice(code="warning", pack="pack", path=agent_path, message="ignored field x", severity="warning"),
            PluginNotice(code="error", pack="pack", path=agent_path, message="fatal parse error", severity="error"),
        ],
    )
    agent_defs.merge_plugin_agents(defs, discovery)
    assert defs.warnings == ["ignored field x"]
    assert defs.errors == ["fatal parse error"]


def test_node_form_base_url_placeholder_ip_and_help_text() -> None:
    assert PLACEHOLDER_LOCAL_BASE_URL in PARAM_HELP["base_url"]
    assert PLACEHOLDER_LAN_BASE_URL in PARAM_HELP["base_url"]
    assert "Anthropic" in PARAM_HELP["base_url"]

    blank_local = NodeForm(NodeDraft(name="local", provider="openai", base_url=""))
    local_screen = _frag_text(blank_local.render(120, 26))
    assert PLACEHOLDER_LOCAL_BASE_URL in local_screen
    assert PLACEHOLDER_LAN_BASE_URL in local_screen

    blank_anthropic = NodeForm(NodeDraft(name="claude", provider="anthropic", base_url=""))
    anth_screen = _frag_text(blank_anthropic.render(120, 26))
    assert PLACEHOLDER_LOCAL_BASE_URL in anth_screen
    assert "api.anthropic.com" in anth_screen
