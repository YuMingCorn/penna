"""/model add 的金鑰遮罩與統一 NodeForm 互動面板行為測試。

- 指令列：--api-key 金鑰不會進歷史，回顯只顯示遮罩（sk-***1234、短的 ****）。
- 面板：淘汰舊 ModelAddPanel 後，/model add 直接開啟 NodeForm（帶 scope 列與 [確認儲存]），
  遵守 ADR 0009 兩段式 Enter 編輯、UNIX 導覽（j/k/g/G）、驗證失敗留在編輯中與髒表單離開確認。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from penna.cli.commands import dispatch
from penna.cli.history import is_secret, mask_command_secrets
from penna.cli.keymap import caret_point
from penna.cli.model_panel import DISCARD_FORM_PROMPT, SAVE, SECRET_DOT, NodeForm, blank_node_draft
from penna.cli.panel import split_lines

from .helpers.node_config import fake_engine_nodes, isolated, make_app, out  # noqa: F401 - fixtures
from .helpers.screen import Harness, transcript_text, until

pytestmark = pytest.mark.usefixtures("fake_engine_nodes")

KEY = "sk-ant-api03-SECRETSECRETSECRET-9f3a1234"


def _text(frags) -> str:
    return "".join(t for _, t in frags)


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


def test_editing_the_api_key_never_shows_the_raw_key_and_uses_two_step_choice_picker():
    form = NodeForm(blank_node_draft(), mode="add", existing={"old"}, scope="user")

    # 導覽模式下按左右鍵絕不改動 auth_mode
    form.cursor = form.row_index("auth_mode")
    form.handle("left")
    assert form.draft.auth_mode == "none"

    # 按 Enter 進入選取模式，用 h/l 切換到 api_key，按 Enter 確認並退出選取模式
    form.handle("enter")
    assert form.picking_choice is not None
    form.insert("h")                                # none -> api_key
    form.handle("enter")
    assert form.picking_choice is None
    assert form.draft.auth_mode == "api_key"

    # 進入 api_key 編輯模式：畫面只顯示圓點與游標，確認後只顯示遮罩
    form.cursor = form.row_index("api_key")
    form.handle("enter")
    assert form.editing is True
    for ch in KEY:
        form.insert(ch)
    editing = _text(form.render(120, 30))
    assert KEY not in editing and SECRET_DOT * 10 in editing
    assert caret_point(split_lines(form.render(120, 30))) is not None
    form.handle("enter")
    assert form.editing is False
    shown = _text(form.render(120, 30))
    assert KEY not in shown and "sk-***1234" in shown and form.draft.api_key == KEY


def test_node_form_validation_keeps_editing_context_tokens_custom_chain_and_dirty_confirm():
    form = NodeForm(blank_node_draft(), mode="add", scope="user")

    # 驗證失敗按 Enter 時留在編輯模式供直接修正，Esc 才放棄退出
    form.cursor = form.row_index("name")
    form.handle("enter")
    form.field.text = "bad name with spaces"
    form.handle("enter")
    assert form.editing is True
    assert form.draft.name == ""
    form.field.text = "good-node"
    form.handle("enter")
    assert form.editing is False
    assert form.draft.name == "good-node"

    # context_tokens 選到 custom 按 Enter 直接接續進入數值輸入；若按 Esc 取消則完全不污染草稿與 is_dirty
    clean = NodeForm(blank_node_draft(), mode="add", scope="user")
    clean.cursor = clean.row_index("context_tokens")
    clean.handle("enter")
    clean.insert("h")                               # auto -> custom
    clean.handle("enter")
    assert clean.editing is True and clean.editing_key == "context_tokens"
    clean.handle("escape")
    assert clean.editing is False
    assert clean.draft.custom_ctx is False
    assert clean.draft.context_tokens == 0
    assert clean.is_dirty is False

    form.cursor = form.row_index("context_tokens")
    form.handle("enter")
    assert form.picking_choice is not None
    form.insert("h")                                # auto -> custom
    form.handle("enter")
    assert form.picking_choice is None
    assert form.editing is True
    assert form.editing_key == "context_tokens"
    form.field.text = "200k"
    form.handle("enter")
    assert form.editing is False
    assert form.draft.context_tokens == 204800

    # 有未套用修改時按 Esc 或 q 跳內嵌 y/n 確認，Enter 不放棄，y 才放棄關閉
    form.handle("escape")
    assert form.confirm_discard is True
    assert not form.closed
    assert form.message is not None and DISCARD_FORM_PROMPT in form.message[1]
    form.handle("enter")
    assert form.confirm_discard is False
    assert not form.closed
    form.insert("q")
    assert form.confirm_discard is True
    form.insert("y")
    assert form.closed is True
    assert form.result is None


@pytest.mark.asyncio
async def test_model_add_command_opens_unified_node_form(tmp_path):
    app = make_app(tmp_path)
    opened: list[NodeForm] = []

    async def fake_open(panel: NodeForm) -> bool:
        assert isinstance(panel, NodeForm)
        opened.append(panel)
        panel.cursor = panel.row_index("name")
        panel.handle("enter")
        panel.field.text = "unified-node"
        panel.handle("enter")
        panel.cursor = panel.row_index("base_url")
        panel.handle("enter")
        panel.field.text = "http://127.0.0.1:11434/v1"
        panel.handle("enter")
        panel.cursor = panel.row_index("scope")
        panel.handle("enter")
        panel.insert("l")                           # user -> project
        panel.handle("enter")
        panel.cursor = panel.row_index(SAVE)
        panel.handle("enter")
        return True

    app.input_layer = SimpleNamespace(is_interactive_tty=True, open_panel=fake_open)
    await dispatch("/model add", app)
    assert len(opened) == 1
    assert "unified-node" in app.agent.services.model_pool.configs
    assert opened[0].scope == "project"
