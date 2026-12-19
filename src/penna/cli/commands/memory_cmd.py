from __future__ import annotations

import json

from dataclasses import replace
from typing import Any
from rich.console import Group
from rich.text import Text
from ...config.sources import resolve
from ...cli.render import data_table, kv_table, section

from .registry import (
    App,
    Result,
    _can_prompt,
    _print_all,
    _short,
    command,
)


_MEMORY_USAGE = "用法：/memory [list | status | show <檔案或名稱> [--scope project|user] | delete <檔案或名稱> [--scope project|user] | verify | rehash | consolidate]"

_MEMORY_SCOPE_LABELS = {"project": "專案記憶（project）", "user": "使用者記憶（user）"}

def _parse_memory_scope_args(rest: str) -> tuple[list[str], str | None]:
    words: list[str] = []
    scope: str | None = None
    it = iter(rest.split())
    for tok in it:
        if tok == "--scope":
            scope = next(it, "")
        elif tok.startswith("--scope="):
            scope = tok.split("=", 1)[1]
        else:
            words.append(tok)
    if scope is not None and scope not in ("project", "user"):
        raise ValueError(f"記憶只有 project 與 user 兩個範圍，收到 {scope!r}")
    return words, scope

def _memory_integrity_label(report: Any) -> Text:
    bits: list[str] = []
    if report.modified:
        bits.append(f"外部修改 {len(report.modified)} 個")
    if report.untracked:
        bits.append(f"未追蹤 {len(report.untracked)} 個")
    if report.missing:
        bits.append(f"遺失 {len(report.missing)} 個")
    if not bits:
        return Text("相符", style="green")
    style = "red" if (report.modified or report.missing) else "yellow"
    return Text("、".join(bits), style=style)

def _find_memory_targets(stores: list[Any], target: str, scope: str | None = None) -> list[tuple[Any, str, str]]:
    """在記憶 store 尋找目標，回傳 [(store, rel, name), ...]。比對相對路徑（含/不含 .md）或主題名稱。"""
    from ...context.memory import PathTraversalError, validate_memory_path

    needle = target.strip().replace("\\", "/")
    low = needle.lower()
    low_md = low if low.endswith(".md") else f"{low}.md"
    chosen = [s for s in stores if scope is None or s.scope == scope]
    matches: list[tuple[Any, str, str]] = []
    for store in chosen:
        headers = store.headers()
        hit = next((h for h in headers if h.rel.lower() in (low, low_md)), None)
        if hit is None:
            hit = next((h for h in headers if h.name.lower() == low), None)
        if hit is not None:
            matches.append((store, hit.rel, hit.name))
            continue
        for cand in (needle, f"{needle}.md") if not low.endswith(".md") else (needle,):
            try:
                p = validate_memory_path(cand, store.root)
            except PathTraversalError:
                continue
            if p.is_file():
                rel = p.relative_to(store.root.resolve()).as_posix() if p.is_relative_to(store.root.resolve()) else cand
                matches.append((store, rel, p.stem))
                break
    return matches

def _extraction_label(app: App) -> tuple[Any, str]:
    agent = app.agent
    st = agent.services.memory_extractor.status(
        agent.services.model_pool,
        enabled=agent.config.memory_extraction,
        read_only=agent.config.memory_read_only,
    )
    if st.read_only:
        return st, "停用（唯讀模式：未信任工作區或 -p 預設）"
    if not st.enabled:
        return st, "停用（memory_extraction=false）"
    if st.route and st.node_name:
        return st, f"啟用（路由 {st.route} → 節點 {st.node_name}）"
    return st, "待機（目前無可用 tier1 / tier2 輔助節點；不自動搶佔主對話）"


def _memory_status_rows(app: App) -> list[tuple[str, str]]:
    agent = app.agent
    recall = agent.config.effective_memory_recall()
    st, ext_label = _extraction_label(app)
    rows: list[tuple[str, str]] = [
        ("召回模式", recall),
        ("寫入權限", "唯讀" if st.read_only else "專案自動寫入／使用者需確認（子代理一律唯讀）"),
        ("背景萃取", ext_label),
        ("外部汙染防護", "開啟（跳過含 WebFetch / Browser / MCP 的片段）" if st.skip_external_taint else "關閉"),
        ("萃取水位線", f"第 {st.watermark} 則訊息（每 {st.turn_batch_turns} 輪批次觸發）"),
    ]
    if st.last_boundary:
        outcome = st.last_skipped_reason or "已執行"
        rows.append(("最近一次萃取", f"{st.last_boundary}：{outcome}"))
    return rows


