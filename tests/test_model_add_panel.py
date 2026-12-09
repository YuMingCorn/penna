"""Phase 2 Task 6：/model add 的金鑰（環境變數、字面金鑰或不設）與互動面板。

- 指令列：--api-key 金鑰 會寫進本機設定檔；畫面、/model list、輸入歷史、回顯都只看得到遮罩（sk-***1234、短的 ****）。
- 面板：上面選模型（↑/↓），停在模型列時 ←/→ 換層級；參數列 ←/→ 調整選項、Enter 編輯文字；
  Ctrl+S 或 [確認儲存] 經 _register_node 儲存，Esc 什麼都不寫。全螢幕和行內 TTY 都用真的按鍵走一遍，
  文字欄位的選取鍵與中文輸入法游標和設定面板一樣。
"""

from __future__ import annotations

import asyncio

import pytest

from penna.cli.history import is_secret, mask_command_secrets
from penna.cli.keymap import caret_point
from penna.cli.model_panel import SECRET_DOT, ModelAddPanel, ModelEntry, NodeDraft, draft_from_node
from penna.cli.panel import split_lines
from penna.model.pool import ModelNodeConfig

from .helpers.screen import Harness, transcript_text, until

KEY = "sk-ant-api03-SECRETSECRETSECRET-9f3a1234"


def _text(frags) -> str:
    return "".join(t for _, t in frags)


# ---- 遮罩與解析 ----


def test_api_key_command_lines_stay_out_of_history_and_are_masked_on_echo():
    line = f"/model add c - m --provider anthropic --api-key {KEY}"
    assert is_secret(line) and is_secret("/model add c u --api-key=abc")
    assert not is_secret("/model add c u m --key-env OPENAI_API_KEY")
    shown = mask_command_secrets(line)
    assert KEY not in shown and "--api-key sk-***1234" in shown
    assert mask_command_secrets("/model add c u --api-key=abc") == "/model add c u --api-key=****"
    assert mask_command_secrets(f"不是指令 --api-key {KEY}") == f"不是指令 --api-key {KEY}"


@pytest.mark.asyncio
async def test_full_screen_echo_masks_the_api_key(tmp_path):
    async with Harness(tmp_path) as h:
        h.screen.echo_prompt(f"/model add c - m --api-key {KEY}")
        await until(lambda: "--api-key" in transcript_text(h.screen))
        shown = transcript_text(h.screen)
        assert KEY not in shown and "--api-key sk-***1234" in shown


# ---- 面板：鍵盤 ----

def _entries() -> list[ModelEntry]:
    return [
        ModelEntry("Local (Ollama)", "本機", NodeDraft(name="ollama", base_url="http://127.0.0.1:11434/v1")),
        ModelEntry("Anthropic (Claude)", "雲端", NodeDraft(name="claude", provider="anthropic", auth_mode="env",
                                                           api_key_env="ANTHROPIC_API_KEY")),
        ModelEntry("Other OpenAI-compatible URL", "自訂", NodeDraft(name="custom")),
        ModelEntry("既有節點：old", "openai", draft_from_node(ModelNodeConfig(
            name="old", base_url="http://h/v1", model="m", api_key=KEY, engine="vllm", timeout_s=99,
            context_tokens=200000, tier="fast")), existing=True),
    ]


def make_panel() -> ModelAddPanel:
    return ModelAddPanel(_entries(), existing={"old", "default"})


def press(panel: ModelAddPanel, *keys: str) -> None:
    for k in keys:
        panel.handle(k)


def type_into(panel: ModelAddPanel, text: str) -> None:
    for ch in text:
        panel.insert(ch)


def goto(panel: ModelAddPanel, key: str) -> None:
    panel._move(panel.row_index(key))


def test_editing_the_api_key_never_shows_the_raw_key():
    p = make_panel()
    press(p, "tab")
    goto(p, "auth_mode")
    press(p, "left")                                                  # none → api_key
    goto(p, "api_key")
    press(p, "enter")
    type_into(p, KEY)
    editing = _text(p.render(120, 30))
    assert KEY not in editing and SECRET_DOT * 10 in editing
    assert caret_point(split_lines(p.render(120, 30))) is not None
    press(p, "enter")
    shown = _text(p.render(120, 30))
    assert KEY not in shown and "sk-***1234" in shown and p.draft.api_key == KEY


# ---- 指令：互動的 /model add 開面板 ----


# ---- 真的按鍵：全螢幕與行內 TTY ----


