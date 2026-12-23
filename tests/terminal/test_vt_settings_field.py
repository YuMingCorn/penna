"""Settings 頁文字欄位的按鍵（VT 路徑）：管線輸入送 VT 序列，各平台都跑，不需要真的終端機。

每個測試在 model 欄位（預填 a）打 b，變成 ab，送出一個按鍵序列，最後打 c 當哨兵，檢查欄位內容與是否還在編輯。
哨兵出現了，代表前面的按鍵都處理完了，所以不必靠固定的 sleep 等逾時。

規格要求：這些按鍵不可以把亂碼打進欄位、不可以取消編輯；方向鍵與詞跳轉要移動游標。
欄位是 prompt_toolkit 的 Buffer（cli/panels/panel.py 的 field），編輯鍵是它的內建綁定加 cli/keymap.py 的共用綁定。
Phase 2 以前欄位是沒有游標位置的字串，這些全部是已知失敗；括號裡的註解是當時量到的結果。
"""

from __future__ import annotations

import pytest

from .keys import (
    ALT_B,
    ALT_BACKSPACE,
    ALT_LEFT,
    ALT_Q,
    ALT_X,
    BACKSPACE,
    CTRL_A,
    CTRL_BACKSPACE,
    CTRL_E,
    CTRL_K,
    CTRL_LEFT,
    CTRL_U,
    CTRL_W,
    CTRL_Z,
    DELETE,
    END,
    ENTER,
    ESC,
    HOME,
    LEFT,
    UNKNOWN_CSI,
    bracketed,
)
from .vt import require, settings_panel

