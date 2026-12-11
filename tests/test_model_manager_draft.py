"""/model 單一面板草稿編輯器（ModelManagerPanel + NodeForm）與 keymap 動作綁定測試。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys

from penna.cli.keymap import (
    BACKGROUND_AGENT_CTRL_KEY,
    BACKGROUND_AGENT_KEY,
    COPY_LAST_KEY,
    SELECT_MODE_KEY,
    add_screen_action_bindings,
)
from penna.cli.model_manager import (
    DIRTY_BADGE,
    DISCARD_PROMPT,
    PROBING,
    UNASSIGNED,
    UNPROBED,
    ModelDraftChanges,
    ModelManagerPanel,
    NodeRow,
    Snapshot,
    probe_status,
)
from penna.cli.model_panel import APPLY_ACTION, TEMPLATE_ACTION
from penna.model.pool import VALID_ROLES, ModelNodeConfig

from .helpers.screen import Harness, until


def _text(frags) -> str:
    return "".join(t for _, t in frags)


def _snap_with(*names: str, routes: dict[str, str] | None = None, statuses: dict[str, str] | None = None) -> Snapshot:
    routes = routes or ({r: names[0] for r in VALID_ROLES} if names else {})
    statuses = statuses or {}
    nodes = tuple(
        NodeRow(
            name=n,
            provider="openai",
            tier="primary" if i == 0 else "fast",
            model=f"model-{n}",
            url=f"http://{n}.local/v1",
            roles=tuple(r for r in VALID_ROLES if routes.get(r) == n),
            status=statuses.get(n, ""),
            config=ModelNodeConfig(
                name=n,
                provider="openai",
                tier="primary" if i == 0 else "fast",
                model=f"model-{n}",
                base_url=f"http://{n}.local/v1",
                engine="vllm",
                timeout_s=45.0,
            ),
        )
        for i, n in enumerate(names)
    )
    return Snapshot(nodes=nodes, routes=tuple((r, routes.get(r, "")) for r in VALID_ROLES))


def _type_field(panel: ModelManagerPanel, value: str) -> None:
    panel.handle("enter")
    assert panel.editing is True
    panel.field.text = value
    panel.handle("enter")
    assert panel.editing is False


def test_empty_pool_renders_cleanly_with_four_unassigned_roles():
    panel = ModelManagerPanel(lambda: Snapshot(nodes=(), routes=()))
    rendered = _text(panel.render(110, 28))
    assert "沒有節點，按 a 新增" in rendered
    for role in VALID_ROLES:
        assert role in rendered
    assert rendered.count(UNASSIGNED) >= len(VALID_ROLES)
    assert not panel.is_dirty

    # 空節點池時在角色列按左右鍵不崩潰也不關閉面板
    panel.move_to("role", "lead")
    panel.handle("right")
    assert not panel.closed
    assert panel.draft_routes["lead"] == ""


def _pick_choice(panel: ModelManagerPanel, *steps: str) -> None:
    """兩段式選擇：Enter 進入選取模式，執行方向鍵或 h/l，Enter 確認退出。"""
    panel.handle("enter")
    for step in steps:
        if len(step) == 1:
            panel.insert(step)
        else:
            panel.handle(step)
    panel.handle("enter")


def test_two_step_role_routing_modifies_draft_and_nav_arrows_are_non_destructive():
    probed: list[list[str]] = []

    async def probe(names):
        probed.append(names)
        return {}

    panel = ModelManagerPanel(
        lambda: _snap_with("alpha", "beta", routes={"lead": "alpha", "subagent": "", "classifier": "", "compact": "alpha"}),
        probe,
    )
    assert not panel.is_dirty

    # 導覽模式按左右鍵不應直接修改角色分流
    panel.move_to("role", "compact")
    panel.handle("right")
    assert not panel.closed
    assert panel.draft_routes["compact"] == "alpha"
    assert panel.is_dirty is False

    # Enter 進入選取模式，按 Esc 或 q 取消還原而不關閉面板
    panel.handle("enter")
    assert panel.picking is not None
    panel.insert("l")                            # candidate: alpha -> beta
    panel.insert("q")                            # cancel picker (step back one level)
    assert panel.picking is None
    assert not panel.closed
    assert panel.draft_routes["compact"] == "alpha"

    # Enter 進選取 -> right -> Enter 確認並退出
    _pick_choice(panel, "right")                 # alpha -> beta
    assert not panel.closed
    assert panel.picking is None
    assert panel.draft_routes["compact"] == "beta"
    assert panel.is_dirty is True
    assert DIRTY_BADGE in _text(panel.render(110, 28))
    assert probed == []

    _pick_choice(panel, "l")                     # beta -> "" (未指派)
    assert not panel.closed
    assert panel.draft_routes["compact"] == ""
    assert UNASSIGNED in _text(panel.render(110, 28))

    _pick_choice(panel, "right")                 # "" -> alpha（回到原值）
    assert panel.draft_routes["compact"] == "alpha"
    assert panel.is_dirty is False


def test_inline_add_form_starts_100_percent_blank_and_templates_are_opt_in():
    panel = ModelManagerPanel(lambda: Snapshot(nodes=(), routes=()))
    panel.insert("a")
    assert not panel.closed
    assert panel.subview == "form"
    assert panel.form is not None

    # 預設 100% 空白：沒有預填名稱、網址、8080、模型、金鑰
    d = panel.form.draft
    assert d.name == ""
    assert d.base_url == ""
    assert d.model == ""
    assert d.api_key == ""
    assert d.api_key_env == ""
    assert d.provider == "openai"
    rendered_blank = _text(panel.render(110, 28))
    assert "8080" not in rendered_blank
    assert "11434" not in rendered_blank
    assert TEMPLATE_ACTION in rendered_blank

    # 開啟範本選單後按 Esc：不套用任何欄位
    panel.insert("t")
    assert panel.form.picking_template is True
    panel.handle("escape")
    assert panel.form.picking_template is False
    assert panel.form.draft.name == ""
    assert panel.form.draft.base_url == ""

    # 主動挑選第一個範本（Ollama）並按 Enter：才填入欄位
    panel.insert("t")
    assert panel.form.picking_template is True
    panel.handle("enter")
    assert panel.form.picking_template is False
    assert panel.form.draft.name == "ollama"
    assert panel.form.draft.base_url == "http://127.0.0.1:11434/v1"

    # 確認套用到草稿：回到同一個面板的主畫面，面板未關閉
    panel.form.cursor = panel.form.row_index(APPLY_ACTION)
    panel.handle("enter")
    assert not panel.closed
    assert panel.subview == "main"
    assert "ollama" in panel.draft_nodes
    assert panel.is_dirty is True


def test_inline_add_blank_manual_fill_and_edit_preserves_extra_fields():
    panel = ModelManagerPanel(lambda: _snap_with("primary_node"))

    # 透過空白表單手動新增節點（不碰任何範本）
    panel.insert("a")
    assert panel.form is not None
    panel.form.cursor = panel.form.row_index("name")
    _type_field(panel, "custom_gpu")
    panel.form.cursor = panel.form.row_index("base_url")
    _type_field(panel, "http://10.0.0.5:9000/v1")
    panel.form.cursor = panel.form.row_index("model")
    _type_field(panel, "qwen3-coder")
    panel.handle("c-s")

    assert not panel.closed
    assert panel.subview == "main"
    assert "custom_gpu" in panel.draft_nodes
    assert panel.draft_nodes["custom_gpu"].base_url == "http://10.0.0.5:9000/v1"
    assert panel.draft_nodes["custom_gpu"].model == "qwen3-coder"

    # 編輯既有節點：保留原本的 engine 與 timeout_s，且重新命名時角色分流跟著改名
    panel.move_to("node", "primary_node")
    panel.insert("e")
    assert panel.subview == "form" and panel.form is not None
    panel.form.cursor = panel.form.row_index("name")
    _type_field(panel, "renamed_node")
    panel.form.cursor = panel.form.row_index("model")
    _type_field(panel, "new-model")
    panel.handle("c-s")

    assert panel.subview == "main" and not panel.closed
    assert "primary_node" not in panel.draft_nodes
    assert panel.draft_nodes["renamed_node"].model == "new-model"
    assert panel.draft_nodes["renamed_node"].engine == "vllm"
    assert panel.draft_nodes["renamed_node"].timeout_s == 45.0
    assert panel.draft_routes["lead"] == "renamed_node"


def test_delete_default_and_last_node_clears_routes_and_n_cancels():
    panel = ModelManagerPanel(lambda: _snap_with("default"))
    assert panel.draft_routes["lead"] == "default"

    # 按 d 進入刪除確認，Enter 與 d 都不會確認刪除，按 n 取消，不關閉面板
    panel.insert("d")
    assert panel.confirm == ("delete", "default")
    assert not panel.closed
    panel.handle("enter")
    assert panel.confirm is None
    assert "default" in panel.draft_nodes

    panel.insert("d")
    panel.insert("d")
    assert panel.confirm is None
    assert "default" in panel.draft_nodes

    panel.insert("d")
    panel.insert("n")
    assert panel.confirm is None
    assert not panel.closed
    assert "default" in panel.draft_nodes

    # 再按 d 後按 y：允許刪除最後一個節點與名稱為 default 的節點，且清除所有指向它的角色
    panel.insert("d")
    panel.insert("y")
    assert not panel.closed
    assert panel.draft_nodes == {}
    assert all(panel.draft_routes[r] == "" for r in VALID_ROLES)
    assert panel.is_dirty is True


def test_escape_dirty_draft_prompts_confirmation_and_ctrl_s_returns_exact_changes():
    panel = ModelManagerPanel(
        lambda: _snap_with("default", "side", routes={"lead": "default", "subagent": "side", "classifier": "", "compact": "default"}),
        scope="user",
    )

    # 尚未修改時按 Esc 立即關閉且 result 為 None
    clean_panel = ModelManagerPanel(lambda: _snap_with("default"))
    clean_panel.handle("escape")
    assert clean_panel.closed is True
    assert clean_panel.result is None

    # 修改草稿：刪除 default、變更 subagent 分流、新增 cloud、切換寫入範圍到 project
    panel.insert("d")
    panel.insert("y")
    panel.insert("a")
    assert panel.form is not None
    panel.form.cursor = panel.form.row_index("name")
    _type_field(panel, "cloud")
    panel.form.cursor = panel.form.row_index("provider")
    _pick_choice(panel, "right")                 # openai -> anthropic
    panel.handle("c-s")
    panel.move_to("role", "lead")
    _pick_choice(panel, "right")                 # "" -> side
    panel.insert("u")                            # 開啟寫入範圍選取模式
    panel.handle("right")                        # user -> project
    panel.handle("enter")
    assert panel.scope == "project"

    # 有未儲存變更時按 Esc：進入放棄確認，不立即關閉
    panel.handle("escape")
    assert not panel.closed
    assert panel.confirm == ("discard", "")
    assert panel.message is not None and DISCARD_PROMPT in panel.message[1]

    # 按 n 繼續編輯
    panel.insert("n")
    assert not panel.closed
    assert panel.confirm is None

    # 按 Ctrl+S 儲存：關閉面板並回傳精確的 ModelDraftChanges
    panel.handle("c-s")
    assert panel.closed is True
    assert isinstance(panel.result, ModelDraftChanges)
    assert panel.result.added == ("cloud",)
    assert panel.result.deleted == ("default",)
    assert panel.result.updated == ()
    assert set(panel.result.nodes) == {"side", "cloud"}
    assert panel.result.routes["lead"] == "side"
    assert panel.result.routes["compact"] == ""
    assert panel.result.scope == "project"


def test_escape_dirty_draft_y_discards_and_closes_with_none():
    panel = ModelManagerPanel(lambda: _snap_with("a", "b"))
    panel.move_to("role", "compact")
    _pick_choice(panel, "right")
    assert panel.is_dirty is True

    panel.insert("q")
    assert not panel.closed
    assert panel.confirm == ("discard", "")
    panel.insert("y")
    assert panel.closed is True
    assert panel.result is None


def test_unix_nav_in_model_manager_settings_pager_and_constants_reset_confirm():
    from penna.cli.pager import PagerPanel
    from penna.cli.panel import ConfigRow, ConstantRow, SettingsPanel

    # 1. ModelManagerPanel j/k/g/G 導覽
    mm = ModelManagerPanel(lambda: _snap_with("a", "b"))
    assert mm.current_row() == ("node", "a")
    mm.insert("j")
    assert mm.current_row() == ("node", "b")
    mm.insert("G")
    assert mm.current_row()[0] == "save"
    mm.insert("g")
    assert mm.current_row() == ("node", "a")
    mm.insert("j")
    mm.insert("k")
    assert mm.current_row() == ("node", "a")

    # 2. SettingsPanel Config 選項列 h/l 選取與 q 退回一層，Constants r 還原需 y/n 確認
    committed: list[tuple[str, object]] = []
    resets: list[tuple[str, object, str]] = []
    sp = SettingsPanel(
        tab="Config",
        views={"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []},
        rows=lambda: [
            ConfigRow("mode", "default", "default", "choice", ("default", "plan", "auto"), "default"),
            ConfigRow("theme", "dark", "dark", "choice", ("dark", "light"), "dark"),
        ],
        on_set=lambda k, v: (committed.append((k, v)) is None, "ok"),
        constants=lambda: [
            ConstantRow("MAX_TURNS", "runtime", "40", "40", "local", "40", "1..500", False, "max turns"),
        ],
        on_constant=lambda name, raw, scope: (resets.append((name, raw, scope)) is None, "reset"),
    )
    sp.insert("j")
    assert sp.cursor == 1
    sp.insert("k")
    assert sp.cursor == 0
    sp.handle("enter")
    assert sp.picking == 0
    sp.insert("l")
    assert sp.picking == 1
    sp.insert("q")                               # q 退回選取模式，不關閉面板
    assert sp.picking is None and not sp.closed
    assert committed == []
    sp.handle("enter")
    sp.insert("l")
    sp.handle("enter")
    assert committed == [("mode", "plan")]

    # Constants 分頁：按 r 先進確認，Enter 不執行還原，按 y 才還原
    sp.tab = "Constants"
    sp.insert("r")
    assert sp.confirm_reset == "MAX_TURNS"
    sp.handle("enter")
    assert sp.confirm_reset is None and resets == []
    sp.insert("r")
    sp.insert("y")
    assert resets == [("MAX_TURNS", None, "user")]

    # 3. PagerPanel 支援 j/k/g/G 捲動
    pager = PagerPanel("log", lambda: [f"line {i}" for i in range(40)])
    pager.render(80, 12)
    pager.insert("g")
    assert pager.top == 0
    pager.insert("j")
    assert pager.top == 1
    pager.insert("k")
    assert pager.top == 0
    pager.insert("G")
    assert pager.top is None


@pytest.mark.asyncio
async def test_bottom_agent_panel_x_requires_y_confirmation_to_stop_running_subagent(tmp_path):
    from penna.runtime.agent_registry import AgentRow

    stopped: list[str] = []
    running_row = AgentRow(
        id="sub1", name="sub1", title="researcher", description="scan", model="m", background=True,
        status="running", activity="執行 Read", since_wall=0.0, elapsed_s=5.0,
        prompt_tokens=100, completion_tokens=50, stoppable=True,
    )
    async with Harness(tmp_path) as h:
        h.screen.agents_fn = lambda: [running_row]
        h.screen.agent_stop = lambda name: (stopped.append(name) is None)
        h.screen._select("sub1")

        # 按 x 進入確認，不立即停止；按 Enter 取消
        h.keys("x")
        await until(lambda: h.screen._agent_confirm_stop == "sub1")
        assert stopped == []
        h.keys("\r")
        await until(lambda: h.screen._agent_confirm_stop is None)
        assert stopped == []

        # 再按 x 後按 y 確認停止
        h.keys("x")
        await until(lambda: h.screen._agent_confirm_stop == "sub1")
        h.keys("y")
        await until(lambda: stopped == ["sub1"])
        assert h.screen._agent_confirm_stop is None


def test_probe_status_never_fakes_zero_ms_and_formats_real_ms_and_err():
    assert probe_status(None) == UNPROBED
    assert probe_status(SimpleNamespace(healthy=True, latency_ms=42.4, error="")) == "OK (42ms)"
    assert probe_status(SimpleNamespace(healthy=True, latency_ms=0.0, error="")) == "OK"
    assert "0ms" not in probe_status(SimpleNamespace(healthy=True, latency_ms=0.0, error=""))
    assert probe_status(SimpleNamespace(healthy=False, latency_ms=0.0, error="connection refused")) == "ERR connection refused"

    # 初始快照帶有假的 OK (0ms) 或「正常」時，顯示未探測
    panel = ModelManagerPanel(lambda: _snap_with("a", statuses={"a": "OK (0ms)"}))
    assert panel.status("a") == (UNPROBED, "fg:#9ca3af")


@pytest.mark.asyncio
async def test_probe_runs_async_and_cancels_cleanly_on_close():
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_probe(names):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {}

    panel = ModelManagerPanel(lambda: _snap_with("a"), slow_probe, asyncio.get_running_loop())
    panel.insert("p")
    await started.wait()
    assert panel.probes["a"] is PROBING

    # 關閉面板會立即取消執行中的探測任務
    panel.handle("escape")
    assert panel.closed is True
    await asyncio.wait_for(cancelled.wait(), timeout=2.0)


@pytest.mark.asyncio
async def test_fullscreen_n_cancels_delete_confirm_in_panel_bindings(tmp_path):
    """回歸測試 panel.py：全螢幕導覽模式按 n 必須送達 panel.insert 以取消確認提示，不能被吃掉。"""
    panel = ModelManagerPanel(lambda: _snap_with("default", "side"), None, asyncio.get_running_loop())
    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.screen.open_panel(panel))
        await until(lambda: h.screen.panel is panel)
        h.keys("d")
        await until(lambda: panel.confirm == ("delete", "default"))
        h.keys("n")
        await until(lambda: panel.confirm is None)
        assert not panel.closed
        assert "default" in panel.draft_nodes
        h.keys("\x1b")                           # 乾淨狀態下 Esc 直接關閉
        await task
        assert panel.closed is True
        assert panel.result is None


@pytest.mark.asyncio
async def test_fullscreen_settings_panel_keeps_working_with_nav_any_key_binding(tmp_path):
    """確認 panel.py 導覽改用 Keys.Any 後，SettingsPanel 的 q/s// 與忽略其他按鍵（如 n）都正常。"""
    from penna.cli.panel import ConstantRow, SettingsPanel

    const_row = ConstantRow(
        name="MAX_TURNS", group="runtime", shown="40", raw="40", source="default",
        default="40", bounds="1..500", restart_bound=False, description="max turns",
    )
    panel = SettingsPanel(
        tab="Constants",
        views={"Status": lambda w: [], "Usage": lambda w: [], "Stats": lambda w: []},
        rows=lambda: [],
        on_set=lambda k, v: (True, "ok"),
        constants=lambda: [const_row],
        on_constant=lambda name, raw, scope: (True, f"saved {name}"),
    )
    async with Harness(tmp_path) as h:
        task = asyncio.create_task(h.screen.open_panel(panel))
        await until(lambda: h.screen.panel is panel)
        h.keys("n")                              # SettingsPanel 忽略 n，不關閉也不出錯
        h.keys("s")                              # 切換常數寫入範圍 user -> project
        await until(lambda: panel.scope == "project")
        assert not panel.closed
        h.keys("q")                              # q 關閉面板
        await task
        assert panel.closed is True


