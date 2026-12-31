"""Targeted unit tests for Round 5 Slice A (context settings/config/precompute/user_file)."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path
from types import MappingProxyType

import pytest

from penna.config.sources import DotenvFile, SourceInputs
from penna.context import compact as compact_mod
from penna.context import config as config_mod
from penna.context import precompute as precompute_mod
from penna.context import settings as settings_mod
from penna.context import user_file as user_file_mod
from penna.utils.events import Event, TextDelta

# ---------------------------------------------------------------------------
# settings.py Forge fixes
# ---------------------------------------------------------------------------


def test_atomic_multi_scope_write_rollback_preserves_utf16_and_unlinks_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rollback restores exact UTF-16 bytes for modified files and unlinks newly created files."""
    user_file = tmp_path / "user.json"
    proj_file = tmp_path / "project.json"
    local_file = tmp_path / "local.json"
    orig_user_bytes = json.dumps(
        {"models": {"nodes": {"alpha": {"base_url": "http://127.0.0.1:8080/v1"}}}},
        ensure_ascii=False,
    ).encode("utf-16")
    user_file.write_bytes(orig_user_bytes)
    local_file.write_text(json.dumps({"models": {"routing": {"lead": "alpha"}}}), encoding="utf-8")

    real_write = settings_mod._write_local_json
    write_paths: list[Path] = []

    def fail_on_local(
        path: Path,
        mutate: Callable[[dict[str, object]], bool],
        after: Callable[[], None] | None = None,
        *,
        strict_existing: bool = False,
    ) -> bool:
        write_paths.append(path)
        if path == local_file:
            return False
        return real_write(path, mutate, after, strict_existing=strict_existing)

    monkeypatch.setattr(settings_mod, "_write_local_json", fail_on_local)

    def _touch(doc: dict[str, object]) -> bool:
        doc["touched"] = True
        return True

    ok, err = settings_mod._atomic_multi_scope_write([
        ("user", user_file, _touch),
        ("project", proj_file, _touch),
        ("local", local_file, _touch),
    ])
    assert not ok
    assert "local" in err
    assert write_paths == [user_file, proj_file, local_file]
    assert user_file.read_bytes() == orig_user_bytes
    assert not proj_file.exists()