# (名稱, 送出的序列, 打完哨兵 c 之後欄位應該是什麼)
CASES = [
    pytest.param("ctrl+left", CTRL_LEFT, "cab", id="ctrl+left"),       # 以前量到 ab[1;5Dc
    pytest.param("alt+b", ALT_B, "cab", id="alt+b"),                    # 以前整個編輯被取消
    pytest.param("alt+left", ALT_LEFT, "cab", id="alt+left"),           # 以前整個編輯被取消
    pytest.param("delete", DELETE, "abc", id="delete-at-end"),           # 以前量到 ab[3~c
    pytest.param("unknown", UNKNOWN_CSI, "abc", id="unknown-csi"),       # 以前整個編輯被取消
    pytest.param("left", LEFT, "acb", id="plain-left"),                  # 以前沒有作用，c 接在尾端
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,sequence,expected", CASES)
async def test_editing_keys_in_the_settings_text_field(tmp_path, name, sequence, expected):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("b")
        require(await page.wait(lambda: page.field() == "ab"), page.screen())

        await page.send(sequence + "c")
        # 哨兵 c 出現在欄位裡，或編輯已經被取消（那時 c 不會出現），兩種情況都表示按鍵處理完了
        await page.wait(lambda: not page.editing or "c" in (page.field() or ""))

        # 還在編輯，而且欄位內容和預期完全一致
        assert (page.editing, page.field()) == (True, expected)


# ---- 更多編輯鍵：Home/End、Ctrl+A/E/U/K/W/Z、Ctrl+Backspace、CJK ----

# (送出的序列, 打完哨兵 c 之後欄位應該是什麼)；欄位預填 a，打了 b，游標在最後
EDIT_KEYS = [
    pytest.param(HOME, "cab", id="home"),
    pytest.param(CTRL_A, "cab", id="ctrl+a-beginning-of-line"),
    pytest.param("\x1b[97;6u", "c", id="ctrl+shift+a-select-all-replaces"),
    pytest.param(LEFT + END, "abc", id="end"),
    pytest.param(LEFT + CTRL_E, "abc", id="ctrl+e"),
    pytest.param(CTRL_U, "c", id="ctrl+u"),
    pytest.param(LEFT + CTRL_K, "ac", id="ctrl+k"),
    pytest.param(CTRL_W, "c", id="ctrl+w"),
    pytest.param(CTRL_BACKSPACE, "c", id="ctrl+backspace"),
    pytest.param(ALT_BACKSPACE, "c", id="alt+backspace"),
    pytest.param(HOME + "\x1b[3;5~", "c", id="ctrl+delete"),
    pytest.param(CTRL_Z, "ac", id="ctrl+z-undoes-the-last-typed-character"),
    pytest.param(BACKSPACE, "ac", id="backspace"),
    pytest.param(ALT_X, "abc", id="alt+x-unbound-does-nothing"),            # 以前：Esc 取消編輯，x 掉到外面
    pytest.param("\x1bZ", "abc", id="alt+shift+z-unbound-does-nothing"),
    pytest.param(ALT_Q, "abc", id="alt+q-does-not-close-the-page"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("sequence,expected", EDIT_KEYS)
async def test_line_editing_keys_in_the_settings_text_field(tmp_path, sequence, expected):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("b")
        require(await page.wait(lambda: page.field() == "ab"), page.screen())
        await page.send(sequence + "c")
        await page.wait(lambda: not page.editing or "c" in (page.field() or ""))
        assert (page.editing, page.field()) == (True, expected)


@pytest.mark.asyncio
async def test_cjk_text_is_edited_by_character_and_stays_inside_the_field(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("中文" + LEFT + "X")
        await page.wait(lambda: "X" in (page.field() or ""))
        assert page.panel.field.text == "a中X文" and page.panel.field.cursor_position == 3


@pytest.mark.asyncio
async def test_escape_restores_the_original_value_and_leaves_edit_mode(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("xyz")
        require(await page.wait(lambda: page.field() == "axyz"), page.screen())
        await page.send(ESC)                                  # 單獨的 Esc：要等一下確定後面沒有接字元
        assert await page.wait(lambda: not page.editing, 3), page.screen()
        assert page.field() == "a" and page.panel.field.text == "a"        # 原值，打的字不見了
        await page.send(ENTER)
        require(await page.wait(lambda: page.editing), "沒有再進入編輯")
        assert page.field() == "a"                                         # 再進入編輯，預填的是原值


@pytest.mark.asyncio
async def test_alt_q_in_the_field_neither_cancels_the_edit_nor_closes_the_page(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("b" + ALT_Q + "c")
        await page.wait(lambda: not page.editing or "c" in (page.field() or ""))
        assert (page.editing, page.field(), page.panel.closed) == (True, "abc", False)


@pytest.mark.asyncio
async def test_alt_x_in_navigation_mode_does_not_close_the_page(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.send(ALT_Q + ALT_X + "\x1b[B")                     # Alt+q、Alt+x 都沒作用；後面的 ↓ 還是照常處理
        await page.wait(lambda: page.panel.cursor == 1)
        assert not page.panel.closed and not page.editing


@pytest.mark.asyncio
async def test_alt_key_in_the_field_is_not_taken_as_escape(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send("b" + ALT_B + "c")
        await page.wait(lambda: not page.editing or "c" in (page.field() or ""))
        assert (page.editing, page.field()) == (True, "cab")


@pytest.mark.asyncio
async def test_bracketed_paste_into_the_field_turns_newlines_into_spaces_and_never_commits(tmp_path):
    async with settings_panel(tmp_path) as page:
        await page.edit_model_field()
        await page.send(bracketed("x\r\ny\nz") + "c")
        await page.wait(lambda: "c" in (page.field() or ""))
        assert page.editing and page.panel.field.text == "ax y zc"
        assert not page.panel.closed


@pytest.mark.asyncio
async def test_vt_tab_into_models_picker_commit_node_form_dirty_esc_delete_confirm_and_q_step_back(tmp_path):
    import asyncio

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from penna.cli.input_layer import InputRouter
    from penna.cli.panels.panel import (
        ModelNodeRow,
        ModelsCallbacks,
        ModelsSnapshot,
        SettingsPanel,
    )
    from penna.model.pool import VALID_ROLES, ModelNodeConfig

    from .keys import DOWN, LEFT, RIGHT, UP
    from .vt import wait_until

    nodes: dict[str, ModelNodeConfig] = {
        "n1": ModelNodeConfig("n1", "http://127.0.0.1:8001/v1", model="m1", tier="tier1"),
        "n2": ModelNodeConfig("n2", "http://127.0.0.1:8002/v1", model="m2", tier="tier2"),
    }
    routes: dict[str, str] = {"lead": "n1", "subagent": "", "classifier": "", "compact": ""}

    def snap() -> ModelsSnapshot:
        return ModelsSnapshot(
            nodes=tuple(
                ModelNodeRow(k, c.provider, c.tier, c.model, c.base_url,
                             tuple(r for r in VALID_ROLES if routes.get(r) == k), scope="user", config=c)
                for k, c in nodes.items()
            ),
            routes=tuple((r, routes[r]) for r in VALID_ROLES),
        )

    def on_route(role: str, node: str, scope: str):
        routes[role] = node
        return True, f"{role} -> {node}", "green"

    def on_delete(name: str):
        nodes.pop(name, None)
        for r in VALID_ROLES:
            if routes[r] == name:
                routes[r] = ""
        return True, f"deleted {name}", "green"

    panel = SettingsPanel(
        tab="Config",
        views={"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []},
        rows=lambda: [],
        on_set=lambda k, v, s: (True, "ok", "green"),
        models=ModelsCallbacks(
            snapshot=snap,
            on_save_node=lambda c, s, o: (True, "ok", "green"),
            on_delete_node=on_delete,
            on_set_route=on_route,
        ),
    )

    with create_pipe_input() as pipe:
        class PipeRouter(InputRouter):
            is_interactive_tty = True

            def _tty_panel_sync(self, p):
                with create_app_session(input=pipe, output=DummyOutput()):
                    return super()._tty_panel_sync(p)

        router = PipeRouter(None, workdir=tmp_path)
        router._loop, router._started = asyncio.get_running_loop(), True
        router._tty_session = object()
        opened = asyncio.create_task(router.open_panel(panel))
        try:
            # Pure D-pad: Up from Config body -> Toolbar -> Tabs -> Right to Models -> Down -> Down into body
            pipe.send_text(UP * 2 + RIGHT + DOWN * 2)
            assert await wait_until(lambda: panel.tab == "Models" and panel.zone == "body")

            # Tab is swallowed in strict 6-key D-pad mode
            pipe.send_text("\t")
            await asyncio.sleep(0.05)
            assert panel.zone == "body"

            # Move down to subagent role (n1 -> n2 -> add -> lead -> subagent = 4 DOWN) and commit picker on Enter
            pipe.send_text(DOWN * 4)
            assert await wait_until(lambda: panel.current_model_row() == ("role", "subagent"))
            pipe.send_text(ENTER + RIGHT + ENTER)      # "" -> n1 -> commit immediately
            assert await wait_until(lambda: routes["subagent"] == "n1" and panel.model_picking is None)

            # Open inline NodeForm via Creation Slot (+ 新增模型…): UP * 2 from subagent -> Enter
            pipe.send_text(UP * 2 + ENTER)
            assert await wait_until(lambda: panel.subview == "form" and panel.form is not None)
            pipe.send_text(ENTER + "dirty-node" + ENTER)
            assert await wait_until(lambda: panel.form is not None and panel.form.draft.name == "dirty-node")
            pipe.send_text(ESC)
            assert await wait_until(lambda: panel.form is not None and panel.form.confirm_discard is True, 3.0)
            pipe.send_text(LEFT + ENTER)               # [繼續編輯] -> [放棄變更]
            assert await wait_until(lambda: panel.subview == "main")
            assert not panel.closed

            # Delete n2 via Inline Action Strip: UP from add -> n2 -> RIGHT * 2 ([刪除]) -> Enter
            pipe.send_text(UP)
            assert await wait_until(lambda: panel.current_model_row() == ("node", "n2"))
            pipe.send_text(RIGHT * 2 + ENTER)          # [編輯] -> [探測] -> [刪除]
            assert await wait_until(lambda: panel.strip.confirm is not None)
            pipe.send_text(ENTER)                      # default focus is [取消] -> never destroys!
            assert await wait_until(lambda: panel.strip.confirm is None)
            assert "n2" in nodes
            pipe.send_text(ENTER)                      # [刪除] still focused on n2
            assert await wait_until(lambda: panel.strip.confirm is not None)
            pipe.send_text(LEFT + ENTER)               # [取消] -> [確認刪除]
            assert await wait_until(lambda: "n2" not in nodes)

            # Esc closes panel cleanly
            pipe.send_text(ESC)
            assert await asyncio.wait_for(opened, 5.0) is True
            assert panel.closed is True
        finally:
            router.close()
