"""壓縮門檻跟著視窗成比例（扣除輸出預留）：
清除點 = usable × compact_clear_ratio（預設 COMPACT_SOFT_RATIO = 0.72），
摘要點 = usable × compact_threshold（預設 COMPACT_HARD_RATIO = 0.85），
預設不套用任何硬編碼 64k／100k 上限；僅在使用者顯式設定 compact_clear_tokens／compact_summary_tokens > 0 時才封頂。"""

from __future__ import annotations

import io

import pytest
from rich.console import Console

from penna.cli.app import build
from penna.cli.args import parse_args
from penna.cli.commands import App, apply_config
from penna.cli.render import Renderer
from penna.context.compact import CompactionConfig, compute_compaction_thresholds
from penna.context.config import CONFIG_SPECS, PROFILE_REGISTRY, Config, LoadedEnv, ProfileRow, compaction_for
from penna.config.defaults import float_constant, int_constant

COMPACT_HARD_RATIO = float_constant("COMPACT_HARD_RATIO")
COMPACT_RESERVE_OUTPUT_TOKENS = int_constant("COMPACT_RESERVE_OUTPUT_TOKENS")
COMPACT_SOFT_RATIO = float_constant("COMPACT_SOFT_RATIO")


FRONTIER_ENV = {"OPENAI_BASE_URL": "https://api.openai.com/v1", "OPENAI_API_KEY": "sk-real-key-123",
                "AGENT_MODEL": "gpt-5"}
LOCAL_ENV = {"OPENAI_BASE_URL": "http://127.0.0.1:8000/v1", "OPENAI_API_KEY": "local"}
PROFILE_ENV = {"local": LOCAL_ENV, "frontier": FRONTIER_ENV}

WINDOWS = (8_192, 32_768, 131_072, 256_000, 1_000_000)
CASES = [(profile, window) for profile in PROFILE_ENV for window in WINDOWS]


def _env(monkeypatch, values: dict[str, str]) -> None:
    for key in ("AGENT_MODEL_PROFILE", "OPENAI_BASE_URL", "OPENAI_API_KEY", "AGENT_MODEL", "AGENT_CONTEXT_TOKENS",
                "AGENT_COMPACT_CLEAR_RATIO", "AGENT_COMPACT_THRESHOLD", *(row.env for row in PROFILE_REGISTRY.values())):
        monkeypatch.delenv(key, raising=False)
    for key, val in values.items():
        monkeypatch.setenv(key, val)


def _config(monkeypatch, profile: str, window: int, **env: str) -> Config:
    _env(monkeypatch, {**PROFILE_ENV[profile], "AGENT_CONTEXT_TOKENS": str(window), **env})
    cfg = Config.from_env()
    assert cfg.model_profile == profile and cfg.context_tokens == window
    return cfg


def _points(cfg: Config) -> tuple[int, int]:
    comp = compaction_for(cfg)
    return comp.clear_at, comp.summarize_at


@pytest.mark.parametrize("profile, window", CASES)
def test_thresholds_by_window_and_profile(monkeypatch, profile, window):
    cfg = _config(monkeypatch, profile, window)
    assert cfg.compact_clear_ratio == COMPACT_SOFT_RATIO and cfg.compact_threshold == COMPACT_HARD_RATIO
    assert _points(cfg) == compute_compaction_thresholds(window)


def test_the_two_caps_are_registry_rows_with_no_hardcoded_default_caps():
    assert tuple(PROFILE_REGISTRY["compact_clear_tokens"]) == (0, 0, "AGENT_COMPACT_CLEAR_TOKENS")
    assert tuple(PROFILE_REGISTRY["compact_summary_tokens"]) == (0, 0, "AGENT_COMPACT_SUMMARY_TOKENS")


@pytest.mark.parametrize("profile", ["local", "frontier"])
def test_explicit_caps_beat_the_profile_default(monkeypatch, profile):
    """評測 compaction_recall 的設定：視窗 200k，明說 16000／40000 封頂，兩種模型類型都照明說的值。"""
    cfg = _config(monkeypatch, profile, 200_000, AGENT_COMPACT_CLEAR_TOKENS="16000",
                  AGENT_COMPACT_SUMMARY_TOKENS="40000")
    assert (cfg.compact_clear_tokens, cfg.compact_summary_tokens) == (16_000, 40_000)
    assert _points(cfg) == (16_000, 40_000)


def test_a_cap_above_the_proportional_point_changes_nothing(monkeypatch):
    cfg = _config(monkeypatch, "frontier", 256_000, AGENT_COMPACT_CLEAR_TOKENS="500000",
                  AGENT_COMPACT_SUMMARY_TOKENS="900000")
    assert _points(cfg) == compute_compaction_thresholds(256_000)


