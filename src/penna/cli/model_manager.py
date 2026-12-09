"""/model 的鍵盤管理面板：上面是模型節點，下面是角色分流與寫入範圍。

面板只讀快照（snapshot）、只決定要做什麼：換主模型、刪除、改分流、新增、修改時，把動作放進 result 並關閉，
呼叫端用原本的 /model 指令執行，再用同一個面板物件重新開啟（reopen）。探測（Probe）不關面板：
在事件迴圈上背景執行，結果回來時呼叫 redraw（由開面板的一方設定）重繪。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from prompt_toolkit.utils import get_cwidth

from .panel import DIM, MUTED, Fragments, fit
from .theme import current_theme

SCOPES = ("user", "project", "local")
SCOPE_ROW = "寫入範圍"
PROBING = "探測中…"
ERROR, OK, WARN = "fg:#ef4444", "fg:#22c55e", "fg:#eab308"
HINT_NODES = "↑/↓ 選節點 · Enter 換主模型 · a 新增 · e 修改 · d 刪除 · p 探測 · P 全部探測 · Tab 角色 · Esc 關閉"
HINT_ROLES = "↑/↓ 選角色 · ←/→ 換節點（立即寫入）· Tab 節點 · Esc 關閉"
HINT_SCOPE = "←/→ 換寫入範圍（刪除與角色分流寫進這一層）· Tab 節點 · Esc 關閉"


@dataclass(frozen=True)
class NodeRow:
    name: str
    provider: str
    tier: str
    model: str
    url: str
    roles: tuple[str, ...]
    status: str


@dataclass(frozen=True)
class Snapshot:
    nodes: tuple[NodeRow, ...]
    routes: tuple[tuple[str, str], ...]       # (角色, 節點)


Action = tuple[str, ...]          # ("use", 節點) ("remove", 節點) ("route", 角色, 節點) ("add",) ("edit", 節點)
Probe = Callable[[list[str]], Awaitable[dict[str, Any]]]


def probe_status(info: Any) -> str:
    return f"OK ({info.latency_ms:.0f}ms)" if info.healthy else f"ERR: {(info.error or '沒有回應')[:40]}"


def probe_detail(info: Any) -> str:
    ctx = f"{info.context_tokens:,} tokens" if info.context_tokens else "視窗未知"
    models = ", ".join(info.models[:3]) + ("…" if len(info.models) > 3 else "")
    return f"引擎 {info.dialect or '—'} · {ctx} · 可用模型 {models or '(無)'}"


class ModelManagerPanel:
    def __init__(self, snapshot: Callable[[], Snapshot], probe: Probe, loop: asyncio.AbstractEventLoop, *,
                 scope: str = "user", targets: dict[str, str] | None = None) -> None:
        from prompt_toolkit.buffer import Buffer

        self._snapshot = snapshot
        self._probe = probe
        self.loop = loop
        self.scope = scope
        self.targets = dict(targets or {})
        self.field = Buffer(multiline=False)       # 開面板的一方要它；這個面板沒有文字欄位
        self.editing = False
        self.area = "nodes"
        self.node_cursor = 0
        self.role_cursor = 0
        self.confirm: str | None = None            # 等待確認刪除的節點
        self.probes: dict[str, Any] = {}           # 節點 → 探測結果；PROBING 表示還在跑；Exception 表示探測失敗
        self.message: tuple[str, str] | None = None
        self.closed = False
        self.result: Action | None = None
        self.redraw: Callable[[], None] = lambda: None
        self._top = 0
        self.snap = snapshot()

    # ---- 狀態 ----

    def reopen(self, message: tuple[str, str] | None = None) -> None:
        self.snap = self._snapshot()
        names = {n.name for n in self.snap.nodes}
        self.probes = {k: v for k, v in self.probes.items() if k in names}   # 刪掉又加回的同名節點不帶舊結果
        self.closed, self.result, self.confirm, self.message = False, None, None, message
        self.node_cursor = min(self.node_cursor, max(0, len(self.snap.nodes) - 1))

    def node(self) -> NodeRow | None:
        return self.snap.nodes[self.node_cursor] if self.snap.nodes else None

    def role_rows(self) -> list[str]:
        return [role for role, _ in self.snap.routes] + [SCOPE_ROW]

    def _finish(self, action: Action) -> None:
        self.result, self.closed = action, True

    # ---- 按鍵 ----

    def handle(self, key: str) -> None:
        if self.confirm is not None:
            self.confirm = None
            self.message = (MUTED, "沒有刪除")
            return
        self.message = None
        if key in ("escape", "c-c", "c-d"):
            self.closed = True
        elif key in ("tab", "s-tab"):
            self.area = "roles" if self.area == "nodes" else "nodes"
        elif key in ("up", "down", "pageup", "pagedown", "home", "end"):
            self._move({"up": -1, "down": 1, "pageup": -5, "pagedown": 5, "home": -10 ** 9, "end": 10 ** 9}[key])
        elif key in ("left", "right"):
            self._adjust(-1 if key == "left" else 1)
        elif key == "enter":
            self._enter()
        elif key == "delete":
            self._ask_remove()

    def insert(self, text: str, *, pasted: bool = False) -> None:
        if pasted or not text:
            return
        if self.confirm is not None:
            name, self.confirm = self.confirm, None
            if text in ("d", "y"):
                self._finish(("remove", name))
            else:
                self.message = (MUTED, "沒有刪除")
            return
        self.message = None
        node = self.node()
        if text == "q":
            self.closed = True
        elif text == "a":
            self._finish(("add",))
        elif text == "P":
            self._start_probe([n.name for n in self.snap.nodes])
        elif self.area != "nodes" or node is None:
            if text in "edp":
                self.message = (MUTED, "先按 Tab 回到節點清單")
        elif text == "e":
            self._finish(("edit", node.name))
        elif text == "d":
            self._ask_remove()
        elif text == "p":
            self._start_probe([node.name])

    def _move(self, step: int) -> None:
        if self.area == "nodes":
            self.node_cursor = max(0, min(self.node_cursor + step, len(self.snap.nodes) - 1))
        else:
            self.role_cursor = max(0, min(self.role_cursor + step, len(self.role_rows()) - 1))

    def _enter(self) -> None:
        node = self.node()
        if self.area == "nodes" and node is not None:
            self._finish(("use", node.name))
        elif self.area == "roles":
            self.message = (MUTED, "←/→ 換這一列的值")

    def _adjust(self, delta: int) -> None:
        if self.area == "nodes":
            self.message = (MUTED, "←/→ 用在角色分流；按 Tab 過去")
            return
        row = self.role_rows()[self.role_cursor]
        if row == SCOPE_ROW:
            self.scope = SCOPES[(SCOPES.index(self.scope) + delta) % len(SCOPES)] if self.scope in SCOPES else SCOPES[0]
            return
        names = [n.name for n in self.snap.nodes]
        if len(names) < 2:
            self.message = (MUTED, "只有一個節點，沒有別的可以換")
            return
        now = dict(self.snap.routes)[row]
        target = names[(names.index(now) + delta) % len(names)] if now in names else names[0]
        self._finish(("route", row, target))

    def _ask_remove(self) -> None:
        node = self.node()
        if self.area != "nodes" or node is None:
            return
        if node.name == "default" or node.roles:
            why = "這是預設節點" if node.name == "default" else f"角色 {'、'.join(node.roles)} 正在用它"
            self.message = (WARN, f"不能刪除 {node.name}：{why}。先到角色分流把角色換到別的節點")
            return
        self.confirm = node.name
        self.message = (WARN, f"刪除節點 {node.name}（{self.scope}）？再按 d 或 y 確認，其他鍵取消")

    # ---- 探測 ----

    def _start_probe(self, names: list[str]) -> None:
        names = [n for n in names if self.probes.get(n) is not PROBING]
        if not names:
            return
        for n in names:
            self.probes[n] = PROBING
        asyncio.run_coroutine_threadsafe(self._run_probe(names), self.loop)

    async def _run_probe(self, names: list[str]) -> None:
        try:
            found = await self._probe(names)
        except Exception as e:                       # 探測失敗只顯示在那一列，不讓面板當掉
            found = {n: e for n in names}
        for n in names:
            self.probes[n] = found.get(n, LookupError("這個節點不支援探測"))
        self.snap = self._snapshot()
        self.redraw()

    def status(self, node: NodeRow) -> tuple[str, str]:
        info = self.probes.get(node.name)
        if info is None:
            return node.status, MUTED
        if info is PROBING:
            return PROBING, WARN
        if isinstance(info, Exception):
            return f"ERR: {str(info)[:40]}", ERROR
        return probe_status(info), OK if info.healthy else ERROR

    # ---- 畫面 ----

    def render(self, width: int, height: int) -> Fragments:
        width, height = max(40, width), max(10, height)
        accent = current_theme().accent
        body_h = height - 4
        target = self.targets.get(self.scope, "")
        title: Fragments = [(f"bold fg:{accent}", " 模型節點 "),
                            (DIM, f" Enter 換主模型只影響這次對話；刪除與分流寫進 {self.scope}" + (f"：{target}" if target else ""))]
        body, cursor_line = self._body(width)
        top = min(max(self._top, cursor_line - body_h + 1), max(0, cursor_line - 1))
        self._top = top = max(0, min(top, max(0, len(body) - body_h)))
        shown = body[top:top + body_h]
        shown += [[] for _ in range(body_h - len(shown))]
        out: Fragments = []
        for i, line in enumerate([title, [(DIM, "─" * width)], *shown, self._detail(width), self._hint(width)]):
            if i:
                out.append(("", "\n"))
            out.extend(line)
        return out

    def _body(self, width: int) -> tuple[list[Fragments], int]:
        accent = current_theme().accent
        nodes = self.snap.nodes
        name_w = min(24, max([get_cwidth(n.name) for n in nodes] + [4]) + 2)
        lines: list[Fragments] = [[(DIM, " 節點")]]
        cursor_line = 0
        for i, n in enumerate(nodes):
            on = self.area == "nodes" and self.node_cursor == i
            status, style = self.status(n)
            lead = "lead" in n.roles
            line: Fragments = [(f"bold fg:{accent}" if on else ("bold" if lead else ""), ("❯ " if on else "  ") + fit(n.name, name_w))]
            facts = f"{n.provider} · {n.tier} · {n.model or '(自動)'}"
            roles = ", ".join(n.roles) or "—"
            status_w = max(12, get_cwidth(status) + 1)
            rest = max(0, width - 2 - name_w - status_w - 1)
            text_w = rest * 2 // 3
            line += [("", fit(facts, text_w)), (DIM, fit(roles, rest - text_w)), ("", " "), (style, fit(status, status_w))]
            if on:
                cursor_line = len(lines)
            lines.append(line)
        if not nodes:
            lines.append([(MUTED, "  （沒有節點，按 a 新增）")])
        lines += [[], [(DIM, " 角色分流")]]
        rows = self.role_rows()
        role_w = max(get_cwidth(r) for r in rows) + 2
        for j, row in enumerate(rows):
            on = self.area == "roles" and self.role_cursor == j
            line = [(f"bold fg:{accent}" if on else "", ("❯ " if on else "  ") + fit(row, role_w))]
            if row == SCOPE_ROW:
                for s in SCOPES:
                    chosen = s == self.scope
                    line.append(((f"reverse bold fg:{accent}" if on else f"bold fg:{accent}") if chosen else MUTED, f" {s} "))
            else:
                value = dict(self.snap.routes)[row]
                line.append((f"reverse bold fg:{accent}" if on else "", f" ‹ {value} › " if on else f"   {value}   "))
            if on:
                cursor_line = len(lines)
            lines.append(line)
        return lines, cursor_line

    def _detail(self, width: int) -> Fragments:
        node = self.node()
        if self.area == "nodes" and node is not None:
            info = self.probes.get(node.name)
            text = probe_detail(info) if info is not None and info is not PROBING and not isinstance(info, Exception) \
                else f"位址 {node.url or '(官方端點)'}"
            return [(MUTED, fit(f"{node.name}：{text}", width))]
        return [(MUTED, fit("角色要用哪個節點；換了立即生效並寫進寫入範圍的設定檔", width))]

    def _hint(self, width: int) -> Fragments:
        if self.message is not None:
            style, text = self.message
            return [(style, fit(text, width))]
        if self.area == "nodes":
            hint = HINT_NODES
        else:
            hint = HINT_SCOPE if self.role_rows()[self.role_cursor] == SCOPE_ROW else HINT_ROLES
        return [(DIM, fit(hint, width))]
