"""/model 的單一面板草稿編輯器：在同一個面板內管理節點、角色分流、範圍、即時探測與內嵌新增／編輯表單。

所有操作（↑/↓/←/→ 切換角色分流、新增、編輯、刪除）只改記憶體裡的草稿狀態，絕不中途關掉再重開面板，
也不在中途寫入磁碟或觸發網路探測。只有在按 Ctrl+S 或選取 [確認儲存] 時才關閉面板並回傳
ModelDraftChanges，交給呼叫端一次原子套用。按 Esc/q 時若有未儲存變更會先內嵌確認。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from prompt_toolkit.utils import get_cwidth

from ..context.config import LOCAL_PROVIDER, mask_url_password
from ..model.pool import VALID_ROLES, ModelNodeConfig
from .model_panel import (NodeForm, blank_node_draft, draft_from_node)
from .panel import DIM, MUTED, NAV_CHAR_KEYS, PICK_CHAR_KEYS, Fragments, clip, fit
from .theme import current_theme

SCOPES = ("user", "project", "local")
SCOPE_ROW = "寫入範圍"
SAVE_ROW = "[確認儲存]"
UNASSIGNED = "未指派"
UNPROBED = "未探測"
PROBING = "探測中…"
DIRTY_BADGE = "* 未儲存變更"
ERROR, OK, WARN = "fg:#ef4444", "fg:#22c55e", "fg:#eab308"

HINT_NODES = "↑/↓/j/k 移動 · a 新增 · e/Enter 編輯 · d 刪除 · p 探測 · P 全部探測 · u 範圍 · Ctrl+S 儲存 · Esc/q 關閉"
HINT_ROLES = "↑/↓/j/k 移動 · Enter 進入選取 · a 新增 · u 範圍 · Ctrl+S 儲存 · Esc/q 關閉"
HINT_SCOPE = "Enter 或 u 進入範圍選取 · Ctrl+S 儲存 · Esc/q 關閉"
HINT_PICK = "←/→ 或 h/l 選擇 · Enter 確認並退出 · Esc/q 取消"
HINT_SAVE = "Enter 或 Ctrl+S 確認儲存變更 · Esc/q 關閉"
DISCARD_PROMPT = "有未儲存變更，按 y 放棄，按 n 或 Esc 繼續編輯"


@dataclass(frozen=True)
class NodeRow:
    name: str
    provider: str
    tier: str
    model: str
    url: str
    roles: tuple[str, ...]
    status: str = ""
    config: Any = None


@dataclass(frozen=True)
class Snapshot:
    nodes: tuple[NodeRow, ...]
    routes: tuple[tuple[str, str], ...]       # (角色, 節點名稱或空字串)


@dataclass(frozen=True)
class ModelDraftChanges:
    """使用者按 Ctrl+S 或 [確認儲存] 後回傳的原子變更摘要，供呼叫端一次套用至模型池與設定檔。"""
    nodes: dict[str, ModelNodeConfig]
    added: tuple[str, ...]
    updated: tuple[str, ...]
    deleted: tuple[str, ...]
    routes: dict[str, str]                    # role -> node_name（空字串＝未指派）
    scope: str


Probe = Callable[[list[str]], Awaitable[dict[str, Any]]]
ProbeConfig = Callable[[ModelNodeConfig], Awaitable[Any]]


def probe_status(info: Any) -> str:
    """把探測結果格式化為狀態文字：永遠不顯示假的 OK (0ms)。"""
    if info is None:
        return UNPROBED
    if getattr(info, "healthy", False):
        latency = getattr(info, "latency_ms", None)
        if isinstance(latency, (int, float)) and latency > 0:
            ms = int(round(latency))
            return "OK (<1ms)" if ms < 1 else f"OK ({ms}ms)"
        return "OK"
    reason = str(getattr(info, "error", "") or "沒有回應").strip()[:40]
    return f"ERR {reason}"


def probe_detail(info: Any) -> str:
    ctx = f"{info.context_tokens:,} tokens" if getattr(info, "context_tokens", 0) else "視窗未知"
    raw_models = getattr(info, "models", None) or ()
    models = ", ".join(raw_models[:3]) + ("…" if len(raw_models) > 3 else "")
    return f"引擎 {getattr(info, 'dialect', '') or '—'} · {ctx} · 可用模型 {models or '(無)'}"


def _node_config_from_row(row: NodeRow) -> ModelNodeConfig:
    if isinstance(row.config, ModelNodeConfig):
        return row.config
    return ModelNodeConfig(
        name=row.name,
        provider=row.provider or LOCAL_PROVIDER,
        tier=row.tier or "primary",
        model=row.model or "",
        base_url=row.url or "",
    )


def _normalize_initial_status(raw: str) -> str:
    text = (raw or "").strip()
    low = text.lower()
    if not text or text in ("正常", "ok", "OK") or "0ms" in low:
        return UNPROBED
    return text


def _normalize_routes(raw_routes: tuple[tuple[str, str], ...], valid_names: set[str]) -> dict[str, str]:
    by_role = dict(raw_routes)
    routes: dict[str, str] = {}
    for role in VALID_ROLES:
        assigned = (by_role.get(role) or "").strip()
        routes[role] = assigned if assigned in valid_names else ""
    return routes


class ModelManagerPanel:
    """單一面板的 /model 草稿編輯器（主清單與內嵌新增／編輯表單共用同一個面板與欄位）。"""

    def __init__(
        self,
        snapshot: Callable[[], Snapshot],
        probe: Probe | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        *,
        scope: str = "user",
        targets: dict[str, str] | None = None,
        probe_config: ProbeConfig | None = None,
    ) -> None:
        from prompt_toolkit.buffer import Buffer

        self._snapshot = snapshot
        self._probe = probe
        self._probe_config = probe_config
        self.loop = loop
        self.scope = scope if scope in SCOPES else SCOPES[0]
        self.targets = dict(targets or {})
        self.field = Buffer(multiline=False)
        self.redraw: Callable[[], None] = lambda: None

        self.subview = "main"                       # "main" | "form"
        self.form: NodeForm | None = None
        self.picking: tuple[str, str, int] | None = None  # ("role" | "scope", key, candidate_idx)
        self.confirm: tuple[str, str] | None = None # ("delete", node_name) | ("discard", "")
        self.probes: dict[str, Any] = {}            # node_name -> ProbeResult | PROBING | Exception
        self._initial_status: dict[str, str] = {}
        self.message: tuple[str, str] | None = None
        self.closed = False
        self.result: ModelDraftChanges | None = None
        self._top = 0
        self._cursor = 0
        self._probe_tasks: set[Any] = set()

        initial = snapshot()
        self._initial_nodes: dict[str, ModelNodeConfig] = {}
        for row in initial.nodes:
            self._initial_nodes[row.name] = _node_config_from_row(row)
            self._initial_status[row.name] = _normalize_initial_status(row.status)
        self._initial_routes: dict[str, str] = _normalize_routes(initial.routes, set(self._initial_nodes))

        self._draft_nodes: dict[str, ModelNodeConfig] = dict(self._initial_nodes)
        self._draft_routes: dict[str, str] = dict(self._initial_routes)

    # ---- 狀態 ----

    @property
    def editing(self) -> bool:
        return self.form is not None and self.form.editing

    @property
    def is_dirty(self) -> bool:
        return self._draft_nodes != self._initial_nodes or self._draft_routes != self._initial_routes

    @property
    def draft_nodes(self) -> dict[str, ModelNodeConfig]:
        return dict(self._draft_nodes)

    @property
    def draft_routes(self) -> dict[str, str]:
        return dict(self._draft_routes)

    @property
    def snap(self) -> Snapshot:
        """反映目前記憶體草稿的即時快照。"""
        nodes = tuple(
            NodeRow(
                name=name,
                provider=cfg.provider,
                tier=cfg.tier,
                model=cfg.model,
                url=mask_url_password(cfg.base_url),
                roles=tuple(r for r in VALID_ROLES if self._draft_routes.get(r) == name),
                status=self.status(name)[0],
                config=cfg,
            )
            for name, cfg in self._draft_nodes.items()
        )
        return Snapshot(nodes=nodes, routes=tuple((r, self._draft_routes.get(r, "")) for r in VALID_ROLES))

    def rows(self) -> list[tuple[str, str]]:
        """主畫面的所有可選列：節點列、四個角色分流列、寫入範圍列、[確認儲存]。"""
        out: list[tuple[str, str]] = [("node", name) for name in self._draft_nodes]
        out += [("role", role) for role in VALID_ROLES]
        out.append(("scope", SCOPE_ROW))
        out.append(("save", SAVE_ROW))
        return out

    def current_row(self) -> tuple[str, str]:
        all_rows = self.rows()
        self._cursor = max(0, min(self._cursor, len(all_rows) - 1))
        return all_rows[self._cursor]

    def selected_node_name(self) -> str | None:
        kind, value = self.current_row()
        return value if kind == "node" else None

    def row_index(self, kind: str, value: str) -> int:
        return next(i for i, row in enumerate(self.rows()) if row == (kind, value))

    def move_to(self, kind: str, value: str) -> None:
        self._cursor = self.row_index(kind, value)

    def build_changes(self) -> ModelDraftChanges:
        added = tuple(n for n in self._draft_nodes if n not in self._initial_nodes)
        deleted = tuple(n for n in self._initial_nodes if n not in self._draft_nodes)
        updated = tuple(
            n for n in self._draft_nodes
            if n in self._initial_nodes and self._draft_nodes[n] != self._initial_nodes[n]
        )
        return ModelDraftChanges(
            nodes=dict(self._draft_nodes),
            added=added,
            updated=updated,
            deleted=deleted,
            routes=dict(self._draft_routes),
            scope=self.scope,
        )

    def _cancel_probes(self) -> None:
        tasks = list(self._probe_tasks)
        self._probe_tasks.clear()
        for task in tasks:
            try:
                task.cancel()
            except Exception:  # noqa: BLE001
                pass

    def _close(self, result: ModelDraftChanges | None) -> None:
        self._cancel_probes()
        self.form = None
        self.subview = "main"
        self.picking = None
        self.confirm = None
        self.result = result
        self.closed = True

    def save(self) -> None:
        self._close(self.build_changes())

    # ---- 子畫面切換 ----

    def open_add_form(self) -> None:
        self.picking = None
        self.confirm = None
        self.message = None
        self.form = NodeForm(
            blank_node_draft(),
            mode="add",
            existing=set(self._draft_nodes),
            field=self.field,
        )
        self.subview = "form"

    def open_edit_form(self, name: str) -> None:
        cfg = self._draft_nodes.get(name)
        if cfg is None:
            return
        self.picking = None
        self.confirm = None
        self.message = None
        self.form = NodeForm(
            draft_from_node(cfg),
            mode="edit",
            original_name=name,
            existing=set(self._draft_nodes),
            field=self.field,
        )
        self.subview = "form"

    def _finish_form(self) -> None:
        form = self.form
        if form is None or not form.done:
            return
        self.form = None
        self.subview = "main"
        if form.cancelled or form.submitted is None:
            self.message = (MUTED, "已返回清單（未套用表單變更）")
            return
        cfg: ModelNodeConfig = form.submitted
        if form.mode == "edit" and form.original_name and form.original_name != cfg.name:
            # 原地重新命名：保留原本在清單中的順序，並把指向舊名稱的角色分流一起改指向新名稱
            rebuilt: dict[str, ModelNodeConfig] = {}
            for existing_name, existing_cfg in self._draft_nodes.items():
                if existing_name == form.original_name:
                    rebuilt[cfg.name] = cfg
                elif existing_name != cfg.name:
                    rebuilt[existing_name] = existing_cfg
            self._draft_nodes = rebuilt
            for role, target in list(self._draft_routes.items()):
                if target == form.original_name:
                    self._draft_routes[role] = cfg.name
            self.probes.pop(form.original_name, None)
            self._initial_status.pop(form.original_name, None)
        else:
            self._draft_nodes[cfg.name] = cfg
        self.probes.pop(cfg.name, None)
        self._initial_status[cfg.name] = UNPROBED
        self._cursor = self.row_index("node", cfg.name)
        action = "已更新節點草稿" if form.mode == "edit" else "已新增節點到草稿"
        self.message = (OK, f"{action}：{cfg.name}（尚未寫入磁碟，按 Ctrl+S 確認儲存）")

    # ---- 按鍵 ----

    def handle(self, key: str) -> None:
        if self.subview == "form" and self.form is not None:
            self.form.handle(key)
            if self.form.done:
                self._finish_form()
            return
        if self.confirm is not None:
            kind, _ = self.confirm
            self.confirm = None
            if kind == "discard" and key in ("c-c", "c-d"):
                self._close(None)
                return
            self.message = (MUTED, "已取消刪除" if kind == "delete" else "繼續編輯草稿")
            return
        if self.picking is not None:
            self._handle_pick(key)
            return
        self.message = None
        if key in ("escape", "c-c", "c-d"):
            self._request_close()
        elif key == "c-s":
            self.save()
        elif key in ("tab", "s-tab"):
            self._jump_section(1 if key == "tab" else -1)
        elif key in ("up", "down", "pageup", "pagedown", "home", "end"):
            step = {"up": -1, "down": 1, "pageup": -5, "pagedown": 5, "home": -10 ** 9, "end": 10 ** 9}[key]
            self._cursor = max(0, min(self._cursor + step, len(self.rows()) - 1))
        elif key in ("left", "right"):
            kind, _ = self.current_row()
            if kind in ("role", "scope"):
                self.message = (MUTED, "按 Enter 進入選取模式，再以 ←/→ 或 h/l 切換")
            else:
                self.message = (MUTED, "導覽模式下 ←/→ 不會修改設定")
        elif key == "enter":
            self._enter()
        elif key == "delete":
            self._ask_remove()

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if self.subview == "form" and self.form is not None:
            self.form.insert(text, pasted=pasted)
            if self.form.done:
                self._finish_form()
            return
        if pasted or not text:
            return
        if self.confirm is not None:
            kind, target = self.confirm
            self.confirm = None
            low = text.lower()
            if kind == "delete":
                if low == "y":
                    self._delete_node_draft(target)
                else:
                    self.message = (MUTED, "已取消刪除")
            elif kind == "discard":
                if low == "y":
                    self._close(None)
                else:
                    self.message = (MUTED, "繼續編輯草稿")
            return
        if self.picking is not None:
            if text == "q":
                self.picking = None
                self.message = (MUTED, "已取消修改")
            elif text in PICK_CHAR_KEYS:
                self._handle_pick(PICK_CHAR_KEYS[text])
            return
        self.message = None
        if text == "q":
            self._request_close()
        elif text in NAV_CHAR_KEYS:
            self.handle(NAV_CHAR_KEYS[text])
        elif text == "a":
            self.open_add_form()
        elif text == "u":
            self.move_to("scope", SCOPE_ROW)
            self._start_pick("scope", SCOPE_ROW)
        elif text == "P":
            self._start_probe(list(self._draft_nodes))
        elif text == "e":
            name = self.selected_node_name()
            if name is not None:
                self.open_edit_form(name)
            else:
                self.message = (MUTED, "先移到要編輯的節點列")
        elif text == "d":
            self._ask_remove()
        elif text == "p":
            name = self.selected_node_name()
            if name is not None:
                self._start_probe([name])
            else:
                self.message = (MUTED, "先移到要探測的節點列，或按 P 探測全部節點")
        elif text == " ":
            kind, value = self.current_row()
            if kind in ("role", "scope"):
                self._start_pick(kind, value)
            elif kind == "save":
                self.save()

    def _request_close(self) -> None:
        if self.is_dirty:
            self.confirm = ("discard", "")
            self.message = (WARN, DISCARD_PROMPT)
        else:
            self._close(None)

    def _jump_section(self, delta: int) -> None:
        all_rows = self.rows()
        cur_kind, _ = self.current_row()
        starts: list[tuple[str, int]] = []
        for idx, (kind, _) in enumerate(all_rows):
            section = "nodes" if kind == "node" else ("roles" if kind in ("role", "scope") else "save")
            if not starts or starts[-1][0] != section:
                starts.append((section, idx))
        cur_section = "nodes" if cur_kind == "node" else ("roles" if cur_kind in ("role", "scope") else "save")
        pos = next((i for i, (sec, _) in enumerate(starts) if sec == cur_section), 0)
        self._cursor = starts[(pos + delta) % len(starts)][1]

    def _pick_options(self, kind: str) -> list[str]:
        if kind == "scope":
            return list(SCOPES)
        return ["", *self._draft_nodes]

    def _start_pick(self, kind: str, value: str) -> None:
        if kind == "role" and not self._draft_nodes:
            self.message = (MUTED, "尚未新增節點，請先按 a 新增")
            return
        options = self._pick_options(kind)
        now = self.scope if kind == "scope" else self._draft_routes.get(value, "")
        idx = options.index(now) if now in options else 0
        self.picking = (kind, value, idx)
        self.message = None

    def _handle_pick(self, key: str) -> None:
        assert self.picking is not None
        kind, target, idx = self.picking
        options = self._pick_options(kind)
        if key in ("escape", "c-c", "c-d"):
            self.picking = None
            self.message = (MUTED, "已取消修改")
        elif key in ("left", "up", "s-tab"):
            self.picking = (kind, target, (idx - 1) % len(options))
        elif key in ("right", "down", "tab"):
            self.picking = (kind, target, (idx + 1) % len(options))
        elif key in ("enter", "c-s"):
            chosen = options[idx]
            self.picking = None
            if kind == "scope":
                self.scope = chosen
                self.message = (MUTED, f"寫入範圍已切換為 {chosen}")
            else:
                self._draft_routes[target] = chosen
                shown = chosen or UNASSIGNED
                self.message = (OK, f"{target} 草稿已指派為 {shown}")
            if key == "c-s":
                self.save()

    def _enter(self) -> None:
        kind, value = self.current_row()
        if kind == "node":
            self.open_edit_form(value)
        elif kind in ("role", "scope"):
            self._start_pick(kind, value)
        elif kind == "save":
            self.save()

    def _ask_remove(self) -> None:
        name = self.selected_node_name()
        if name is None:
            self.message = (MUTED, "先移到要刪除的節點列")
            return
        self.confirm = ("delete", name)
        roles = [r for r in VALID_ROLES if self._draft_routes.get(r) == name]
        extra = f"（會一併清除角色 {'、'.join(roles)} 的指派）" if roles else ""
        self.message = (WARN, f"刪除節點 {name}{extra}？按 y 確認，按 n 或 Esc 取消")

    def _delete_node_draft(self, name: str) -> None:
        if name not in self._draft_nodes:
            return
        del self._draft_nodes[name]
        self.probes.pop(name, None)
        self._initial_status.pop(name, None)
        cleared: list[str] = []
        for role in VALID_ROLES:
            if self._draft_routes.get(role) == name:
                self._draft_routes[role] = ""
                cleared.append(role)
        self._cursor = max(0, min(self._cursor, len(self.rows()) - 1))
        tail = f"（已清除角色 {'、'.join(cleared)} 的指派）" if cleared else ""
        self.message = (OK, f"已從草稿移除節點 {name}{tail}；按 Ctrl+S 確認儲存")

    # ---- 探測 ----

    def _start_probe(self, names: list[str]) -> None:
        names = [n for n in names if n in self._draft_nodes and self.probes.get(n) is not PROBING]
        if not names:
            if not self._draft_nodes:
                self.message = (MUTED, "沒有可探測的節點")
            return
        if self._probe is None and self._probe_config is None:
            self.message = (MUTED, "目前未設定探測函式")
            return
        loop = self.loop
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                self.message = (MUTED, "沒有執行中的事件迴圈，無法探測")
                return
        for n in names:
            self.probes[n] = PROBING
        configs = {n: self._draft_nodes[n] for n in names}
        coro = self._run_probe(names, configs)
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            handle: Any = loop.create_task(coro)
        else:
            handle = asyncio.run_coroutine_threadsafe(coro, loop)
        self._probe_tasks.add(handle)
        handle.add_done_callback(self._probe_tasks.discard)

    async def _run_probe(self, names: list[str], configs: dict[str, ModelNodeConfig]) -> None:
        try:
            found: dict[str, Any] = {}
            if self._probe_config is not None:
                for n in names:
                    try:
                        found[n] = await self._probe_config(configs[n])
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        found[n] = exc
            elif self._probe is not None:
                try:
                    found = await self._probe(names)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    found = {n: exc for n in names}
            if self.closed:
                return
            for n in names:
                if n not in self._draft_nodes:
                    continue
                self.probes[n] = found.get(n, LookupError("這個節點不支援探測"))
            self.redraw()
        except asyncio.CancelledError:
            for n in names:
                if self.probes.get(n) is PROBING:
                    self.probes.pop(n, None)
            raise

    def status(self, node: NodeRow | str) -> tuple[str, str]:
        name = node.name if isinstance(node, NodeRow) else node
        info = self.probes.get(name)
        if info is None:
            initial = self._initial_status.get(name, UNPROBED)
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

    # ---- 畫面 ----

    def render(self, width: int, height: int) -> Fragments:
        if self.subview == "form" and self.form is not None:
            return self.form.render(width, height)
        width, height = max(40, width), max(10, height)
        accent = current_theme().accent
        body_h = height - 4
        target = self.targets.get(self.scope, "")
        title: Fragments = [(f"bold fg:{accent}", " 模型管理 ")]
        if self.is_dirty:
            title.append((f"bold {WARN}", f" {DIRTY_BADGE} "))
        title.append((DIM, f" 寫入範圍 {self.scope}" + (f"：{target}" if target else "") + " · Ctrl+S 才寫入磁碟"))
        body, cursor_line = self._body(width)
        top = min(max(self._top, cursor_line - body_h + 1), max(0, cursor_line - 1))
        self._top = top = max(0, min(top, max(0, len(body) - body_h)))
        shown = body[top:top + body_h]
        shown += [[] for _ in range(body_h - len(shown))]
        out: Fragments = []
        for i, line in enumerate([clip(title, width), [(DIM, "─" * width)], *shown, self._detail(width), self._hint(width)]):
            if i:
                out.append(("", "\n"))
            out.extend(line)
        return out

    def _body(self, width: int) -> tuple[list[Fragments], int]:
        accent = current_theme().accent
        cur_kind, cur_val = self.current_row()
        names = list(self._draft_nodes)
        name_w = min(24, max([get_cwidth(n) for n in names] + [4]) + 2)
        lines: list[Fragments] = [[(DIM, " 節點")]]
        cursor_line = 0
        for name in names:
            cfg = self._draft_nodes[name]
            on = cur_kind == "node" and cur_val == name
            status_text, status_style = self.status(name)
            roles = tuple(r for r in VALID_ROLES if self._draft_routes.get(r) == name)
            lead = "lead" in roles
            line: Fragments = [(
                f"bold fg:{accent}" if on else ("bold" if lead else ""),
                ("❯ " if on else "  ") + fit(name, name_w),
            )]
            facts = f"{cfg.provider} · {cfg.tier} · {cfg.model or '(自動)'}"
            roles_text = ", ".join(roles) or "—"
            status_w = max(12, get_cwidth(status_text) + 1)
            rest = max(0, width - 2 - name_w - status_w - 1)
            text_w = rest * 2 // 3
            line += [
                ("", fit(facts, text_w)),
                (DIM, fit(roles_text, rest - text_w)),
                ("", " "),
                (status_style, fit(status_text, status_w)),
            ]
            if on:
                cursor_line = len(lines)
            lines.append(line)
        if not names:
            lines.append([(MUTED, "  （沒有節點，按 a 新增）")])

        lines += [[], [(DIM, " 角色分流")]]
        role_w = max(get_cwidth(r) for r in (*VALID_ROLES, SCOPE_ROW)) + 2
        for role in VALID_ROLES:
            on = cur_kind == "role" and cur_val == role
            picking_role = on and self.picking is not None and self.picking[0] == "role" and self.picking[1] == role
            if picking_role and self.picking is not None:
                opts = self._pick_options("role")
                assigned = opts[self.picking[2]] if self.picking[2] < len(opts) else ""
            else:
                assigned = self._draft_routes.get(role, "")
            shown_val = assigned if assigned else UNASSIGNED
            line = [(f"bold fg:{accent}" if on else "", ("❯ " if on else "  ") + fit(role, role_w))]
            if picking_role:
                val_style = f"reverse bold fg:{accent}"
                val_text = f" ‹ {shown_val} › "
            elif on:
                val_style = f"bold fg:{accent}" if assigned else DIM
                val_text = f"   {shown_val}   "
            else:
                val_style = "" if assigned else DIM
                val_text = f"   {shown_val}   "
            line.append((val_style, val_text))
            if on:
                cursor_line = len(lines)
            lines.append(line)

        on_scope = cur_kind == "scope"
        picking_scope = on_scope and self.picking is not None and self.picking[0] == "scope"
        active_scope = SCOPES[self.picking[2]] if picking_scope and self.picking is not None else self.scope
        scope_line: Fragments = [(f"bold fg:{accent}" if on_scope else "", ("❯ " if on_scope else "  ") + fit(SCOPE_ROW, role_w))]
        for s in SCOPES:
            chosen = s == active_scope
            style = (f"reverse bold fg:{accent}" if picking_scope else f"bold fg:{accent}") if chosen else MUTED
            scope_line.append((style, f" {s} "))
        if on_scope:
            cursor_line = len(lines)
        lines.append(scope_line)

        on_save = cur_kind == "save"
        lines.append([])
        if on_save:
            cursor_line = len(lines)
        save_label = f" {SAVE_ROW} " + (f"({DIRTY_BADGE})" if self.is_dirty else "")
        lines.append([("", "  "), (f"reverse bold fg:{accent}" if on_save else f"fg:{accent}", save_label)])
        return lines, cursor_line

    def _detail(self, width: int) -> Fragments:
        kind, value = self.current_row()
        if kind == "node" and value in self._draft_nodes:
            cfg = self._draft_nodes[value]
            info = self.probes.get(value)
            if info is not None and info is not PROBING and not isinstance(info, Exception):
                text = probe_detail(info)
            else:
                text = f"位址 {mask_url_password(cfg.base_url) or '(官方端點)'}"
            return [(MUTED, fit(f"{value}：{text}", width))]
        if kind == "role":
            return [(MUTED, fit(f"{value}：按 Enter 進入選取模式切換此角色的草稿指派（可設為 {UNASSIGNED}），按 Ctrl+S 才儲存", width))]
        if kind == "scope":
            return [(MUTED, fit("按 Enter 或 u 進入選取模式，決定 Ctrl+S 儲存時寫入的設定檔範圍（user / project / local）", width))]
        return [(MUTED, fit("按 Enter 或 Ctrl+S 一次套用所有節點與角色分流變更", width))]

    def _hint(self, width: int) -> Fragments:
        if self.message is not None:
            style, text = self.message
            return [(style, fit(text, width))]
        if self.picking is not None:
            return [(DIM, fit(HINT_PICK, width))]
        kind, _ = self.current_row()
        if kind == "node":
            hint = HINT_NODES
        elif kind == "role":
            hint = HINT_ROLES
        elif kind == "scope":
            hint = HINT_SCOPE
        else:
            hint = HINT_SAVE
        return [(DIM, fit(hint, width))]
