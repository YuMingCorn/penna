"""Tests for legacy Config UI key hiding, Role Route > classifier_model precedence,
Config.classifier_timeout preservation, and distinct auto-mode diagnostics."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli import app as cli_app
from penna.cli.args import parse_args
from penna.cli.commands import (
    CLASSIFIER_DISABLED_JUDGES_REASON,
    CLASSIFIER_UNAVAILABLE_ROUTE_REASON,
    HIDDEN_CONFIG_UI_KEYS,
    _sync_agent_models,
    config_rows,
)
from penna.context.config import LoadedEnv
from penna.context.settings import load_settings, settings_path_for_scope
from penna.model.pool import ModelNodeConfig, ModelPool, RoleRouting
from penna.permission.engine import CheckScope
from penna.tools import default_tools

from .helpers.node_config import fake_engine_nodes, isolated, make_app  # noqa: F401 - fixtures

pytestmark = pytest.mark.usefixtures("fake_engine_nodes")


def test_legacy_config_keys_hidden_from_config_rows_yet_still_loaded(tmp_path):
    app = make_app(tmp_path)
    visible_keys = {row.key for row in config_rows(app)}
    expected_hidden = {"model", "base_url", "api_key", "provider", "classifier_model"}
    assert expected_hidden == set(HIDDEN_CONFIG_UI_KEYS)
    assert visible_keys.isdisjoint(expected_hidden)
    assert "llm_judges_enabled" in visible_keys
    assert "permission_mode" in visible_keys

    # Silent backward-compatible reading from legacy settings files still works
    user_path = settings_path_for_scope("user", tmp_path)
    user_path.parent.mkdir(parents=True, exist_ok=True)
    user_path.write_text(json.dumps({
        "model": {"base_url": "http://127.0.0.1:8088/v1", "name": "legacy-m", "provider": "openai"},
        "config": {"classifier_model": "legacy-clf"},
    }), encoding="utf-8")
    loaded = load_settings(tmp_path)
    assert loaded.errors == []
    assert loaded.model.base_url == "http://127.0.0.1:8088/v1"
    assert loaded.model.model == "legacy-m"
    assert loaded.model.provider == "openai"
    assert loaded.config["classifier_model"] == "legacy-clf"


def test_explicit_classifier_route_overrides_legacy_classifier_model_at_startup(tmp_path, monkeypatch):
    home = tmp_path / "home"
    work = tmp_path / "work"
    (home / ".penna").mkdir(parents=True)
    work.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(home / ".penna"))
    for var in ("OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_PROVIDER"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("AGENT_CLASSIFIER_MODEL", "legacy-clf-model")
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))

    (home / ".penna" / "settings.json").write_text(json.dumps({
        "llmJudgesEnabled": True,
        "models": {
            "nodes": {
                "lead-node": {"base_url": "http://127.0.0.1:8001/v1", "model": "lead-m", "tier": "tier1"},
                "judge-node": {"base_url": "http://127.0.0.1:8002/v1", "model": "judge-m", "tier": "tier2"},
            },
            "routing": {
                "lead": "lead-node",
                "classifier": "judge-node",
            },
        },
    }), encoding="utf-8")

    console = Console(file=io.StringIO(), force_terminal=False, width=160)
    agent, cfg = cli_app.build(parse_args(["--workdir", str(work)]), console)
    assert cfg.classifier_model == "legacy-clf-model"
    assert agent.services.permissions.classifier is not None
    # Explicit Role Route `judge-node` MUST beat legacy `AGENT_CLASSIFIER_MODEL`
    assert agent.services.permissions.classifier.model is agent.services.model_pool.for_node("judge-node")
    assert agent.services.permissions.classifier.model.name == "judge-m"


def test_sync_agent_models_preserves_route_precedence_and_classifier_timeout(tmp_path):
    app = make_app(tmp_path)
    app.cfg.llm_judges_enabled = True
    app.cfg.classifier_model = "legacy-clf"
    app.cfg.classifier_timeout = 42.5
    pool = app.agent.services.model_pool
    pool.add_node(ModelNodeConfig(name="judge", base_url="http://127.0.0.1:8002/v1", model="judge-m", tier="tier2"))

    # 1. Without explicit classifier route: legacy classifier_model applies and preserves classifier_timeout
    pool.routing.set("classifier", "")
    _sync_agent_models(app, "test")
    clf = app.agent.services.permissions.classifier
    assert clf is not None
    assert clf.model.name == "legacy-clf"
    assert clf.timeout == 42.5

    # 2. With explicit classifier route: Role Route beats legacy classifier_model and keeps classifier_timeout
    pool.routing.set("classifier", "judge")
    _sync_agent_models(app, "test")
    clf = app.agent.services.permissions.classifier
    assert clf is not None
    assert clf.model is pool.for_node("judge")
    assert clf.model.name == "judge-m"
    assert clf.timeout == 42.5

    # 3. Default Config.classifier_timeout (60.0) used instead of hardcoded 20.0 when app.cfg lacks override
    app.agent.services.permissions.classifier = None
    app.cfg = None
    app.agent.reconfigure(llm_judges_enabled=True)
    _sync_agent_models(app, "test")
    clf = app.agent.services.permissions.classifier
    assert clf is not None
    assert clf.timeout == 60.0


@pytest.mark.asyncio
async def test_auto_mode_reports_distinct_reasons_for_disabled_judges_vs_missing_route(tmp_path):
    bash = default_tools().get("Bash")
    scope = CheckScope("auto", tmp_path)

    # Case 1: llm_judges_enabled = False (even with configured pool)
    app1 = make_app(tmp_path)
    app1.cfg.llm_judges_enabled = False
    app1.agent.reconfigure(llm_judges_enabled=False)
    _sync_agent_models(app1, "test")
    d_disabled = await app1.agent.services.permissions.decide_async(scope, bash, {"command": "rm temp.txt"})
    assert d_disabled.verdict == "ask"
    assert d_disabled.reason == CLASSIFIER_DISABLED_JUDGES_REASON
    assert "llm_judges_enabled" in d_disabled.reason

    # Case 2: llm_judges_enabled = True, but no configured nodes / classifier route
    app2 = make_app(tmp_path)
    app2.cfg.llm_judges_enabled = True
    app2.agent.reconfigure(llm_judges_enabled=True)
    app2.agent.services.model_pool = ModelPool({}, RoleRouting())
    _sync_agent_models(app2, "test")
    d_missing = await app2.agent.services.permissions.decide_async(scope, bash, {"command": "rm temp.txt"})
    assert d_missing.verdict == "ask"
    assert d_missing.reason == CLASSIFIER_UNAVAILABLE_ROUTE_REASON
    assert d_missing.reason != d_disabled.reason
    assert "llm_judges_enabled" not in d_missing.reason
