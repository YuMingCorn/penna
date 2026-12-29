"""Data models, display constants, and pure tab renderers for SettingsPanel."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from penna.cli.panels.common import (
    DIM,
    ERROR,
    MUTED,
    OK,
    PROBING,
    UI_SCOPE_CYCLE,
    UNPROBED,
    WARN,
    Fragments,
    clip,
    cwidth,
    fit,
    inline_field_view,
    probe_detail,
)
from penna.cli.panels.widgets import (
    ActionButton,
    OptionPicker,
    RowStripState,
    SliderControl,
    render_creation_slot,
    render_inline_strip_row,
    render_tab_bar,
)
from penna.cli.slider import SliderSpec, slider_index, slider_value_label
from penna.cli.theme import current_theme
from penna.config.primitives import mask_url_password
from penna.config.specs import CONFIG_GROUP_MAP
from penna.context.config import USER_SCOPE_KEYS
from penna.model.pool import VALID_ROLES

if TYPE_CHECKING:
    from prompt_toolkit.buffer import Buffer

    from penna.model.pool import ModelNodeConfig

TABS = ("Status", "Config", "Models", "Usage", "Stats", "Constants")
TAB_LABELS = {
    "Status": "狀態",
    "Config": "設定",
    "Models": "模型",
    "Usage": "用量",
    "Stats": "統計",
    "Constants": "常數",
}
UNASSIGNED = "未指派"
AUTO_ROUTE_LABEL = "自動 (tier1→tier2)"
MODEL_SCOPE_ROW = "寫入範圍"
READ_ONLY_USER_SCOPE = "僅 user"
USER_SCOPE_ONLY_MSG = "此項目僅能寫入 user 範圍"
CREATE_MODEL_LABEL = "+ 新增模型…"
BOOL_LABELS: tuple[str, str] = ("開啟", "關閉")
NODE_STRIP_BUTTONS: tuple[ActionButton, ...] = (
    ActionButton("edit", "編輯", primary=True),
    ActionButton("probe", "探測"),
    ActionButton("delete", "刪除", warn=True),
)
RESET_STRIP_BUTTONS: tuple[ActionButton, ...] = (
    ActionButton("reset", "還原預設", warn=True),
)
TOOLBAR_TABS: frozenset[str] = frozenset({"Models", "Config", "Constants"})
PanelZone = Literal["tabs", "toolbar", "body"]

STYLE_MAP: dict[str, str] = {
    "ok": OK,
    "green": OK,
    "warn": WARN,
    "warning": WARN,
    "yellow": WARN,
    "error": ERROR,
    "red": ERROR,
    "muted": MUTED,
    "dim": DIM,
}


@dataclass(frozen=True)
class ModelNodeRow:
    name: str
    provider: str
    tier: str
    model: str
    url: str
    roles: tuple[str, ...]
    status: str = ""
    slots: int = 1
    slot_source: str = "預設"
    scope: str = ""
    config: ModelNodeConfig | None = None


@dataclass(frozen=True)
class ModelsSnapshot:
    nodes: tuple[ModelNodeRow, ...]
    routes: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ConfigRow:
    key: str
    shown: str
    raw: str
    kind: str
    choices: tuple[str, ...] = ()
    current: object = None
    scope: str = "—"
    description: str = ""
    secret: bool = False
    hidden: str = ""
    slider: SliderSpec | None = None
    group: str = "general"
    restart_bound: bool = False
    default_shown: str = ""


@dataclass(frozen=True)
class ConstantRow:
    """One Operational Constant as the Constants tab shows it. Every text is already formatted for display."""

    name: str
    group: str
    shown: str
    raw: str
    source: str
    default: str
    bounds: str
    restart_bound: bool
    description: str
    kind: str = "int"
    error: str = ""
    hidden: str = ""
    pending: str = ""
    minimum: str = ""
    maximum: str = ""


def normalize_initial_status(raw: str) -> str:
    text = (raw or "").strip()
    low = text.lower()
    if not text or text in ("正常", "ok", "OK") or "0ms" in low:
        return UNPROBED
    return text


def message_from_result(result: object) -> tuple[bool, tuple[str, str]]:
    """Normalize `(ok, text)` or `(ok, text, level)` callback results into `(ok, (style, text))`."""
    if not isinstance(result, tuple):
        raise TypeError(f"Expected callback result tuple, got {type(result).__name__}")
    if len(result) >= 3:
        ok, text, raw_style = bool(result[0]), str(result[1]), str(result[2] or "")
        style = raw_style if raw_style.startswith("fg:") else STYLE_MAP.get(raw_style.lower(), OK if ok else ERROR)
        return ok, (style, text)
    ok, text = bool(result[0]), str(result[1])
    return ok, (OK if ok else ERROR, text)


def value_style(row: ConfigRow) -> str:
    if row.kind == "bool":
        return "fg:#22c55e" if row.current else "fg:#9ca3af"
    if row.shown == "(未設定)":
        return DIM
    return ""


def visible_config_rows(rows: list[ConfigRow], needle_raw: str) -> list[ConfigRow]:
    """Config rows matching the live filter query across key, section title/description, and description."""
    needle = needle_raw.strip().lower()
    if not needle:
        return rows
    out: list[ConfigRow] = []
    for row in rows:
        grp = CONFIG_GROUP_MAP.get(row.group)
        hay = " ".join((
            row.key,
            row.description,
            grp.title if grp is not None else row.group,
            grp.description if grp is not None else "",
        )).lower()
        if needle in hay:
            out.append(row)
    return out


def visible_constants(rows: list[ConstantRow], needle_raw: str) -> list[ConstantRow]:
    """Return constant rows matching the filter text against name and description."""
    needle = needle_raw.strip().lower()
    if not needle:
        return rows
    return [row for row in rows if needle in row.name.lower() or needle in row.description.lower()]


def is_constant_modified(row: ConstantRow) -> bool:
    return row.shown != row.default


def render_settings_tab_bar(active_tab: str, *, focused: bool, width: int) -> Fragments:
    return render_tab_bar(
        [(tab, f"{tab} {TAB_LABELS[tab]}") for tab in TABS],
        active_tab,
        prefix=" Settings ",
        short_labels={tab: tab for tab in TABS},
        width=width,
        style_mode="reverse",
        separator=("", " "),
        hide_prefix_when_narrow=True,
        focused=focused,
    )


def choice_fragments(row: ConfigRow, picking: int | None, width: int) -> Fragments:
    choices: tuple[str, ...] = BOOL_LABELS if row.kind == "bool" else row.choices
    return OptionPicker(choices, picking if picking is not None else -1).render_pills(width, picking=True)


def model_node_label_frags(
    row: ModelNodeRow,
    *,
    status_text: str,
    status_style: str,
    on: bool,
    name_w: int,
    accent: str,
) -> Fragments:
    lead = "lead" in row.roles
    scope_tag = f"[{row.scope}]" if row.scope else ""
    slot_tag = f"{row.slots}槽({row.slot_source})"
    facts = (
        f"{row.provider} · {row.tier} · {row.model or '(自動)'} · {slot_tag}"
        + (f" · {scope_tag}" if scope_tag else "")
    )
    roles_text = ", ".join(row.roles) or "—"
    return [
        (f"bold fg:{accent}" if on else ("bold" if lead else ""), fit(row.name, name_w)),
        ("", f"{facts} "),
        (DIM, f"{roles_text} "),
        (status_style, status_text),
    ]


def render_model_role_row(
    role: str,
    *,
    on: bool,
    routes: dict[str, str],
    model_picking: tuple[str, str, int] | None,
    pick_options: Sequence[str],
    role_w: int,
    width: int,
    accent: str,
) -> Fragments:
    picking_role = on and model_picking is not None and model_picking[0] == "role" and model_picking[1] == role
    if picking_role and model_picking is not None:
        assigned = pick_options[model_picking[2]] if model_picking[2] < len(pick_options) else ""
    else:
        assigned = routes.get(role, "")
    empty_label = UNASSIGNED if role == "lead" else AUTO_ROUTE_LABEL
    shown_val = assigned if assigned else empty_label
    line: Fragments = [(f"bold fg:{accent}" if on else "", ("❯ " if on else "  ") + fit(role, role_w))]
    if picking_role:
        val_style, val_text = f"reverse bold fg:{accent}", f" ‹ {shown_val} › "
    elif on:
        val_style, val_text = (f"bold fg:{accent}" if assigned else DIM), f"   {shown_val}   "
    else:
        val_style, val_text = ("" if assigned else DIM), f"   {shown_val}   "
    line.append((val_style, val_text))
    return clip(line, width)


def models_detail_footer(
    *,
    zone: PanelZone,
    cur_kind: str,
    cur_value: str,
    model_scope: str,
    targets: dict[str, str],
    node_row: ModelNodeRow | None,
    probe_info: object,
    width: int,
) -> Fragments:
    if zone == "toolbar":
        target_path = targets.get(model_scope, "")
        tail = f"：{target_path}" if target_path else ""
        return [(MUTED, fit(f"寫入範圍 {model_scope}{tail}（新增節點與角色分流的目標設定檔）", width))]
    if cur_kind == "node" and node_row is not None:
        if probe_info is not None and probe_info is not PROBING and not isinstance(probe_info, Exception):
            text = probe_detail(probe_info)
        else:
            url = mask_url_password(node_row.url) or "(官方端點)"
            scope_note = f" · 範圍 {node_row.scope}" if node_row.scope else ""
            text = f"位址 {url} · {node_row.slots} 槽（{node_row.slot_source}）{scope_note}"
        return [(MUTED, fit(f"{cur_value}：{text}", width))]
    if cur_kind == "add":
        target_path = targets.get(model_scope, "")
        tail = f"（寫入 {model_scope}：{target_path}）" if target_path else f"（寫入 {model_scope}）"
        return [(MUTED, fit(f"按 Enter 開啟空白表單新增模型節點{tail}", width))]
    if cur_kind == "role":
        if cur_value == "classifier":
            msg = f"classifier：按 Enter 選擇節點（可設為 {AUTO_ROUTE_LABEL}）；綁定不會自動開啟 llm_judges_enabled"
            return [(MUTED, fit(msg, width))]
        empty_label = UNASSIGNED if cur_value == "lead" else AUTO_ROUTE_LABEL
        return [(MUTED, fit(f"{cur_value}：按 Enter 選擇節點（可設為 {empty_label}）", width))]
    return [(MUTED, "")]


def render_models_section(
    *,
    nodes: tuple[ModelNodeRow, ...],
    routes: dict[str, str],
    cur_kind: str,
    cur_val: str,
    zone: PanelZone,
    strip: RowStripState,
    offset: int,
    width: int,
    height: int,
    status_for: dict[str, tuple[str, str]],
    model_picking: tuple[str, str, int] | None,
    pick_options: Sequence[str],
    judges_on: bool | None,
    model_scope: str,
    targets: dict[str, str],
    node_row: ModelNodeRow | None,
    probe_info: object,
) -> tuple[list[Fragments], Fragments, int]:
    accent = current_theme().accent
    role_w = max(cwidth(role) for role in VALID_ROLES) + 2
    name_w = min(20, max([cwidth(node.name) for node in nodes] + [4]) + 2)
    in_body = zone == "body"
    lines: list[Fragments] = [[("bold", " 節點")]]
    cursor_start = 0
    cursor_end = 0
    for row in nodes:
        on = in_body and cur_kind == "node" and cur_val == row.name
        st_text, st_style = status_for[row.name]
        label_frags = model_node_label_frags(
            row, status_text=st_text, status_style=st_style, on=on, name_w=name_w, accent=accent,
        )
        row_lines = render_inline_strip_row(
            label_frags, NODE_STRIP_BUTTONS, strip, width, focused=on, accent=accent,
        )
        if on:
            cursor_start = len(lines)
            cursor_end = cursor_start + len(row_lines) - 1
        lines.extend(row_lines)
    if not nodes:
        lines.append([(MUTED, "  （尚未設定模型節點）")])

    on_add = in_body and cur_kind == "add"
    if on_add:
        cursor_start = cursor_end = len(lines)
    lines.append(render_creation_slot(CREATE_MODEL_LABEL, focused=on_add, width=width, accent=accent))

    lines += [[], [("bold", " 角色分流")]]
    for role in VALID_ROLES:
        on = in_body and cur_kind == "role" and cur_val == role
        if on:
            cursor_start = cursor_end = len(lines)
        lines.append(render_model_role_row(
            role,
            on=on,
            routes=routes,
            model_picking=model_picking,
            pick_options=pick_options,
            role_w=role_w,
            width=width,
            accent=accent,
        ))
        if role == "classifier" and routes.get("classifier") and judges_on is False:
            warn_line = clip(
                [(WARN, "  ⚠ llm_judges_enabled 目前關閉，classifier 尚未生效（請至 Config 分頁開啟）")],
                width,
            )
            lines.append(warn_line)
            if on:
                cursor_end = len(lines) - 1

    top = max(offset, cursor_end - height + 1)
    top = min(top, max(0, cursor_start - 1))
    top = max(0, min(top, max(0, len(lines) - height)))
    footer = models_detail_footer(
        zone=zone,
        cur_kind=cur_kind,
        cur_value=cur_val,
        model_scope=model_scope,
        targets=targets,
        node_row=node_row,
        probe_info=probe_info,
        width=width,
    )
    return lines[top:top + height], footer, top


def config_filter_line(
    width: int,
    visible_count: int,
    total: int,
    *,
    config_filtering: bool,
    config_filter: str,
) -> Fragments:
    if config_filtering:
        filter_line: Fragments = [(MUTED, f" 篩選中（顯示 {visible_count} / {total} 項）")]
    elif config_filter:
        filter_line = [(MUTED, f" 篩選：{config_filter}（顯示 {visible_count} / {total} 項）")]
    else:
        filter_line = [(MUTED, f" 共 {total} 項")]
    return clip(filter_line, width)


def config_section_header(group_id: str, width: int) -> Fragments:
    grp = CONFIG_GROUP_MAP.get(group_id)
    title = grp.title if grp is not None else group_id
    desc = grp.description if grp is not None else ""
    prefix_title = f"── {title} "
    if desc:
        full = f"── {title} · {desc} "
        if cwidth(full) <= width:
            return [(MUTED, full + "─" * max(0, width - cwidth(full)))]
        head = f"── {title} · "
        room = width - cwidth(head) - 1
        if room >= 6:
            short_desc = fit(desc, room).rstrip()
            line = f"{head}{short_desc} "
            return clip([(MUTED, line + "─" * max(0, width - cwidth(line)))], width)
    return clip([(MUTED, prefix_title + "─" * max(0, width - cwidth(prefix_title)))], width)


def config_footer(cur: ConfigRow, *, config_scope: str, width: int) -> Fragments:
    facts: list[str] = []
    if cur.default_shown:
        facts.append(f"預設 {cur.default_shown}")
    if cur.restart_bound:
        facts.append("需重啟／下個對話生效")
    if cur.kind == "choice" and cur.choices:
        facts.append("選項 " + " / ".join(cur.choices))
    if cur.hidden:
        facts.append(f"被蓋過：{cur.hidden}")
    if config_scope == "project" and cur.key in USER_SCOPE_KEYS:
        facts.append("僅 user 範圍可修改")
    return [(MUTED, fit("　".join(facts), width))]


def config_column_layout(all_rows: list[ConfigRow], width: int) -> tuple[int, int, int, int]:
    key_w = min(24, max([cwidth(MODEL_SCOPE_ROW)] + [cwidth(row.key) for row in all_rows]) + 1)
    scope_w = min(17, max([cwidth(READ_ONLY_USER_SCOPE)] + [cwidth(row.scope) for row in all_rows]) + 1)
    mark_w = 5 if any(row.restart_bound for row in all_rows) else 0
    longest = max(
        [sum(cwidth(f" {sc} ") for sc in UI_SCOPE_CYCLE)]
        + [
            cwidth(slider_value_label(row.slider, row.current) if row.kind == "slider" and row.slider is not None else row.shown)
            for row in all_rows
        ],
    ) + 14
    value_w = max(8, min(width - key_w - scope_w - mark_w - 4, max(36, longest)))
    return key_w, value_w, scope_w, mark_w


def config_row_line(
    row: ConfigRow,
    on: bool,
    *,
    config_scope: str,
    editing: bool,
    config_filtering: bool,
    sliding: int | None,
    picking: int | None,
    field: Buffer,
    key_w: int,
    value_w: int,
    scope_w: int,
    mark_w: int,
    accent: str,
    width: int,
) -> Fragments:
    read_only = config_scope == "project" and row.key in USER_SCOPE_KEYS
    pointer = "❯ " if on else "  "
    key_style = (f"{DIM} bold" if on else DIM) if read_only else (f"bold fg:{accent}" if on else "")
    line: Fragments = [(key_style, pointer + fit(row.key, key_w))]
    shown = slider_value_label(row.slider, row.current) if row.kind == "slider" and row.slider is not None else row.shown
    if not read_only and on and editing and not config_filtering:
        line += inline_field_view(field, value_w)
    elif not read_only and on and sliding is not None and row.slider is not None:
        line += SliderControl(row.slider, sliding).render(value_w)
    elif not read_only and on and picking is not None:
        line += choice_fragments(row, picking, value_w)
    else:
        base_style = DIM if read_only else value_style(row)
        v_style = (base_style + (" bold" if on else "")).strip()
        if row.slider is not None and row.slider.show_bar:
            line += SliderControl(row.slider, slider_index(row.slider, row.current)).render(
                value_w,
                active=False,
                label_override=shown,
                style_override=v_style,
                track_width=10,
            )
        else:
            line.append((v_style, fit(shown, value_w)))
    scope_cell = READ_ONLY_USER_SCOPE if read_only else row.scope
    line.append((DIM, " " + fit(scope_cell, scope_w)))
    if mark_w:
        line.append(("fg:#eab308", fit("重啟", mark_w)) if row.restart_bound else ("", " " * mark_w))
    return clip(line, width)


def render_config_section(
    *,
    all_rows: list[ConfigRow],
    rows: list[ConfigRow],
    cursor: int,
    offset: int,
    zone: PanelZone,
    config_scope: str,
    config_filtering: bool,
    config_filter: str,
    editing: bool,
    sliding: int | None,
    picking: int | None,
    field: Buffer,
    width: int,
    height: int,
) -> tuple[list[Fragments], Fragments, int]:
    total = len(all_rows)
    accent = current_theme().accent
    in_body = zone == "body"
    key_w, value_w, scope_w, mark_w = config_column_layout(all_rows, width)
    filter_line = config_filter_line(
        width, len(rows), total, config_filtering=config_filtering, config_filter=config_filter,
    )
    if not rows:
        body: list[Fragments] = [
            filter_line,
            [(DIM, "  沒有符合篩選的設定" if total else "  沒有可調整的設定")],
        ]
        body += [[] for _ in range(max(0, height - len(body) - 1))]
        body.append([(MUTED, fit(f"寫入範圍 {config_scope}（修改設定時寫入的設定檔）", width))])
        return body, [(MUTED, fit("user 為全域設定，project 為專案共用設定", width))], offset

    entries: list[tuple[str, int]] = []
    last_group: str | None = None
    for idx, row in enumerate(rows):
        if row.group != last_group:
            entries.append(("h", idx))
            last_group = row.group
        entries.append(("r", idx))

    list_h = max(1, height - 2)
    cur_idx = max(0, min(cursor, len(rows) - 1))
    at = next(k for k, (kind, idx) in enumerate(entries) if kind == "r" and idx == cur_idx)
    at_top = at - 1 if list_h >= 2 and at > 0 and entries[at - 1][0] == "h" else at
    top = max(0, min(max(offset, at - list_h + 1), at_top))

    out: list[Fragments] = []
    for kind, idx in entries[top:top + list_h]:
        row = rows[idx]
        if kind == "h":
            out.append(config_section_header(row.group, width))
        else:
            out.append(config_row_line(
                row,
                in_body and idx == cur_idx,
                config_scope=config_scope,
                editing=editing,
                config_filtering=config_filtering,
                sliding=sliding,
                picking=picking,
                field=field,
                key_w=key_w,
                value_w=value_w,
                scope_w=scope_w,
                mark_w=mark_w,
                accent=accent,
                width=width,
            ))

    body = [filter_line] + out
    body += [[] for _ in range(max(0, list_h - len(out)))]
    if zone == "toolbar":
        body.append([(MUTED, fit(f"寫入範圍 {config_scope}（修改設定時寫入的設定檔）", width))])
        return body, [(MUTED, fit("user 為全域設定，project 為專案共用設定", width))], top
    cur = rows[cur_idx]
    body.append([(MUTED, fit(f"{cur.key}：{cur.description}", width))])
    return body, config_footer(cur, config_scope=config_scope, width=width), top


def constants_filter_line(
    width: int,
    visible_count: int,
    total: int,
    *,
    filtering: bool,
    filter_text: str,
) -> Fragments:
    if filtering:
        filter_line: Fragments = [(MUTED, f" 篩選中（{visible_count}/{total}）")]
    else:
        tail = f" 篩選：{filter_text}（{visible_count}/{total}）" if filter_text else f" 共 {total} 項"
        filter_line = [(MUTED, tail)]
    return clip(filter_line, width)


def constants_column_layout(all_rows: list[ConstantRow], width: int) -> tuple[int, int, int, int, int, bool, bool]:
    name_w0 = min(46, max(cwidth(row.name) for row in all_rows) + 1)
    val_w = min(14, max(cwidth(row.shown) for row in all_rows) + 1)
    def_w = min(15, max(cwidth(row.default) for row in all_rows) + 1)
    bounds_w = min(26, max(cwidth(row.bounds) for row in all_rows) + 1)
    src_w, mark_w = 9, 6
    show_bounds = show_default = True
    name_w = width - 2 - val_w - src_w - def_w - bounds_w - mark_w
    if name_w < 26:
        show_bounds, name_w = False, name_w + bounds_w
    if name_w < 26:
        show_default, name_w = False, name_w + def_w
    name_w = max(14, min(name_w0, name_w))
    return name_w, val_w, def_w, bounds_w, src_w, show_default, show_bounds


def constant_row_line(
    row: ConstantRow,
    on: bool,
    layout: tuple[int, int, int, int, int, bool, bool],
    *,
    editing: bool,
    filtering: bool,
    has_on_constant: bool,
    strip: RowStripState,
    field: Buffer,
    accent: str,
    width: int,
) -> Fragments:
    name_w, val_w, def_w, bounds_w, src_w, show_default, show_bounds = layout
    bad = bool(row.error)
    style = ("fg:#ef4444" if bad else "") + (" bold" if on else "")
    line: Fragments = [(accent if on else "", ("❯ " if on else "  ") + fit(row.name, name_w))]
    if on and editing and not filtering:
        line += inline_field_view(field, val_w)
    else:
        line.append((style.strip(), fit(row.shown, val_w)))
    line.append((DIM, fit(row.source, src_w)))
    if show_default:
        line.append((DIM, fit(row.default, def_w)))
    if show_bounds:
        line.append((DIM, fit(row.bounds, bounds_w)))
    marks: Fragments = []
    if row.restart_bound:
        marks.append(("fg:#eab308", "重啟"))
    if bad:
        marks.append(("fg:#ef4444", "✗" if not marks else " ✗"))
    line += marks
    if on and not editing and is_constant_modified(row) and has_on_constant:
        raw_acc = current_theme().accent
        if strip.confirm is not None:
            ok_style = f"reverse bold fg:{raw_acc}" if strip.confirm_focus == "confirm" else f"bold {WARN}"
            cancel_style = f"reverse bold fg:{raw_acc}" if strip.confirm_focus == "cancel" else f"bold fg:{raw_acc}"
            suffix: Fragments = [("", " "), (ok_style, "[確認還原]"), ("", " "), (cancel_style, "[取消]")]
        else:
            rst_style = f"reverse bold fg:{raw_acc}" if strip.action_id == "reset" else f"bold {WARN}"
            suffix = [("", " "), (rst_style, "[還原預設]")]
        suffix_w = sum(cwidth(txt) for _, txt in suffix)
        left_room = max(0, width - suffix_w)
        left_frags = clip(line, left_room)
        used = sum(cwidth(txt) for _, txt in left_frags)
        if used < left_room:
            left_frags.append(("", " " * (left_room - used)))
        return clip(left_frags + suffix, width)
    return clip(line, width)


def constants_footer(cur: ConstantRow, width: int) -> Fragments:
    facts = [f"預設 {cur.default}", f"範圍 {cur.bounds}"]
    if cur.restart_bound:
        facts.append("重啟生效的常數：新值要下次啟動才生效")
    if cur.error:
        facts.append(cur.error)
    if cur.hidden:
        facts.append(f"被蓋過：{cur.hidden}")
    if cur.pending:
        facts.append(cur.pending)
    return [(("fg:#ef4444" if cur.error else MUTED), fit("　".join(facts), width))]


def render_constants_section(
    *,
    all_rows: list[ConstantRow],
    rows: list[ConstantRow],
    cursor: int,
    offset: int,
    zone: PanelZone,
    scope: str,
    filtering: bool,
    filter_text: str,
    editing: bool,
    has_on_constant: bool,
    strip: RowStripState,
    field: Buffer,
    width: int,
    height: int,
) -> tuple[list[Fragments], Fragments, int, int]:
    """Render filter line, column header, grouped constants rows, description, and footer."""
    accent = f"bold fg:{current_theme().accent}"
    in_body = zone == "body"
    total = len(all_rows)
    filter_line = constants_filter_line(width, len(rows), total, filtering=filtering, filter_text=filter_text)
    if not rows:
        body: list[Fragments] = [filter_line, [], [(DIM, "沒有符合篩選的常數" if total else "沒有可調整的常數")]]
        body += [[] for _ in range(max(0, height - len(body) - 1))]
        body.append([(MUTED, fit(f"寫入範圍 {scope}（修改或還原常數時寫入的設定檔）", width))])
        return body, [(MUTED, fit("user 為全域設定，project 為專案共用設定", width))], offset, 0

    cur_idx = max(0, min(cursor, len(rows) - 1))
    layout = constants_column_layout(all_rows, width)
    name_w, val_w, def_w, bounds_w, src_w, show_default, show_bounds = layout
    header: Fragments = [(
        DIM,
        "  "
        + fit("名稱", name_w)
        + fit("值", val_w)
        + fit("來源", src_w)
        + (fit("預設", def_w) if show_default else "")
        + (fit("範圍", bounds_w) if show_bounds else "")
        + "標記",
    )]
    entries: list[tuple[str, int]] = []
    last: str | None = None
    for idx, row in enumerate(rows):
        if row.group != last:
            entries.append(("h", idx))
            last = row.group
        entries.append(("r", idx))
    list_h = max(1, height - 3)
    at = next(k for k, (kind, idx) in enumerate(entries) if kind == "r" and idx == cur_idx)
    at_top = at - 1 if list_h >= 2 and at > 0 and entries[at - 1][0] == "h" else at
    top = max(0, min(max(offset, at - list_h + 1), at_top))
    out: list[Fragments] = []
    for kind, idx in entries[top:top + list_h]:
        row = rows[idx]
        if kind == "h":
            out.append([(MUTED, f"── {row.group} " + "─" * max(0, width - 4 - cwidth(row.group)))])
        else:
            out.append(constant_row_line(
                row,
                in_body and idx == cur_idx,
                layout,
                editing=editing,
                filtering=filtering,
                has_on_constant=has_on_constant,
                strip=strip,
                field=field,
                accent=accent,
                width=width,
            ))
    body = [filter_line, clip(header, width)] + out
    body += [[] for _ in range(max(0, list_h - len(out)))]
    if zone == "toolbar":
        body.append([(MUTED, fit(f"寫入範圍 {scope}（修改或還原常數時寫入的設定檔）", width))])
        return body, [(MUTED, fit("user 為全域設定，project 為專案共用設定", width))], top, cur_idx
    cur = rows[cur_idx]
    body.append([(MUTED, fit(f"{cur.name}：{cur.description}", width))])
    return body, constants_footer(cur, width), top, cur_idx