def test_ratios_come_from_the_environment(monkeypatch):
    cfg = _config(monkeypatch, "frontier", 256_000, AGENT_COMPACT_CLEAR_RATIO="0.25", AGENT_COMPACT_THRESHOLD="0.6")
    assert (cfg.compact_clear_ratio, cfg.compact_threshold) == (0.25, 0.6)
    usable = 256_000 - COMPACT_RESERVE_OUTPUT_TOKENS
    assert _points(cfg) == (int(usable * 0.25), int(usable * 0.6))


def test_the_summary_point_is_never_below_the_clear_point(monkeypatch):
    cfg = _config(monkeypatch, "frontier", 256_000, AGENT_COMPACT_CLEAR_RATIO="0.7", AGENT_COMPACT_THRESHOLD="0.5")
    usable = 256_000 - COMPACT_RESERVE_OUTPUT_TOKENS
    expected = int(usable * 0.7)
    assert _points(cfg) == (expected, expected)                      # 摘要點被抬到清除點
    cfg = _config(monkeypatch, "local", 256_000, AGENT_COMPACT_CLEAR_TOKENS="50000",
                  AGENT_COMPACT_SUMMARY_TOKENS="30000")
    assert _points(cfg) == (50_000, 50_000)                         # 兩個封頂設反了：摘要點跟著清除點


def test_for_window_never_returns_a_zero_threshold():
    """門檻是 0 會讓每一輪都壓縮：視窗未知、封頂是 0、比例不合法時都退回預設。"""
    default = (CompactionConfig().clear_at, CompactionConfig().summarize_at)
    for window, kw in [(0, {}), (-1, {}), (0, {"clear_cap": 0, "summary_cap": 0}), (-5, {"clear_cap": 0})]:
        comp = CompactionConfig.for_window(window, **kw)
        assert (comp.clear_at, comp.summarize_at) == default, (window, kw)
    comp = CompactionConfig.for_window(0, clear_cap=1000, summary_cap=2000)
    assert (comp.clear_at, comp.summarize_at) == (1000, 2000)       # 視窗未知：直接用封頂
    expected_256k = compute_compaction_thresholds(256_000)
    for bad in (0, -0.5, 1.5, float("nan")):
        comp = CompactionConfig.for_window(256_000, 0, 0, clear_ratio=bad, summary_ratio=bad)
        assert (comp.clear_at, comp.summarize_at) == expected_256k, bad
    comp = CompactionConfig.for_window(1_024, 0, 0, clear_ratio=0.0001, summary_ratio=0.0001)
    assert 1 <= comp.clear_at <= comp.summarize_at


def test_for_window_defaults_are_proportional_without_caps():
    """未指定封頂時，各視窗皆依比例計算且不被 64k／100k 截斷。"""
    for window in (32_768, 250_000, 1_000_000):
        c = CompactionConfig.for_window(window)
        assert (c.clear_at, c.summarize_at) == compute_compaction_thresholds(window)
    large = CompactionConfig.for_window(256_000)
    assert large.clear_at > 64_000 and large.summarize_at > 100_000


def test_clear_ratio_is_a_user_setting_with_a_valid_range():
    spec = CONFIG_SPECS["compact_clear_ratio"]
    assert spec.coerce("0.25") == 0.25 and spec.coerce(1) == 1.0
    for bad in ("0", "-0.1", "1.5", "abc"):
        with pytest.raises(ValueError):
            spec.coerce(bad)


def test_a_zero_cap_in_a_registry_row_means_no_cap(monkeypatch):
    """之後新增的封頂也照同一個規則：登記表的 frontier 預設 0 = 不封頂。"""
    monkeypatch.setitem(PROFILE_REGISTRY, "compact_clear_tokens", ProfileRow(64_000, 0, "AGENT_COMPACT_CLEAR_TOKENS"))
    cfg = _config(monkeypatch, "frontier", 1_000_000)
    expected_clear, _ = compute_compaction_thresholds(1_000_000)
    assert cfg.compact_clear_tokens == 0 and _points(cfg)[0] == expected_clear


def test_config_set_clear_ratio_rebuilds_the_live_compaction(tmp_path, monkeypatch):
    _env(monkeypatch, {**FRONTIER_ENV, "AGENT_CONTEXT_TOKENS": "256000"})
    monkeypatch.setattr("penna.cli.app.load_env", lambda: LoadedEnv([], set()))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))
    ctx, cfg = build(parse_args(["--workdir", str(tmp_path)]), Console(file=io.StringIO()))
    assert (ctx.config.compaction.clear_at, ctx.config.compaction.summarize_at) == compute_compaction_thresholds(256_000)
    console = Console(file=io.StringIO())
    app = App(console=console, agent=ctx, renderer=Renderer(console), cfg=cfg)
    apply_config(app, "compact_clear_ratio", 0.25)
    assert (ctx.config.compaction.clear_at, ctx.config.compaction.summarize_at) == compute_compaction_thresholds(
        256_000, clear_ratio=0.25
    )
