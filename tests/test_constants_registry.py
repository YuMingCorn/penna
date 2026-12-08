"""Operational Constants registry: integrity, divergence fixes, setting-layer overrides, runtime lookup."""

from __future__ import annotations

import ast
import json
import math
from pathlib import Path

import pytest

from penna.config import defaults
from penna.config.defaults import (CONSTANTS, GROUPS, Constant, constant, float_constant, int_constant,
                                   set_constant_overrides)
from penna.context.settings import load_settings

REGISTRY_OBJECTS = {"CONSTANTS", "GROUPS", "DEFAULTS_REGISTRY"}
SRC = Path(__file__).resolve().parent.parent / "src" / "penna"


@pytest.fixture(autouse=True)
def _reset_constants():
    set_constant_overrides({})
    yield
    set_constant_overrides({})


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _layers(tmp_path: Path, user=None, project=None, local=None) -> tuple[Path, Path]:
    home, work = tmp_path / "home", tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    for path, data in ((home / ".penna" / "settings.json", user), (work / ".penna" / "settings.json", project),
                       (work / ".penna" / "settings.local.json", local)):
        if data is not None:
            _write(path, data)
    return home, work


# --- registry integrity -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("c", list(CONSTANTS.values()), ids=lambda c: c.name)
def test_entry_is_well_formed(c: Constant):
    assert c.name.isupper() and c.group in GROUPS and c.description.strip()
    assert c.kind in (int, float) and type(c.minimum) in (int, float) and type(c.maximum) in (int, float)
    assert c.minimum <= c.default <= c.maximum
    assert math.isfinite(c.default)
    assert c.parse(c.default) == c.default and type(c.parse(c.default)) is c.kind


def test_every_group_is_used_and_the_six_planned_groups_exist():
    used = {c.group for c in CONSTANTS.values()}
    assert used == set(GROUPS)
    assert {"model", "tools", "concurrency", "memory", "classifier", "tui"} <= used


@pytest.mark.parametrize("raw", [True, "5", None, [1], float("nan"), float("inf"), 1.5, 10**12, -1])
def test_int_constant_rejects_bad_values(raw):
    with pytest.raises(ValueError):
        CONSTANTS["MAX_IDENTICAL_TOOL_CALLS"].parse(raw)


def test_float_constant_accepts_int_and_rejects_out_of_bounds():
    spec = CONSTANTS["COMPACT_SOFT_RATIO"]
    assert spec.parse(1) == 1.0 and type(spec.parse(1)) is float
    for raw in (0.0, 1.5, True, float("nan")):
        with pytest.raises(ValueError):
            spec.parse(raw)


def test_no_source_module_imports_uppercase_names_from_defaults():
    offenders = []
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith("config.defaults"):
                offenders += [f"{path.name}:{a.name}" for a in node.names if a.name.isupper() and a.name not in REGISTRY_OBJECTS]
    assert offenders == []


def test_every_registered_constant_has_a_consumer():
    text = {p: p.read_text(encoding="utf-8") for p in SRC.rglob("*.py") if p.parent.name != "config"}
    unused = [name for name in CONSTANTS if not any(f'"{name}"' in t for t in text.values())]
    assert unused == []


# --- divergences fixed ------------------------------------------------------------------------------------------

def test_live_values_match_registry():
    from penna.context.compact import _estimate_message

    assert int_constant("READ_MAX_OUTPUT") == 30_000 and int_constant("COMPACT_IMAGE_TOKEN_ESTIMATE") == 1_024
    plain = {"role": "user", "content": [{"type": "text", "text": "x"}]}
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    with_image = {"role": "user", "content": [{"type": "text", "text": "x"}, image]}
    assert _estimate_message(with_image) - _estimate_message(plain) == 1_024
    set_constant_overrides({"COMPACT_IMAGE_TOKEN_ESTIMATE": 2_000})
    assert _estimate_message(with_image) - _estimate_message(plain) == 2_000


# --- overrides from setting layers ------------------------------------------------------------------------------

def test_precedence_user_then_project_then_local(tmp_path):
    home, work = _layers(tmp_path, user={"constants": {"MAX_IDENTICAL_TOOL_CALLS": 4, "MAX_LOOP_INTERCEPTS": 5}},
                         project={"constants": {"MAX_IDENTICAL_TOOL_CALLS": 6}},
                         local={"constants": {"MAX_IDENTICAL_TOOL_CALLS": 7}})
    s = load_settings(work, home)
    assert s.constants["MAX_IDENTICAL_TOOL_CALLS"] == 7 and s.constants["MAX_LOOP_INTERCEPTS"] == 5
    assert s.constant_scopes == {"MAX_IDENTICAL_TOOL_CALLS": "local", "MAX_LOOP_INTERCEPTS": "user"}
    home, work = _layers(tmp_path / "b", user={"constants": {"MAX_IDENTICAL_TOOL_CALLS": 4}},
                         project={"constants": {"MAX_IDENTICAL_TOOL_CALLS": 6}})
    assert load_settings(work, home).constants["MAX_IDENTICAL_TOOL_CALLS"] == 6


def test_restricted_project_constants_are_ignored_with_a_notice_but_local_still_applies(tmp_path):
    home, work = _layers(tmp_path, user={"constants": {"MAX_IDENTICAL_TOOL_CALLS": 4}},
                         project={"constants": {"MAX_IDENTICAL_TOOL_CALLS": 6, "MAX_LOOP_INTERCEPTS": 9}},
                         local={"constants": {"MAX_LOOP_INTERCEPTS": 3}})
    s = load_settings(work, home, restrict_project=True)
    assert s.constants == {"MAX_IDENTICAL_TOOL_CALLS": 4, "MAX_LOOP_INTERCEPTS": 3}
    assert any("constants" in e and "專案" in e for e in s.errors)


