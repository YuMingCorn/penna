"""Tests for /config vs Constants cleanup per ADR 0020."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from penna.cli.commands import (
    HIDDEN_CONFIG_UI_KEYS,
    apply_config,
    config_rows,
    constant_rows,
    live_config_value,
)
from penna.config.defaults import (
    CONSTANTS,
    GROUPS,
    constant_overrides,
    set_constant_overrides,
)
from penna.config.sources import SourceInputs
from penna.config.specs import CONFIG_SPECS
from penna.context.compact import CompactionConfig
from penna.context.config import Config, compaction_for, resolve_config_settings
from penna.context.settings import load_settings
from penna.context.user_file import builtin_defaults, slot_for_setting
from tests.helpers.state_and_config import make_app, run

MOVED_MODEL_KEYS = (
    "context_tokens",
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "presence_penalty",
    "repetition_penalty",
    "max_tokens",
    "seed",
    "extra_body",
    "effort",
)

EXISTING_HIDDEN_KEYS = ("model", "base_url", "api_key", "provider", "classifier_model")
MOVED_COMPACT_KEYS = (
    "compact_swap_cap_tokens",
    "compact_shard_min_tokens",
    "compact_user_messages_budget",
)
MOVED_COMPACT_CONSTANTS = (
    ("COMPACT_SWAP_CAP_TOKENS", 0),
    ("COMPACT_SHARD_MIN_TOKENS", 100_000),
    ("COMPACT_USER_MESSAGES_BUDGET", 8_000),
)
EXPECTED_HINT = "提示：此參數已移至 /model 的節點設定，這裡只作全域備援。"


@pytest.fixture
def restore_constants():
    saved = constant_overrides()
    try:
        yield
    finally:
        set_constant_overrides(saved)


def test_compaction_constants_registered_in_compaction_group() -> None:
    assert "compaction" in GROUPS
    assert GROUPS["compaction"]
    for name, expected_default in MOVED_COMPACT_CONSTANTS:
        spec = CONSTANTS[name]
        assert spec.group == "compaction"
        assert spec.default == expected_default
        assert spec.description.strip()
        assert "—" not in spec.description


def test_compaction_constants_appear_in_constants_tab(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    by_name = {row.name: row for row in constant_rows(app)}
    for name, _ in MOVED_COMPACT_CONSTANTS:
        assert name in by_name
        assert by_name[name].group == GROUPS["compaction"]


def test_compaction_constants_override_defaults_and_respect_legacy_settings(restore_constants) -> None:
    set_constant_overrides({
        "COMPACT_SWAP_CAP_TOKENS": 64_000,
        "COMPACT_SHARD_MIN_TOKENS": 50_000,
        "COMPACT_USER_MESSAGES_BUDGET": 4_000,
    })

    # No explicit legacy setting -> constants take effect everywhere
    comp = CompactionConfig.for_window(128_000, strategy="precompute")
    assert comp.policy is not None and comp.policy.swap_cap == 64_000
    assert comp.summarize_at == 64_000
    assert comp.shard_min_tokens == 50_000
    assert comp.user_messages_budget == 4_000

    cfg = Config.from_resolved(resolve_config_settings(SourceInputs(), {}, frozenset()))
    assert cfg.compact_swap_cap_tokens == 64_000
    assert cfg.compact_shard_min_tokens == 50_000
    assert cfg.compact_user_messages_budget == 4_000
    comp_from_cfg = compaction_for(cfg, context_tokens=128_000)
    assert comp_from_cfg.policy is not None and comp_from_cfg.policy.swap_cap == 64_000
    assert comp_from_cfg.shard_min_tokens == 50_000
    assert comp_from_cfg.user_messages_budget == 4_000

    # Generated defaults in User settings.json still yield to Constants overrides
    gen_layers = {"user": {
        "compact_swap_cap_tokens": 0,
        "compact_shard_min_tokens": 100_000,
        "compact_user_messages_budget": 8_000,
    }}
    cfg_gen = Config.from_resolved(resolve_config_settings(
        SourceInputs(),
        gen_layers,
        frozenset(MOVED_COMPACT_KEYS),
    ))
    assert cfg_gen.compact_swap_cap_tokens == 64_000
    assert cfg_gen.compact_shard_min_tokens == 50_000
    assert cfg_gen.compact_user_messages_budget == 4_000

    # Explicit legacy settings.json value still overrides Constants
    legacy_layers = {"user": {
        "compact_swap_cap_tokens": 42_000,
        "compact_shard_min_tokens": 77_000,
        "compact_user_messages_budget": 2_500,
    }}
    cfg_legacy = Config.from_resolved(resolve_config_settings(SourceInputs(), legacy_layers, frozenset()))
    assert cfg_legacy.compact_swap_cap_tokens == 42_000
    assert cfg_legacy.compact_shard_min_tokens == 77_000
    assert cfg_legacy.compact_user_messages_budget == 2_500


def test_hidden_config_ui_keys_exclude_moved_keys_while_keeping_load_compat(tmp_path: Path) -> None:
    expected_hidden = {
        *EXISTING_HIDDEN_KEYS,
        *MOVED_MODEL_KEYS,
        "memory_select",
        *MOVED_COMPACT_KEYS,
    }
    assert expected_hidden <= HIDDEN_CONFIG_UI_KEYS
    for key in expected_hidden:
        assert key in CONFIG_SPECS

    app = make_app(tmp_path)
    visible_keys = {row.key for row in config_rows(app)}
    assert visible_keys.isdisjoint(expected_hidden)
    assert "auto_memory" in visible_keys

    # Legacy settings.json keys still load cleanly without error
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    user_dir = home / ".penna"
    user_dir.mkdir(parents=True)
    (user_dir / "settings.json").write_text(
        json.dumps({
            "config": {
                "context_tokens": 32_768,
                "temperature": 0.4,
                "memory_select": False,
                "compact_swap_cap_tokens": 20_000,
            }
        }),
        encoding="utf-8",
    )
    settings = load_settings(work, home=home)
    assert not settings.errors
    cfg = Config.from_resolved(resolve_config_settings(SourceInputs(), settings.layers, settings.generated_settings()))
    assert cfg.context_tokens == 32_768
    assert cfg.temperature == 0.4
    assert cfg.memory_select is False
    assert cfg.compact_swap_cap_tokens == 20_000


def test_auto_memory_exposed_in_config_and_obeys_env_precedence(tmp_path: Path) -> None:
    assert "auto_memory" in CONFIG_SPECS
    assert CONFIG_SPECS["auto_memory"].kind == "bool"
    slot = slot_for_setting("auto_memory")
    assert slot is not None and slot.block == "config"
    assert builtin_defaults()["config.auto_memory"] is True

    app = make_app(tmp_path)
    rows = {row.key: row for row in config_rows(app)}
    assert "auto_memory" in rows
    assert rows["auto_memory"].kind == "bool"
    assert rows["auto_memory"].current is True

    note = apply_config(app, "auto_memory", False)
    assert app.cfg.auto_memory is False
    assert live_config_value(app, "auto_memory") is False
    assert app.agent.config.memory_extraction is False
    assert "下次啟動" in note

    # Precedence with legacy PENNA_DISABLE_AUTO_MEMORY
    cfg_default = Config.from_resolved(resolve_config_settings(SourceInputs(), {}, frozenset()))
    assert cfg_default.auto_memory is True

    cfg_env_disable = Config.from_resolved(resolve_config_settings(
        SourceInputs(real_env={"PENNA_DISABLE_AUTO_MEMORY": "1"}),
        {},
        frozenset(),
    ))
    assert cfg_env_disable.auto_memory is False

    cfg_user_disable = Config.from_resolved(resolve_config_settings(
        SourceInputs(),
        {"user": {"auto_memory": False}},
        frozenset(),
    ))
    assert cfg_user_disable.auto_memory is False

    # Env beats lower-ranked user setting
    cfg_env_beats_user = Config.from_resolved(resolve_config_settings(
        SourceInputs(real_env={"PENNA_DISABLE_AUTO_MEMORY": "1"}),
        {"user": {"auto_memory": True}},
        frozenset(),
    ))
    assert cfg_env_beats_user.auto_memory is False

    # Higher-ranked local setting beats user_env disable
    cfg_local_beats_user_env = Config.from_resolved(resolve_config_settings(
        SourceInputs(real_env={"PENNA_DISABLE_AUTO_MEMORY": "0"}),
        {"user": {"auto_memory": False}},
        frozenset(),
    ))
    assert cfg_local_beats_user_env.auto_memory is True


@pytest.mark.asyncio
async def test_config_set_moved_model_key_writes_and_prints_hint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("PENNA_HOME", str(home))
    app = make_app(tmp_path)

    out = await run(app, "/config set temperature 0.3 --scope user")
    assert "temperature = 0.3" in out
    assert EXPECTED_HINT in out
    assert app.cfg.temperature == 0.3

    out_regular = await run(app, "/config set max_turns 25 --scope user")
    assert "max_turns = 25" in out_regular
    assert EXPECTED_HINT not in out_regular
    assert app.cfg.max_turns == 25

    # Invalid value on moved key does not print misleading hint
    out_bad = await run(app, "/config set temperature 99 --scope user")
    assert EXPECTED_HINT not in out_bad
    assert app.cfg.temperature == 0.3


def test_config_spec_descriptions_are_concise_and_clean() -> None:
    for key, spec in CONFIG_SPECS.items():
        desc = spec.description.strip()
        assert desc, f"{key} has empty description"
        assert "—" not in desc, f"{key} description contains em dash: {desc!r}"
        assert len(desc) <= 60, f"{key} description is too long ({len(desc)} chars): {desc!r}"
