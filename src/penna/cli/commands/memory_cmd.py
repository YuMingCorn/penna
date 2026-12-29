"""Slash command handler and panel wiring for inspecting and managing project memory."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.console import Group, RenderableType
from rich.text import Text

from penna.cli.commands.registry import (
    App,
    Result,
    can_prompt,
    command,
    print_all,
    short,
)
from penna.cli.panels.memory import (
    MemoryEntry,
    MemoryPanel,
    MemorySnapshot,
    MemoryStatusSummary,
)
from penna.cli.render import data_table, kv_table, section
from penna.context.memory import extract as memory_extract
from penna.context.memory.store import (
    PathTraversalError,
    delete_memory,
    file_sha256,
    rehash_store,
    validate_memory_path,
    verify_memory_hashes,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from penna.context.memory.extract import ConsolidationResult, ExtractionStatus
    from penna.context.memory.store import (
        FileMemoryStore,
        MemoryHeader,
        MemoryIntegrityReport,
    )
    from penna.context.project import ProjectContext
    from penna.model.client import ModelClient

_MEMORY_USAGE = "用法：/memory [list | status | show <檔案或名稱> | delete <檔案或名稱> | verify | rehash | consolidate]"

_MEMORY_SCOPE_LABELS = {"project": "專案記憶"}

def _parse_memory_args(rest: str) -> list[str]:
    words: list[str] = []
    for tok in rest.split():
        if tok == "--scope" or tok.startswith("--scope="):
            raise ValueError("--scope 參數已移除；Penna 僅支援單一專案範圍記憶")
        words.append(tok)
    return words

def _sort_headers_for_display(headers: Sequence[MemoryHeader]) -> list[MemoryHeader]:
    """Sort topic headers deterministically by path for display without mtime jitter."""
    return sorted(headers, key=lambda h: (h.scope, h.rel.lower(), h.rel))


def _memory_integrity_label(report: MemoryIntegrityReport) -> Text:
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

def _find_memory_targets(stores: list[FileMemoryStore], target: str, scope: str | None = None) -> list[tuple[FileMemoryStore, str, str]]:
    """在記憶 store 尋找目標，回傳 [(store, rel, name), ...]。比對相對路徑（含/不含 .md）或主題名稱。"""
    needle = target.strip().replace("\\", "/")
    low = needle.lower()
    low_md = low if low.endswith(".md") else f"{low}.md"
    chosen = [s for s in stores if scope is None or s.scope == scope]
    matches: list[tuple[FileMemoryStore, str, str]] = []
    for store in chosen:
        headers = _sort_headers_for_display(store.headers())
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

def _extraction_label(app: App) -> tuple[ExtractionStatus, str]:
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
        ("寫入權限", "唯讀" if st.read_only else "主代理自動寫入（含直接編輯 MEMORY.md；子代理一律唯讀）"),
        ("背景萃取", ext_label),
        ("外部汙染防護", "開啟（跳過含 WebFetch / WebSearch / Browser / MCP 的片段）" if st.skip_external_taint else "關閉"),
        ("萃取水位線", f"第 {st.watermark} 則訊息（每 {st.turn_batch_turns} 輪批次觸發）"),
    ]
    if st.last_boundary:
        outcome = st.last_skipped_reason or "已執行"
        rows.append(("最近一次萃取", f"{st.last_boundary}：{outcome}"))
    return rows


def _read_memory_with_digest(store: FileMemoryStore, rel: str, *, fallback_digest: str = "") -> tuple[str, str] | None:
    body = store.read(rel)
    if body is None:
        return None
    try:
        digest = file_sha256(validate_memory_path(rel, store.root))
    except (PathTraversalError, OSError):
        digest = fallback_digest
    return body, digest


def _delete_from_store(project: ProjectContext | None, store: FileMemoryStore, rel: str) -> str | None:
    try:
        delete_memory(store, rel)
    except (FileNotFoundError, ValueError, PathTraversalError, IsADirectoryError, OSError) as exc:
        return f"刪除失敗：{exc}"
    if project is not None and hasattr(project, "rescan_memories"):
        project.rescan_memories()
    return None


def _rehash_stores(stores: list[FileMemoryStore]) -> list[tuple[FileMemoryStore, int]]:
    return [(store, len(rehash_store(store))) for store in stores]


def _format_consolidate_summary(res: ConsolidationResult, header: str, unit: str = "") -> str:
    parts = [f"更新 {len(res.updated)}{unit}", f"刪除 {len(res.deleted)}{unit}"]
    if res.skipped_conflicts:
        parts.append(f"衝突略過 {len(res.skipped_conflicts)}{unit}")
    if res.skipped_unsafe:
        parts.append(f"安全攔截 {len(res.skipped_unsafe)}{unit}")
    return f"{header}{'、'.join(parts)}"


async def _run_consolidate_store(project: ProjectContext | None, proj_store: FileMemoryStore, model: ModelClient) -> ConsolidationResult:
    workspace_root = getattr(project, "workdir", None)
    res = await memory_extract.consolidate_project_store(proj_store, model, workspace_root=workspace_root)
    if not res.skipped_reason and project is not None and hasattr(project, "rescan_memories"):
        project.rescan_memories()
    return res


def _build_memory_panel(app: App, project: ProjectContext | None) -> MemoryPanel:
    import asyncio

    def _current_stores() -> list[FileMemoryStore]:
        return list(project.memory_stores) if project is not None else []

    def _find_store(scope: str) -> FileMemoryStore | None:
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
            for h in _sort_headers_for_display(store.headers()):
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
        return _read_memory_with_digest(store, entry.rel, fallback_digest="")

    def _on_delete(entry: MemoryEntry) -> tuple[bool, str]:
        if bool(getattr(app.agent.config, "memory_read_only", False)):
            return False, "目前為唯讀模式，無法刪除記憶"
        store = _find_store(entry.scope)
        if store is None:
            return False, f"找不到 {entry.scope} 記憶資料夾"
        err = _delete_from_store(project, store, entry.rel)
        if err is not None:
            return False, err
        return True, f"已刪除 {entry.rel}"

    def _on_rehash() -> tuple[bool, str]:
        if bool(getattr(app.agent.config, "memory_read_only", False)):
            return False, "目前為唯讀模式，無法重建雜湊"
        total = sum(count for _, count in _rehash_stores(_current_stores()))
        return True, f"已重建雜湊（共 {total} 個檔案）"

    async def _on_consolidate() -> tuple[bool, str]:
        if bool(getattr(app.agent.config, "memory_read_only", False)):
            return False, "目前為唯讀模式，無法執行整併"
        proj_store = _find_store("project")
        if proj_store is None:
            return False, "找不到專案記憶資料夾"
        role, node, model = memory_extract.resolve_extraction_route(app.agent.services.model_pool)
        if model is None:
            return False, "無可用的 tier1 / tier2 輔助節點"
        res = await _run_consolidate_store(project, proj_store, model)
        if res.skipped_reason:
            return False, f"未執行整併：{res.skipped_reason}"
        return True, _format_consolidate_summary(res, f"整併完成（{role} → {node}）：")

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


async def _cmd_memory_consolidate(app: App, project: ProjectContext | None, stores: list[FileMemoryStore]) -> Result:
    c = app.console
    if app.agent.config.memory_read_only:
        c.print(Text("目前模式對記憶為唯讀，無法執行整併。", style="yellow"))
        return Result(error=True)
    proj_store = next((s for s in stores if s.scope == "project"), None)
    if proj_store is None:
        c.print(Text("找不到專案記憶資料夾。", style="red"))
        return Result(error=True)
    role, node, model = memory_extract.resolve_extraction_route(app.agent.services.model_pool)
    if model is None:
        c.print(Text("目前沒有可用的 tier1 / tier2 輔助節點，無法執行專案記憶整併（請先開啟 /model 設定輔助節點）。",
                     style="yellow"), soft_wrap=True)
        return Result(error=True)
    c.print(Text(f"正在使用 {role} 路由（{node}）整併專案記憶…", style="dim"), soft_wrap=True)
    res = await _run_consolidate_store(project, proj_store, model)
    if res.skipped_reason:
        c.print(Text(f"未執行整併：{res.skipped_reason}", style="yellow"))
        return Result()
    c.print(Text(_format_consolidate_summary(res, "整併完成：", unit=" 個"), style="green"), soft_wrap=True)
    return Result()


def _cmd_memory_list(app: App, stores: list[FileMemoryStore]) -> Result:
    c = app.console
    parts = [section(c, "記憶運作狀態", kv_table(_memory_status_rows(app)))]
    for store in stores:
        label = _MEMORY_SCOPE_LABELS.get(store.scope, store.scope)
        headers = _sort_headers_for_display(store.headers())
        report = verify_memory_hashes(store)
        mod_set = {x.lower() for x in report.modified}
        untracked_set = {x.lower() for x in report.untracked}
        badge = _memory_integrity_label(report)
        sub_text = f"資料夾 {short(store.root, app.agent.scope.workdir)} · SHA-256：{badge.plain}"
        if not headers:
            body: RenderableType = Text(f"（尚無記憶主題）  SHA-256：{badge.plain}", style="dim")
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
                rows.append([title, h.type or "—", h.description or "—", st])
            body = data_table(["名稱 / 檔案", "類型", "說明", "SHA-256"], rows, align="left",
                              wrap_columns=(0, 2))
        parts.append(section(c, f"{label}（{len(headers)} 個主題）", body, subtitle=sub_text))
    print_all(app, parts)
    return Result()


def _cmd_memory_verify(app: App, stores: list[FileMemoryStore]) -> Result:
    c = app.console
    any_issue = False
    for store in stores:
        label = _MEMORY_SCOPE_LABELS.get(store.scope, store.scope)
        report = verify_memory_hashes(store)
        where = short(store.root, app.agent.scope.workdir)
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
        c.print(Text("提示：確認手動編輯無誤後，可開啟 /memory 面板重建雜湊。", style="dim"))
    return Result()


def _cmd_memory_rehash(app: App, stores: list[FileMemoryStore]) -> Result:
    c = app.console
    if bool(getattr(app.agent.config, "memory_read_only", False)):
        c.print(Text("目前模式對記憶為唯讀（未信任工作區或 -p 預設），無法重建雜湊。", style="yellow"))
        return Result(error=True)
    for store, count in _rehash_stores(stores):
        label = _MEMORY_SCOPE_LABELS.get(store.scope, store.scope)
        where = short(store.root, app.agent.scope.workdir)
        c.print(Text(f"{label}（{where}）：已更新 .hashes.json（共 {count} 個主題檔）", style="green"),
                soft_wrap=True)
    return Result()


def _cmd_memory_show_or_delete(app: App, project: ProjectContext | None, stores: list[FileMemoryStore], sub_l: str, rest: str) -> Result:
    c = app.console
    if sub_l == "delete" and bool(getattr(app.agent.config, "memory_read_only", False)):
        c.print(Text("目前模式對記憶為唯讀（未信任工作區或 -p 預設），無法刪除記憶。", style="yellow"))
        return Result(error=True)
    try:
        words = _parse_memory_args(rest)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
        return Result(error=True)
    if not words:
        c.print(Text("請指定記憶主題名稱或檔案，或直接輸入 /memory 開啟面板", style="yellow"))
        return Result(error=True)
    target = " ".join(words)
    matches = _find_memory_targets(stores, target)
    if not matches:
        c.print(Text(f"找不到記憶主題 {target!r}", style="red"))
        return Result(error=True)
    store, rel, name = matches[0]
    if sub_l == "show":
        loaded = _read_memory_with_digest(store, rel, fallback_digest="(無法計算)")
        if loaded is None:
            c.print(Text(f"無法讀取記憶檔案：{rel}", style="red"))
            return Result(error=True)
        body, digest = loaded
        meta = kv_table([
            ("檔案", rel),
            ("名稱", name),
            ("SHA-256", digest),
        ])
        c.print(section(c, f"記憶：{name}", Group(meta, Text(""), Text(body.strip()))))
        return Result()
    err = _delete_from_store(project, store, rel)
    if err is not None:
        c.print(Text(err, style="red"), soft_wrap=True)
        return Result(error=True)
    c.print(Text(f"已刪除記憶：{rel}（已更新 MEMORY.md 與 .hashes.json）", style="green"),
            soft_wrap=True)
    return Result()


@command("/memory", "",
         "檢視與管理專案記憶（含狀態診斷、SHA-256 完整性驗證、重建雜湊與專案記憶整併）", "info")
async def cmd_memory(app: App, args: str) -> Result | None:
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
        if opener is not None and can_prompt(app):
            panel = _build_memory_panel(app, p)
            if await opener(panel):
                return Result()
        sub_l = "list"

    if sub_l == "status":
        c.print(section(c, "記憶運作狀態", kv_table(_memory_status_rows(app))))
        return Result()
    if sub_l == "consolidate":
        return await _cmd_memory_consolidate(app, p, stores)
    if sub_l == "list":
        return _cmd_memory_list(app, stores)
    if sub_l == "verify":
        return _cmd_memory_verify(app, stores)
    if sub_l == "rehash":
        return _cmd_memory_rehash(app, stores)
    if sub_l in ("show", "delete"):
        return _cmd_memory_show_or_delete(app, p, stores, sub_l, rest)

    c.print(Text(f"未知子指令 {sub!r}。{_MEMORY_USAGE}", style="yellow"))
    return Result(error=True)
