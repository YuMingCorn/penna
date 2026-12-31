"""Interactive modal SettingsPanel controller and D-pad panel key bindings."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

from penna.cli.keymap import (
    add_edit_bindings,
    add_ignore_alt_chords,
    delete_selection,
    paste_as_one_line,
)
from penna.cli.panels.common import (
    DIM,
    ERROR,
    MUTED,
    PROBING,
    UI_SCOPE_CYCLE,
    WARN,
    Fragments,
    config_fingerprint,
    probe_status,
)
from penna.cli.panels.settings_models import (
    activate_model_row,
    ask_delete_model_node,
    bump_probe_gen,
    current_model_row,
    delete_model_node,
    find_node_row,
    finish_form,
    handle_model_pick,
    handle_models_key,
    model_pick_options,
    model_rows,
    model_status,
    move_model_to,
    node_capabilities,
    open_add_form,
    open_edit_form,
    prepare_probes,
    refresh_models,
    routes_dict,
    selected_model_node,
    start_model_pick,
)
from penna.cli.panels.settings_views import (
    AUTO_ROUTE_LABEL,
    BOOL_LABELS,
    CREATE_MODEL_LABEL,
    MODEL_SCOPE_ROW,
    READ_ONLY_USER_SCOPE,
    RESET_STRIP_BUTTONS,
    TAB_LABELS,
    TABS,
    TOOLBAR_TABS,
    UNASSIGNED,
    USER_SCOPE_ONLY_MSG,
    ConfigRow,
    ConstantRow,
    ModelNodeRow,
    ModelsSnapshot,
    PanelZone,
    is_constant_modified,
    message_from_result,
    render_config_section,
    render_constants_section,
    render_models_section,
    render_settings_tab_bar,
    visible_config_rows,
    visible_constants,
)
from penna.cli.panels.widgets import (
    ActionButton,
    ConfirmSpec,
    OptionPicker,
    RowStripState,
    SliderControl,
    render_panel_frame,
    render_toolbar_row,
    resolve_action_focus,
    step_action_focus,
)
from penna.cli.slider import CUSTOM_SENTINEL, slider_index
from penna.config.defaults import int_constant
from penna.context.config import USER_SCOPE_KEYS
from penna.model.dialect import EngineProbe
from penna.model.pool import ModelNodeConfig

if TYPE_CHECKING:
    from concurrent.futures import Future

    from prompt_toolkit.filters import FilterOrBool
    from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent

    from penna.cli.panels.model import NodeForm, ProbeConfig
    from penna.cli.panels.settings_models import ModelsCallbacksProto
    from penna.model.capabilities import ServerCapabilities

__all__ = [
    "AUTO_ROUTE_LABEL",
    "BOOL_LABELS",
    "CREATE_MODEL_LABEL",
    "DIM",
    "MODEL_SCOPE_ROW",
    "MUTED",
    "READ_ONLY_USER_SCOPE",
    "TABS",
    "TAB_LABELS",
    "UI_SCOPE_CYCLE",
    "UNASSIGNED",
    "USER_SCOPE_ONLY_MSG",
    "ConfigRow",
    "ConstantRow",
    "ModelNodeRow",
    "ModelsCallbacks",
    "ModelsSnapshot",
    "PanelZone",
    "SettingsPanel",
    "add_panel_bindings",
    "config_fingerprint",
    "probe_status",
]


@dataclass
class ModelsCallbacks:
    snapshot: Callable[[], ModelsSnapshot]
    on_save_node: Callable[[ModelNodeConfig, str, str], object]
    on_delete_node: Callable[[str], object]
    on_set_route: Callable[[str, str, str], object]
    inspect_delete: Callable[[str], tuple[str, list[tuple[str, str]]]] | None = None
    probe_node: Callable[[str, ModelNodeConfig], Awaitable[object]] | None = None
    apply_probe: Callable[[str, ModelNodeConfig, EngineProbe], None] | None = None
    probe_config: ProbeConfig | None = None
    targets: dict[str, str] = field(default_factory=dict)
    loop: asyncio.AbstractEventLoop | None = None
    default_scope: str = "user"
    model_pool: object = None


class _ModelsCallbacksAdapter:
    """Adapt typed ModelsCallbacks to ModelsCallbacksProto for settings_models helpers."""

    def __init__(self, inner: ModelsCallbacks) -> None:
        self._inner = inner

    @property
    def targets(self) -> dict[str, str]:
        return self._inner.targets

    @targets.setter
    def targets(self, value: dict[str, str]) -> None:
        self._inner.targets = value

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        return self._inner.loop

    @loop.setter
    def loop(self, value: asyncio.AbstractEventLoop | None) -> None:
        self._inner.loop = value

    @property
    def default_scope(self) -> str:
        return self._inner.default_scope

    @default_scope.setter
    def default_scope(self, value: str) -> None:
        self._inner.default_scope = value

    @property
    def model_pool(self) -> object:
        return self._inner.model_pool

    @model_pool.setter
    def model_pool(self, value: object) -> None:
        self._inner.model_pool = value

    def snapshot(self) -> ModelsSnapshot:
        return self._inner.snapshot()

    def on_save_node(self, cfg: ModelNodeConfig, scope: str, orig_name: str) -> object:
        return self._inner.on_save_node(cfg, scope, orig_name)

    def on_delete_node(self, name: str) -> object:
        return self._inner.on_delete_node(name)

    def on_set_route(self, role: str, node_name: str, scope: str) -> object:
        return self._inner.on_set_route(role, node_name, scope)

    @property
    def inspect_delete(self) -> Callable[[str], tuple[str, list[tuple[str, str]]]] | None:
        return self._inner.inspect_delete

    @property
    def probe_node(self) -> Callable[[str, object], object] | None:
        fn = self._inner.probe_node
        if fn is None:
            return None

        def _invoke(name: str, cfg: object) -> object:
            if not isinstance(cfg, ModelNodeConfig):
                raise TypeError(f"Expected ModelNodeConfig, got {type(cfg).__name__}")
            return fn(name, cfg)

        return _invoke

    @property
    def apply_probe(self) -> Callable[[str, object, object], None] | None:
        fn = self._inner.apply_probe
        if fn is None:
            return None

        def _invoke(name: str, cfg: object, info: object) -> None:
            if isinstance(cfg, ModelNodeConfig) and isinstance(info, EngineProbe):
                fn(name, cfg, info)

        return _invoke

    @property
    def probe_config(self) -> ProbeConfig | None:
        return self._inner.probe_config


class SettingsPanel:
    def __init__(self, *, tab: str, views: dict[str, Callable[[int], list[Fragments]]],
                 rows: Callable[[], list[ConfigRow]], on_set: Callable[[str, object, str], object],
                 constants: Callable[[], list[ConstantRow]] | None = None,
                 on_constant: Callable[[str, str | None, str], object] | None = None,
                 models: ModelsCallbacks | None = None) -> None:
        from prompt_toolkit.buffer import Buffer

        self.tab = tab if tab in TABS else "Config"
        self._views = views
        self._rows_fn = rows
        self.on_set = on_set
        self.rows: list[ConfigRow] = rows()
        self.config_scope = UI_SCOPE_CYCLE[0]
        self.cursor = 0
        self.config_filter = ""
        self.config_filtering = False
        self._constants_fn = constants
        self.on_constant = on_constant
        self.constant_rows: list[ConstantRow] = constants() if constants is not None else []
        self.constant_cursor = 0
        self.constant_picking: int | None = None
        self.scope = UI_SCOPE_CYCLE[0]
        self.filter = ""
        self.filtering = False
        self.offsets: dict[str, int] = {t: 0 for t in TABS}
        self._editing = False
        self.field = Buffer(multiline=False)
        self.picking: int | None = None
        self.sliding: int | None = None
        self.zone: PanelZone = "body"
        self.toolbar_focus: str | None = None
        self.strip = RowStripState()
        self._last_width = 100
        self.message: tuple[str, str] | None = None
        self.closed = False
        self._cache: dict[tuple[str, int], list[Fragments]] = {}
        self._page = 10
        self._view_has_more = False
        self.redraw: Callable[[], None] = lambda: None

        self._models = models
        self.model_scope = (
            models.default_scope if models and models.default_scope in UI_SCOPE_CYCLE else UI_SCOPE_CYCLE[0]
        )
        self.model_cursor = 0
        self._selected_node_name: str | None = None
        self.model_changes: list[str] = []
        self.subview = "main"
        self.form: NodeForm | None = None
        self.model_picking: tuple[str, str, int] | None = None
        self.probes: dict[str, object] = {}
        self._probe_gen: dict[str, int] = {}
        self._probe_tasks: set[asyncio.Task[None] | Future[None]] = set()
        self.models_snap: ModelsSnapshot = ModelsSnapshot((), ())
        self._models_adapter: ModelsCallbacksProto | None = (
            _ModelsCallbacksAdapter(models) if models is not None else None
        )
        if models is not None:
            self._refresh_models()

    def get_models(self) -> ModelsCallbacksProto | None:
        return self._models_adapter

    def get_selected_node_name(self) -> str | None:
        return self._selected_node_name

    def set_selected_node_name(self, name: str | None) -> None:
        self._selected_node_name = name

    def get_probe_gen(self, name: str) -> int:
        return self._probe_gen.get(name, 0)

    def set_probe_gen(self, name: str, value: int) -> None:
        self._probe_gen[name] = value

    def get_last_width(self) -> int:
        return self._last_width

    def reload_rows(self) -> list[ConfigRow]:
        return self._rows_fn()

    def clear_cache(self) -> None:
        self._cache.clear()

    def close_panel(self) -> None:
        self._close()

    async def aclose_panel(self) -> None:
        """Close the panel, cancel all pending probes (including form probes), and await their exit."""
        pending: list[asyncio.Task[None]] = [t for t in self._probe_tasks if isinstance(t, asyncio.Task)]
        if self.form is not None:
            form_task = self.form.pending_probe_task()
            if form_task is not None:
                pending.append(form_task)
        self._close()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def enter_toolbar(self) -> None:
        self._enter_toolbar()

    def start_probes(self, names: list[str]) -> None:
        self._start_probes(names)

    @property
    def editing(self) -> bool:
        if self.tab == "Models" and self.subview == "form" and self.form is not None:
            return bool(self.form.editing)
        return self._editing

    @editing.setter
    def editing(self, value: bool) -> None:
        self._editing = bool(value)

    def _cancel_probes(self) -> None:
        if self.form is not None and hasattr(self.form, "cancel_probe"):
            self.form.cancel_probe()
        tasks = list(self._probe_tasks)
        self._probe_tasks.clear()
        for task in tasks:
            try:
                task.cancel()
            except (RuntimeError, asyncio.InvalidStateError):
                logger.debug("probe task cancel failed", exc_info=True)

    def _close(self) -> None:
        self._cancel_probes()
        self.form = None
        self.subview = "main"
        self.model_picking = None
        self.constant_picking = None
        self.strip.reset()
        self.toolbar_focus = None
        self.closed = True

    def _has_toolbar(self) -> bool:
        if self.tab == "Models":
            return self._models is not None
        return self.tab in TOOLBAR_TABS

    def _toolbar_buttons(self) -> tuple[ActionButton, ...]:
        if self.tab == "Models" and self._models is not None:
            return (
                ActionButton("scope", f"寫入範圍: {self.model_scope}"),
                ActionButton("probe_all", "全部探測", enabled=bool(self.models_snap.nodes)),
            )
        if self.tab == "Config":
            btns = [
                ActionButton("scope", f"寫入範圍: {self.config_scope}"),
                ActionButton("filter", "篩選…"),
            ]
            if self.config_filter:
                btns.append(ActionButton("clear_filter", "清除篩選"))
            return tuple(btns)
        if self.tab == "Constants":
            btns = [
                ActionButton("scope", f"寫入範圍: {self.scope}"),
                ActionButton("filter", "篩選…"),
            ]
            if self.filter:
                btns.append(ActionButton("clear_filter", "清除篩選"))
            return tuple(btns)
        return ()

    @staticmethod
    def _next_scope(current: str) -> str:
        idx = UI_SCOPE_CYCLE.index(current) if current in UI_SCOPE_CYCLE else 0
        return UI_SCOPE_CYCLE[(idx + 1) % len(UI_SCOPE_CYCLE)]

    def _activate_toolbar(self) -> None:
        btns = self._toolbar_buttons()
        action = resolve_action_focus(btns, self.toolbar_focus)
        if action is None:
            return
        self.toolbar_focus = action
        if action == "scope":
            if self.tab == "Models":
                self.model_scope = self._next_scope(self.model_scope)
                self.message = (MUTED, f"寫入範圍已切換為 {self.model_scope}")
            elif self.tab == "Config":
                self.config_scope = self._next_scope(self.config_scope)
                self.message = (MUTED, f"寫入範圍已切換為 {self.config_scope}")
            elif self.tab == "Constants":
                self.scope = self._next_scope(self.scope)
                self.message = (MUTED, f"常數寫入範圍：{self.scope}")
        elif action == "probe_all":
            self.probe_all()
        elif action == "filter":
            if self.tab == "Config":
                self.config_filtering = self._editing = True
                self._set_field(self.config_filter)
                self.message = None
            elif self.tab == "Constants":
                self.filtering = self._editing = True
                self._set_field(self.filter)
                self.message = None
        elif action == "clear_filter":
            if self.tab == "Config":
                self.config_filter = ""
                self.cursor = 0
                self._cache.clear()
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")
            elif self.tab == "Constants":
                self.filter = ""
                self.constant_cursor = 0
                self._cache.clear()
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")

    def _enter_toolbar(self) -> None:
        btns = self._toolbar_buttons()
        if not btns:
            self.zone = "tabs"
            self.toolbar_focus = None
            return
        self.zone = "toolbar"
        self.strip.reset()
        self.toolbar_focus = resolve_action_focus(btns, self.toolbar_focus)

    def _enter_body(self) -> None:
        self.zone = "body"
        self.toolbar_focus = None
        self.strip.reset()

    def _handle_tabs(self, key: str) -> None:
        if key in ("escape", "c-c"):
            self._close()
        elif key == "right":
            self._switch(1)
        elif key == "left":
            self._switch(-1)
        elif key in ("down", "enter"):
            if self._has_toolbar():
                self._enter_toolbar()
            else:
                self._enter_body()

    def _handle_toolbar(self, key: str) -> None:
        btns = self._toolbar_buttons()
        if key in ("escape", "c-c"):
            self._close()
        elif key == "up":
            self.zone = "tabs"
            self.toolbar_focus = None
        elif key == "down":
            self._enter_body()
        elif key in ("left", "right"):
            self.toolbar_focus = step_action_focus(btns, self.toolbar_focus, -1 if key == "left" else 1)
        elif key == "enter":
            self._activate_toolbar()

    def handle(self, key: str) -> None:
        if self.tab == "Models" and self.subview == "form" and self.form is not None:
            self.form.handle(key)
            if self.form.done:
                self._finish_form()
            return
        if self.editing:
            self._handle_edit(key)
            return
        if self.model_picking is not None:
            self._handle_model_pick(key)
            return
        if self.constant_picking is not None:
            self._handle_constant_pick(key)
            return
        if self.sliding is not None:
            self._handle_slide(key)
            return
        if self.picking is not None:
            self._handle_pick(key)
            return
        if key not in ("up", "down", "left", "right", "enter", "escape", "c-c"):
            return
        if key != "enter":
            self.message = None
        if self.zone == "tabs":
            self._handle_tabs(key)
            return
        if self.zone == "toolbar":
            self._handle_toolbar(key)
            return
        if self.tab == "Config":
            self._handle_config(key)
        elif self.tab == "Models":
            self._handle_models(key)
        elif self.tab == "Constants":
            self._handle_constants(key)
        else:
            self._handle_scroll_view(key)

    def _handle_scroll_view(self, key: str) -> None:
        if key in ("escape", "c-c"):
            self._close()
        elif key == "up":
            if self.offsets[self.tab] <= 0:
                self.zone = "tabs"
            else:
                self.offsets[self.tab] = max(0, self.offsets[self.tab] - 1)
        elif key == "down":
            if self._view_has_more:
                self.offsets[self.tab] += 1

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if self.tab == "Models" and self.subview == "form" and self.form is not None:
            self.form.insert(text, pasted=pasted)
            if self.form.done:
                self._finish_form()
            return
        if not self.editing:
            return
        text = paste_as_one_line(text)
        if not text:
            return
        delete_selection(self.field)
        self.field.insert_text(text)

    def _switch(self, delta: int) -> None:
        self.tab = TABS[(TABS.index(self.tab) + delta) % len(TABS)]
        self.toolbar_focus = None
        self.strip.reset()
        self.message = None
        if self.tab == "Models" and self._models is not None:
            self._refresh_models()

    def visible_config_rows(self) -> list[ConfigRow]:
        needle = self.field.text if self.config_filtering else self.config_filter
        return visible_config_rows(self.rows, needle)

    def _config_row(self) -> ConfigRow | None:
        rows = self.visible_config_rows()
        if not rows or self.cursor < 0 or self.cursor >= len(rows):
            return None
        return rows[self.cursor]

    def _handle_config(self, key: str) -> None:
        if key in ("escape", "c-c"):
            self._close()
            return
        rows = self.visible_config_rows()
        if key == "up":
            if not rows or self.cursor <= 0:
                self._enter_toolbar()
            else:
                self.cursor = max(0, self.cursor - 1)
        elif key == "down":
            if rows:
                self.cursor = min(len(rows) - 1, self.cursor + 1)
        elif key == "enter":
            self._activate_config()

    def _activate_config(self) -> None:
        row = self._config_row()
        if row is not None:
            self._activate(row)

    def _activate(self, row: ConfigRow) -> None:
        if self.config_scope == "project" and row.key in USER_SCOPE_KEYS:
            self.message = (MUTED, USER_SCOPE_ONLY_MSG)
            return
        if row.kind == "bool":
            self.picking = 0 if bool(row.current) else 1
            self.message = None
        elif row.kind == "slider" and row.slider is not None:
            self.sliding = slider_index(row.slider, row.current)
            self.message = None
        elif row.kind == "choice" and row.choices:
            self.picking = row.choices.index(row.current) if row.current in row.choices else 0
            self.message = None
        else:
            self._reset_field(row)
            self.editing = True
            self.message = None

    def _handle_slide(self, key: str) -> None:
        row = self._config_row()
        if row is None or row.slider is None or self.sliding is None:
            self.sliding = None
            return
        spec = row.slider
        action, nxt = SliderControl(spec, self.sliding).step(key)
        if action == "cancel":
            self.sliding = None
        elif action == "move":
            self.sliding = nxt
        elif action == "confirm":
            self.sliding = None
            stop_val = spec.stops[nxt]
            if stop_val is CUSTOM_SENTINEL:
                self._reset_field(row)
                self.editing = True
                self.message = None
            elif stop_val != row.current:
                self._commit(row.key, stop_val)

    def _handle_pick(self, key: str) -> None:
        if self.picking is None:
            return
        row = self._config_row()
        if row is None:
            self.picking = None
            return
        is_bool = row.kind == "bool"
        choices: tuple[str, ...] = BOOL_LABELS if is_bool else row.choices
        if not choices:
            self.picking = None
            return
        action, nxt = OptionPicker(choices, self.picking).step(key)
        if action == "cancel":
            self.picking = None
        elif action == "move":
            self.picking = nxt
        elif action == "confirm":
            self.picking = None
            if is_bool:
                value: object = nxt == 0
                if value != bool(row.current):
                    self._commit(row.key, value)
            else:
                chosen = choices[nxt]
                if chosen != row.current:
                    self._commit(row.key, chosen)

    def _reset_field(self, row: ConfigRow) -> None:
        self._set_field(row.raw)

    def _handle_edit(self, key: str) -> None:
        if self.tab == "Constants":
            self._handle_constant_edit(key)
            return
        if self.config_filtering:
            if key in ("escape", "c-c"):
                self.editing = self.config_filtering = False
                self.config_filter = ""
                self._set_field("")
                self.cursor = 0
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")
                self._cache.clear()
            elif key == "enter":
                self.config_filter = self.field.text.strip()
                self.editing = self.config_filtering = False
                self.cursor = 0
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")
                self._cache.clear()
            return
        row = self._config_row()
        if row is None:
            self.editing = False
            return
        if key in ("escape", "c-c"):
            self.editing = False
            self._reset_field(row)
        elif key == "enter":
            value = self.field.text
            if row.secret and not value.strip():
                self.editing = False
                self._reset_field(row)
                self.message = (MUTED, f"{row.key} 沒有修改（金鑰留空視為取消）")
            elif self._commit(row.key, value):
                self.editing = False
                updated = self._config_row()
                if updated is not None:
                    self._reset_field(updated)

    def _refresh_models(self) -> None:
        refresh_models(self)

    def _node_row(self, name: str) -> ModelNodeRow | None:
        return find_node_row(self.models_snap, name)

    def _routes_dict(self) -> dict[str, str]:
        return routes_dict(self.models_snap)

    def model_rows(self) -> list[tuple[str, str]]:
        return model_rows(self.models_snap)

    def current_model_row(self) -> tuple[str, str]:
        return current_model_row(self)

    def selected_model_node(self) -> str | None:
        return selected_model_node(self)

    def move_model_to(self, kind: str, value: str) -> None:
        move_model_to(self, kind, value)

    def _bump_probe_gen(self, name: str) -> int:
        return bump_probe_gen(self, name)

    def model_status(self, name: str) -> tuple[str, str]:
        return model_status(self, name)

    def open_add_form(self) -> None:
        open_add_form(self)

    def _node_capabilities(self, name: str, cfg: object) -> tuple[ServerCapabilities, tuple[str, ...]]:
        return node_capabilities(self, name, cfg)

    def open_edit_form(self, name: str) -> None:
        open_edit_form(self, name)

    def _finish_form(self) -> None:
        finish_form(self)

    def _handle_models(self, key: str) -> None:
        handle_models_key(self, key)

    def _activate_model_row(self) -> None:
        activate_model_row(self)

    def _model_pick_options(self, kind: str) -> list[str]:
        return model_pick_options(self, kind)

    def _start_model_pick(self, kind: str, target: str) -> None:
        start_model_pick(self, kind, target)

    def _handle_model_pick(self, key: str) -> None:
        handle_model_pick(self, key)

    def _ask_delete_model_node(self, name: str | None = None) -> None:
        ask_delete_model_node(self, name)

    def _delete_model_node(self, name: str) -> None:
        delete_model_node(self, name)

    def probe_all(self) -> None:
        names = [node.name for node in self.models_snap.nodes]
        if not names:
            self.message = (MUTED, "沒有可探測的節點")
            return
        self._start_probes(names)

    def _start_probes(self, names: list[str]) -> None:
        if self._models is None or self._models.probe_node is None:
            self.message = (MUTED, "目前未設定探測函式")
            return
        items = prepare_probes(self, names)
        if not items:
            return
        loop = self._models.loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                for name, _, gen, _ in items:
                    if self._probe_gen.get(name) == gen and self.probes.get(name) is PROBING:
                        self.probes.pop(name, None)
                self.message = (MUTED, "沒有執行中的事件迴圈，無法探測")
                return
        coro = self._run_probes_concurrent(items)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            handle: asyncio.Task[None] | Future[None] = loop.create_task(coro)
        else:
            handle = asyncio.run_coroutine_threadsafe(coro, loop)
        self._probe_tasks.add(handle)
        handle.add_done_callback(self._probe_tasks.discard)

    async def _run_probes_concurrent(self, items: list[tuple[str, object, int, tuple[object, ...]]]) -> None:
        if self._models is None or self._models.probe_node is None:
            raise RuntimeError("probe_node is not configured")
        probe_fn = self._models.probe_node
        fanout = max(1, int_constant("IO_FANOUT"))
        sem = asyncio.Semaphore(fanout)

        async def _probe_one(name: str, cfg: object, gen: int, fp: tuple[object, ...]) -> None:
            if not isinstance(cfg, ModelNodeConfig):
                result: object = TypeError(f"Expected ModelNodeConfig for {name}")
            else:
                try:
                    async with sem:
                        result = await probe_fn(name, cfg)
                except asyncio.CancelledError:
                    if self._probe_gen.get(name) == gen and self.probes.get(name) is PROBING:
                        self.probes.pop(name, None)
                    raise
                except (OSError, RuntimeError, ValueError, LookupError, TypeError) as exc:
                    result = exc
            if self.closed or self._probe_gen.get(name) != gen:
                return
            cur = self._node_row(name)
            if cur is None or config_fingerprint(cur.config) != fp:
                return
            self.probes[name] = result
            if (
                isinstance(cfg, ModelNodeConfig)
                and isinstance(result, EngineProbe)
                and self._models is not None
                and self._models.apply_probe is not None
            ):
                self._models.apply_probe(name, cfg, result)
                self._refresh_models()
            self.redraw()

        await asyncio.gather(*(_probe_one(name, cfg, gen, fp) for name, cfg, gen, fp in items))

    def visible_constants(self) -> list[ConstantRow]:
        needle = self.field.text if self.filtering else self.filter
        return visible_constants(self.constant_rows, needle)

    def _constant_row(self) -> ConstantRow | None:
        rows = self.visible_constants()
        if not rows:
            return None
        self.constant_cursor = max(0, min(self.constant_cursor, len(rows) - 1))
        return rows[self.constant_cursor]

    def _handle_constants(self, key: str) -> None:
        rows = self.visible_constants()
        row = self._constant_row()
        modified = row is not None and is_constant_modified(row) and self.on_constant is not None
        if self.strip.confirm is not None and row is not None:
            if key in ("left", "right"):
                self.strip.step(RESET_STRIP_BUTTONS, -1 if key == "left" else 1, narrow=False)
            elif key == "enter":
                act, aid = self.strip.activate(RESET_STRIP_BUTTONS, narrow=False)
                if act == "confirm_ok" and aid == "reset":
                    self._commit_constant(row.name, None)
                else:
                    self.message = (MUTED, "已取消還原預設值")
            elif key in ("escape", "c-c"):
                self.strip.escape()
                self.message = (MUTED, "已取消還原預設值")
            return
        if key in ("escape", "c-c"):
            self._close()
            return
        if modified and self.strip.action_id == "reset" and row is not None:
            if key == "left":
                self.strip.action_id = None
                return
            if key == "enter":
                msg = f"確定還原 {row.name} 為預設值？"
                self.strip.enter_confirm(ConfirmSpec("reset", "確認還原", message=msg))
                self.message = (WARN, msg)
                return
        if key == "right" and modified:
            self.strip.action_id = "reset"
            return
        if key == "up":
            if not rows or self.constant_cursor <= 0:
                self._enter_toolbar()
            else:
                self.constant_cursor -= 1
                self.strip.reset()
        elif key == "down":
            if rows and self.constant_cursor < len(rows) - 1:
                self.constant_cursor += 1
                self.strip.reset()
        elif key == "enter":
            self._activate_constant()

    def _activate_constant(self) -> None:
        self._edit_constant()

    def _handle_constant_pick(self, key: str) -> None:
        if self.constant_picking is None:
            return
        action, nxt = OptionPicker(UI_SCOPE_CYCLE, self.constant_picking).step(key)
        if action == "cancel":
            self.constant_picking = None
            self.message = (MUTED, "已取消修改")
        elif action == "move":
            self.constant_picking = nxt
        elif action == "confirm":
            chosen, self.constant_picking = UI_SCOPE_CYCLE[nxt], None
            self.scope = chosen
            self.message = (MUTED, f"常數寫入範圍：{chosen}")

    def _edit_constant(self) -> None:
        row = self._constant_row()
        if row is not None and self.on_constant is not None:
            self._set_field(row.raw)
            self.editing = True
            self.message = None

    def _set_field(self, text: str) -> None:
        from prompt_toolkit.document import Document

        self.field.reset(Document(text, len(text)))

    def _handle_constant_edit(self, key: str) -> None:
        if key in ("escape", "c-c"):
            was_filtering = self.filtering
            self.editing = self.filtering = False
            if was_filtering:
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")
        elif key == "enter":
            value, was_filtering = self.field.text, self.filtering
            if was_filtering:
                self.editing = self.filtering = False
                self.filter = value.strip()
                self.constant_cursor = 0
                self.toolbar_focus = resolve_action_focus(self._toolbar_buttons(), "filter")
                self._cache.clear()
                return
            row = self._constant_row()
            if row is None:
                self.editing = False
                return
            if not value.strip():
                self.editing = False
                self.message = (MUTED, f"{row.name} 沒有修改（留空視為取消）")
            elif self._commit_constant(row.name, value):
                self.editing = False

    def _commit_constant(self, name: str, raw: str | None) -> bool:
        if self.on_constant is None:
            raise RuntimeError("on_constant callback is not configured")
        ok, msg = message_from_result(self.on_constant(name, raw, self.scope))
        self.message = msg
        if ok:
            if self._constants_fn is not None:
                self.constant_rows = self._constants_fn()
            self._cache.clear()
        return ok

    def _commit(self, key: str, value: object) -> bool:
        ok, msg = message_from_result(self.on_set(key, value, self.config_scope))
        self.message = msg
        if ok:
            self.rows = self._rows_fn()
            rows = self.visible_config_rows()
            self.cursor = max(0, min(self.cursor, len(rows) - 1)) if rows else 0
            self._cache.clear()
        return ok

    def _evict_stale_cache(self, keep_width: int) -> None:
        if any(cached_w != keep_width for _, cached_w in self._cache):
            self._cache = {k: v for k, v in self._cache.items() if k[1] == keep_width}

    def view_lines(self, tab: str, width: int) -> list[Fragments]:
        key = (tab, width)
        if key not in self._cache:
            self._evict_stale_cache(width)
            try:
                self._cache[key] = self._views[tab](width)
            except (OSError, RuntimeError, ValueError, LookupError, TypeError, AttributeError) as err:
                self._cache[key] = [[(ERROR, f"無法顯示這個分頁：{err}")]]
        return self._cache[key]

    def _llm_judges_enabled(self) -> bool | None:
        for row in self.rows:
            if row.key == "llm_judges_enabled":
                return bool(row.current)
        return None

    def render(self, width: int, height: int) -> Fragments:
        if self.tab == "Models" and self.subview == "form" and self.form is not None:
            return self.form.render(width, height)
        width, height = max(30, width), max(8, height)
        if width != self._last_width:
            self._evict_stale_cache(width - 1)
        self._last_width = width
        toast: Fragments | None = [self.message] if self.message is not None else None
        toast_h = 1 if toast is not None else 0
        toolbar_btns = self._toolbar_buttons()
        has_toolbar = bool(toolbar_btns)
        body_h = max(1, height - 3 - (1 if has_toolbar else 0) - toast_h)
        self._page = max(1, body_h - 1)
        self._view_has_more = False
        if self.tab == "Config":
            rows = self.visible_config_rows()
            if not self.config_filtering:
                self.cursor = max(0, min(self.cursor, len(rows) - 1)) if rows else 0
            body, foot, self.offsets["Config"] = render_config_section(
                all_rows=self.rows,
                rows=rows,
                cursor=self.cursor,
                offset=self.offsets["Config"],
                zone=self.zone,
                config_scope=self.config_scope,
                config_filtering=self.config_filtering,
                config_filter=self.config_filter,
                editing=self.editing,
                sliding=self.sliding,
                picking=self.picking,
                field=self.field,
                width=width,
                height=body_h,
            )
        elif self.tab == "Models":
            body, foot = self._render_models(width, body_h)
        elif self.tab == "Constants":
            body, foot, self.offsets["Constants"], self.constant_cursor = render_constants_section(
                all_rows=self.constant_rows,
                rows=self.visible_constants(),
                cursor=self.constant_cursor,
                offset=self.offsets["Constants"],
                zone=self.zone,
                scope=self.scope,
                filtering=self.filtering,
                filter_text=self.filter,
                editing=self.editing,
                has_on_constant=self.on_constant is not None,
                strip=self.strip,
                field=self.field,
                width=width,
                height=body_h,
            )
        else:
            content = self.view_lines(self.tab, width - 1)
            top = min(self.offsets[self.tab], max(0, len(content) - body_h))
            self.offsets[self.tab] = top
            body = content[top:top + body_h]
            more = len(content) - top - body_h
            self._view_has_more = more > 0
            foot = [(MUTED, f"尚有 {more} 行" if more > 0 else ("已在底端" if top else ""))]
        toolbar: Fragments | None = None
        if has_toolbar:
            toolbar_active = self.zone == "toolbar"
            if toolbar_active:
                self.toolbar_focus = resolve_action_focus(toolbar_btns, self.toolbar_focus)
            editing_id = "filter" if (self.editing and (self.config_filtering or self.filtering)) else None
            toolbar = render_toolbar_row(
                toolbar_btns,
                self.toolbar_focus if toolbar_active else None,
                width,
                active=toolbar_active,
                editing_id=editing_id,
                field=self.field if editing_id is not None else None,
            )
        tab_bar = render_settings_tab_bar(self.tab, focused=(self.zone == "tabs"), width=width)
        return render_panel_frame(tab_bar, body, width, body_h, toolbar=toolbar, footer=foot, toast=toast)

    def _render_models(self, width: int, height: int) -> tuple[list[Fragments], Fragments]:
        if self._models is None:
            return [[(MUTED, "尚未掛載模型管理")]], []
        cur_kind, cur_val = self.current_model_row()
        nodes = self.models_snap.nodes
        status_for = {node.name: self.model_status(node.name) for node in nodes}
        node_row = self._node_row(cur_val) if cur_kind == "node" else None
        probe_info = self.probes.get(cur_val) if cur_kind == "node" else None
        body, foot, self.offsets["Models"] = render_models_section(
            nodes=nodes,
            routes=self._routes_dict(),
            cur_kind=cur_kind,
            cur_val=cur_val,
            zone=self.zone,
            strip=self.strip,
            offset=self.offsets["Models"],
            width=width,
            height=height,
            status_for=status_for,
            model_picking=self.model_picking,
            pick_options=self._model_pick_options("role"),
            judges_on=self._llm_judges_enabled(),
            model_scope=self.model_scope,
            targets=self._models.targets,
            node_row=node_row,
            probe_info=probe_info,
        )
        return body, foot


_NAV_KEYS: dict[str, str] = {
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "enter": "c-m",
    "escape": "escape",
    "c-c": "c-c",
}
_NAV_SWALLOWED: tuple[str, ...] = (
    "c-i",
    "s-tab",
    "pageup",
    "pagedown",
    "home",
    "end",
    "delete",
    "c-d",
    "c-o",
    " ",
)
_EDIT_KEYS: dict[str, str] = {
    "enter": "c-m",
    "escape": "escape",
    "c-c": "c-c",
}
_EDIT_SWALLOWED: tuple[str, ...] = (
    "up",
    "down",
    "c-i",
    "s-tab",
    "pageup",
    "pagedown",
    "c-d",
    "c-o",
)


@runtime_checkable
class _BindablePanelProto(Protocol):
    @property
    def editing(self) -> bool: ...
    @property
    def closed(self) -> bool: ...
    def handle(self, key: str) -> None: ...
    def insert(self, text: str, *, pasted: bool = False) -> None: ...


def add_panel_bindings(
    kb: KeyBindings,
    get_panel: Callable[[], object],
    on_closed: Callable[[KeyPressEvent], None],
    *,
    filter: FilterOrBool = True,
    on_edit_change: Callable[[KeyPressEvent, bool], None] | None = None,
) -> None:
    """Bind strict ADR 0007 6-key D-pad navigation (plus edit-mode Buffer keys) for modal panels.

    Must be added after base bindings so modal handlers win priority; Esc stays non-eager so
    prompt_toolkit distinguishes standalone Esc from Alt+key sequences.
    """
    from prompt_toolkit.filters import Condition, to_filter
    from prompt_toolkit.keys import Keys

    def is_editing() -> bool:
        panel = get_panel()
        return isinstance(panel, _BindablePanelProto) and panel.editing

    base = to_filter(filter)
    nav = base & ~Condition(is_editing)
    edit = base & Condition(is_editing)

    def feed(event: KeyPressEvent, key: str | None = None, text: str = "", pasted: bool = False) -> None:
        panel = get_panel()
        if not isinstance(panel, _BindablePanelProto):
            return
        was_editing = panel.editing
        if key is not None:
            panel.handle(key)
        else:
            panel.insert(text, pasted=pasted)
        if on_edit_change is not None and panel.editing != was_editing:
            on_edit_change(event, panel.editing)
        if panel.closed:
            on_closed(event)

    for name, pt_key in _NAV_KEYS.items():
        kb.add(pt_key, filter=nav)(lambda event, n=name: feed(event, n))
    for pt_key in _NAV_SWALLOWED:
        kb.add(pt_key, filter=nav)(lambda event: None)

    @kb.add("<any>", filter=nav)
    def _nav_char_swallow(event: KeyPressEvent) -> None:
        return

    add_edit_bindings(kb, filter=edit)
    for pt_key in _EDIT_SWALLOWED:
        kb.add(pt_key, filter=edit)(lambda event: None)
    for name, pt_key in _EDIT_KEYS.items():
        kb.add(pt_key, filter=edit)(lambda event, n=name: feed(event, n))
    add_ignore_alt_chords(kb, filter=base)

    @kb.add(Keys.BracketedPaste, filter=edit)
    def _paste(event: KeyPressEvent) -> None:
        feed(event, text=event.data or "", pasted=True)