def test_keymap_screen_action_bindings_avoid_conflicts_and_gate_ctrl_b():
    kb = KeyBindings()
    fired: list[str] = []
    running = [False]
    empty = [True]

    add_screen_action_bindings(
        kb,
        on_toggle_select_mode=lambda e: fired.append("select"),
        on_copy_last=lambda e: fired.append("copy"),
        on_background_agent=lambda e: fired.append("bg"),
        filter=True,
        can_background=Condition(lambda: running[0]),
        empty_input=Condition(lambda: empty[0]),
    )

    assert SELECT_MODE_KEY == "f2"
    assert COPY_LAST_KEY == "f3"
    assert BACKGROUND_AGENT_KEY == "f4"
    assert BACKGROUND_AGENT_CTRL_KEY == "c-b"

    def active_handlers(key: Keys) -> list:
        return [b for b in kb.get_bindings_for_keys((key,)) if b.filter()]

    # F2 / F3 永遠啟用
    assert len(active_handlers(Keys.F2)) == 1
    assert len(active_handlers(Keys.F3)) == 1
    active_handlers(Keys.F2)[0].handler(None)
    active_handlers(Keys.F3)[0].handler(None)
    assert fired == ["select", "copy"]

    # 未執行中：F4 與 Ctrl+B 都不觸發
    assert active_handlers(Keys.F4) == []
    assert active_handlers(Keys.ControlB) == []

    # 執行中但輸入框有文字：F4 可觸發，Ctrl+B 不劫持 Emacs backward-char
    running[0] = True
    empty[0] = False
    assert len(active_handlers(Keys.F4)) == 1
    assert active_handlers(Keys.ControlB) == []

    # 執行中且輸入框空白：F4 與 Ctrl+B 都可觸發
    empty[0] = True
    assert len(active_handlers(Keys.F4)) == 1
    assert len(active_handlers(Keys.ControlB)) == 1
    active_handlers(Keys.ControlB)[0].handler(None)
    assert fired[-1] == "bg"