def _build_memory_panel(app: App, project: Any) -> Any:
    import asyncio

    from ...context.memory import (
        PathTraversalError,
        delete_memory,
        file_sha256,
        rehash_store,
        validate_memory_path,
        verify_memory_hashes,
    )
    from ..memory_panel import MemoryEntry, MemoryPanel, MemorySnapshot, MemoryStatusSummary

    def _current_stores() -> list[Any]:
        return list(project.memory_stores) if project is not None else []

    def _find_store(scope: str) -> Any | None:
        return next((s for s in _current_stores() if s.scope == scope), None)

    def _snapshot() -> MemorySnapshot:
        agent = app.agent
        _, ext_label = _extraction_label(app)
        status = MemoryStatusSummary(
            recall=agent.config.effective_memory_recall(),
            read_only=bool(getattr(agent.config, "memory_read_only", False)),
            extraction_label=ext_label,
        )
        entries: list[MemoryEntry] = []
        missing: list[tuple[str, str]] = []
        for store in _current_stores():
            report = verify_memory_hashes(store)
            mod_set = {x.lower() for x in report.modified}
            untracked_set = {x.lower() for x in report.untracked}
            for rel in report.missing:
                missing.append((store.scope, rel))
            for h in store.headers():
                low = h.rel.lower()
                integrity = "modified" if low in mod_set else ("untracked" if low in untracked_set else "ok")
                entries.append(MemoryEntry(
                    scope=h.scope,
                    rel=h.rel,
                    name=h.name,
                    type=h.type or "",
                    description=h.description or "",
                    integrity=integrity,
                ))
        return MemorySnapshot(status=status, entries=tuple(entries), missing=tuple(missing))

    def _on_read(entry: MemoryEntry) -> tuple[str, str] | None:
        store = _find_store(entry.scope)
        if store is None:
            return None
        body = store.read(entry.rel)
        if body is None:
            return None
        try:
            digest = file_sha256(validate_memory_path(entry.rel, store.root))
        except (PathTraversalError, OSError):
            digest = ""
        return body, digest

    def _on_delete(entry: MemoryEntry) -> tuple[bool, str]:
        if bool(getattr(app.agent.config, "memory_read_only", False)):
            return False, "目前為唯讀模式，無法刪除記憶"
        store = _find_store(entry.scope)
        if store is None:
            return False, f"找不到 {entry.scope} 記憶資料夾"
        try:
            delete_memory(store, entry.rel)
        except (FileNotFoundError, ValueError, PathTraversalError, IsADirectoryError, OSError) as exc:
            return False, f"刪除失敗：{exc}"
        if hasattr(project, "rescan_memories"):
            project.rescan_memories()
        return True, f"已刪除 [{entry.scope}] {entry.rel}"

    def _on_rehash() -> tuple[bool, str]:
        if bool(getattr(app.agent.config, "memory_read_only", False)):
            return False, "目前為唯讀模式，無法重建雜湊"
        total = 0
        for store in _current_stores():
            total += len(rehash_store(store))
        return True, f"已重建雜湊（共 {total} 個檔案）"

    async def _on_consolidate() -> tuple[bool, str]:
        from ...context.memory_extract import consolidate_project_store, resolve_extraction_route

        if bool(getattr(app.agent.config, "memory_read_only", False)):
            return False, "目前為唯讀模式，無法執行整併"
        proj_store = _find_store("project")
        if proj_store is None:
            return False, "找不到專案記憶資料夾"
        role, node, model = resolve_extraction_route(app.agent.services.model_pool)
        if model is None:
            return False, "無可用的 tier1 / tier2 輔助節點"
        res = await consolidate_project_store(proj_store, model)
        if res.skipped_reason:
            return False, f"未執行整併：{res.skipped_reason}"
        if hasattr(project, "rescan_memories"):
            project.rescan_memories()
        summary = f"整併完成（{role} → {node}）：更新 {len(res.updated)}、刪除 {len(res.deleted)}"
        if res.skipped_conflicts:
            summary += f"、衝突略過 {len(res.skipped_conflicts)}"
        if res.skipped_unsafe:
            summary += f"、安全攔截 {len(res.skipped_unsafe)}"
        return True, summary

    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    return MemoryPanel(
        fetch_snapshot=_snapshot,
        on_read=_on_read,
        on_delete=_on_delete,
        on_verify=_snapshot,
        on_rehash=_on_rehash,
        on_consolidate=_on_consolidate,
        loop=loop,
    )

