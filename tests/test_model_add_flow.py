"""不帶參數的 /model add 引導流程：用照劇本回答的假輸入層走完本機（Ollama）與雲端（Anthropic）兩種類型，
中途 Esc 取消什麼都不寫；另外檢查 /model 的子指令補全與非互動時的用法說明。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from prompt_toolkit.document import Document

from penna.cli.commands import dispatch
from penna.cli.completion import make_completer
from penna.context.settings import settings_path_for_scope

from .test_node_config import fake_engine_nodes, isolated, make_app, out  # noqa: F401

pytestmark = pytest.mark.asyncio


class ScriptedLayer:
    """依序回答 ask_choice / ask_text；答案是 EOFError 時當成按了 Esc。"""
    is_interactive_tty = True

    def __init__(self, answers: list) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []

    async def _next(self, prompt: str, default: str) -> str:
        self.prompts.append(prompt)
        answer = self.answers.pop(0)
        if answer is EOFError:
            raise EOFError
        return default if answer is None else answer

    async def ask_choice(self, prompt, choices, *, default=None, **_):
        return await self._next(prompt, default or "")

    async def ask_text(self, prompt, *, default=""):
        return await self._next(prompt, default)


def _saved(tmp_path: Path) -> dict:
    p = settings_path_for_scope("user", tmp_path)
    if not p.is_file():
        return {}
    return json.loads(p.read_text(encoding="utf-8")).get("models", {}).get("nodes", {})


async def test_guided_add_with_the_ollama_preset(tmp_path, fake_engine_nodes):
    app = make_app(tmp_path)
    # 類型、名稱（預設）、位址（預設）、模型、層級、上下文視窗（留空）、確認
    app.input_layer = ScriptedLayer(["ollama", None, None, "qwen2.5-coder:32b", "primary", "", "yes"])
    await dispatch("/model add", app)
    node = _saved(tmp_path)["ollama"]
    assert node["base_url"] == "http://127.0.0.1:11434/v1"
    assert node["model"] == "qwen2.5-coder:32b" and node["tier"] == "primary"
    assert node.get("provider", "openai") == "openai" and "api_key_env" not in node
    o = out(app)
    assert "http://127.0.0.1:11434/v1" in o and "/model use ollama" in o
    assert any("↑↓ 選擇 · Enter 確認 · Esc 取消" in p for p in app.input_layer.prompts)


async def test_guided_add_with_the_anthropic_preset_masks_the_url(tmp_path, fake_engine_nodes):
    app = make_app(tmp_path)
    # 類型、名稱、位址（使用者自己貼了帶密碼的代理位址）、模型、層級、金鑰變數（預設）、上下文視窗、確認
    app.input_layer = ScriptedLayer(["anthropic", None, "https://user:hunter2@proxy.test/v1",
                                     "claude-sonnet-4-5", "fast", None, "200000", "yes"])
    await dispatch("/model add", app)
    node = _saved(tmp_path)["claude"]
    assert node["provider"] == "anthropic" and node["model"] == "claude-sonnet-4-5"
    assert node["tier"] == "fast" and node["api_key_env"] == "ANTHROPIC_API_KEY"
    assert node["context_tokens"] == 200000
    o = out(app)
    assert "hunter2" not in o
    assert "ANTHROPIC_API_KEY" in o


async def test_guided_add_cloud_default_endpoint_needs_no_dash(tmp_path, fake_engine_nodes):
    app = make_app(tmp_path)
    app.input_layer = ScriptedLayer(["anthropic", None, None, "", "fast", None, "", "yes"])
    await dispatch("/model add", app)
    node = _saved(tmp_path)["claude"]
    assert node["provider"] == "anthropic" and "model" not in node
    assert "官方端點" in app.input_layer.prompts[2] and "（官方端點）" in out(app)


@pytest.mark.parametrize("steps", [1, 3, 5, 7])
async def test_esc_at_any_step_cancels_and_writes_nothing(tmp_path, fake_engine_nodes, steps):
    app = make_app(tmp_path)
    answers = ["anthropic", None, None, "claude-sonnet-4-5", "fast", None, "", "yes"]
    app.input_layer = ScriptedLayer(answers[:steps] + [EOFError])
    await dispatch("/model add", app)
    assert "已取消新增模型" in out(app)
    assert "claude" not in _saved(tmp_path)
    assert "claude" not in app.agent.services.model_pool.configs


async def test_model_subcommand_completion(tmp_path):
    completer = make_completer([("/model", "模型")], tmp_path)
    names = [c.text for c in completer.get_completions(Document("/model "), None)]
    assert {"add", "remove", "use", "route", "test", "list"} <= set(names)
    assert [c.text for c in completer.get_completions(Document("/model r"), None)] == ["route", "remove"]


async def test_non_interactive_partial_args_print_local_and_cloud_examples(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model add onlyname", app)
    await dispatch("/model add", app)     # 沒有輸入層：不能問，只印用法
    o = out(app)
    for want in ("用法：/model add", "Ollama", "vLLM", "Anthropic", "Gemini", "OpenAI", "--provider"):
        assert want in o
    assert _saved(tmp_path) == {}
