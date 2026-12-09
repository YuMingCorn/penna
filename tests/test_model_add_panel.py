"""Phase 2 Task 6：/model add 的金鑰（環境變數、字面金鑰或不設）與互動面板。

- 指令列：--api-key 金鑰 會寫進本機設定檔；畫面、/model list、輸入歷史、回顯都只看得到遮罩（sk-***1234、短的 ****）。
- 面板：上面選模型（↑/↓），停在模型列時 ←/→ 換層級；參數列 ←/→ 調整選項、Enter 編輯文字；
  Ctrl+S 或 [確認儲存] 經 _register_node 儲存，Esc 什麼都不寫。全螢幕和行內 TTY 都用真的按鍵走一遍，
  文字欄位的選取鍵與中文輸入法游標和設定面板一樣。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from prompt_toolkit.input import create_pipe_input

from penna.cli.commands import _parse_model_add, dispatch
from penna.cli.history import is_secret, mask_command_secrets
from penna.cli.keymap import CURSOR_MARK, caret_point
from penna.cli.model_panel import (CTX_CUSTOM, SAVE, SECRET_DOT, ModelAddPanel, ModelEntry, NodeDraft,
                                   draft_from_node)
from penna.cli.panel import split_lines
from penna.context.config import mask_api_key, parse_token_count
from penna.context.config import user_env_path
from penna.context.settings import settings_path_for_scope
from penna.model.pool import ModelNodeConfig

from .terminal.keys import ENTER
from .helpers.node_config import fake_engine_nodes, make_app, out  # noqa: F401  （fixture 由 usefixtures 取用）
from .helpers.screen import Harness, transcript_text, until
from .helpers.text_field_selection_and_ime import (CTRL_A, SELECTION_CASES, SHIFT_LEFT, Term, _assert_cjk_steps,
                                                _tty_term_router, _type_and_track)

KEY = "sk-ant-api03-SECRETSECRETSECRET-9f3a1234"
UP, DOWN, LEFT, RIGHT, TAB, ESC, CTRL_S = "\x1b[A", "\x1b[B", "\x1b[D", "\x1b[C", "\t", "\x1b", "\x13"


def _saved(tmp_path: Path) -> dict:
    p = settings_path_for_scope("user", tmp_path)
    if not p.is_file():
        return {}
    return json.loads(p.read_text(encoding="utf-8")).get("models", {}).get("nodes", {})


def _text(frags) -> str:
    return "".join(t for _, t in frags)


# ---- 遮罩與解析 ----

@pytest.mark.parametrize("key,shown", [
    (KEY, "sk-***1234"), ("abc", "****"), ("short-key01", "****"), ("", ""), ("local", ""), ("  ", ""),
])
def test_mask_api_key_shows_only_the_ends_of_long_keys(key, shown):
    assert mask_api_key(key) == shown


@pytest.mark.parametrize("raw,n", [("32768", 32768), ("32k", 32768), ("1M", 1 << 20), ("200,000", 200000),
                                   ("1_000_000", 1000000), ("512", None), ("abc", None)])
def test_parse_token_count(raw, n):
    assert parse_token_count(raw) == n


def test_to_dict_keeps_the_literal_key_and_never_writes_local():
    assert ModelNodeConfig(name="a", base_url="u", api_key=KEY).to_dict()["api_key"] == KEY
    assert "api_key" not in ModelNodeConfig(name="a", base_url="u").to_dict()
    with_env = ModelNodeConfig(name="a", base_url="u", api_key=KEY, api_key_env="X_KEY").to_dict()
    assert with_env["api_key_env"] == "X_KEY" and "api_key" not in with_env


def test_parse_model_add_takes_api_key_and_rejects_mixing_it_with_key_env():
    pos, opts, bad = _parse_model_add(["c", "-", "m", "--provider", "anthropic", "--api-key", KEY])
    assert not bad and opts["api_key"] == KEY and pos == ["c", "-", "m"]
    assert _parse_model_add(["c", "-", f"--api-key={KEY}"])[1]["api_key"] == KEY
    assert "擇一" in _parse_model_add(["c", "u", "--api-key", KEY, "--key-env", "X_KEY"])[2]
    assert "金鑰本身" in _parse_model_add(["c", "u", "--api-key=local"])[2]
    assert "後面要接" in _parse_model_add(["c", "u", "--api-key"])[2]


def test_api_key_command_lines_stay_out_of_history_and_are_masked_on_echo():
    line = f"/model add c - m --provider anthropic --api-key {KEY}"
    assert is_secret(line) and is_secret("/model add c u --api-key=abc")
    assert not is_secret("/model add c u m --key-env OPENAI_API_KEY")
    shown = mask_command_secrets(line)
    assert KEY not in shown and "--api-key sk-***1234" in shown
    assert mask_command_secrets("/model add c u --api-key=abc") == "/model add c u --api-key=****"
    assert mask_command_secrets(f"不是指令 --api-key {KEY}") == f"不是指令 --api-key {KEY}"


@pytest.mark.usefixtures("fake_engine_nodes")
@pytest.mark.asyncio
async def test_model_add_with_api_key_writes_the_literal_key_and_shows_only_the_mask(tmp_path):
    app = make_app(tmp_path)
    await dispatch(f"/model add claude - claude-sonnet-4-5 fast --provider anthropic --api-key {KEY}", app)
    node = _saved(tmp_path)["claude"]
    assert node["api_key_env"] == "PENNA_KEY_CLAUDE" and node["provider"] == "anthropic" and "api_key" not in node
    assert KEY not in settings_path_for_scope("user", tmp_path).read_text(encoding="utf-8")        # Q21：金鑰不進 JSON
    assert f"PENNA_KEY_CLAUDE={KEY}" in user_env_path().read_text(encoding="utf-8")
    pool = app.agent.services.model_pool
    assert pool.configs["claude"].api_key_env == "PENNA_KEY_CLAUDE" and pool.for_node("claude").api_key == KEY
    await dispatch("/model list", app)
    o = out(app)
    assert KEY not in o and "env:PENNA_KEY_CLAUDE" in o and "金鑰" in o


@pytest.mark.asyncio
async def test_model_list_has_no_key_column_when_no_node_has_a_key(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model list", app)
    assert "金鑰" not in out(app).split("用法")[0]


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


def test_up_and_down_select_the_model_and_left_right_on_a_model_row_cycle_the_tier():
    p = make_panel()
    assert p.selected == 0 and p.draft.tier == "fast"
    press(p, "down")
    assert p.selected == 1 and p.draft.name == "claude"
    press(p, "right")
    assert p.draft.tier == "low"
    press(p, "left", "left")
    assert p.draft.tier == "primary"
    press(p, "up")
    assert p.selected == 0 and p.draft.tier == "fast"              # 每個模型有自己的草稿
    press(p, "down")
    assert p.draft.tier == "primary"                               # 回來時改過的值還在


def test_tab_jumps_between_the_model_list_and_the_parameters():
    p = make_panel()
    press(p, "down", "tab")
    assert p.current_row() == ("param", "name") and p.selected == 1
    press(p, "down", "down")
    assert p.current_row() == ("param", "base_url")
    press(p, "s-tab")
    assert p.current_row() == ("model", 1)
    press(p, "enter")
    assert p.current_row() == ("param", "name")                    # 模型列按 Enter 也跳到參數


def test_left_and_right_adjust_discrete_parameters_and_auth_mode_swaps_the_key_row():
    p = make_panel()
    press(p, "tab")
    goto(p, "provider")
    press(p, "right")
    assert p.draft.provider == "anthropic"
    press(p, "left")
    assert p.draft.provider == "openai"
    goto(p, "auth_mode")
    assert p.draft.auth_mode == "none" and "api_key" not in [k for _, k in p.rows()]
    press(p, "left")
    assert p.draft.auth_mode == "api_key" and ("param", "api_key") in p.rows()
    press(p, "left")
    assert p.draft.auth_mode == "env" and ("param", "api_key_env") in p.rows()
    goto(p, "context_tokens")
    for label, n in (("32k", 32768), ("64k", 65536), ("128k", 131072), ("256k", 262144), ("1M", 1 << 20)):
        press(p, "right")
        assert p.draft.context_tokens == n, label
    press(p, "right")
    assert p.draft.custom_ctx
    press(p, "enter")
    assert p.editing and p.editing_key == "context_tokens"
    type_into(p, "200k")
    press(p, "enter")
    assert p.draft.context_tokens == 204800 and p.draft.custom_ctx and not p.editing
    assert "204,800 tokens" in _text(p.render(100, 30))


def test_enter_on_a_text_parameter_edits_it_with_selection_and_overtyping():
    p = make_panel()
    press(p, "tab")
    assert p.current_row() == ("param", "name")
    press(p, "enter")
    assert p.editing and p.field.text == "ollama"
    p.field.cursor_position = 0
    p.field.start_selection()
    p.field.cursor_position = len(p.field.text)
    type_into(p, "本機")                                              # 有選取時打字取代整段
    press(p, "enter")
    assert p.draft.name == "本機" and not p.editing
    press(p, "enter")
    type_into(p, " x")
    press(p, "enter")
    assert p.draft.name == "本機" and "空白" in p.message[1]           # 不合法的名稱不套用
    press(p, "enter")
    type_into(p, "zzz")
    press(p, "escape")
    assert p.draft.name == "本機" and not p.editing and not p.closed  # Esc 只放棄這次修改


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


def test_ctrl_s_saves_a_literal_key_and_escape_saves_nothing():
    p = make_panel()
    press(p, "down", "tab")
    goto(p, "auth_mode")
    press(p, "right")                                                 # env → api_key
    goto(p, "api_key")
    press(p, "enter")
    type_into(p, KEY)
    press(p, "c-s")                                                   # 編輯中 Ctrl+S：先套用再儲存
    assert p.closed and isinstance(p.result, ModelNodeConfig)
    assert p.result.api_key == KEY and p.result.api_key_env == "" and p.result.provider == "anthropic"
    assert p.result.to_dict()["api_key"] == KEY

    q = make_panel()
    press(q, "down", "right", "escape")
    assert q.closed and q.result is None


def test_the_save_row_validates_and_points_at_the_problem():
    p = make_panel()
    press(p, "down", "down", "end")                                   # 自訂位址：沒填 base_url
    assert p.current_row() == ("action", SAVE)
    press(p, "enter")
    assert not p.closed and p.current_row() == ("param", "base_url") and "base_url" in p.message[1]
    press(p, "enter")
    type_into(p, "http://192.168.1.20:8000/v1")
    press(p, "enter", "end", "enter")
    assert p.closed and p.result.base_url == "http://192.168.1.20:8000/v1" and p.result.api_key == "local"


def test_api_key_mode_without_a_key_is_rejected():
    p = make_panel()
    press(p, "tab")
    goto(p, "auth_mode")
    press(p, "left")
    press(p, "c-s")
    assert not p.closed and p.current_row() == ("param", "api_key")


def test_editing_an_existing_node_keeps_the_fields_the_panel_does_not_show():
    p = make_panel()
    press(p, "end")
    press(p, "s-tab")                                                 # 參數 → 目前選的模型（第 0 個）
    p._move(3)
    assert p.selected == 3 and p.draft.auth_mode == "api_key" and p.draft.custom_ctx
    shown = _text(p.render(120, 30))
    assert KEY not in shown and "sk-***1234" in shown and "編輯既有節點" in shown
    press(p, "right")                                                 # 層級
    press(p, "c-s")
    cfg = p.result
    assert cfg.name == "old" and cfg.engine == "vllm" and cfg.timeout_s == 99 and cfg.api_key == KEY
    assert cfg.context_tokens == 200000 and cfg.tier == "low"


def test_render_lists_models_parameters_hints_and_fits_the_height():
    p = make_panel()
    for height in (12, 20, 40):
        rows = split_lines(p.render(100, height))
        assert len(rows) == height
    full = _text(p.render(100, 40))
    for text in ("Local (Ollama)", "既有節點：old", "name", "auth_mode", "context_tokens", SAVE, "Ctrl+S 儲存", "Esc 取消"):
        assert text in full, text
    assert KEY not in full
    p._move(len(p.rows()) - 1)                                        # 矮的畫面捲到 [確認儲存] 也看得到
    assert SAVE in _text(p.render(100, 12))


def test_the_name_row_warns_before_replacing_a_node():
    p = ModelAddPanel(_entries(), existing={"ollama"})
    assert "會取代現有的同名節點" in _text(p.render(100, 40))


# ---- 指令：互動的 /model add 開面板 ----

class PanelLayer:
    """open_panel 照劇本按鍵；沒有 ask_text / ask_choice，用不到逐步提問。"""
    is_interactive_tty = True

    def __init__(self, keys: list[str], text: dict[str, str] | None = None) -> None:
        self.keys, self.text, self.panel = keys, text or {}, None

    async def open_panel(self, panel) -> bool:
        self.panel = panel
        for k in self.keys:
            if k.startswith("type:"):
                type_into(panel, k[5:])
            else:
                panel.handle(k)
            if panel.closed:
                break
        assert panel.closed
        return True


@pytest.mark.usefixtures("fake_engine_nodes")
@pytest.mark.asyncio
async def test_interactive_model_add_opens_the_panel_and_saves_through_register_node(tmp_path):
    app = make_app(tmp_path)
    keys = ["down", "down", "down", "down", "tab", "down", "down", "down", "enter", "type:gpt-5", "enter",
            "down", "left", "down", "right", "down", "enter", f"type:{KEY}", "enter", "c-s"]
    app.input_layer = PanelLayer(keys)
    await dispatch("/model add", app)
    labels = [e.label for e in app.input_layer.panel.entries]
    assert labels[:6] == ["Local (Ollama)", "Local (vLLM / LM Studio / llama.cpp)", "Anthropic (Claude)",
                          "Google Gemini", "OpenAI / Codex", "Other OpenAI-compatible URL"]
    assert "既有節點：default" in labels
    node = _saved(tmp_path)["openai"]
    assert node["provider"] == "codex" and node["model"] == "gpt-5" and node["tier"] == "primary"
    assert node["api_key_env"] == "PENNA_KEY_OPENAI" and "api_key" not in node
    assert f"PENNA_KEY_OPENAI={KEY}" in user_env_path().read_text(encoding="utf-8")
    o = out(app)
    assert KEY not in o and "PENNA_KEY_OPENAI" in o and "已新增節點 openai" in o and "/model use openai" in o


@pytest.mark.usefixtures("fake_engine_nodes")
@pytest.mark.asyncio
async def test_escape_in_the_panel_writes_nothing(tmp_path):
    app = make_app(tmp_path)
    app.input_layer = PanelLayer(["down", "tab", "right", "escape"])
    await dispatch("/model add", app)
    assert _saved(tmp_path) == {} and "已取消新增模型" in out(app)
    assert set(app.agent.services.model_pool.configs) == {"default"}


@pytest.mark.usefixtures("fake_engine_nodes")
@pytest.mark.asyncio
async def test_the_panel_can_change_an_existing_nodes_key(tmp_path):
    app = make_app(tmp_path)
    await dispatch("/model add box http://127.0.0.1:9000/v1 m low", app)
    # 模型區：6 個預設 + 既有的 default、box → 第 8 個（index 7）是 box；參數區 auth_mode 在第 6 列
    app.input_layer = PanelLayer(["home"] + ["down"] * 7 + ["tab"] + ["down"] * 5
                                 + ["left", "down", "enter", f"type:{KEY}", "enter", "c-s"])
    await dispatch("/model add", app)
    assert app.input_layer.panel.entries[7].label == "既有節點：box"
    node = _saved(tmp_path)["box"]
    assert node["api_key_env"] == "PENNA_KEY_BOX" and "api_key" not in node and node["tier"] == "low" and node["model"] == "m"
    assert f"PENNA_KEY_BOX={KEY}" in user_env_path().read_text(encoding="utf-8")
    assert KEY not in out(app) and KEY not in settings_path_for_scope("user", tmp_path).read_text(encoding="utf-8")


@pytest.mark.usefixtures("fake_engine_nodes")
@pytest.mark.asyncio
async def test_layers_without_a_panel_still_get_the_step_by_step_flow(tmp_path):
    from .helpers.model_add_flow import ScriptedLayer

    app = make_app(tmp_path)
    app.input_layer = ScriptedLayer(["ollama", None, None, "qwen", "primary", "", "yes"])
    await dispatch("/model add", app)
    assert _saved(tmp_path)["ollama"]["model"] == "qwen"


# ---- 真的按鍵：全螢幕與行內 TTY ----

class _Router:
    """讓 dispatch 用真的 InputRouter（全螢幕或行內 TTY）開面板。"""

    def __init__(self, router) -> None:
        self.router = router
        self.is_interactive_tty = True
        self.screen = getattr(router, "screen", None)

    async def open_panel(self, panel) -> bool:
        self.panel = panel
        return await self.router.open_panel(panel)


async def _drive_add(send, layer: _Router, app) -> None:
    task = asyncio.create_task(dispatch("/model add", app))
    await until(lambda: getattr(layer, "panel", None) is not None)
    panel = layer.panel
    await asyncio.sleep(0.1)
    send(DOWN * 2 + TAB)                                               # Anthropic → 參數
    await until(lambda: panel.current_row() == ("param", "name"))
    send(DOWN * 5 + RIGHT + DOWN)                                      # auth_mode env → api_key，再到 api_key 列
    await until(lambda: panel.current_row() == ("param", "api_key"))
    send(ENTER)
    await until(lambda: panel.editing)
    send(KEY)
    await until(lambda: panel.field.text == KEY)
    send(ENTER)
    await until(lambda: not panel.editing)
    send(DOWN * 3)                                                     # context_tokens → scope → [確認儲存]
    await until(lambda: panel.current_row() == ("action", SAVE))
    send(ENTER)
    await asyncio.wait_for(task, 10)


@pytest.mark.usefixtures("fake_engine_nodes")
@pytest.mark.asyncio
async def test_full_screen_model_add_with_real_keys(tmp_path):
    term = Term()
    async with Harness(tmp_path, output=term.output) as h:
        app = make_app(tmp_path)
        layer = _Router(h.router)
        app.input_layer = layer
        await _drive_add(h.keys, layer, app)
        node = _saved(tmp_path)["claude"]
        assert node["api_key_env"] == "PENNA_KEY_CLAUDE" and "api_key" not in node and node["provider"] == "anthropic"
        assert KEY not in term.tap.getvalue() and KEY not in out(app)


@pytest.mark.usefixtures("fake_engine_nodes")
@pytest.mark.asyncio
async def test_inline_tty_model_add_with_real_keys(tmp_path):
    term = Term()
    with create_pipe_input() as pipe:
        router = _tty_term_router(pipe, term)
        app = make_app(tmp_path)
        layer = _Router(router)
        app.input_layer = layer
        await _drive_add(pipe.send_text, layer, app)
        assert _saved(tmp_path)["claude"]["api_key_env"] == "PENNA_KEY_CLAUDE"
        assert f"PENNA_KEY_CLAUDE={KEY}" in user_env_path().read_text(encoding="utf-8")
        assert KEY not in term.tap.getvalue() and KEY not in out(app)


@pytest.mark.usefixtures("fake_engine_nodes")
@pytest.mark.asyncio
async def test_inline_tty_escape_closes_without_writing(tmp_path):
    term = Term()
    with create_pipe_input() as pipe:
        router = _tty_term_router(pipe, term)
        app = make_app(tmp_path)
        layer = _Router(router)
        app.input_layer = layer
        task = asyncio.create_task(dispatch("/model add", app))
        await until(lambda: getattr(layer, "panel", None) is not None)
        await asyncio.sleep(0.1)
        pipe.send_text(DOWN + RIGHT)
        await until(lambda: layer.panel.draft.tier == "low")
        await asyncio.sleep(0.2)
        pipe.send_text(ESC)
        await asyncio.wait_for(task, 10)
        assert _saved(tmp_path) == {} and "已取消新增模型" in out(app)


async def _open_name_field(send, panel) -> None:
    await asyncio.sleep(0.1)
    send(TAB + ENTER)
    await until(lambda: panel.editing)
    send(CTRL_A + "\x7f")
    await until(lambda: panel.field.text == "")


async def _cleared_on_screen(term: Term) -> None:
    """等終端機真的畫出清空的 name 列（負載高時重畫會晚到，起點不能還停在舊的「ollama」後面）。"""
    def ready(p: tuple[int, int]) -> bool:
        row = term.screen.display[p[1]]
        return p != (0, 0) and "name" in row and "ollama" not in row

    assert ready(await term.settle(ready, timeout=5))


@pytest.mark.asyncio
@pytest.mark.parametrize("keys,expected", SELECTION_CASES)
async def test_selection_keys_in_the_model_panel_field(tmp_path, keys, expected):
    async with Harness(tmp_path) as h:
        panel = make_panel()
        opened = asyncio.create_task(h.router.open_panel(panel))
        await until(lambda: h.screen.panel is not None)
        await _open_name_field(h.keys, panel)
        h.keys("ab cd")
        await until(lambda: panel.field.text == "ab cd")
        h.keys(keys + "X")
        await until(lambda: "X" in panel.field.text)
        assert panel.field.text == expected and panel.editing
        h.keys(ESC)
        await until(lambda: not panel.editing)
        await asyncio.sleep(0.2)
        h.keys(ESC)
        await asyncio.wait_for(opened, 5)


@pytest.fixture
def plain_vt(monkeypatch):
    monkeypatch.setenv("PENNA_KITTY_KEYS", "0")
    monkeypatch.setenv("PENNA_SYNC_OUTPUT", "0")
    return Term()


@pytest.mark.asyncio
async def test_full_screen_model_panel_puts_the_terminal_cursor_after_each_cjk_character(tmp_path, plain_vt):
    term = plain_vt
    async with Harness(tmp_path, output=term.output) as h:
        panel = make_panel()
        opened = asyncio.create_task(h.router.open_panel(panel))
        await until(lambda: h.screen.panel is not None)
        await _open_name_field(h.keys, panel)
        await _cleared_on_screen(term)
        seen = await _type_and_track(term, h.keys, lambda: panel.field.text, "中文測試")
        _assert_cjk_steps(seen, term, "中文測試")
        x_end, y = seen[-1]
        h.keys(SHIFT_LEFT * 2)
        assert await term.settle(lambda p: p == (x_end - 4, y)) == (x_end - 4, y)
        h.keys(ENTER)
        await until(lambda: panel.draft.name == "中文測試")
        await asyncio.sleep(0.2)
        h.keys(ESC)
        await asyncio.wait_for(opened, 5)


@pytest.mark.asyncio
async def test_inline_model_panel_puts_the_terminal_cursor_after_each_cjk_character(plain_vt):
    term = plain_vt
    with create_pipe_input() as pipe:
        router = _tty_term_router(pipe, term)
        panel = make_panel()
        opened = asyncio.create_task(router.open_panel(panel))
        await _open_name_field(pipe.send_text, panel)
        await _cleared_on_screen(term)
        seen = await _type_and_track(term, pipe.send_text, lambda: panel.field.text, "中文測試")
        _assert_cjk_steps(seen, term, "中文測試")
        pipe.send_text(ESC)
        await until(lambda: not panel.editing)
        await asyncio.sleep(0.2)
        pipe.send_text(ESC)
        assert await asyncio.wait_for(opened, 5) is True and panel.result is None


def test_the_editing_mark_is_on_the_name_row():
    p = make_panel()
    press(p, "tab", "enter")
    rows = split_lines(p.render(100, 30))
    point = caret_point(rows)
    assert point is not None and "name" in _text(rows[point.y])
    assert CURSOR_MARK not in [s for s, _ in make_panel().render(100, 30)]
    assert CTX_CUSTOM == "custom"