def test_invalid_value_falls_back_to_lower_source_with_warning(tmp_path):
    home, work = _layers(tmp_path, user={"constants": {"MAX_IDENTICAL_TOOL_CALLS": 4}},
                         project={"constants": {"MAX_IDENTICAL_TOOL_CALLS": 9999, "NO_SUCH_CONSTANT": 1,
                                                "MAX_LOOP_INTERCEPTS": "many"}})
    s = load_settings(work, home)
    assert s.constants == {"MAX_IDENTICAL_TOOL_CALLS": 4} and "MAX_LOOP_INTERCEPTS" not in s.constants
    joined = "\n".join(s.errors)
    assert "MAX_IDENTICAL_TOOL_CALLS" in joined and "NO_SUCH_CONSTANT" in joined and "MAX_LOOP_INTERCEPTS" in joined


def test_constants_block_must_be_an_object(tmp_path):
    home, work = _layers(tmp_path, user={"constants": [1, 2]})
    s = load_settings(work, home)
    assert s.constants == {} and any("constants" in e for e in s.errors)


def test_loading_settings_does_not_change_live_values(tmp_path):
    home, work = _layers(tmp_path, user={"constants": {"MAX_IDENTICAL_TOOL_CALLS": 4}})
    load_settings(work, home)
    assert int_constant("MAX_IDENTICAL_TOOL_CALLS") == 3


# --- runtime lookup ---------------------------------------------------------------------------------------------

def test_set_replaces_all_overrides_and_lookup_types():
    set_constant_overrides({"MAX_IDENTICAL_TOOL_CALLS": 5})
    assert int_constant("MAX_IDENTICAL_TOOL_CALLS") == 5 and constant("MAX_IDENTICAL_TOOL_CALLS") == 5
    set_constant_overrides({"MAX_LOOP_INTERCEPTS": 7})
    assert int_constant("MAX_IDENTICAL_TOOL_CALLS") == 3 and int_constant("MAX_LOOP_INTERCEPTS") == 7
    assert float_constant("MAX_LOOP_INTERCEPTS") == 7.0 and type(float_constant("COMPACT_SOFT_RATIO")) is float
    with pytest.raises(TypeError):
        int_constant("COMPACT_SOFT_RATIO")
    with pytest.raises(KeyError):
        int_constant("NOPE")
    with pytest.raises(KeyError):
        set_constant_overrides({"NOPE": 1})


def test_changed_value_reaches_a_live_consumer_without_reimport():
    from penna.runtime.loop_guard import LoopGuard
    from penna.tools.base import limit_output

    long = "x" * 5_000
    assert limit_output(long) == long
    set_constant_overrides({"TOOL_MAX_OUTPUT": 1_000})
    assert len(limit_output(long)) < 2_000 and "omitted" in limit_output(long)
    set_constant_overrides({})
    assert limit_output(long) == long

    guard = LoopGuard()
    assert guard.max_identical_calls == 3
    set_constant_overrides({"MAX_IDENTICAL_TOOL_CALLS": 5})
    assert guard.max_identical_calls == 5


def test_read_output_limit_follows_constant():
    from penna.tools import default_tools

    read = default_tools().get("Read")
    assert read is not None
    assert read.output_limit() == 30_000
    set_constant_overrides({"READ_MAX_OUTPUT": 2_000})
    assert read.output_limit() == 2_000
    read.max_output = 77
    assert read.output_limit() == 77


def test_restart_bound_flag_marks_startup_sized_constants():
    assert CONSTANTS["LOOP_GUARD_WINDOW_SIZE"].restart_bound and CONSTANTS["EVENT_QUEUE_MAXSIZE"].restart_bound
    assert not CONSTANTS["READ_MAX_OUTPUT"].restart_bound and not CONSTANTS["TOOL_MAX_OUTPUT"].restart_bound
    # precompute 的三個常數在啟動時就被抄進 CompactionConfig，面板改了要說「下次啟動才生效」
    assert all(CONSTANTS[n].restart_bound for n in ("COMPACT_PRECOMPUTE_RATIO", "COMPACT_SHARD_MIN_TOKENS",
                                                      "COMPACT_USER_MESSAGES_BUDGET"))


def test_export_defaults_matches_registry():
    assert defaults.export_defaults() == {n: c.default for n, c in CONSTANTS.items()}


# --- startup wiring ---------------------------------------------------------------------------------------------

def test_startup_installs_constants_before_config_defaults_are_read(tmp_path, monkeypatch):
    import io

    from rich.console import Console

    from penna.cli.app import _load_config_and_settings
    from penna.cli.args import parse_args
    from penna.context.config import LoadedEnv

    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    for name in ("AGENT_MAX_TURNS", "AGENT_CONTEXT_TOKENS", "AGENT_COMPACT_KEEP_RECENT", "AGENT_MODEL_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "home"))
    work = tmp_path / "proj"
    work.mkdir()
    _write(tmp_path / "home" / "settings.json", {"constants": {"DEFAULT_MAX_TURNS": 33, "COMPACT_KEEP_RECENT_TURNS": 5,
                                                              "MAX_IDENTICAL_TOOL_CALLS": 6}})
    console = Console(file=io.StringIO(), force_terminal=False)
    cfg, settings, *_ = _load_config_and_settings(parse_args(["--workdir", str(work)]), console)
    assert settings.constants["DEFAULT_MAX_TURNS"] == 33
    assert cfg.max_turns == 33 and cfg.compact_keep_recent == 5
    assert int_constant("MAX_IDENTICAL_TOOL_CALLS") == 6