def test_delete_and_rename_node_across_scopes_single_read_per_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deleting and renaming across scopes reads each scope file only once during planning."""
    user_path = tmp_path / "user.json"
    proj_path = tmp_path / "project.json"
    local_path = tmp_path / "local.json"
    scope_paths = {"user": user_path, "project": proj_path, "local": local_path}

    user_path.write_text(
        json.dumps({"models": {"nodes": {"n1": {"base_url": "http://127.0.0.1:8080/v1", "model": "m1"}}}}),
        encoding="utf-8",
    )
    proj_path.write_text(
        json.dumps({"models": {"routing": {"lead": "n1"}, "fallback_order": ["n1"]}}),
        encoding="utf-8",
    )
    local_path.write_text(json.dumps({}), encoding="utf-8")

    real_read_scope = settings_mod._read_scope_dict
    read_count = 0

    def counting_read(path: Path) -> dict[str, object] | None:
        nonlocal read_count
        read_count += 1
        return real_read_scope(path)

    monkeypatch.setattr(settings_mod, "_read_scope_dict", counting_read)

    # Rename using a read-only MappingProxyType to verify covariant Mapping contract.
    ok, err = settings_mod.rename_node_across_scopes(
        "n1",
        "n2",
        MappingProxyType({"base_url": "http://127.0.0.1:8080/v1", "model": "m2"}),
        "user",
        tmp_path,
        home=tmp_path,
        scope_paths=scope_paths,
    )
    assert ok, err
    assert read_count == 3
    proj_after = json.loads(proj_path.read_text(encoding="utf-8"))
    assert proj_after["models"]["routing"]["lead"] == "n2"
    assert proj_after["models"]["fallback_order"] == ["n2"]

    read_count = 0
    res = settings_mod.delete_node_across_scopes(
        "n2", tmp_path, home=tmp_path, scope_paths=scope_paths,
    )
    assert res.ok
    assert res.deleted_from == "user"
    assert res.cleared_routes == (("project", "lead"),)
    assert read_count == 3


def test_save_local_node_accepts_readonly_mapping(tmp_path: Path) -> None:
    """save_local_node accepts covariant Mapping[str, object] inputs."""
    path = tmp_path / "settings.json"
    node_cfg: Mapping[str, object] = MappingProxyType({"base_url": "http://127.0.0.1:9000/v1", "model": "demo"})
    assert settings_mod.save_local_node(path, "demo-node", node_cfg)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["models"]["nodes"]["demo-node"] == {"base_url": "http://127.0.0.1:9000/v1", "model": "demo"}


def test_reset_setting_reuses_builtin_defaults_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """reset_setting on user scope builds builtin_defaults at most once."""
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    assert settings_mod.save_setting("max_turns", 99, scope="user", workdir=work, home=home)

    real_defaults = settings_mod.builtin_defaults
    calls = 0

    def counting_defaults() -> dict[str, object]:
        nonlocal calls
        calls += 1
        return real_defaults()

    monkeypatch.setattr(settings_mod, "builtin_defaults", counting_defaults)
    monkeypatch.setattr(user_file_mod, "builtin_defaults", counting_defaults)
    assert settings_mod.reset_setting("max_turns", scope="user", workdir=work, home=home)
    assert calls == 1


# ---------------------------------------------------------------------------
# config.py Forge fixes
# ---------------------------------------------------------------------------


def test_resolve_web_search_settings_skips_redundant_dotenv_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When SourceInputs already includes user_env, _resolve_custom_env_var never re-reads ~/.penna/.env."""
    penna_dir = tmp_path / "home" / ".penna"
    penna_dir.mkdir(parents=True)
    dotenv_path = penna_dir / ".env"
    dotenv_path.write_text("CUSTOM_SEARCH_KEY=from_disk\n", encoding="utf-8")
    monkeypatch.setenv("PENNA_HOME", str(penna_dir))
    monkeypatch.delenv("CUSTOM_SEARCH_KEY", raising=False)

    real_dotenv_file = config_mod.user_dotenv_file
    disk_calls = 0

    def spy_dotenv_file() -> DotenvFile | None:
        nonlocal disk_calls
        disk_calls += 1
        return real_dotenv_file()

    monkeypatch.setattr(config_mod, "user_dotenv_file", spy_dotenv_file)

    ws = config_mod.WebSearchSettings(provider="tavily", api_key_env="CUSTOM_SEARCH_KEY")
    # 1. Present in inputs' user_env DotenvFile -> 0 disk reads
    inputs_present = SourceInputs(
        real_env={},
        dotenv=(DotenvFile("user_env", str(dotenv_path), {"CUSTOM_SEARCH_KEY": "from_inputs"}),),
        flags={},
    )
    resolved, errs = config_mod.resolve_web_search_settings(ws, inputs=inputs_present)
    assert not errs
    assert resolved.api_key == "from_inputs"
    assert disk_calls == 0

    # 2. Absent from inputs' user_env DotenvFile -> still 0 disk reads (already loaded)
    inputs_empty = SourceInputs(
        real_env={},
        dotenv=(DotenvFile("user_env", str(dotenv_path), {}),),
        flags={},
    )
    resolved_missing, _ = config_mod.resolve_web_search_settings(ws, inputs=inputs_empty)
    assert resolved_missing.api_key == ""
    assert disk_calls == 0

    # 3. inputs=None -> reads user_dotenv_file once via _user_env_maps, never again in _resolve_custom_env_var
    resolved_disk, errs_disk = config_mod.resolve_web_search_settings(ws, inputs=None)
    assert not errs_disk
    assert resolved_disk.api_key == "from_disk"
    assert disk_calls == 1


def test_set_and_remove_user_env_var_atomic_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """set_user_env_var / remove_user_env_var leave no temp files even when os.replace fails."""
    home = tmp_path / "home"
    env_path = config_mod.set_user_env_var("PENNA_KEY_TEST", "secret-val-1", home=home)
    assert env_path.is_file()
    assert not list(env_path.parent.glob("*.tmp"))

    def boom_replace(src: object, dst: object) -> None:
        raise OSError("simulated replace failure")

    monkeypatch.setattr(os, "replace", boom_replace)
    with pytest.raises(OSError, match="simulated replace failure"):
        config_mod.set_user_env_var("PENNA_KEY_TEST", "secret-val-2", home=home)
    assert not list(env_path.parent.glob("*.tmp"))
    assert "secret-val-1" in env_path.read_text(encoding="utf-8")