@command("/memory", "[list|status|show|delete|verify|rehash|consolidate]",
         "檢視與管理專案／使用者記憶（含狀態診斷、SHA-256 完整性驗證、重建雜湊與專案記憶整併）", "info")
async def cmd_memory(app: App, args: str) -> Result | None:
    from ...context.memory import (PathTraversalError, delete_memory, file_sha256, rehash_store,
                                  validate_memory_path, verify_memory_hashes)

    c = app.console
    p = app.agent.services.project
    stores = list(p.memory_stores) if p is not None else []
    if not stores:
        c.print("記憶功能目前未啟用（auto_memory=false）。")
        return Result()

    raw = args.strip()
    sub, _, rest = raw.partition(" ")
    sub_l = sub.lower() if sub else "panel"

    if sub_l == "panel" and not rest.strip():
        opener = getattr(app.input_layer, "open_panel", None)
        if opener is not None and _can_prompt(app):
            panel = _build_memory_panel(app, p)
            if await opener(panel):
                return Result()
        sub_l = "list"

    if sub_l == "status":
        c.print(section(c, "記憶運作狀態", kv_table(_memory_status_rows(app))))
        return Result()

    if sub_l == "consolidate":
        from ...context.memory_extract import consolidate_project_store, resolve_extraction_route

        if app.agent.config.memory_read_only:
            c.print(Text("目前模式對記憶為唯讀，無法執行整併。", style="yellow"))
            return Result(error=True)
        proj_store = next((s for s in stores if s.scope == "project"), None)
        if proj_store is None:
            c.print(Text("找不到專案記憶資料夾。", style="red"))
            return Result(error=True)
        role, node, model = resolve_extraction_route(app.agent.services.model_pool)
        if model is None:
            c.print(Text("目前沒有可用的 tier1 / tier2 輔助節點，無法執行專案記憶整併（請先用 /model add 或 /model tier 設定）。",
                         style="yellow"), soft_wrap=True)
            return Result(error=True)
        c.print(Text(f"正在使用 {role} 路由（{node}）整併專案記憶…", style="dim"), soft_wrap=True)
        res = await consolidate_project_store(proj_store, model)
        if res.skipped_reason:
            c.print(Text(f"未執行整併：{res.skipped_reason}", style="yellow"))
            return Result()
        if hasattr(p, "rescan_memories"):
            p.rescan_memories()
        summary = f"整併完成：更新 {len(res.updated)} 個、刪除 {len(res.deleted)} 個"
        if res.skipped_conflicts:
            summary += f"、衝突略過 {len(res.skipped_conflicts)} 個"
        if res.skipped_unsafe:
            summary += f"、安全攔截 {len(res.skipped_unsafe)} 個"
        c.print(Text(summary, style="green"), soft_wrap=True)
        return Result()

    if sub_l == "list":
        parts = [section(c, "記憶運作狀態", kv_table(_memory_status_rows(app)))]
        for store in stores:
            label = _MEMORY_SCOPE_LABELS.get(store.scope, store.scope)
            headers = store.headers()
            report = verify_memory_hashes(store)
            mod_set = {x.lower() for x in report.modified}
            untracked_set = {x.lower() for x in report.untracked}
            badge = _memory_integrity_label(report)
            sub_text = f"資料夾 {_short(store.root, app.agent.scope.workdir)} · SHA-256：{badge.plain}"
            if not headers:
                body: Any = Text(f"（尚無記憶主題）  SHA-256：{badge.plain}", style="dim")
            else:
                rows = []
                for h in headers:
                    if h.rel.lower() in mod_set:
                        st = Text("外部修改", style="red")
                    elif h.rel.lower() in untracked_set:
                        st = Text("未追蹤", style="yellow")
                    else:
                        st = Text("相符", style="green")
                    title = f"{h.name} ({h.rel})" if h.name != h.rel else h.rel
                    rows.append([h.scope, title, h.type or "—", h.description or "—", st])
                body = data_table(["範圍", "名稱 / 檔案", "類型", "說明", "SHA-256"], rows, align="left",
                                  wrap_columns=(1, 3))
            parts.append(section(c, f"{label}（{len(headers)} 個主題）", body, subtitle=sub_text))
        _print_all(app, parts)
        c.print(Text(_MEMORY_USAGE, style="dim"))
        return Result()

    if sub_l == "verify":
        any_issue = False
        for store in stores:
            label = _MEMORY_SCOPE_LABELS.get(store.scope, store.scope)
            report = verify_memory_hashes(store)
            where = _short(store.root, app.agent.scope.workdir)
            if not report.modified and not report.untracked and not report.missing:
                c.print(Text(f"{label}（{where}）：全部相符", style="green"), soft_wrap=True)
                continue
            any_issue = True
            rows: list[tuple[str, str | Text]] = []
            if report.modified:
                rows.append(("外部修改 (modified)", Text(", ".join(report.modified), style="red")))
            if report.untracked:
                rows.append(("未追蹤 (untracked)", Text(", ".join(report.untracked), style="yellow")))
            if report.missing:
                rows.append(("遺失 (missing)", Text(", ".join(report.missing), style="red")))
            c.print(section(c, f"{label}（{where}）", kv_table(rows)))
        if any_issue:
            c.print(Text("提示：確認手動編輯無誤後，可執行 /memory rehash 更新 .hashes.json。", style="dim"))
        return Result()

    if sub_l == "rehash":
        if bool(getattr(app.agent.config, "memory_read_only", False)):
            c.print(Text("目前模式對記憶為唯讀（未信任工作區或 -p 預設），無法執行 /memory rehash。", style="yellow"))
            return Result(error=True)
        for store in stores:
            label = _MEMORY_SCOPE_LABELS.get(store.scope, store.scope)
            where = _short(store.root, app.agent.scope.workdir)
            hashed = rehash_store(store)
            c.print(Text(f"{label}（{where}）：已更新 .hashes.json（共 {len(hashed)} 個主題檔）", style="green"),
                    soft_wrap=True)
        return Result()

    if sub_l in ("show", "delete"):
        if sub_l == "delete" and bool(getattr(app.agent.config, "memory_read_only", False)):
            c.print(Text("目前模式對記憶為唯讀（未信任工作區或 -p 預設），無法執行 /memory delete。", style="yellow"))
            return Result(error=True)
        try:
            words, scope = _parse_memory_scope_args(rest)
        except ValueError as e:
            c.print(Text(str(e), style="red"))
            return Result(error=True)
        if not words:
            c.print(Text(_MEMORY_USAGE, style="yellow"))
            return Result(error=True)
        target = " ".join(words)
        matches = _find_memory_targets(stores, target, scope=scope)
        if not matches:
            c.print(Text(f"找不到記憶主題 {target!r}（用 /memory list 查看現有主題）", style="red"))
            return Result(error=True)
        if sub_l == "delete" and len(matches) > 1 and scope is None:
            scopes_found = "、".join(m[0].scope for m in matches)
            c.print(Text(f"在多個範圍（{scopes_found}）都找到 {target!r}；請加上 --scope project 或 --scope user 指定要刪除哪一份。",
                         style="yellow"), soft_wrap=True)
            return Result(error=True)
        store, rel, name = matches[0]
        if sub_l == "show":
            body = store.read(rel)
            if body is None:
                c.print(Text(f"無法讀取記憶檔案：{rel}", style="red"))
                return Result(error=True)
            try:
                digest = file_sha256(validate_memory_path(rel, store.root))
            except (PathTraversalError, OSError):
                digest = "(無法計算)"
            meta = kv_table([
                ("範圍", store.scope),
                ("檔案", rel),
                ("名稱", name),
                ("SHA-256", digest),
            ])
            c.print(section(c, f"記憶：{name}", Group(meta, Text(""), Text(body.strip()))))
            return Result()
        try:
            delete_memory(store, rel)
        except (FileNotFoundError, ValueError, PathTraversalError, IsADirectoryError, OSError) as e:
            c.print(Text(f"刪除失敗：{e}", style="red"), soft_wrap=True)
            return Result(error=True)
        if hasattr(p, "rescan_memories"):
            p.rescan_memories()
        c.print(Text(f"已刪除 {store.scope} 記憶：{rel}（已同步 MEMORY.md 與 .hashes.json）", style="green"),
                soft_wrap=True)
        return Result()

    c.print(Text(f"未知子指令 {sub!r}。{_MEMORY_USAGE}", style="yellow"))
    return Result(error=True)
