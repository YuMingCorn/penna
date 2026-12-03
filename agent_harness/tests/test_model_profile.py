"""model_profile：本機模型開啟重複偵測與任務提醒，前沿雲端模型預設關閉；明確設定一律優先。"""

import pytest

from agent_harness.context.config import Config, resolve_model_profile


@pytest.mark.parametrize("base_url,key,expected", [  # 模型名稱固定是前沿家族，只看端點與金鑰
    ("http://127.0.0.1:8000/v1", "sk-real-key-123", "local"),
    ("http://localhost:11434/v1", "sk-real-key-123", "local"),
    ("http://192.168.1.20:8080/v1", "sk-real-key-123", "local"),
    ("http://10.0.0.5/v1", "sk-real-key-123", "local"),
    ("http://[::1]:8000/v1", "sk-real-key-123", "local"),
    ("http://gpu-box:8000/v1", "sk-real-key-123", "local"),
    ("http://llm.lan/v1", "sk-real-key-123", "local"),
    ("http://Box.LOCAL./v1", "sk-real-key-123", "local"),
    ("http://100.101.102.103:8000/v1", "sk-real-key-123", "local"),   # Tailscale
    ("https://api.openai.com/v1", "local", "local"),          # 佔位金鑰 = 本機伺服器
    ("https://api.openai.com/v1", "EMPTY", "local"),
    ("https://api.openai.com/v1", "sk-real-key-123", "frontier"),
    ("https://openrouter.ai/api/v1", "sk-or-123456", "frontier"),
    ("http://8.8.8.8/v1", "sk-real-key-123", "frontier"),
    ("http://[2001:4860:4860::8888]/v1", "sk-real-key-123", "frontier"),
])
def test_auto_detects_local_and_frontier_endpoints(base_url, key, expected):
    assert resolve_model_profile("auto", base_url, key, "gpt-5") == expected


@pytest.mark.parametrize("model,expected", [
    ("gpt-5", "frontier"), ("openai/gpt-4o", "frontier"), ("o3", "frontier"), ("o4-mini", "frontier"),
    ("claude-opus-5-5", "frontier"), ("anthropic/claude-sonnet-5-5", "frontier"), ("gemini-3-pro", "frontier"),
    ("grok-4", "frontier"),
    ("gpt-oss-120b", "local"), ("qwen3.8-flash-next", "local"), ("deepseek-v4", "local"),
    ("meta-llama/llama-4-70b", "local"), ("olmo-3", "local"), ("", "local"),
])
def test_on_a_public_endpoint_only_known_frontier_families_are_frontier(model, expected):
    """雲端上的開源模型（例如託管的 Qwen）和還不知道名稱的模型都偏向 local，護欄維持開啟。"""
    assert resolve_model_profile("auto", "https://api.example.com/v1", "sk-real-key-123", model) == expected


def test_explicit_profile_wins_over_detection():
    assert resolve_model_profile("local", "https://api.openai.com/v1", "sk-real-key-123") == "local"
    assert resolve_model_profile("FRONTIER", "http://127.0.0.1/v1", "local") == "frontier"
    assert resolve_model_profile("bogus", "http://127.0.0.1/v1", "local") == "local"


def _clear(monkeypatch):
    for name in ("AGENT_MODEL_PROFILE", "AGENT_REPETITION_GUARD", "AGENT_TASK_REMINDER_TURNS"):
        monkeypatch.delenv(name, raising=False)


def test_frontier_turns_local_only_guards_off_by_default(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-key-123")
    monkeypatch.setenv("AGENT_MODEL", "gpt-5")
    cfg = Config.from_env()
    assert (cfg.model_profile, cfg.repetition_guard, cfg.task_reminder_turns) == ("frontier", False, 0)


def test_local_keeps_guards_on_by_default(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "local")
    cfg = Config.from_env()
    assert (cfg.model_profile, cfg.repetition_guard, cfg.task_reminder_turns) == ("local", True, 3)


def test_explicit_settings_win_over_the_profile_defaults(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-real-key-123")
    monkeypatch.setenv("AGENT_MODEL", "gpt-5")
    monkeypatch.setenv("AGENT_REPETITION_GUARD", "1")
    monkeypatch.setenv("AGENT_TASK_REMINDER_TURNS", "5")
    cfg = Config.from_env()
    assert (cfg.model_profile, cfg.repetition_guard, cfg.task_reminder_turns) == ("frontier", True, 5)
    monkeypatch.setenv("AGENT_MODEL_PROFILE", "local")
    monkeypatch.delenv("AGENT_REPETITION_GUARD")
    assert Config.from_env().repetition_guard is True
