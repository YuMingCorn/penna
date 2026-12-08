"""src/penna/.env.example 是環境變數的範本，使用者會把它複製成 .env 用；而環境變數只要有設就算「明確設定」，
會蓋過模型類型（local／frontier）的預設值。所以範本裡登記表（PROFILE_REGISTRY）的變數一律要註解掉。
測試從登記表算出名稱，之後新增的開關自動受檢。"""

from __future__ import annotations

import os
import re

from penna.context import config as config_module
from penna.context.config import (PROFILE_REGISTRY, Config, collect_sources, env_template, explicit_profile_fields,
                                  resolve_config_settings)


def _assignments(text: str) -> dict[str, str]:
    """範本裡沒被註解掉的 NAME=VALUE 行（和 dotenv 一樣：# 開頭的整行是註解）。"""
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        if sep:
            out[name.removeprefix("export ").strip()] = value.strip()
    return out


def test_template_leaves_every_profile_registry_variable_commented_out():
    set_in_template = _assignments(env_template())
    offenders = sorted(row.env for row in PROFILE_REGISTRY.values() if row.env in set_in_template)
    assert not offenders, f".env.example 不可直接設定（要註解掉，否則蓋過 local／frontier 預設）：{offenders}"


def test_template_still_documents_each_registry_variable_with_both_defaults():
    lines = env_template().splitlines()
    for field, row in PROFILE_REGISTRY.items():
        at = next((i for i, ln in enumerate(lines) if re.match(rf"#\s*{row.env}=", ln.strip())), None)
        assert at is not None, f"{row.env} 沒有註解掉的範例行"
        start = at
        while start > 0 and lines[start - 1].lstrip().startswith("#"):
            start -= 1
        block = "\n".join(lines[start:at + 1]).lower()
        for default in (row.local, row.frontier):
            assert re.search(rf"(?<![\w.]){re.escape(str(default).lower())}(?![\w.])", block), \
                f"{row.env} 的說明要寫出預設值 {default!r}"


def test_a_fresh_user_env_does_not_make_any_profile_field_explicit(tmp_path, monkeypatch):
    """走一次真的流程：把範本複製成 ~/.penna/.env → load_env 載入 → 前沿模型仍拿到 frontier 預設。"""
    env = dict(os.environ)
    for key in [k for k in env if k.startswith(("AGENT_", "OPENAI_"))]:
        del env[key]
    monkeypatch.setattr(os, "environ", env)                        # load_dotenv 寫進這份複本，不污染其他測試
    monkeypatch.setenv("PENNA_HOME", str(tmp_path / "penna"))
    monkeypatch.chdir(tmp_path)
    path = config_module.user_env_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(env_template(), encoding="utf-8")
    loaded = config_module.load_env()
    assert loaded.files
    resolved = resolve_config_settings(collect_sources(loaded, loaded.names, {}))
    assert explicit_profile_fields(resolved) == set()
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-key-123")
    monkeypatch.setenv("AGENT_MODEL", "gpt-5")
    cfg = Config.from_env()
    assert cfg.model_profile == "frontier"
    for field, row in PROFILE_REGISTRY.items():
        assert getattr(cfg, field) == row.frontier, field
