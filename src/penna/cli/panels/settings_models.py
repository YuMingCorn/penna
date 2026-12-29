"""Models tab controller helpers for SettingsPanel node CRUD, routing, and forms."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol

from penna.cli.panels.common import (
    ERROR,
    MUTED,
    OK,
    PROBING,
    UI_SCOPE_CYCLE,
    WARN,
    config_fingerprint,
    probe_status,
)
from penna.cli.panels.model import (
    NodeForm,
    ProbeConfig,
    blank_node_draft,
    draft_from_node,
)
from penna.cli.panels.settings_views import (
    AUTO_ROUTE_LABEL,
    CREATE_MODEL_LABEL,
    NODE_STRIP_BUTTONS,
    UNASSIGNED,
    ConfigRow,
    ModelNodeRow,
    ModelsSnapshot,
    PanelZone,
    message_from_result,
    normalize_initial_status,
)
from penna.cli.panels.widgets import (
    ConfirmSpec,
    RowStripState,
    step_option_key,
    strip_is_narrow,
)
from penna.model.capabilities import ServerCapabilities, capabilities_for_node
from penna.model.dialect import EngineProbe
from penna.model.pool import VALID_ROLES

if TYPE_CHECKING:
    from prompt_toolkit.buffer import Buffer

    from penna.model.pool import ModelNodeConfig


class ModelsCallbacksProto(Protocol):
    targets: dict[str, str]
    loop: asyncio.AbstractEventLoop | None
    default_scope: str
    model_pool: object

    def snapshot(self) -> ModelsSnapshot: ...
    def on_save_node(self, cfg: ModelNodeConfig, scope: str, orig_name: str) -> object: ...
    def on_delete_node(self, name: str) -> object: ...
    def on_set_route(self, role: str, node_name: str, scope: str) -> object: ...
    @property
    def inspect_delete(self) -> Callable[[str], tuple[str, list[tuple[str, str]]]] | None: ...
    @property
    def probe_node(self) -> Callable[[str, object], object] | None: ...
    @property
    def apply_probe(self) -> Callable[[str, object, object], None] | None: ...
    @property
    def probe_config(self) -> ProbeConfig | None: ...


class ModelsHost(Protocol):
    models_snap: ModelsSnapshot
    model_cursor: int
    model_scope: str
    model_changes: list[str]
    subview: str
    form: NodeForm | None
    model_picking: tuple[str, str, int] | None
    probes: dict[str, object]
    rows: list[ConfigRow]
    zone: PanelZone
    toolbar_focus: str | None
    strip: RowStripState
    field: Buffer
    message: tuple[str, str] | None
    redraw: Callable[[], None]

    def get_models(self) -> ModelsCallbacksProto | None: ...
    def get_selected_node_name(self) -> str | None: ...
    def set_selected_node_name(self, name: str | None) -> None: ...
    def get_probe_gen(self, name: str) -> int: ...
    def set_probe_gen(self, name: str, value: int) -> None: ...
    def get_last_width(self) -> int: ...
    def reload_rows(self) -> list[ConfigRow]: ...
    def clear_cache(self) -> None: ...
    def close_panel(self) -> None: ...
    def enter_toolbar(self) -> None: ...
    def start_probes(self, names: list[str]) -> None: ...


def refresh_models(host: ModelsHost) -> None:
    models = host.get_models()
    if models is None:
        return
    host.models_snap = models.snapshot()
    all_rows = model_rows(host.models_snap)
    if all_rows:
        host.model_cursor = max(0, min(host.model_cursor, len(all_rows) - 1))
    names = {node.name for node in host.models_snap.nodes}
    if host.get_selected_node_name() not in names:
        host.set_selected_node_name(host.models_snap.nodes[0].name if host.models_snap.nodes else None)


def find_node_row(snap: ModelsSnapshot, name: str) -> ModelNodeRow | None:
    return next((node for node in snap.nodes if node.name == name), None)


def routes_dict(snap: ModelsSnapshot) -> dict[str, str]:
    by_role = dict(snap.routes)
    return {role: str(by_role.get(role) or "") for role in VALID_ROLES}


def model_rows(snap: ModelsSnapshot) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = [("node", node.name) for node in snap.nodes]
    out.append(("add", CREATE_MODEL_LABEL))
    out += [("role", role) for role in VALID_ROLES]
    return out


def current_model_row(host: ModelsHost) -> tuple[str, str]:
    rows = model_rows(host.models_snap)
    host.model_cursor = max(0, min(host.model_cursor, len(rows) - 1))
    return rows[host.model_cursor]


def selected_model_node(host: ModelsHost) -> str | None:
    kind, value = current_model_row(host)
    return value if kind == "node" else None


def move_model_to(host: ModelsHost, kind: str, value: str) -> None:
    rows = model_rows(host.models_snap)
    host.model_cursor = next(idx for idx, row in enumerate(rows) if row == (kind, value))
    host.zone = "body"
    host.toolbar_focus = None
    host.strip.reset()
    if kind == "node":
        host.set_selected_node_name(value)


def bump_probe_gen(host: ModelsHost, name: str) -> int:
    nxt = host.get_probe_gen(name) + 1
    host.set_probe_gen(name, nxt)
    return nxt


def model_status(host: ModelsHost, name: str) -> tuple[str, str]:
    info = host.probes.get(name)
    if info is None:
        row = find_node_row(host.models_snap, name)
        initial = normalize_initial_status(row.status if row is not None else "")
        if initial.startswith("ERR"):
            return initial, ERROR
        if initial.startswith("OK"):
            return initial, OK
        return initial, MUTED
    if info is PROBING:
        return PROBING, WARN
    if isinstance(info, Exception):
        return f"ERR {str(info)[:40]}", ERROR
    return probe_status(info), OK if getattr(info, "healthy", False) else ERROR


def node_capabilities(host: ModelsHost, name: str, cfg: object) -> tuple[ServerCapabilities, tuple[str, ...]]:
    probe = host.probes.get(name)
    if probe is PROBING or isinstance(probe, Exception):
        probe = None
    models = host.get_models()
    pool = getattr(models, "model_pool", None) if models is not None else None
    rejected: tuple[str, ...] = ()
    dialect = str(getattr(probe, "dialect", "") or getattr(cfg, "engine", "") or "generic")
    if pool is not None:
        models_map = getattr(pool, "models", None)
        live_model = models_map.get(name) if isinstance(models_map, dict) else None
        if live_model is not None:
            raw_rej = getattr(live_model, "rejected_params", ())
            if raw_rej:
                rejected = tuple(raw_rej)
            if probe is None:
                raw_probe = getattr(live_model, "last_probe", None)
                if hasattr(raw_probe, "models"):
                    probe = raw_probe
            if dialect in ("", "auto", "generic"):
                model_dialect = getattr(live_model, "dialect", None)
                d_name = getattr(model_dialect, "name", "") or (
                    model_dialect if isinstance(model_dialect, str) else ""
                )
                if d_name:
                    dialect = d_name
    caps = capabilities_for_node(
        provider=str(getattr(cfg, "provider", "") or "openai"),
        dialect=dialect,
        model_name=str(getattr(cfg, "model", "") or ""),
        probe=probe if isinstance(probe, EngineProbe) else None,
        rejected_params=rejected,
    )
    return caps, caps.probed_models


def open_add_form(host: ModelsHost) -> None:
    models = host.get_models()
    if models is None:
        return
    host.model_picking = None
    host.strip.reset()
    host.message = None
    host.form = NodeForm(
        blank_node_draft(),
        mode="add",
        existing={node.name for node in host.models_snap.nodes},
        field=host.field,
        target_scope=host.model_scope,
        targets=models.targets,
        probe_config=models.probe_config,
        loop=models.loop,
        redraw=lambda: host.redraw(),
    )
    host.subview = "form"


def open_edit_form(host: ModelsHost, name: str) -> None:
    models = host.get_models()
    if models is None:
        return
    row = find_node_row(host.models_snap, name)
    if row is None or row.config is None:
        return
    host.model_picking = None
    host.strip.reset()
    host.message = None
    owning = row.scope if row.scope in UI_SCOPE_CYCLE else host.model_scope
    caps, probed_models = node_capabilities(host, name, row.config)
    host.form = NodeForm(
        draft_from_node(row.config),
        mode="edit",
        original_name=name,
        existing={node.name for node in host.models_snap.nodes},
        field=host.field,
        target_scope=owning,
        targets=models.targets,
        probe_config=models.probe_config,
        loop=models.loop,
        redraw=lambda: host.redraw(),
        capabilities=caps,
        probed_models=probed_models,
    )
    host.subview = "form"


def finish_form(host: ModelsHost) -> None:
    form = host.form
    if form is None or not form.done:
        return
    if hasattr(form, "cancel_probe"):
        form.cancel_probe()
    host.form = None
    host.subview = "main"
    models = host.get_models()
    if form.cancelled or form.submitted is None or models is None:
        host.message = (MUTED, "已返回模型清單（未儲存表單）")
        return
    cfg = form.submitted
    target_scope = form.target_scope if getattr(form, "target_scope", "") in UI_SCOPE_CYCLE else host.model_scope
    orig_name = form.original_name if form.mode == "edit" else ""
    ok, msg = message_from_result(models.on_save_node(cfg, target_scope, orig_name))
    host.message = msg
    refresh_models(host)
    host.rows = host.reload_rows()
    host.clear_cache()
    if not ok:
        return
    action = "更新" if orig_name else "新增"
    host.model_changes.append(f"{action}模型節點 {cfg.name}（{target_scope}）")
    if orig_name and orig_name != cfg.name:
        bump_probe_gen(host, orig_name)
        host.probes.pop(orig_name, None)
    bump_probe_gen(host, cfg.name)
    host.probes.pop(cfg.name, None)
    if find_node_row(host.models_snap, cfg.name) is not None:
        move_model_to(host, "node", cfg.name)
        if models.probe_node is not None:
            host.start_probes([cfg.name])
    else:
        host.zone = "body"
        host.toolbar_focus = None
        host.strip.reset()


def model_pick_options(host: ModelsHost, kind: str) -> list[str]:
    if kind == "scope":
        return list(UI_SCOPE_CYCLE)
    return ["", *(node.name for node in host.models_snap.nodes)]


def start_model_pick(host: ModelsHost, kind: str, target: str) -> None:
    if kind == "role" and not host.models_snap.nodes:
        host.message = (MUTED, f"尚未設定模型節點，請先選擇 [ {CREATE_MODEL_LABEL} ]")
        return
    options = model_pick_options(host, kind)
    now = host.model_scope if kind == "scope" else routes_dict(host.models_snap).get(target, "")
    idx = options.index(now) if now in options else 0
    host.model_picking = (kind, target, idx)
    host.message = None


def handle_model_pick(host: ModelsHost, key: str) -> None:
    if host.model_picking is None:
        raise RuntimeError("model_picking is not active")
    kind, target, idx = host.model_picking
    options = model_pick_options(host, kind)
    action, nxt = step_option_key(len(options), idx, key)
    if action == "cancel":
        host.model_picking = None
        host.message = (MUTED, "已取消修改")
    elif action == "move":
        host.model_picking = (kind, target, nxt)
    elif action == "confirm":
        chosen = options[nxt]
        host.model_picking = None
        models = host.get_models()
        if models is not None:
            ok, msg = message_from_result(models.on_set_route(target, chosen, host.model_scope))
            host.message = msg
            if ok:
                route_target = chosen or (UNASSIGNED if target == "lead" else AUTO_ROUTE_LABEL)
                host.model_changes.append(f"更新角色分流 {target} → {route_target}（{host.model_scope}）")
            refresh_models(host)
            host.rows = host.reload_rows()
            host.clear_cache()


def ask_delete_model_node(host: ModelsHost, name: str | None = None) -> None:
    models = host.get_models()
    if models is None:
        return
    target = name if name is not None else selected_model_node(host)
    if target is None:
        host.message = (MUTED, "先移到要刪除的節點列")
        return
    row = find_node_row(host.models_snap, target)
    owning = row.scope if (row is not None and row.scope) else host.model_scope
    affected: list[tuple[str, str]] = []
    if models.inspect_delete is not None:
        inspected_scope, affected = models.inspect_delete(target)
        if inspected_scope:
            owning = inspected_scope
    else:
        routes = routes_dict(host.models_snap)
        affected = [(owning or "session", role) for role in VALID_ROLES if routes.get(role) == target]
    scope_tag = f"{owning} " if owning else ""
    if affected:
        refs = "、".join(f"{sc}:{role}" for sc, role in affected)
        extra = f"（將同時清除受影響路由：{refs}）"
    else:
        extra = ""
    msg = f"確定刪除 {scope_tag}節點 {target}{extra}？"
    host.strip.enter_confirm(ConfirmSpec("delete", "確認刪除", message=msg))
    host.message = (WARN, msg)


def delete_model_node(host: ModelsHost, name: str) -> None:
    models = host.get_models()
    if models is None:
        return
    row = find_node_row(host.models_snap, name)
    scope_label = row.scope if (row is not None and row.scope) else host.model_scope
    ok, msg = message_from_result(models.on_delete_node(name))
    host.message = msg
    if ok:
        scope_note = f"（{scope_label}）" if scope_label else ""
        host.model_changes.append(f"刪除模型節點 {name}{scope_note}")
        bump_probe_gen(host, name)
        host.probes.pop(name, None)
    refresh_models(host)
    host.rows = host.reload_rows()
    host.clear_cache()


def activate_model_row(host: ModelsHost) -> None:
    kind, value = current_model_row(host)
    if kind == "node":
        host.set_selected_node_name(value)
        open_edit_form(host, value)
    elif kind == "add":
        open_add_form(host)
    elif kind == "role":
        start_model_pick(host, kind, value)


def _handle_node_strip_key(host: ModelsHost, value: str, key: str) -> bool:
    narrow = strip_is_narrow(host.get_last_width(), NODE_STRIP_BUTTONS)
    if host.strip.confirm is not None:
        if key in ("left", "right"):
            host.strip.step(NODE_STRIP_BUTTONS, -1 if key == "left" else 1, narrow=narrow)
        elif key == "enter":
            act, aid = host.strip.activate(NODE_STRIP_BUTTONS, narrow=narrow)
            if act == "confirm_ok" and aid == "delete":
                delete_model_node(host, value)
            else:
                host.message = (MUTED, "已取消刪除")
        elif key in ("escape", "c-c"):
            host.strip.escape()
            host.message = (MUTED, "已取消刪除")
        return True
    if key in ("escape", "c-c"):
        if not host.strip.escape():
            host.close_panel()
        return True
    if key in ("left", "right"):
        host.strip.step(NODE_STRIP_BUTTONS, -1 if key == "left" else 1, narrow=narrow)
        return True
    if key == "enter":
        act, aid = host.strip.activate(NODE_STRIP_BUTTONS, narrow=narrow)
        if act == "action":
            if aid == "edit":
                host.set_selected_node_name(value)
                open_edit_form(host, value)
            elif aid == "probe":
                host.set_selected_node_name(value)
                host.start_probes([value])
            elif aid == "delete":
                host.set_selected_node_name(value)
                ask_delete_model_node(host, value)
        return True
    return False


def handle_models_key(host: ModelsHost, key: str) -> None:
    if host.get_models() is None:
        return
    rows = model_rows(host.models_snap)
    if not rows:
        return
    kind, value = current_model_row(host)
    if kind == "node":
        if _handle_node_strip_key(host, value, key):
            return
    elif key in ("escape", "c-c"):
        host.close_panel()
        return
    if key == "up":
        if host.model_cursor <= 0:
            host.enter_toolbar()
            return
        host.model_cursor -= 1
        host.strip.reset()
        nk, nv = current_model_row(host)
        if nk == "node":
            host.set_selected_node_name(nv)
    elif key == "down":
        if host.model_cursor < len(rows) - 1:
            host.model_cursor += 1
            host.strip.reset()
            nk, nv = current_model_row(host)
            if nk == "node":
                host.set_selected_node_name(nv)
    elif key == "enter":
        activate_model_row(host)


def prepare_probes(host: ModelsHost, names: list[str]) -> list[tuple[str, object, int, tuple[object, ...]]]:
    items: list[tuple[str, object, int, tuple[object, ...]]] = []
    for name in names:
        row = find_node_row(host.models_snap, name)
        if row is None:
            continue
        gen = bump_probe_gen(host, name)
        fp = config_fingerprint(row.config)
        host.probes[name] = PROBING
        items.append((name, row.config, gen, fp))
    return items