def test_config_from_resolved_populates_fields_explicitly() -> None:
    """Config.from_resolved constructs Config with explicit typed fields and no dynamic kwargs."""
    inputs = SourceInputs(
        real_env={},
        dotenv=(),
        flags={
            "model": "gpt-test",
            "base_url": "http://127.0.0.1:8080/v1",
            "max_turns": 42,
            "context_tokens": 32768,
            "effort": "high",
            "extra_body": {"reasoning": {"effort": "high"}},
        },
    )
    resolved = config_mod.resolve_config_settings(inputs)
    cfg = config_mod.Config.from_resolved(resolved)
    assert cfg.model == "gpt-test"
    assert cfg.base_url == "http://127.0.0.1:8080/v1"
    assert cfg.max_turns == 42
    assert cfg.context_tokens == 32768
    assert cfg.effort == "high"
    assert cfg.extra_body == {"reasoning": {"effort": "high"}}
    assert config_mod.compaction_for(cfg).strategy == cfg.compaction_strategy
    assert config_mod.profile_guards(cfg)["model_profile"] == cfg.model_profile


# ---------------------------------------------------------------------------
# precompute.py Forge fixes
# ---------------------------------------------------------------------------


def _sample_summary(prefix: str = "content") -> str:
    return "\n".join(f"## {sec.number}. {sec.title}\n{prefix} {sec.number}" for sec in compact_mod.SUMMARY_SECTIONS)


class _StubSummaryModel:
    """Minimal SummaryModel protocol stub for offline precompute tests."""

    def __init__(self, reply: str, delay: float = 0.0) -> None:
        self.name = "stub-summary-model"
        self.reply = reply
        self.delay = delay
        self.calls = 0

    async def stream(
        self,
        messages: list[dict[str, object]],
        tools: list[dict[str, object]],
    ) -> AsyncIterator[Event]:
        self.calls += 1
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        yield TextDelta(text=self.reply)


@pytest.mark.asyncio
async def test_sidecar_start_is_idempotent() -> None:
    """Calling Sidecar.start() multiple times while running or finished never spawns duplicate tasks."""
    sc = precompute_mod.Sidecar(snapshot=2, prefix_hash="ph", system_hash="sh")
    runs = 0

    async def work() -> str:
        nonlocal runs
        runs += 1
        await asyncio.sleep(0.03)
        return _sample_summary()

    sc.start(work)
    first_task = sc.task
    assert first_task is not None

    # Second start while still running is a no-op
    sc.start(work)
    assert sc.task is first_task

    await first_task
    assert sc.state is precompute_mod.SidecarState.READY
    assert runs == 1

    # Calling start again after READY is also a no-op
    sc.start(work)
    assert sc.task is first_task
    assert runs == 1

    # Calling start on a DISCARDED sidecar before any start is a no-op
    discarded = precompute_mod.Sidecar(snapshot=2, prefix_hash="ph", system_hash="sh")
    discarded.discard("not needed")
    discarded.start(work)
    assert discarded.task is None
    assert runs == 1


def test_split_sections_precompiled_regexes() -> None:
    """split_sections parses ordered 1..9 headings and rejects missing or out-of-order headings."""
    wanted = tuple(range(1, 10))
    body = _sample_summary("line")
    sections = precompute_mod.split_sections(body, wanted)
    assert sections is not None
    assert len(sections) == 9
    assert sections[1].startswith("## 1. ")
    assert "line 9" in sections[9]

    # Missing section 5 -> None
    missing = "\n".join(
        f"## {sec.number}. {sec.title}\nline-{sec.number}"
        for sec in compact_mod.SUMMARY_SECTIONS
        if sec.number != 5
    )
    assert precompute_mod.split_sections(missing, wanted) is None

    # Out of order (swap 2 and 3) -> None
    swapped_indices = [1, 3, 2, 4, 5, 6, 7, 8, 9]
    out_of_order = "\n".join(
        f"## {i}. {compact_mod.SUMMARY_SECTIONS[i - 1].title}\nline-{i}" for i in swapped_indices
    )
    assert precompute_mod.split_sections(out_of_order, wanted) is None


