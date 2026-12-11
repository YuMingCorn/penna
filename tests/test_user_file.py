"""ADR 0002: the complete User file, its baseline, the upgrade of untouched defaults and the first-run migration."""

from __future__ import annotations

import copy
import io
import json
import os
from pathlib import Path

import pytest
from rich.console import Console

from penna.cli import app as cli_app
from penna.cli.args import parse_args
from penna.config.defaults import CONSTANTS, float_constant, int_constant, set_constant_overrides
from penna.config.sources import DotenvFile, SourceInputs, hidden_by_environment, shadow_summary, short_label
from penna.context.config import (CONFIG_SPECS, DEFAULT_BASE_URL, Config, LoadedEnv, resolve_config_settings,
                                  user_config_dir)
from penna.context.settings import load_settings, reset_setting, save_local_model_settings, save_setting
from penna.context.user_file import (BASELINE_NAME, SLOTS, Baseline, builtin_defaults, carried_from_env, merge,
                                     read_baseline, sync_user_file)

from .helpers.state_and_config import make_app, run


def user_json(folder: Path) -> dict:
    return json.loads((folder / "settings.json").read_text(encoding="utf-8"))


def write_user(folder: Path, data: dict) -> None:
    (folder / "settings.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def rewind(folder: Path, slot_id: str, old) -> None:
    """Pretend an older release wrote `old` for this slot: in the file and in the baseline."""
    data = user_json(folder)
    block, _, name = slot_id.partition(".")
    data[block][name] = old
    write_user(folder, data)
    base = json.loads((folder / BASELINE_NAME).read_text(encoding="utf-8"))
    base["generated"][slot_id] = old
    (folder / BASELINE_NAME).write_text(json.dumps(base), encoding="utf-8")


@pytest.fixture(autouse=True)
def _no_constant_overrides():
    yield
    set_constant_overrides({})


# ---- the pure merge ------------------------------------------------------------------------------------------------

def test_a_first_generation_lists_every_setting_model_field_and_constant():
    data, baseline, report = merge(None, Baseline(), builtin_defaults())
    assert report.created and report.changed and len(report.added) == len(SLOTS)
    assert list(data)[:4] == ["model", "config", "constants", "models"]
    assert set(data["constants"]) == set(CONSTANTS)
    assert data["constants"]["READ_MAX_OUTPUT"] == 30_000 and data["constants"]["COMPACT_IMAGE_TOKEN_ESTIMATE"] == 1_024
    assert set(data["model"]) == {"name", "base_url", "provider", "context_tokens"}      # never a key
    assert data["model"]["base_url"] == ""
    assert data["model"]["name"] == ""
    for stays_out in ("api_key", "permission_mode", "worktrees", "trace_dir", "repetition_guard"):
        assert stays_out not in data["config"] and stays_out not in data["model"]
    assert data["permissions"] == {"allow": [], "ask": [], "deny": []}
    assert data["models"] == {
        "nodes": {},
        "routing": {"lead": "", "subagent": "", "classifier": "", "compact": ""},
        "sampling": {},
        "fallback_order": [],
    }
    assert (data["hooks"], data["mcpServers"], data["postEditChecks"], data["skillPaths"],
            data["autoMemoryDirectory"]) == ({}, {}, [], [], "")
    assert set(baseline.generated) == {s.id for s in SLOTS} and baseline.explicit == set()


def test_generating_twice_gives_the_same_file():
    defaults = builtin_defaults()
    data, baseline, _ = merge(None, Baseline(), defaults)
    again, baseline2, report = merge(data, baseline, defaults)
    assert not report.changed and again == data and baseline2 == baseline
    assert not (report.added or report.updated or report.retired)


def test_an_upgrade_moves_untouched_defaults_and_keeps_what_the_user_chose():
    defaults = builtin_defaults()
    data, baseline, _ = merge(None, Baseline(), defaults)
    data["config"]["temperature"] = 0.7                       # the user's own value
    data["config"]["my_note"] = "kept"                        # an unknown key
    data["custom"] = {"a": 1}
    newer = {**defaults, "config.max_turns": 150, "constants.READ_MAX_OUTPUT": 40_000, "config.temperature": 0.2}
    out, new_baseline, report = merge(data, baseline, newer)
    assert out["config"]["max_turns"] == 150 and out["constants"]["READ_MAX_OUTPUT"] == 40_000
    assert out["config"]["temperature"] == 0.7 and out["config"]["my_note"] == "kept" and out["custom"] == {"a": 1}
    assert {(i, o, n) for i, o, n in report.updated} == {("config.max_turns", 100, 150),
                                                         ("constants.READ_MAX_OUTPUT", 30_000, 40_000)}
    assert "config.temperature" in new_baseline.explicit and "config.temperature" not in new_baseline.generated
    assert new_baseline.generated["config.max_turns"] == 150
    again, _, second = merge(out, new_baseline, newer)
    assert not second.changed and again == out


def test_a_value_pinned_through_config_set_is_never_moved_even_when_it_equals_the_default():
    defaults = builtin_defaults()
    data, baseline, _ = merge(None, Baseline(), defaults)
    baseline.generated.pop("config.max_turns")
    baseline.explicit.add("config.max_turns")
    out, new_baseline, report = merge(data, baseline, {**defaults, "config.max_turns": 150})
    assert out["config"]["max_turns"] == 100 and not report.updated and "config.max_turns" in new_baseline.explicit


def test_an_interrupted_upgrade_heals_instead_of_freezing_the_new_default():
    """The file is written before the baseline: a crash between them leaves the file at the new default and the
    baseline at the old one. That must not look like a user edit."""
    defaults = builtin_defaults()
    data, baseline, _ = merge(None, Baseline(), defaults)
    baseline.generated["config.max_turns"] = 80
    out, new_baseline, report = merge(data, baseline, defaults)
    assert not report.updated and "config.max_turns" not in new_baseline.explicit
    assert new_baseline.generated["config.max_turns"] == 100 and out == data


def test_a_deleted_key_is_added_back_as_a_generated_default():
    defaults = builtin_defaults()
    data, baseline, _ = merge(None, Baseline(), defaults)
    del data["config"]["max_turns"]
    out, new_baseline, report = merge(data, baseline, defaults)
    assert out["config"]["max_turns"] == 100 and report.added == ["config.max_turns"]
    assert "config.max_turns" in new_baseline.generated


def test_a_default_that_a_release_dropped_is_removed_only_when_untouched():
    defaults = builtin_defaults()
    data, baseline, _ = merge(None, Baseline(), defaults)
    data["constants"]["OLD_UNTOUCHED"] = 5
    data["constants"]["OLD_EDITED"] = 9
    baseline.generated.update({"constants.OLD_UNTOUCHED": 5, "constants.OLD_EDITED": 6})
    out, new_baseline, report = merge(data, baseline, defaults)
    assert "OLD_UNTOUCHED" not in out["constants"] and out["constants"]["OLD_EDITED"] == 9
    assert report.retired == ["constants.OLD_UNTOUCHED"] and not any("OLD_" in i for i in new_baseline.generated)


def test_older_file_shapes_are_kept_as_they_are():
    defaults = builtin_defaults()
    legacy_string, _, _ = merge({"model": "qwen", "mcp_servers": {"x": {"command": "y"}}}, Baseline(), defaults)
    assert legacy_string["model"] == "qwen" and "mcpServers" not in legacy_string and "mcp_servers" in legacy_string
    top_level, base, _ = merge({"base_url": "http://x:1/v1", "model": {"name": "m"}}, Baseline(), defaults)
    assert "base_url" not in top_level["model"] and top_level["base_url"] == "http://x:1/v1"      # the top-level one wins
    assert "model.name" in base.explicit
    in_block, _, _ = merge({"model": {"ip": "10.0.0.5", "port": 8000, "contextTokens": 8192}}, Baseline(), defaults)
    assert "base_url" not in in_block["model"] and "context_tokens" not in in_block["model"]      # the old spellings win
    in_config, _, _ = merge({"config": {"model": "from-config"}}, Baseline(), defaults)
    assert "name" not in in_config["model"] and in_config["config"]["model"] == "from-config"


def test_a_block_that_is_not_an_object_is_left_alone():
    out, _, _ = merge({"constants": [1, 2]}, Baseline(), builtin_defaults())
    assert out["constants"] == [1, 2]


# ---- the first-run migration ---------------------------------------------------------------------------------------

def _env(**values: str) -> DotenvFile:
    return DotenvFile("user_env", "/home/me/.penna/.env", values)


def _packaged(**values: str) -> DotenvFile:
    return DotenvFile("packaged_env", "/pkg/.env", values)


def test_endpoint_and_model_from_the_old_dotenv_are_copied_as_explicit_and_the_key_is_not():
    carried, blocked = carried_from_env(_env(
        OPENAI_BASE_URL="http://10.0.0.5:8000/v1", AGENT_MODEL="qwen", OPENAI_API_KEY="sk-secret-0123456789",
        AGENT_TEMPERATURE="0.6", AGENT_CONTEXT_TOKENS="256000", AGENT_ENGINE="vllm", AGENT_TASK_REMINDER_TURNS="9"))
    assert carried == {"model.base_url": "http://10.0.0.5:8000/v1", "model.name": "qwen", "config.temperature": 0.6}
    assert not blocked                               # the window equals the default; engine and profile switches are not slots
    data, baseline, report = merge(None, Baseline(), builtin_defaults(), carried, blocked)
    assert data["model"]["base_url"] == "http://10.0.0.5:8000/v1" and data["config"]["temperature"] == 0.6
    assert baseline.explicit == set(carried) and sorted(report.migrated) == sorted(carried)
    assert "sk-secret" not in json.dumps(data) and "sk-secret" not in baseline.to_text()


def test_a_dotenv_value_that_cannot_be_copied_leaves_its_slot_out_so_it_stays_in_force():
    carried, blocked = carried_from_env(_env(OPENAI_BASE_URL="http://me:hunter2@host:8000/v1", AGENT_TEMPERATURE="9",
                                             AGENT_PROVIDER="nope", AGENT_MAX_TURNS="12"))
    assert carried == {"config.max_turns": 12}
    assert blocked == {"model.base_url", "config.temperature", "model.provider"}
    data, baseline, _ = merge(None, Baseline(), builtin_defaults(), carried, blocked)
    assert "base_url" not in data["model"] and "temperature" not in data["config"] and "provider" not in data["model"]
    assert not blocked & set(baseline.generated)
    assert "hunter2" not in json.dumps(data)


def test_a_dotenv_that_only_repeats_the_defaults_copies_nothing():
    carried, blocked = carried_from_env(_env(OPENAI_BASE_URL=DEFAULT_BASE_URL, AGENT_TEMPERATURE="0",
                                             AGENT_CONTEXT_TOKENS="256000", AGENT_MODEL=""))
    assert carried == {} and blocked == set()


# ---- the file on disk ----------------------------------------------------------------------------------------------

def test_sync_creates_both_files_and_a_second_sync_writes_nothing(tmp_path):
    folder = tmp_path / ".penna"
    first = sync_user_file(folder)
    assert first.created and not first.errors and (folder / "settings.json").is_file() and (folder / BASELINE_NAME).is_file()
    before = {p.name: p.stat().st_mtime_ns for p in folder.iterdir()}
    again = sync_user_file(folder)
    assert not again.changed and not again.notices()
    assert {p.name: p.stat().st_mtime_ns for p in folder.iterdir()} == before
    assert [p.name for p in folder.iterdir() if p.name.startswith(".penna-")] == []      # no temp files left behind


def test_the_file_a_start_writes_loads_with_no_error_and_changes_no_setting(tmp_path):
    folder = tmp_path / "home" / ".penna"
    sync_user_file(folder)
    settings = load_settings(tmp_path / "work", tmp_path / "home")
    assert settings.errors == [] and settings.constants == {} and settings.skipped == []
    inputs = SourceInputs(real_env={"AGENT_MAX_TURNS": "12"})
    bare = resolve_config_settings(inputs)
    full = resolve_config_settings(inputs, settings.layers, settings.generated_settings())
    assert {k: r.value for k, r in full.items()} == {k: r.value for k, r in bare.items()}
    assert Config.from_resolved(full) == Config.from_resolved(bare)


def test_the_upgrade_through_the_files_moves_a_rewound_default_and_says_so(tmp_path):
    folder = tmp_path / ".penna"
    sync_user_file(folder)
    rewind(folder, "config.max_turns", 80)
    rewind(folder, "constants.READ_MAX_OUTPUT", 20_000)
    data = user_json(folder)
    data["config"]["temperature"] = 0.9                       # chosen by hand: not moved
    write_user(folder, data)
    report = sync_user_file(folder)
    assert not report.created and sorted(i for i, _o, _n in report.updated) == ["config.max_turns", "constants.READ_MAX_OUTPUT"]
    line = next(n for n in report.notices() if "內建預設值有更新" in n)
    assert "max_turns: 80 → 100" in line and "READ_MAX_OUTPUT: 20000 → 30000" in line and "temperature" not in line
    assert user_json(folder)["config"]["max_turns"] == 100 and user_json(folder)["config"]["temperature"] == 0.9
    assert "config.temperature" in read_baseline(folder).explicit


def test_a_file_that_cannot_be_parsed_is_reported_and_never_rewritten(tmp_path):
    folder = tmp_path / ".penna"
    folder.mkdir()
    (folder / "settings.json").write_text("{not json", encoding="utf-8")
    report = sync_user_file(folder)
    assert report.errors and (folder / "settings.json").read_text(encoding="utf-8") == "{not json"
    assert not (folder / BASELINE_NAME).exists()
    (folder / "settings.json").write_text("[1]", encoding="utf-8")
    assert sync_user_file(folder).errors and (folder / "settings.json").read_text(encoding="utf-8") == "[1]"


def test_a_folder_that_cannot_be_written_is_reported_not_raised(tmp_path):
    blocker = tmp_path / "file-not-folder"
    blocker.write_text("x", encoding="utf-8")
    report = sync_user_file(blocker / ".penna")
    assert report.errors


# ---- load_settings and the resolver -----------------------------------------------------------------------------------

def test_load_settings_flags_generated_values_and_installs_only_chosen_constants(tmp_path):
    folder = tmp_path / "home" / ".penna"
    sync_user_file(folder)
    data = user_json(folder)
    data["constants"]["READ_MAX_OUTPUT"] = 12_000
    data["config"]["max_turns"] = 7
    write_user(folder, data)
    s = load_settings(tmp_path / "work", tmp_path / "home")
    assert s.constants == {"READ_MAX_OUTPUT": 12_000} and s.constant_scopes == {"READ_MAX_OUTPUT": "user"}
    assert "config.max_turns" not in s.generated and "config.temperature" in s.generated
    assert "temperature" in s.generated_settings() and "max_turns" not in s.generated_settings()
    assert s.config["max_turns"] == 7


def test_a_generated_default_keeps_the_user_rank_but_is_not_a_choice():
    layers = {"user": {"temperature": 0.0, "max_turns": 100, "base_url": DEFAULT_BASE_URL, "provider": "openai",
                       "context_tokens": 256_000}}
    names = {"temperature", "max_turns", "base_url", "provider", "context_tokens"}
    inputs = SourceInputs(dotenv=(_env(AGENT_TEMPERATURE="0.5"),))
    r = resolve_config_settings(inputs, layers, names)
    assert (r["temperature"].source, r["temperature"].value) == ("user_env", 0.5)  # ADR 0001 amendment: ~/.penna/.env beats a Generated Default
    assert [c.source for c in r["temperature"].shadowed] == ["user"] and r["temperature"].shadowed[0].generated
    assert r["max_turns"].generated and not r["max_turns"].chosen and r["max_turns"].source == "user"   # alone, it still ranks above the built-in default
    assert short_label(r["max_turns"]) == "user（自動產生）"
    explicit = resolve_config_settings(inputs, layers, names - {"temperature"})["temperature"]
    assert (explicit.source, explicit.value) == ("user", 0.0)                       # an Explicit Value keeps the User rank
    cfg = Config.from_resolved(r)
    assert cfg.context_explicit is False and cfg.provider_from_settings is False and cfg.endpoint_fields_above_env == frozenset()
    chosen = resolve_config_settings(inputs, layers, names - {"context_tokens", "provider", "base_url"})
    cfg = Config.from_resolved(chosen)
    assert cfg.context_explicit is True and cfg.provider_from_settings is True and "base_url" in cfg.endpoint_fields_above_env


def test_a_generated_default_follows_the_current_built_in_default_including_constant_overrides():
    layers = {"user": {"max_turns": 100}}
    set_constant_overrides({"DEFAULT_MAX_TURNS": 150})
    assert resolve_config_settings(SourceInputs(), layers, {"max_turns"})["max_turns"].value == 150
    assert resolve_config_settings(SourceInputs(), layers)["max_turns"].value == 100          # a chosen 100 stays 100


def test_a_generated_default_is_not_announced_as_a_hidden_value_but_is_listed_in_config_get():
    inputs = SourceInputs(real_env={"AGENT_TEMPERATURE": "0.5"})
    r = resolve_config_settings(inputs, {"user": {"temperature": 0.0}}, {"temperature"})["temperature"]
    assert r.source == "env" and hidden_by_environment(r) == []
    assert "user 範圍的設定 = 0.0（自動產生的預設值）" in shadow_summary(r)
    chosen = resolve_config_settings(inputs, {"user": {"temperature": 0.0}})["temperature"]
    assert [c.source for c in hidden_by_environment(chosen)] == ["user"]


# ---- writes -----------------------------------------------------------------------------------------------------

def test_writing_a_model_block_key_removes_the_same_key_from_that_files_config_block(tmp_path):
    path = tmp_path / "settings.local.json"
    path.write_text(json.dumps({"config": {"model": "old", "temperature": 0.3}}), encoding="utf-8")
    assert save_local_model_settings(path, model="new")
    assert json.loads(path.read_text(encoding="utf-8")) == {"model": {"name": "new"}, "config": {"temperature": 0.3}}
    path.write_text(json.dumps({"config": {"base_url": "http://old/v1"}}), encoding="utf-8")
    assert save_local_model_settings(path, base_url="http://new:1/v1")
    assert json.loads(path.read_text(encoding="utf-8")) == {"model": {"base_url": "http://new:1/v1"}}


def test_a_user_scope_write_pins_the_value_and_a_reset_makes_it_generated_again(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    folder = home / ".penna"
    sync_user_file(folder)
    assert save_setting("max_turns", 100, "user", work, home)          # the same text as the default: still pinned
    assert "config.max_turns" in read_baseline(folder).explicit
    assert "config.max_turns" not in load_settings(work, home).generated
    assert save_setting("base_url", "10.0.0.2:9000", "user", work, home)
    assert user_json(folder)["model"]["base_url"] == "http://10.0.0.2:9000/v1" and "model.base_url" in read_baseline(folder).explicit
    assert reset_setting("max_turns", "user", work, home)
    assert user_json(folder)["config"]["max_turns"] == 100 and read_baseline(folder).generated["config.max_turns"] == 100
    assert "config.max_turns" in load_settings(work, home).generated
    assert reset_setting("max_turns", "user", work, home) is False          # nothing left to reset
    assert reset_setting("base_url", "user", work, home)
    assert user_json(folder)["model"]["base_url"] == DEFAULT_BASE_URL


def test_project_and_local_scope_stay_sparse_and_a_reset_there_deletes_the_key(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    sync_user_file(home / ".penna")
    assert save_setting("max_turns", 5, "local", work, home)
    local = work / ".penna" / "settings.local.json"
    assert json.loads(local.read_text(encoding="utf-8")) == {"config": {"max_turns": 5}}
    assert reset_setting("max_turns", "local", work, home)
    assert json.loads(local.read_text(encoding="utf-8")) == {}


@pytest.mark.asyncio
async def test_config_set_and_reset_in_user_scope_report_what_happened(tmp_path):
    app = make_app(tmp_path)
    sync_user_file(user_config_dir())
    assert "已寫入 user" in await run(app, "/config set max_turns 33 --scope user")
    assert "還原成內建預設值" in await run(app, "/config reset max_turns --scope user")
    assert "已經是內建預設值" in await run(app, "/config reset max_turns --scope user")
    assert app.agent.config.max_turns == 100
    assert "自動產生" in await run(app, "/config get max_turns")


# ---- /config reload ---------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reload_applies_a_hand_edit_names_restart_bound_constants_and_leaves_session_switches(tmp_path):
    app = make_app(tmp_path)
    folder = user_config_dir()
    sync_user_file(folder)
    app.agent.reconfigure(language="English")                                  # a session switch, not in any file
    data = user_json(folder)
    data["config"]["max_turns"] = 7
    data["constants"]["READ_MAX_OUTPUT"] = 12_000
    data["constants"]["MODEL_REQUEST_TIMEOUT_S"] = 700.0
    write_user(folder, data)
    text = await run(app, "/config reload")
    assert app.agent.config.max_turns == 7 and app.agent.config.language == "English"
    assert int_constant("READ_MAX_OUTPUT") == 12_000
    assert "max_turns：100 → 7" in text and "常數 READ_MAX_OUTPUT：30000 → 12000" in text
    restart_line = next(line for line in text.splitlines() if "MODEL_REQUEST_TIMEOUT_S" in line)
    assert "下次啟動才生效" in restart_line and "下次啟動才生效" not in next(
        line for line in text.splitlines() if "READ_MAX_OUTPUT" in line)
    assert float_constant("MODEL_REQUEST_TIMEOUT_S") != 700.0                  # R9: a Restart-Bound edit is reported, not applied
    again = await run(app, "/config reload")
    assert "READ_MAX_OUTPUT" not in again and "檔案裡是 700.0" in again and "這次沒有套用" in again
    assert float_constant("MODEL_REQUEST_TIMEOUT_S") != 700.0
    data["constants"]["READ_MAX_OUTPUT"] = 30_000
    write_user(folder, data)
    assert "常數 READ_MAX_OUTPUT：12000 → 30000" in await run(app, "/config reload")
    assert int_constant("READ_MAX_OUTPUT") == 30_000


@pytest.mark.asyncio
async def test_reload_reports_an_invalid_constant_and_keeps_the_value_in_force(tmp_path):
    app = make_app(tmp_path)
    folder = user_config_dir()
    sync_user_file(folder)
    data = user_json(folder)
    data["constants"]["READ_MAX_OUTPUT"] = "lots"
    write_user(folder, data)
    text = await run(app, "/config reload")
    assert "READ_MAX_OUTPUT" in text and "設定檔讀取失敗" in text and int_constant("READ_MAX_OUTPUT") == 30_000


# ---- startup and --init ---------------------------------------------------------------------------------------------

@pytest.fixture
def start(tmp_path, monkeypatch):
    """Run the real start-up loader against a scratch PENNA_HOME. Returns call(dotenv_values=None) -> (cfg, printed)."""
    for var in list(os.environ):
        if var.startswith(("AGENT_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "CODEX_")):
            monkeypatch.delenv(var)
    work = tmp_path / "work"
    work.mkdir()
    home = tmp_path / "home" / ".penna"
    monkeypatch.setenv("PENNA_HOME", str(home))
    monkeypatch.chdir(work)
    state: dict[str, dict] = {"env": {}}
    monkeypatch.setattr(cli_app, "load_env", lambda: LoadedEnv(
        [], set(), dotenv=(_env(**state["env"]),) if state["env"] else ()))

    def call(env: dict[str, str] | None = None):
        if env is not None:
            state["env"] = env
        console = Console(file=io.StringIO(), force_terminal=False, width=300)
        cfg, *_ = cli_app._load_config_and_settings(parse_args(["--workdir", str(work)]), console, resolve_node=False)
        return cfg, console.file.getvalue()
    call.home, call.work = home, work
    return call


def test_the_first_start_with_an_old_dotenv_creates_the_file_and_keeps_the_setup_working(start):
    env = {"OPENAI_BASE_URL": "http://10.0.0.5:8000/v1", "AGENT_MODEL": "qwen3-coder", "OPENAI_API_KEY": "sk-keep-me-0123456789",
           "AGENT_TEMPERATURE": "0.6"}
    cfg, printed = start(env)
    assert (cfg.base_url, cfg.model, cfg.temperature, cfg.api_key) == ("http://10.0.0.5:8000/v1", "qwen3-coder", 0.6,
                                                                       "sk-keep-me-0123456789")
    assert "已建立使用者設定檔" in printed and "複製進去" in printed and "model、base_url、temperature" in printed
    assert "sk-keep-me" not in printed
    written = user_json(start.home)
    assert written["model"]["base_url"] == "http://10.0.0.5:8000/v1" and written["model"]["name"] == "qwen3-coder"
    assert "sk-keep-me" not in json.dumps(written) and "api_key" not in written["model"]
    base = read_baseline(start.home)
    assert {"model.base_url", "model.name", "config.temperature"} <= base.explicit
    cfg2, printed2 = start()
    assert printed2 == "" and (cfg2.base_url, cfg2.model, cfg2.temperature) == (cfg.base_url, cfg.model, cfg.temperature)


def test_a_new_built_in_default_reaches_an_untouched_key_with_one_startup_line(start):
    start()
    rewind(start.home, "config.max_turns", 80)
    data = user_json(start.home)
    data["config"]["temperature"] = 0.8
    write_user(start.home, data)
    cfg, printed = start()
    assert cfg.max_turns == 100 and cfg.temperature == 0.8
    lines = [line for line in printed.splitlines() if "內建預設值有更新" in line]
    assert len(lines) == 1 and "max_turns: 80 → 100" in lines[0]
    assert start()[1] == ""


def test_init_writes_the_full_file_puts_flags_in_it_as_explicit_and_only_the_key_in_dotenv(tmp_path, monkeypatch):
    home = tmp_path / "h" / ".penna"
    monkeypatch.setenv("PENNA_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    console = Console(file=io.StringIO(), force_terminal=False, width=300)
    args = parse_args(["--init", "--base-url", "10.0.0.5:8000", "--model", "qwen", "--api-key", "sk-init-0123456789"])
    assert cli_app.run_init(args, console) == 0
    env_text = (home / ".env").read_text(encoding="utf-8")
    assert "OPENAI_API_KEY=sk-init-0123456789" in env_text and "OPENAI_BASE_URL" not in env_text and "AGENT_MODEL" not in env_text
    data = user_json(home)
    assert data["model"]["base_url"] == "http://10.0.0.5:8000/v1" and data["model"]["name"] == "qwen"
    assert set(data["constants"]) == set(CONSTANTS) and "sk-init" not in json.dumps(data)
    assert {"model.base_url", "model.name"} <= read_baseline(home).explicit
    (home / ".env").write_text("OPENAI_API_KEY=mine\n", encoding="utf-8")
    again = Console(file=io.StringIO(), force_terminal=False, width=300)
    assert cli_app.run_init(parse_args(["--init", "--api-key", "other-0123456789"]), again) == 0
    assert (home / ".env").read_text(encoding="utf-8") == "OPENAI_API_KEY=mine\n"
    assert "未覆寫" in again.file.getvalue() and "沒有寫入" in again.file.getvalue()
    assert user_json(home) == data


def test_init_keeps_an_existing_user_file_and_adds_what_is_missing(tmp_path, monkeypatch):
    home = tmp_path / "h" / ".penna"
    home.mkdir(parents=True)
    write_user(home, {"config": {"theme": "forest", "max_turns": 9}, "custom": 1})
    monkeypatch.setenv("PENNA_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    console = Console(file=io.StringIO(), force_terminal=False, width=300)
    assert cli_app.run_init(parse_args(["--init"]), console) == 0
    data = user_json(home)
    assert data["config"]["theme"] == "forest" and data["config"]["max_turns"] == 9 and data["custom"] == 1
    assert set(data["constants"]) == set(CONSTANTS) and {"config.theme", "config.max_turns"} <= read_baseline(home).explicit


def test_a_copy_of_the_registry_defaults_matches_the_slots():
    defaults = builtin_defaults()
    assert {i for i in defaults if i.startswith("constants.")} == {f"constants.{n}" for n in CONSTANTS}
    assert all(s.setting in CONFIG_SPECS for s in SLOTS if s.block != "constants")
    assert copy.deepcopy(defaults) == defaults


def test_a_project_folder_that_is_the_home_folder_does_not_read_the_user_file_twice(tmp_path):
    """Working in ~ makes the project's .penna/settings.json the same file as the User file: it is one layer."""
    folder = tmp_path / ".penna"
    sync_user_file(folder)
    data = user_json(folder)
    data["config"]["max_turns"] = 7
    write_user(folder, data)
    s = load_settings(tmp_path, tmp_path)
    assert s.errors == [] and s.constants == {}
    assert s.layers["user"]["max_turns"] == 7 and "project" not in s.layers and s.config_scopes["max_turns"] == "user"


@pytest.mark.asyncio
async def test_reload_applies_nothing_when_a_settings_file_cannot_be_read(tmp_path):
    app = make_app(tmp_path)
    folder = user_config_dir()
    sync_user_file(folder)
    data = user_json(folder)
    data["config"]["max_turns"] = 7
    data["constants"]["READ_MAX_OUTPUT"] = 12_000
    write_user(folder, data)
    await run(app, "/config reload")
    assert app.agent.config.max_turns == 7 and int_constant("READ_MAX_OUTPUT") == 12_000
    (folder / "settings.json").write_text('{"config": {"max_turns": 9,', encoding="utf-8")        # a typo while editing
    text = await run(app, "/config reload")
    assert "沒有套用任何變動" in text and "設定檔讀取失敗" in text
    assert app.agent.config.max_turns == 7 and int_constant("READ_MAX_OUTPUT") == 12_000       # nothing fell back to a lower layer


@pytest.mark.asyncio
async def test_a_hidden_generated_default_is_no_reason_for_a_star_in_the_list(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    sync_user_file(user_config_dir())
    monkeypatch.setenv("AGENT_TEMPERATURE", "0.5")
    app.cfg.source_inputs = SourceInputs(real_env={"AGENT_TEMPERATURE": "0.5"})
    listing = await run(app, "/config list")
    row = next(line for line in listing.splitlines() if " temperature " in line)
    assert "env" in row and "env*" not in row
    assert "自動產生的預設值" in await run(app, "/config get temperature")


# ---- findings of the independent check ---------------------------------------------------------------------------

def test_a_user_file_that_predates_the_baseline_keeps_every_value_as_the_users(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    folder = home / ".penna"
    folder.mkdir(parents=True)
    write_user(folder, {"model": {"context_tokens": 256_000, "base_url": "http://127.0.0.1:8080/v1"}, "config": {"max_turns": 100}})
    before = load_settings(work, home)
    assert before.generated == frozenset()                          # no baseline: nothing is a Generated Default
    report = sync_user_file(folder)
    assert not report.errors and report.added                       # the missing slots are filled in
    base = read_baseline(folder)
    assert {"model.context_tokens", "model.base_url", "config.max_turns"} <= base.explicit
    settings = load_settings(work, home)
    cfg = Config.from_resolved(resolve_config_settings(SourceInputs(), settings.layers, settings.generated_settings()))
    assert cfg.context_explicit is True and "base_url" in cfg.endpoint_fields_above_env      # the user's pins still count


def test_the_first_baseline_written_by_a_setting_change_adopts_what_the_file_already_held(tmp_path):
    work, home = tmp_path / "work", tmp_path / "home"
    folder = home / ".penna"
    folder.mkdir(parents=True)
    write_user(folder, {"config": {"max_turns": 100, "theme": "forest"}})
    assert save_setting("temperature", 0.3, "user", work, home)
    assert {"config.max_turns", "config.theme", "config.temperature"} <= read_baseline(folder).explicit
    assert reset_setting("temperature", "user", work, home)
    base = read_baseline(folder)
    assert "config.temperature" in base.generated and "config.max_turns" in base.explicit


def test_a_failed_write_does_not_announce_a_file_that_was_not_created(tmp_path):
    folder = tmp_path / ".penna"
    folder.mkdir()
    (folder / "settings.json").mkdir()                               # a directory where the file should go
    report = sync_user_file(folder)
    assert report.errors and not report.created and not report.added
    assert [n for n in report.notices() if "已建立" in n] == []


def test_a_dotenv_value_that_holds_a_secret_is_not_copied_into_json():
    carried, blocked = carried_from_env(_env(AGENT_EXTRA_BODY='{"api_key": "sk-supersecret123456", "mirostat": 2}',
                                             AGENT_MODEL="sk-abcdefgh12345678", AGENT_TEMPERATURE="0.4"))
    assert carried == {"config.temperature": 0.4}
    assert blocked == {"config.extra_body", "model.name"}


def test_init_refuses_an_endpoint_with_a_password_and_writes_nothing(tmp_path, monkeypatch):
    home = tmp_path / "h" / ".penna"
    monkeypatch.setenv("PENNA_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    for flag, value in (("--base-url", "http://u:pw@h:1/v1"), ("--base-url", "http://h:1/v1?key=abc12345678")):
        console = Console(file=io.StringIO(), force_terminal=False, width=300)
        assert cli_app.run_init(parse_args(["--init", flag, value]), console) == 1
        assert "pw@" not in console.file.getvalue() and "abc12345678" not in console.file.getvalue()
    assert not home.exists() or not (home / "settings.json").exists()


@pytest.mark.asyncio
async def test_a_legacy_settings_command_does_not_leave_a_phantom_reload_line(tmp_path):
    app = make_app(tmp_path)
    sync_user_file(user_config_dir())
    await run(app, "/settings model qwen-legacy")
    text = await run(app, "/config reload")
    assert "model：" not in text and "沒有需要套用的變動" in text


def test_a_hidden_value_that_repeats_the_generated_default_is_not_worth_a_mark():
    from penna.config.sources import visible_shadowed

    layers = {"user": {"context_tokens": 256_000}}
    same_text = resolve_config_settings(SourceInputs(dotenv=(_packaged(AGENT_CONTEXT_TOKENS="256000"),)), layers, {"context_tokens"})
    assert same_text["context_tokens"].shadowed and visible_shadowed(same_text["context_tokens"]) == ()
    other = resolve_config_settings(SourceInputs(dotenv=(_packaged(AGENT_CONTEXT_TOKENS="65536"),)), layers, {"context_tokens"})
    assert [c.value for c in visible_shadowed(other["context_tokens"])] == [65_536]


def test_many_starts_at_once_create_the_file_once_and_agree_on_its_content(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    folder = tmp_path / ".penna"
    gate = Barrier(8)

    def start(_: int):
        gate.wait()
        return sync_user_file(folder)

    with ThreadPoolExecutor(8) as pool:
        reports = list(pool.map(start, range(8)))
    assert sum(r.created for r in reports) == 1 and not any(r.errors for r in reports)
    reference = tmp_path / "ref" / ".penna"
    sync_user_file(reference)
    assert (folder / "settings.json").read_text(encoding="utf-8") == (reference / "settings.json").read_text(encoding="utf-8")
    assert (folder / BASELINE_NAME).read_text(encoding="utf-8") == (reference / BASELINE_NAME).read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_generated_default_in_force_shows_user_auto_generated_as_its_source(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_TEMPERATURE", raising=False)
    app = make_app(tmp_path)
    sync_user_file(user_config_dir())
    app.cfg.source_inputs = SourceInputs()
    row = next(line for line in (await run(app, "/config list")).splitlines() if " temperature " in line)
    assert "user（自動產生）" in row and " — " not in row
    assert "範圍：user（自動產生）" in await run(app, "/config get temperature")


@pytest.mark.asyncio
async def test_config_set_and_reset_write_user_scope_unless_scope_names_a_project_file(tmp_path):
    from penna.context.settings import settings_path_for_scope

    app = make_app(tmp_path)
    await run(app, "/config set max_turns 33")
    user_path, local_path = settings_path_for_scope("user", tmp_path), settings_path_for_scope("local", tmp_path)
    assert json.loads(user_path.read_text(encoding="utf-8"))["config"]["max_turns"] == 33 and not local_path.exists()
    await run(app, "/config set max_turns 44 --scope local")
    assert json.loads(local_path.read_text(encoding="utf-8"))["config"]["max_turns"] == 44
    assert json.loads(user_path.read_text(encoding="utf-8"))["config"]["max_turns"] == 33
    await run(app, "/config reset max_turns --scope local")
    assert "max_turns" not in json.loads(local_path.read_text(encoding="utf-8")).get("config", {})
    await run(app, "/config reset max_turns")                       # no scope: the User file
    assert "config.max_turns" in read_baseline(user_config_dir()).generated