@pytest.mark.asyncio
async def test_run_shards_serializes_tools_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """run_shards computes tools token count once and passes it into _single without re-dumping."""
    model = _StubSummaryModel(_sample_summary("val"))
    tools: list[dict[str, object]] = [{"type": "function", "function": {"name": "read_file"}}]
    main_messages: list[dict[str, object]] = [
        {"role": "system", "content": "You are helpful."},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi there"},
    ]

    real_dumps = json.dumps
    tools_dumps_count = 0

    def counting_dumps(obj: object, *, ensure_ascii: bool = True) -> str:
        nonlocal tools_dumps_count
        if isinstance(obj, list) and obj and isinstance(obj[0], dict) and obj[0].get("type") == "function":
            tools_dumps_count += 1
        return real_dumps(obj, ensure_ascii=ensure_ascii)

    monkeypatch.setattr(precompute_mod.json, "dumps", counting_dumps)
    text = await precompute_mod.run_shards(
        model,
        main_messages,
        tools,
        snapshot=2,
        cfg=compact_mod.CompactionConfig(),
        shares_server=True,
        window=32000,
        cold_budget=16000,
    )
    assert "val 9" in text
    assert tools_dumps_count == 1


def test_write_sidecar_json_atomic_and_cleans_up_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """write_sidecar_json writes atomically without leaving .tmp files and cleans up on replace failure."""
    sc = precompute_mod.Sidecar(snapshot=2, prefix_hash="ph", system_hash="sh", started_at=1234.5)
    sc.ready("summary text")
    written = precompute_mod.write_sidecar_json(tmp_path, sc)
    assert written is not None
    assert written.is_file()
    assert json.loads(written.read_text(encoding="utf-8"))["state"] == "ready"
    assert not list((tmp_path / "sidecar").glob("*.tmp"))

    def boom_replace(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom_replace)
    sc2 = precompute_mod.Sidecar(snapshot=2, prefix_hash="ph", system_hash="sh", started_at=1235.5)
    assert precompute_mod.write_sidecar_json(tmp_path, sc2) is None
    assert not list((tmp_path / "sidecar").glob("*.tmp"))


# ---------------------------------------------------------------------------
# user_file.py Forge fixes
# ---------------------------------------------------------------------------


def test_slot_for_setting_and_ordered_block() -> None:
    """slot_for_setting performs O(1) lookup for non-constant slots and _ordered_block preserves canonical order."""
    for slot in user_file_mod.SLOTS:
        if slot.block == "constants":
            assert user_file_mod.slot_for_setting(slot.setting) is None
        else:
            assert user_file_mod.slot_for_setting(slot.setting) is slot
    assert user_file_mod.slot_for_setting("nonexistent_setting_key") is None
    assert user_file_mod.slot_for_setting("") is None

    reordered = user_file_mod._ordered_block(
        {"custom_extra": 1, "provider": "openai", "name": "gpt", "base_url": "http://127.0.0.1:8080/v1"},
        "model",
    )
    assert list(reordered.keys()) == ["name", "base_url", "provider", "custom_extra"]
    assert user_file_mod._ordered_block({"b": 2, "a": 1}, "unknown_block") == {"b": 2, "a": 1}


def test_user_file_write_text_cleans_up_temp_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """user_file._write_text removes its temp file if os.replace raises OSError."""
    target = tmp_path / "settings.json"
    user_file_mod._write_text(target, '{"a": 1}\n')
    assert target.read_text(encoding="utf-8") == '{"a": 1}\n'

    def boom_replace(src: object, dst: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", boom_replace)
    with pytest.raises(OSError, match="replace failed"):
        user_file_mod._write_text(target, '{"a": 2}\n')
    assert not list(tmp_path.glob("*.tmp"))
    assert target.read_text(encoding="utf-8") == '{"a": 1}\n'
