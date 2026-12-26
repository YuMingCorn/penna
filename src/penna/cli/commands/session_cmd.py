from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import shlex
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from penna.model.client import ModelClient
    from penna.model.endpoint import SlotReservation
    from penna.tools.remote import RemoteWorkspace

from rich.console import Console
from rich.markdown import Markdown
from rich.text import Text

logger = logging.getLogger(__name__)

import penna.cli.clipboard as clipboard
from penna import __version__
from penna.cli.banner import print_welcome
from penna.cli.commands.registry import (
    COMMANDS,
    GROUP_LABELS,
    GROUP_ORDER,
    HELP_TITLE,
    KEY_NOTES,
    SKILL_NOTE,
    App,
    Result,
    active_screen,
    ask,
    can_prompt,
    command,
    one_line_snippet,
    print_all,
    record_setting,
    refresh_project,
    reload_agent_defs,
    set_mode,
    settings_reload_inputs,
    short,
    sync_slash_commands,
)
from penna.cli.commands.settings_cmd import open_settings
from penna.cli.lifecycle import live_background_count
from penna.cli.pager import PagerPanel
from penna.cli.panels.btw import BtwOverlayState, format_btw_subtitle
from penna.cli.render import data_table, fmt_n, kv_table, section
from penna.cli.theme import current_theme
from penna.cli.tui_state import Choice
from penna.cli.views import (
    build_context_skill_rows,
    context_panel,
    context_parts,
    effective_window,
    project_shell_rows,
    stats_view,
    status_view,
    usage_view,
    window_fact,
)
from penna.config.defaults import int_constant
from penna.config.modes import MODES, normalize_mode
from penna.config.primitives import penna_home
from penna.config.rules import parse_rule
from penna.context.compact import content_text, estimate_text, estimate_tokens
from penna.context.config import legacy_memory_hints
from penna.context.recap import RECAP_TITLE, build_recap, pick_models
from penna.context.session import (
    Session,
    SessionControllerError,
    SessionLayout,
    delete_session_data,
    inspect_controller,
    list_session_layouts,
    resolve_session_layout,
    sessions_dir,
)
from penna.permission.engine import MODE_LABELS, mode_table
from penna.permission.trust import TrustStore, normalize_dir, scan_workspace_risks
from penna.runtime.core.compaction import compact_now
from penna.runtime.core.loop import ERROR_NOTE, INTERRUPTED_NOTE
from penna.runtime.subagent.registry import MAIN
from penna.task.worktree import WorktreeManager
from penna.tools.plan_mode import plan_file_path, write_plan_file
from penna.tools.remote import RemoteError
from penna.trace.export import export_trace
from penna.utils.attachments import (
    AttachmentError,
    ImageAttachment,
    load_file_attachment,
)
from penna.utils.events import stream_text
from penna.utils.gitroot import project_trust_root
from penna.utils.humanize import fmt_bytes
from penna.utils.remote import normalize_remote_posix
from penna.utils.shell import current_shell


def print_help(console: Console) -> None:
    from rich.table import Table

    console.print(HELP_TITLE)
    table = Table(box=None, show_header=False, pad_edge=False, padding=(0, 2, 0, 0), expand=False)
    table.add_column(no_wrap=True)
    table.add_column(overflow="fold")
    for group in sorted({c.group for c in COMMANDS}, key=lambda g: GROUP_ORDER.get(g, len(GROUP_ORDER))):
        table.add_row(Text(GROUP_LABELS.get(group, group), style=f"bold {current_theme().accent}"), "")
        for c in (c for c in COMMANDS if c.group == group):
            usage = Text("  " + c.name, style="bold")
            if c.args:
                usage.append(" " + c.args, style="dim")
            desc = Text(c.desc)
            extra = [a for a in c.aliases if a not in c.desc]
            if extra:
                desc.append("  " + " ".join(extra), style="dim")
            table.add_row(usage, desc)
    console.print(table)
    console.print(SKILL_NOTE)
    for note in KEY_NOTES:
        console.print(note)

@command("/help", "", "顯示說明", "general")
def cmd_help(app: App, args: str) -> Result | None:
    print_help(app.console)

@command("/exit", "", "離開（空白輸入框按 Ctrl-D 也行，全螢幕要連按兩次）", "general", aliases=("/quit", "/q"))
async def cmd_exit(app: App, args: str) -> Result:
    n = live_background_count(app.agent)
    if n > 0 and app.input_layer is not None and bool(getattr(app.input_layer, "is_interactive_tty", False)):
        ans = await ask(
            app.input_layer.ask_choice,
            f"尚有 {n} 個背景工作執行中，確定強制中止並離開？",
            [Choice("n", "返回對話"), Choice("y", "強制中止並離開")],
            default="n",
        )
        if ans.lower() == "y":
            return Result(exit=True)
        app.console.print(Text("已取消離開", style="dim"))
        return Result()
    return Result(exit=True)

@command("/pager", "", "以分頁器檢視超長工具輸出（預設開啟最近一次落盤的輸出檔）", "general")
async def cmd_pager(app: App, args: str) -> Result:
    target = args.strip()
    title = ""
    if target:
        path = Path(target).expanduser()
        if not path.is_absolute():
            path = app.agent.scope.workdir / path
        title = path.name
    else:
        last_spill = getattr(app.renderer, "last_spill", None)
        if not last_spill:
            app.console.print(Text("目前沒有落盤的超長工具輸出可檢視", style="dim"))
            return Result()
        title, raw_path = last_spill
        path = Path(raw_path)

    if not path.is_file():
        app.console.print(Text(f"找不到檔案：{path}", style="red"))
        return Result(error=True)

    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        app.console.print(Text(f"無法讀取檔案 {path}：{e}", style="red"))
        return Result(error=True)

    opener = getattr(app.input_layer, "open_panel", None) or getattr(active_screen(app), "open_panel", None)
    if callable(opener) and (can_prompt(app) or getattr(app, "screen", None) is not None):
        panel = PagerPanel(title or path.name, lambda: lines, lambda: f"{len(lines):,} 行 · {path}")
        panel.live = False
        panel.top = 0
        if await opener(panel):
            return Result()
    app.console.print(Text(f"檔案：{path}（共 {len(lines):,} 行）", style="dim"))
    for ln in lines:
        app.console.print(ln, soft_wrap=True)
    return Result()

@command("/select", "", "切換終端機原生滑鼠選取模式（同 F2）", "general")
def cmd_select(app: App, args: str) -> Result:
    screen = active_screen(app)
    toggle = getattr(screen, "toggle_select_mode", None)
    if not callable(toggle):
        app.console.print(Text("原生選取模式僅在全螢幕 TUI 有效", style="dim"))
        return Result()
    selecting = bool(toggle())
    msg = "已切換為原生選取模式（再執行 /select 或按 F2 恢復滑鼠捲動）" if selecting else "已恢復滑鼠捲動模式"
    app.console.print(Text(msg, style="dim"))
    return Result()

@command("/approve", "", "展開待核准的背景子代理權限請求（同 Alt+A）", "perm")
def cmd_approve(app: App, args: str) -> Result:
    screen = active_screen(app)
    opener = getattr(screen, "open_deferred_approval", None)
    if not callable(opener):
        app.console.print(Text("目前沒有待核准的背景權限請求", style="dim"))
        return Result()
    if opener():
        app.console.print(Text("已展開待核准的背景權限請求", style="dim"))
    else:
        app.console.print(Text("目前沒有待核准的背景權限請求", style="dim"))
    return Result()

@command("/usage", "", "token 用量與上下文使用率（開啟 Settings 頁的 Usage 分頁）", "info",
         aliases=("/tokens", "/cost"))
async def cmd_usage(app: App, args: str) -> Result | None:
    if not await open_settings(app, "Usage"):
        print_all(app, usage_view(app, app.console))

@command("/status", "", "目前模型、模式、上下文等狀態（開啟 Settings 頁的 Status 分頁）", "info")
async def cmd_status(app: App, args: str) -> Result | None:
    if not await open_settings(app, "Status"):
        print_all(app, status_view(app, app.console))

@command("/stats", "", "這個工作目錄所有對話的累計統計與每日活動（開啟 Settings 頁的 Stats 分頁）", "info")
async def cmd_stats(app: App, args: str) -> Result | None:
    if not await open_settings(app, "Stats"):
        print_all(app, stats_view(app, app.console))

def _session_workspace_key(app: App) -> str | None:
    key = getattr(app.agent.scope.session, "workspace_key", None)
    return key if isinstance(key, str) and key else None


def _list_sessions(workdir: Path, *, workspace_key: str | None = None) -> list[SessionLayout]:
    return list_session_layouts(sessions_dir(workdir, workspace_key=workspace_key))

@command("/sessions", "", "列出或刪除這個工作目錄的對話存檔", "session", aliases=("/ls-sessions",))
def cmd_sessions(app: App, args: str) -> Result | None:
    c = app.console
    ws_key = _session_workspace_key(app)
    d = sessions_dir(app.agent.scope.workdir, workspace_key=ws_key)
    raw = args.strip()
    if raw:
        try:
            tokens = shlex.split(raw)
        except ValueError as exc:
            c.print(Text(f"參數格式錯誤：{exc}", style="red"))
            return Result(error=True)
        if tokens[0] != "delete":
            c.print(Text("用法：/sessions 或 /sessions delete <id> [--with-traces]", style="yellow"))
            return Result(error=True)
        with_traces = False
        targets: list[str] = []
        for tok in tokens[1:]:
            if tok == "--with-traces":
                with_traces = True
            elif tok.startswith("-"):
                c.print(Text(f"不支援的選項：{tok}。用法：/sessions delete <id> [--with-traces]", style="yellow"))
                return Result(error=True)
            else:
                targets.append(tok)
        if len(targets) != 1:
            c.print(Text("用法：/sessions delete <id> [--with-traces]", style="yellow"))
            return Result(error=True)
        target_id = targets[0].removesuffix(".jsonl")
        if target_id == app.agent.scope.session.id:
            c.print(Text(f"無法刪除目前使用中的對話：{target_id}（請先 /new 或 /resume 切換到其他對話）", style="red"))
            return Result(error=True)
        layout = resolve_session_layout(d, target_id)
        if layout is None:
            c.print(Text(f"找不到對話存檔：{target_id}", style="red"))
            return Result(error=True)
        try:
            deleted = delete_session_data(d, layout.session_id, with_traces=with_traces)
        except SessionControllerError as exc:
            holder = exc.holder
            detail = holder.display_label() if holder is not None else str(exc)
            c.print(Text(f"無法刪除對話 {layout.session_id}：正由 {detail} 控制中", style="red"), soft_wrap=True)
            return Result(error=True)
        except (OSError, ValueError) as exc:
            c.print(Text(f"刪除對話 {layout.session_id} 失敗：{exc}", style="red"), soft_wrap=True)
            return Result(error=True)
        if not deleted:
            c.print(Text(f"找不到對話存檔：{layout.session_id}", style="red"))
            return Result(error=True)
        trace_note = "（已一併刪除 traces）" if with_traces else "（traces 已保留）"
        c.print(Text(f"已刪除對話存檔：{layout.session_id} {trace_note}", style="green"), soft_wrap=True)
        return Result()
    layouts = _list_sessions(app.agent.scope.workdir, workspace_key=ws_key)
    if not layouts:
        c.print("這個工作目錄還沒有對話存檔")
        return Result()
    c.print(f"對話存檔（{d}）：")
    for layout in layouts[:20]:
        p = layout.wal_path
        mark = "← 目前" if layout.session_id == app.agent.scope.session.id else ""
        st = p.stat()
        when = time.strftime("%m-%d %H:%M", time.localtime(st.st_mtime))
        size = st.st_size
        c.print(f"  {layout.session_id:<28} {when}  {size / 1024:.0f} KB  {mark}", soft_wrap=True)
    if len(layouts) > 20:
        c.print(Text(f"  … 只列最近 20 個（共 {len(layouts)} 個）", style="dim"))
    c.print(Text("輸入 /resume 可選擇並接續對話，或 /sessions delete <id> [--with-traces] 刪除", style="dim"))

def _message_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(p for p in parts if p)
    return ""

def last_assistant_text(messages: Iterable[dict[str, Any]]) -> str | None:
    """回傳對話裡最後一則非空白的助理回覆文字；沒有時回傳 None。"""
    for m in reversed(list(messages)):
        if m.get("role") != "assistant":
            continue
        body = _message_text(m.get("content")).strip()
        if body:
            return body
    return None

_FENCED_CODE_RX = re.compile(r"```[^\n`]*\n(.*?)```", re.DOTALL)

def last_assistant_code_block(messages: Iterable[dict[str, Any]]) -> str | None:
    """回傳對話裡最後一段助理回覆中的 fenced code block 內容；沒有時回傳 None。"""
    for m in reversed(list(messages)):
        if m.get("role") != "assistant":
            continue
        body = _message_text(m.get("content"))
        matches = _FENCED_CODE_RX.findall(body)
        if matches:
            return matches[-1].rstrip("\r\n")
    return None

def _truncate_replay(text: str, *, max_lines: int = 3, max_chars: int = 240) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    lines = cleaned.splitlines()
    clipped = False
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        clipped = True
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = out[: max(1, max_chars - 1)].rstrip()
        clipped = True
    return out + "…" if clipped else out

def _session_preview(path: Path) -> tuple[int, str, bool]:
    """唯讀重播對話存檔的 message／compact 紀錄，回傳 (有效訊息數, 主題摘要片段, 是否經 /clear 清空)。"""
    messages: list[dict[str, Any]] = []
    had_messages = False
    was_cleared = False
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0, "", False
    for line in raw_lines:
        if '"message"' not in line and '"compact"' not in line and '"rewind"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        kind = rec.get("kind")
        if kind == "message" and isinstance(rec.get("message"), dict):
            messages.append(rec["message"])
            had_messages = True
        elif kind == "compact":
            new_msgs = list(rec.get("messages") or [])
            if not new_msgs and (messages or had_messages):
                was_cleared = True
            elif new_msgs:
                was_cleared = False
            messages = new_msgs
        elif kind == "rewind":
            messages = list(rec.get("messages") or [])
            was_cleared = False
    snippet = ""
    for role in ("user", "assistant"):
        for m in messages:
            if m.get("role") == role:
                txt = _message_text(m.get("content")).strip()
                if txt:
                    snippet = one_line_snippet(txt, 48)
                    break
        if snippet:
            break
    return len(messages), snippet, (was_cleared or (len(messages) == 0 and had_messages))

def _recent_replay_messages(messages: list[dict[str, Any]], max_turns: int = 4) -> tuple[list[tuple[str, str]], int]:
    """取出最近 max_turns 輪的 user／assistant 文字訊息，回傳 (清單, 前面略過的訊息數)。"""
    items: list[tuple[str, str]] = []
    for m in messages:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        body = _message_text(m.get("content")).strip()
        if not body:
            continue
        items.append((role, body))
    if not items:
        return [], 0
    user_indices = [i for i, (role, _) in enumerate(items) if role == "user"]
    if user_indices:
        start = user_indices[-max_turns] if len(user_indices) > max_turns else 0
    else:
        start = max(0, len(items) - max_turns)
    return items[start:], start

RECAP_RESUME_HINT = "提示：輸入 /recap 可產生這段對話的完整摘要回顧。"

async def _switch_session(app: App, new: Session) -> Result:
    old = app.agent.scope.session
    for e in await app.agent.end_session("other"):      # 舊對話的 session_end 要在換掉它之前跑
        app.renderer.handle(e)
    if old is not new:
        release_fn = getattr(old, "release_controller", None)
        if callable(release_fn):
            try:
                release_fn()
            except OSError:
                logger.debug("old session controller lease release failed", exc_info=True)
    app.agent.adopt_session(new)
    if getattr(new, "persist", False) or getattr(new, "controller_read_only", False):
        acq_fn = getattr(new, "acquire_controller", None)
        if getattr(new, "controller_lease", None) is None and callable(acq_fn):
            acq_fn("cli")
    if hasattr(app.renderer, "spills_dir"):
        new_layout = getattr(new, "layout", None)
        raw_spills = getattr(new_layout, "spills_dir", None) if getattr(new, "persist", False) else None
        app.renderer.spills_dir = raw_spills if isinstance(raw_spills, Path) else None
    if new.messages:
        screen = active_screen(app)
        if screen is not None and callable(getattr(screen, "clear_transcript", None)):
            screen.clear_transcript()
    app.console.print(f"目前對話：{new.id}（{len(new.messages)} 則訊息）  {new.path}", soft_wrap=True)
    if getattr(new, "controller_read_only", False):
        holder = getattr(new, "controller_holder", None)
        label = holder.display_label() if holder is not None else "unknown"
        app.console.print(
            Text(f"[read-only: controlled by {label}] — 輸入 /takeover 取得寫入控制權", style="yellow"),
            soft_wrap=True,
        )
    for line in new.recovery.notices():
        app.console.print(Text(line, style="yellow"), soft_wrap=True)
    if new.messages:
        recent, omitted = _recent_replay_messages(new.messages, max_turns=4)
        if omitted > 0:
            app.console.print(Text(f"…（前面略過 {omitted} 則較早的訊息）", style="dim"))
        for role, body in recent:
            snippet = _truncate_replay(body, max_lines=3, max_chars=240)
            if role == "user":
                app.console.print(Text(f"> {snippet}", style="bold"), soft_wrap=True)
            else:
                app.console.print(Text(f"  {snippet}", style="dim"), soft_wrap=True)
        app.console.print(Text(RECAP_RESUME_HINT, style="dim italic"), soft_wrap=True)
    for e in await app.agent.begin_session("resume" if new.messages else "startup"):
        app.renderer.handle(e)
    return Result()

@command("/new", "", "展開新對話（保留舊存檔）", "session")
async def cmd_new(app: App, args: str) -> Result:
    old = app.agent.scope.session
    return await _switch_session(app, Session.create(app.agent.scope.workdir, persist=old.persist,
                                                     traces_root=old.traces_root,
                                                     workspace_key=_session_workspace_key(app)))

from penna.utils.async_ops import accepts_kwarg as _accepts_kwarg


@command("/takeover", "", "取得目前對話的寫入控制權並重新載入最新紀錄", "session")
def cmd_takeover(app: App, args: str) -> Result:
    session = app.agent.scope.session
    if not getattr(session, "persist", False) and not getattr(session, "controller_read_only", False):
        app.console.print(Text("目前對話為暫存模式（未持久化），無需接管控制權", style="dim"))
        return Result()
    takeover_fn = getattr(session, "takeover_controller", None)
    if not callable(takeover_fn):
        app.console.print(Text("目前對話不支援接管控制權", style="yellow"))
        return Result(error=True)
    lease = takeover_fn("cli")
    msg_count = len(getattr(session, "messages", ()))
    app.console.print(
        Text(
            f"已取得寫入控制權：{lease.display_label()}（epoch {lease.epoch}，已載入 {msg_count} 則訊息）",
            style="green",
        ),
        soft_wrap=True,
    )
    return Result()


@command("/clear", "", "清空目前對話的上下文", "session")
async def cmd_clear(app: App, args: str) -> Result | None:
    session = app.agent.scope.session
    if getattr(session, "controller_read_only", False):
        sess_path = getattr(session, "path", None)
        holder = inspect_controller(sess_path) if isinstance(sess_path, Path) else getattr(session, "controller_holder", None)
        session.controller_holder = holder
        label = holder.display_label() if holder is not None else "unknown"
        app.console.print(
            Text(f"[read-only: controlled by {label}] — 輸入 /takeover 取得寫入控制權", style="yellow"),
            soft_wrap=True,
        )
        return Result(error=True)
    verify_fn = getattr(session, "verify_controller", None)
    if getattr(session, "controller_lease", None) is not None and callable(verify_fn):
        valid, holder = verify_fn()
        if not valid:
            label = holder.display_label() if holder is not None else "unknown"
            app.console.print(
                Text(f"[read-only: controlled by {label}] — 輸入 /takeover 取得寫入控制權", style="yellow"),
                soft_wrap=True,
            )
            return Result(error=True)
    old_messages = list(getattr(session, "messages", ()))

    if _accepts_kwarg(session.replace, "defer_disk"):
        session.replace([], defer_disk=True)
    else:
        session.replace([])
    app.agent.scope.injected_memories.clear()
    app.agent.services.memory_extractor.reset(0)
    if _accepts_kwarg(app.agent.discard_sidecar, "defer_disk"):
        pending_sidecar_write = app.agent.discard_sidecar("/clear", defer_disk=True)   # 背景摘要寫的是剛清掉的那段
    else:
        pending_sidecar_write = app.agent.discard_sidecar("/clear")
    app.agent.scope.usage.reset()
    reset_cards = getattr(app.renderer, "reset_cards", None)
    if callable(reset_cards):
        reset_cards()

    screen = active_screen(app)
    if screen is not None:
        screen.clear_transcript()            # 全螢幕：畫面上的舊內容一起清掉，再重繪歡迎畫面
    elif getattr(app.console, "is_terminal", False):
        stream = getattr(app.console, "file", None)
        if stream is not None and callable(getattr(stream, "write", None)):
            stream.write("\x1b[2J\x1b[H")
            flush = getattr(stream, "flush", None)
            if callable(flush):
                flush()
        else:
            app.console.rule(style="dim")
    else:
        app.console.rule(style="dim")        # 非 TTY：畫一條分隔線，線以上是已經清掉的對話
    pool = getattr(app.agent.services, "model_pool", None)
    configured = bool(getattr(pool, "is_configured", True)) if pool is not None else True
    active_lead = getattr(app.agent, "lead_model", None) or getattr(app.agent.scope, "model", None)
    model_name = str(getattr(active_lead, "name", "") or getattr(app.cfg, "model", "") or "")
    base_url = str(getattr(active_lead, "base_url", "") or getattr(app.cfg, "base_url", "") or "")
    try:
        fact = window_fact(app.agent)
    except Exception:  # noqa: BLE001
        fact = None
    try:
        ctx_tokens = effective_window(app.agent, app.cfg) if configured else 0
    except Exception:  # noqa: BLE001
        ctx_tokens = 0
    sandbox_status = getattr(app.agent.services, "sandbox_status", None)
    sandbox_label = sandbox_status.label() if sandbox_status is not None else ""
    remote = getattr(app.agent.services, "remote", None)
    print_welcome(
        app.console,
        version=__version__,
        model=model_name,
        base_url=base_url,
        context_tokens=ctx_tokens,
        context_source=fact.label if fact else "",
        workdir=remote.cwd if remote is not None else str(app.agent.scope.workdir),
        mode=app.agent.config.mode,
        session_id=session.id,
        resumed_messages=0,
        shell=remote.shell_label if remote is not None else current_shell().label,
        model_configured=configured,
        restricted=bool(getattr(app.cfg, "restrict_project", False)),
        sandbox=sandbox_label,
        remote=remote.target.display_label() if remote is not None else "",
    )
    app.console.print(Text("已清空畫面與對話上下文"))
    if screen is not None:
        flush_now = getattr(screen, "flush_now", None)
        if callable(flush_now):
            flush_now()

    prev_tasks = app.snapshot_background_tasks()

    async def _teardown() -> None:
        if prev_tasks:
            await asyncio.gather(*prev_tasks, return_exceptions=True)
        try:
            if callable(pending_sidecar_write):
                await asyncio.to_thread(pending_sidecar_write)
            flush_sidecar = getattr(app.agent, "flush_pending_sidecar_disk", None)
            if callable(flush_sidecar):
                await asyncio.to_thread(flush_sidecar)
            flush_pending = getattr(session, "flush_pending_disk", None)
            if callable(flush_pending):
                await asyncio.to_thread(flush_pending)
            if _accepts_kwarg(app.agent.end_session, "snapshot_messages"):
                end_events = await app.agent.end_session("clear", snapshot_messages=old_messages)
            else:
                end_events = await app.agent.end_session("clear")
            for e in end_events or ():
                app.renderer.handle(e)
            begin_events = await app.agent.begin_session("clear")
            for e in begin_events or ():
                app.renderer.handle(e)
            app.agent.refresh_system_prompt()
            sys_prompt_fn = getattr(app.agent, "system_prompt", None)
            if callable(sys_prompt_fn):
                await asyncio.to_thread(sys_prompt_fn)
            if screen is not None:
                mark_dirty = getattr(screen, "mark_dirty", None)
                if callable(mark_dirty):
                    mark_dirty("status")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - best-effort background teardown
            logger.debug("background session teardown failed", exc_info=True)

    app.spawn_background_task(_teardown())

@command("/resume", "", "選擇並接續對話存檔", "session", interactive_empty=True)
async def cmd_resume(app: App, args: str) -> Result:
    ws_key = _session_workspace_key(app)
    target = args.strip()
    if not target:
        if not can_prompt(app):
            app.console.print(Text("請指定對話存檔 ID，或在互動模式直接輸入 /resume 選擇", style="red"))
            return Result()
        layouts = _list_sessions(app.agent.scope.workdir, workspace_key=ws_key)[:20]
        if not layouts:
            app.console.print("這個工作目錄還沒有對話存檔")
            return Result()
        choices = []
        for i, layout in enumerate(layouts, 1):
            p = layout.wal_path
            when = time.strftime("%m-%d %H:%M", time.localtime(p.stat().st_mtime))
            count, snippet, cleared = _session_preview(p)
            count_label = "0 則訊息（已清空）" if count == 0 and cleared else f"{count} 則訊息"
            mark = "（目前）" if layout.session_id == app.agent.scope.session.id else ""
            parts = [when, count_label]
            if snippet:
                parts.append(f"「{snippet}」")
            desc = " · ".join(parts) + mark
            choices.append(Choice(str(i), layout.session_id, desc, value=layout.session_id))
        target = await ask(app.input_layer.ask_choice, "選擇要接續的對話存檔：", choices)
        if not target:
            return Result()
    if target.removesuffix(".jsonl") == app.agent.scope.session.id:
        app.console.print(Text(f"已經在對話 {app.agent.scope.session.id} 中", style="dim"))
        return Result()
    try:
        s = Session.load(app.agent.scope.workdir, target, app.agent.scope.session.traces_root,
                         workspace_key=ws_key)
    except FileNotFoundError as e:
        app.console.print(Text(str(e), style="red"))
        return Result()
    return await _switch_session(app, s)

@command("/copy", "", "複製最後一則助理回覆或最後一段程式碼區塊", "session")
async def cmd_copy(app: App, args: str) -> Result | None:
    c = app.console
    raw = args.strip().lower()
    if not raw and can_prompt(app):
        choices = [
            Choice("last", "複製最後回覆", value="last"),
            Choice("code", "複製最後程式碼區塊", value="code"),
        ]
        mode = (await ask(app.input_layer.ask_choice, "選擇要複製的內容：", choices, default="last")).lower()
        if not mode:
            return Result()
    else:
        mode = raw or "last"
    if mode not in ("last", "code"):
        c.print(Text("無效的複製選項，請直接輸入 /copy 開啟選單", style="yellow"))
        return Result(error=True)
    msgs = app.agent.scope.session.messages
    text = last_assistant_code_block(msgs) if mode == "code" else last_assistant_text(msgs)
    if not text:
        what = "程式碼區塊" if mode == "code" else "助理回覆"
        c.print(Text(f"目前對話裡沒有可複製的{what}", style="yellow"))
        return Result(error=True)
    screen = active_screen(app)
    stream = getattr(getattr(screen, "app", None), "output", None) if screen is not None else None
    ok, info = clipboard.copy_text(text, stream=stream)
    if not ok:
        c.print(Text(f"複製失敗：{info}", style="red"), soft_wrap=True)
        return Result(error=True)
    what = "最後一段程式碼區塊" if mode == "code" else "最後一則助理回覆"
    c.print(Text(f"已複製{what}（{len(text):,} 字，{info}）", style="green"))
    return Result()

def _parse_attach_args(raw: str, workdir: Path) -> tuple[str, str]:
    stripped = raw.strip()
    if not stripped:
        return "", ""
    if stripped[0] in ('"', "'"):
        quote = stripped[0]
        end = stripped.find(quote, 1)
        if end > 0:
            return stripped[1:end], stripped[end + 1 :].strip()
        return stripped[1:].strip(), ""
    whole = Path(stripped).expanduser()
    if not whole.is_absolute():
        whole = workdir / whole
    try:
        if whole.is_file():
            return stripped, ""
    except OSError:
        pass
    is_win_drive = len(stripped) >= 3 and stripped[1] == ":" and stripped[2] in ("\\", "/")
    if is_win_drive or stripped.startswith("\\\\"):
        parts = stripped.split(None, 1)
        return parts[0], parts[1].strip() if len(parts) > 1 else ""
    i = 0
    n = len(stripped)
    buf: list[str] = []
    while i < n:
        ch = stripped[i]
        if ch == "\\" and i + 1 < n and stripped[i + 1] == " ":
            buf.append(" ")
            i += 2
            continue
        if ch.isspace():
            break
        buf.append(ch)
        i += 1
    return "".join(buf), stripped[i:].strip()


@command("/attach", "<路徑> [問題文字]", "附加圖片或檔案到下一則訊息（支援拖曳與 Ctrl+V / Alt+V）", "session")
def cmd_attach(app: App, args: str) -> Result:
    c = app.console
    if not args.strip():
        c.print(Text("用法：/attach <路徑> [問題文字]", style="yellow"))
        c.print(Text("提示：在全螢幕輸入框也支援直接拖曳檔案，或按 Ctrl+V / Alt+V 貼上剪貼簿圖片與檔案。", style="dim"))
        return Result()
    path_str, prompt_text = _parse_attach_args(args, app.agent.scope.workdir)
    if not path_str:
        c.print(Text("用法：/attach <路徑> [問題文字]", style="yellow"))
        return Result(error=True)
    target = Path(path_str).expanduser()
    if not target.is_absolute():
        target = app.agent.scope.workdir / target
    try:
        att = load_file_attachment(target)
    except AttachmentError as err:
        c.print(Text(f"無法附加 {target}：{err.message}", style="red"), soft_wrap=True)
        return Result(error=True)

    screen = active_screen(app)
    if not prompt_text and screen is not None:
        markers = screen.attach_items((att,))
        if isinstance(att, ImageAttachment):
            dims = f" {att.width}x{att.height}" if att.width and att.height else ""
            label = f"{att.display_name()}{dims}"
        else:
            label = f"{att.name} ({fmt_bytes(att.byte_size)})"
        if markers:
            c.print(Text(f"已附加 {label}，請輸入訊息並按 Enter 送出", style="dim"), soft_wrap=True)
        return Result()
    return Result(run_prompt=prompt_text, attachments=(att,))


@command("/compact", "[指示]", "立刻摘要壓縮目前對話", "session")
async def cmd_compact(app: App, args: str) -> Result | None:
    if not app.agent.scope.session.messages:
        app.console.print("還沒有對話可以壓縮")
        return Result()
    extra = args.strip()
    if not extra and can_prompt(app):
        choices = [
            Choice("1", "標準摘要壓縮", "使用預設壓縮方式", value=""),
            Choice("2", "保留檔案路徑與修改細節", value="保留所有檔案路徑與修改細節"),
            Choice("3", "保留測試與錯誤訊息", value="保留測試結果與錯誤訊息"),
            Choice("4", "自訂指示", "自行輸入額外壓縮指示", value="__custom__"),
        ]
        try:
            picked = (await app.input_layer.ask_choice("選擇壓縮方式：", choices, default="1",
                                                       allow_free_text=True)).strip()
        except EOFError:
            return Result()
        if picked == "__custom__":
            try:
                extra = (await app.input_layer.ask_text("輸入壓縮指示（可留空）：", default="")).strip()
            except EOFError:
                return Result()
        else:
            extra = picked
    async for e in compact_now(app.agent, extra=extra):
        app.renderer.handle(e)

@command("/recap", "[重點]", "整理目前對話的摘要：目標、做了什麼、改了哪些檔、未完成任務、下一步（唯讀）", "session")
async def cmd_recap(app: App, args: str) -> Result | None:
    from rich.markdown import Markdown

    c = app.console
    messages = app.agent.scope.session.messages
    if not messages:
        c.print("還沒有對話可以摘要；先聊幾句或做點事，再用 /recap 回顧。")
        return Result()
    focus = args.strip()
    store = app.agent.services.tasks
    try:
        tasks = store.list() if store is not None else []
    except Exception:                    # 任務清單讀不到時照樣摘要
        tasks = []
    models = pick_models(app.agent.services.model_pool, app.agent.scope.model)
    c.print(Text("正在整理對話摘要…", style="dim"))
    recap = await build_recap(list(messages), tasks, models, stream_text, focus,
                               edit_tools=app.agent.scope.tools.edit_names())
    subtitle = f"重點：{focus}" if focus else ""
    c.print(section(c, RECAP_TITLE, Markdown(recap.text), subtitle=subtitle))
    if recap.fallback_reason:
        c.print(Text(f"模型摘要失敗（{recap.fallback_reason}），以上是本機整理的摘要", style="dim"), soft_wrap=True)
    return Result()


_BTW_SYSTEM_PROMPT = (
    "Answer the user's side question concisely in the same language the user uses. "
    "Use the read-only conversation excerpt below only as context. "
    "Do not call tools or claim to modify any files or conversation state."
)

_BTW_SIDE_QUESTION_TEMPLATE = (
    '<side-question ephemeral="true">\n'
    "This is a read-only side question (/btw) asked by the user mid-conversation.\n"
    "Answer concisely in the same language as the question using only the conversation context above.\n"
    "Do NOT call any tools, do NOT claim to edit files or change state, and do NOT continue the previous task.\n"
    "This exchange is ephemeral and will NOT be saved to the main conversation history.\n\n"
    "Question: {question}\n"
    "</side-question>"
)

_BTW_NO_SLOT_MSG = "目前沒有可用的輔助節點或空閒 slot 可執行 /btw（請稍後再試或設定 tier2 節點）。"


def _strip_incomplete_trailing_tool_group(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    """Trim any trailing assistant(tool_calls) whose matching role='tool' results are incomplete."""
    out = list(messages)
    while out:
        last_role = out[-1].get("role")
        if last_role == "assistant":
            tcs = out[-1].get("tool_calls")
            if isinstance(tcs, Sequence) and not isinstance(tcs, (str, bytes)) and len(tcs) > 0:
                out.pop()
                continue
            break
        if last_role == "tool":
            tool_start = len(out) - 1
            while tool_start > 0 and out[tool_start - 1].get("role") == "tool":
                tool_start -= 1
            if tool_start == 0 or out[tool_start - 1].get("role") != "assistant":
                del out[tool_start:]
                continue
            tcs = out[tool_start - 1].get("tool_calls")
            if not isinstance(tcs, Sequence) or isinstance(tcs, (str, bytes)) or not tcs:
                del out[tool_start:]
                continue
            expected_ids = {str(tc.get("id")) for tc in tcs if isinstance(tc, Mapping) and tc.get("id")}
            got_ids = {str(m.get("tool_call_id")) for m in out[tool_start:] if m.get("tool_call_id")}
            if (expected_ids and not expected_ids.issubset(got_ids)) or (
                not expected_ids and len(out) - tool_start < len(tcs)
            ):
                del out[tool_start - 1 :]
                continue
            break
        break
    return out


def _clone_json_value(val: object) -> object:
    """Clone mutable JSON-like containers without copy.deepcopy memo overhead on immutable scalars."""
    if val is None or isinstance(val, (str, bytes, int, float, bool)):
        return val
    if isinstance(val, dict):
        return {k: _clone_json_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_clone_json_value(item) for item in val]
    if isinstance(val, tuple):
        return tuple(_clone_json_value(item) for item in val)
    return copy.deepcopy(val)


def _snapshot_prefix_messages(
    system_prompt: str,
    session_messages: Sequence[Mapping[str, object]],
    question: str,
) -> list[dict[str, object]]:
    """Create a read-only isolated prefix snapshot for KV-cache reuse, trimming incomplete trailing tool calls."""
    copied: list[dict[str, object]] = [
        {k: _clone_json_value(v) for k, v in m.items()}
        for m in session_messages
    ]
    clean_prefix = _strip_incomplete_trailing_tool_group(copied)
    wrapped = _BTW_SIDE_QUESTION_TEMPLATE.format(question=question.strip())
    return [
        {"role": "system", "content": system_prompt},
        *clean_prefix,
        {"role": "user", "content": wrapped},
    ]


def _messages_fit_window(messages: list[dict[str, object]], target_model: object) -> bool:
    """Return True when ``messages`` fit within the target model's context window with reply headroom."""
    fact = getattr(target_model, "window", None)
    tokens = getattr(fact, "tokens", 0)
    if not isinstance(tokens, int) or tokens <= 0:
        return True
    budget = max(1, int(tokens * 0.9) if tokens >= 5120 else tokens - 512)
    return estimate_tokens(messages) <= budget


def _session_model_messages(session: object) -> Sequence[Mapping[str, object]]:
    model_msgs = getattr(session, "model_messages", None)
    if callable(model_msgs):
        result = model_msgs()
        return result if isinstance(result, Sequence) else ()
    msgs = getattr(session, "messages", ())
    return msgs if isinstance(msgs, Sequence) else ()


def _select_btw_messages(
    app: App,
    *,
    pool: object,
    btw_model: object,
    question: str,
) -> tuple[list[dict[str, object]], bool]:
    """Choose prefix-reusing messages when sharing the lead server and fitting the window; else condensed."""
    raw_messages = _session_model_messages(app.agent.scope.session)
    lead_model = getattr(app.agent, "lead_model", None) or getattr(app.agent.scope, "model", None)
    shares_server_fn = getattr(pool, "shares_server", None) if pool is not None else None
    same_server = bool(
        lead_model is not None
        and callable(shares_server_fn)
        and shares_server_fn(btw_model, lead_model)
    )
    if same_server:
        sys_prompt_fn = getattr(app.agent, "system_prompt", None)
        sys_prompt = str(sys_prompt_fn() or "") if callable(sys_prompt_fn) else ""
        if sys_prompt:
            prefix_msgs = _snapshot_prefix_messages(sys_prompt, raw_messages, question)
            if _messages_fit_window(prefix_msgs, btw_model):
                return prefix_msgs, True
    condensed: list[dict[str, object]] = _build_btw_messages([dict(m) for m in raw_messages], question)
    return condensed, False


def _build_btw_messages(
    session_messages: Sequence[dict[str, Any]],
    question: str,
    *,
    max_context_chars: int = 16000,
) -> list[dict[str, Any]]:
    """Build a fresh read-only message list for /btw without mutating session_messages."""
    budget = max(0, int(max_context_chars))
    picked: list[dict[str, Any]] = []
    used = 0
    for m in reversed(session_messages):
        if budget <= 0:
            break
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        text = content_text(m.get("content")).strip()
        if not text:
            continue
        cost = len(text)
        if used + cost > budget:
            if not picked:
                picked.append({"role": role, "content": text[-budget:]})
            break
        picked.append({"role": role, "content": text})
        used += cost
    picked.reverse()
    return [
        {"role": "system", "content": _BTW_SYSTEM_PROMPT},
        *picked,
        {"role": "user", "content": question.strip()},
    ]


def _set_overlay_error(screen: object, overlay: BtwOverlayState | None, message: str) -> None:
    if overlay is None:
        return
    overlay.status = "error"
    overlay.error = message
    overlay.cancel_fn = None
    refresh = getattr(screen, "refresh_btw_overlay", None)
    if callable(refresh):
        refresh()


@dataclass(frozen=True)
class _BtwTarget:
    model: ModelClient | None = None
    reservation: SlotReservation | None = None
    node_name: str = ""
    shared: bool = False
    error_msg: str = ""
    is_error: bool = False


async def _stream_btw_to_overlay(
    model: ModelClient,
    btw_messages: list[dict[str, object]],
    *,
    overlay: BtwOverlayState,
    screen: object,
) -> str:
    """Stream model deltas directly into the ephemeral overlay without blocking the main turn."""
    refresh = getattr(screen, "refresh_btw_overlay", None)
    chunks: list[str] = []
    async for event in model.stream(btw_messages, []):
        ev_type = getattr(event, "type", "")
        if ev_type == "stream_restart":
            chunks.clear()
            overlay.text = ""
            if callable(refresh):
                refresh()
            continue
        if ev_type == "text_delta":
            delta = str(getattr(event, "text", "") or "")
            if not delta:
                continue
            if overlay.status == "waiting":
                overlay.status = "streaming"
            chunks.append(delta)
            overlay.text = "".join(chunks)
            if callable(refresh):
                refresh()
    overlay.status = "done"
    overlay.cancel_fn = None
    if callable(refresh):
        refresh()
    return "".join(chunks)


async def _resolve_btw_target(
    app: App,
    *,
    has_overlay: bool,
) -> _BtwTarget:
    """Resolve the model, reservation, node name, and error status for /btw."""
    pool = app.agent.services.model_pool
    if pool is not None and hasattr(pool, "dispatch_auxiliary"):
        decision = await pool.dispatch_auxiliary("btw", deferrable=True, background=False)
        if decision is None and has_overlay:
            decision = await pool.dispatch_auxiliary("btw", deferrable=False, background=True)
        if decision is None:
            return _BtwTarget(error_msg=_BTW_NO_SLOT_MSG)
        model = decision.model
        reservation = getattr(decision, "reservation", None)
        node_name = str(getattr(decision, "node_name", "") or "")
        lead_ep = pool.lead_endpoint() if hasattr(pool, "lead_endpoint") else None
        shared = lead_ep is not None and reservation is not None and reservation.endpoint is lead_ep
        return _BtwTarget(model=model, reservation=reservation, node_name=node_name, shared=shared)
    if pool is None:
        model = getattr(app.agent.scope, "model", None)
        if model is None:
            return _BtwTarget(error_msg="目前沒有可用的模型可執行 /btw。", is_error=True)
        return _BtwTarget(model=model, node_name=str(getattr(model, "name", "") or ""))
    return _BtwTarget(error_msg="目前沒有可用的模型可執行 /btw。", is_error=True)


@command("/btw", "<問題>", "唯讀側問（透過輔助節點回答，不寫入主對話脈絡）", "session")
async def cmd_btw(app: App, args: str) -> Result:
    c = app.console
    question = args.strip()
    if not question:
        c.print(Text("用法：/btw <問題>", style="yellow"))
        return Result()

    screen = active_screen(app)
    has_overlay = screen is not None and callable(getattr(screen, "set_btw_overlay", None))
    overlay: BtwOverlayState | None = None
    cur_task = asyncio.current_task()
    if has_overlay:
        def _cancel_btw_task() -> None:
            if cur_task is not None:
                cur_task.cancel()

        overlay = BtwOverlayState(
            question=question,
            status="waiting",
            cancel_fn=_cancel_btw_task if cur_task is not None else None,
        )
        screen.set_btw_overlay(overlay)

    target = await _resolve_btw_target(
        app,
        has_overlay=has_overlay,
    )
    if target.model is None:
        if has_overlay:
            _set_overlay_error(screen, overlay, target.error_msg)
        else:
            c.print(Text(target.error_msg, style="red" if target.is_error else "yellow"), soft_wrap=True)
        return Result(error=target.is_error)

    pool = app.agent.services.model_pool
    btw_messages, cache_reused = _select_btw_messages(
        app,
        pool=pool,
        btw_model=target.model,
        question=question,
    )
    if overlay is not None:
        overlay.model_label = target.node_name
        overlay.cache_reused = cache_reused
        refresh = getattr(screen, "refresh_btw_overlay", None)
        if callable(refresh):
            refresh()

    try:
        if target.reservation is not None:
            async with target.reservation.hold(shared_with_lead=target.shared, background=False):
                if overlay is not None:
                    reply = await _stream_btw_to_overlay(target.model, btw_messages, overlay=overlay, screen=screen)
                else:
                    reply = await stream_text(target.model.stream(btw_messages, []))
        else:
            if overlay is not None:
                reply = await _stream_btw_to_overlay(target.model, btw_messages, overlay=overlay, screen=screen)
            else:
                reply = await stream_text(target.model.stream(btw_messages, []))
    except asyncio.CancelledError:
        if overlay is not None:
            overlay.status = "cancelled"
            overlay.cancel_fn = None
            refresh = getattr(screen, "refresh_btw_overlay", None)
            if callable(refresh) and getattr(screen, "btw", None) is overlay:
                refresh()
        raise
    except Exception as e:  # noqa: BLE001
        if has_overlay:
            _set_overlay_error(screen, overlay, f"側問執行失敗：{e}")
        else:
            c.print(Text(f"側問執行失敗：{e}", style="red"), soft_wrap=True)
        return Result(error=True)
    finally:
        if target.reservation is not None:
            target.reservation.release()

    if not has_overlay:
        subtitle = format_btw_subtitle(target.node_name, cache_reused=cache_reused)
        c.print(section(c, "側問（/btw）", Markdown(reply), subtitle=subtitle))
    return Result()

def _plan_path(app: App) -> Path:
    remote = _remote_workspace(app)
    return plan_file_path(
        app.agent.scope.workdir,
        app.agent.scope.session.id,
        is_remote=remote is not None,
        remote_uri=remote.canonical_uri if remote is not None else "",
    )

@command("/plan", "[需求]", "切到 plan 模式並請模型提出計畫（唯讀，存檔至 ~/.penna/projects/.../plans/）", "plan")
def cmd_plan(app: App, args: str) -> Result:
    set_mode(app, "plan", "/plan")
    plan_file = _plan_path(app)
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    ask = args.strip() or "根據目前對話的脈絡，提出接下來的執行計畫。"
    if not plan_file.exists():
        plan_file.write_text(f"# Plan ({app.agent.scope.session.id})\n\nRequest: {ask}\n", encoding="utf-8")
    app.console.print(f"已切到 plan 模式（只讀；計畫檔：{plan_file}）")
    return Result(run_prompt=(
        f"(I switched to plan mode. Investigate read-only, then present a concrete plan for: {ask}\n"
        "Number the steps, list the files you will touch, and call out risks and verification steps. "
        "Do not modify anything yet — wait for the user to approve with /build.)"
    ))

INIT_GUIDE = (
    "Cover: what the project is, the directory layout, the exact build, test and lint commands, coding "
    "conventions, and rules an agent must not break. Take every command and rule from files you read "
    "(package manifests, CI config, existing docs); never invent one. Keep it under {limit} characters, "
    "because penna loads at most that much. Write it in {language}."
)

def _remote_workspace(app: App) -> RemoteWorkspace | None:
    if bool(getattr(app.agent, "is_remote", False)):
        remote = getattr(app.agent, "remote", None)
        if remote is not None:
            return remote
    services = getattr(app.agent, "services", None)
    return getattr(services, "remote", None) if services is not None else None


@command("/init", "[補充說明]", "掃描專案並寫出根目錄的 AGENTS.md（已存在時先列出修改並等你確認）", "plan")
async def cmd_init(app: App, args: str) -> Result:
    guide = INIT_GUIDE.format(limit=app.cfg.instruction_max_chars, language=app.agent.config.language or "English")
    extra = f"\nExtra instructions from the user: {args.strip()}" if args.strip() else ""
    remote = _remote_workspace(app)
    if remote is not None:
        target_label = normalize_remote_posix(remote.cwd, "AGENTS.md")
        try:
            st = await remote.stat(target_label)
            exists = st.exists
        except (RemoteError, OSError) as e:
            app.console.print(Text(f"無法檢查遠端 {target_label}：{e}", style="red"), soft_wrap=True)
            return Result(error=True)
    else:
        target = app.agent.scope.workdir / "AGENTS.md"
        target_label = str(target)
        exists = target.exists()
    if exists:
        app.console.print(f"{target_label} 已存在：模型會先列出要修改的內容，你確認後才寫入。")
        prompt = (f"(/init) {target_label} already exists. Read it, then scan the project. {guide}\n"
                  "Reply with a numbered list of the changes you propose (additions, corrections, removals) and "
                  "stop. Do not edit the file in this turn; apply the changes only after the user confirms.")
    else:
        app.console.print(f"掃描專案後寫出 {target_label}")
        prompt = f"(/init) Scan the project, then create {target_label} with the Write tool. {guide}"
    return Result(run_prompt=prompt + extra)

@command("/build", "", "離開 plan 模式，自動建立檢查點並照計畫實作", "plan")
async def cmd_build(app: App, args: str) -> Result:
    cfg = app.agent.config
    was_plan = cfg.mode == "plan"
    cp_id = await app.agent.take_pre_build_checkpoint()
    if cp_id is not None:
        app.console.print(Text(f"· 已建立 pre-build 檢查點 #{cp_id}（可用 /rewind 還原）", style="dim"))
    if was_plan:
        back = cfg.pre_plan_mode or "default"
        set_mode(app, back, "/build")
        app.console.print(f"已切回 {back} 模式"
                          + ("（寫入類工具會再詢問）" if back == "default" else ""))
    plan_file = _plan_path(app)
    has_assistant_plan = False
    if was_plan:
        for m in reversed(app.agent.scope.session.messages):
            if m.get("role") == "assistant" and str(m.get("content") or "").strip() \
                    and m.get("content") not in (INTERRUPTED_NOTE, ERROR_NOTE):
                write_plan_file(plan_file, str(m["content"]))
                has_assistant_plan = True
                break
    plan_note = ""
    if has_assistant_plan and plan_file.is_file():
        body = plan_file.read_text(encoding="utf-8", errors="replace").strip()
        if body:
            plan_note = f"\n\n<approved-plan path=\"{plan_file.name}\">\n{body[:8000]}\n</approved-plan>"
    ask = args.strip() or "照你剛才提出的計畫實作，做完一步就簡短回報一次。"
    return Result(run_prompt=ask + plan_note)

async def _run_remote_diff(
    remote: RemoteWorkspace,
    raw_stripped: str,
    stat_only: bool,
    console: Console,
) -> tuple[str | None, bool, bool]:
    """Run `git diff` over RemoteWorkspace. Returns (diff_text_or_None, effective_stat_only, had_error)."""
    if stat_only:
        remote_argv = ["git", "diff", "--stat"]
    elif raw_stripped:
        try:
            extra_args = shlex.split(raw_stripped)
        except ValueError as e:
            console.print(Text(f"無法解析 /diff 參數：{e}", style="red"))
            return None, stat_only, True
        remote_argv = ["git", "diff", *extra_args]
        stat_only = any(tok in ("--stat", "-s") for tok in extra_args)
    else:
        remote_argv = ["git", "diff"]
    try:
        await remote.ensure_connected()
        res = await remote.run_bash(shlex.join(remote_argv), cwd=remote.active_cwd, timeout=30.0)
    except (RemoteError, OSError) as e:
        console.print(Text(f"無法執行遠端 git diff：{e}", style="red"))
        return None, stat_only, False
    if res.timed_out:
        console.print(Text("無法執行遠端 git diff：命令逾時（超過 30 秒）", style="red"))
        return None, stat_only, False
    if res.cancelled:
        console.print(Text("遠端 git diff 已取消", style="yellow"))
        return None, stat_only, False
    if res.exit_code != 0:
        console.print(Text(res.output.strip() or "目前遠端目錄不是 git repo", style="yellow"))
        return None, stat_only, False
    return res.output.strip(), stat_only, False


@command("/diff", "", "檢視目前工作區尚未 commit 的 git diff", "plan")
async def cmd_diff(app: App, args: str) -> Result | None:
    import subprocess

    from rich.syntax import Syntax

    c = app.console
    raw_stripped = args.strip()
    raw = raw_stripped.lower()
    if not raw and can_prompt(app):
        choices = [
            Choice("full", "完整 diff", value="full"),
            Choice("stat", "變更摘要 (stat)", value="stat"),
        ]
        picked = (await ask(app.input_layer.ask_choice, "選擇 diff 檢視方式：", choices, default="full")).lower()
        if not picked:
            return Result()
        stat_only = picked == "stat"
    else:
        stat_only = raw in ("stat", "--stat", "-s")
    remote = _remote_workspace(app)
    if remote is not None:
        out_or_none, stat_only, had_error = await _run_remote_diff(remote, raw_stripped, stat_only, c)
        if out_or_none is None:
            return Result(error=had_error)
        out = out_or_none
    else:
        cmd = ["git", "diff", "--stat"] if stat_only else ["git", "diff"]
        try:
            r = subprocess.run(cmd, cwd=str(app.agent.scope.workdir), capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=30)
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as e:
            c.print(Text(f"無法執行 git diff：{e}", style="red"))
            return Result()
        if r.returncode != 0:
            c.print(Text(r.stderr.strip() or "目前目錄不是 git repo", style="yellow"))
            return Result()
        out = r.stdout.strip()
    if not out:
        c.print("工作區沒有未 commit 的變更")
        return Result()
    lines = out.splitlines()
    if len(lines) > 200 and not stat_only:
        out = "\n".join(lines[:200]) + f"\n... ({len(lines) - 200} more lines)"
    if stat_only:
        c.print(section(c, "工作區變更統計（git diff --stat）", Text(out)))
    else:
        c.print(section(c, "工作區變更（git diff）", Syntax(out, "diff", theme="ansi_dark", word_wrap=False)))

@command("/mcp", "", "檢視或重新連線設定好的 MCP 伺服器", "config")
async def cmd_mcp(app: App, args: str) -> Result | None:
    c = app.console
    mgr = app.agent.services.mcp
    if mgr is None or not getattr(mgr, "configs", None):
        c.print("尚未設定任何 MCP 伺服器（可在 .penna/mcp.json 或 .penna/settings.json 新增 mcpServers）")
        return Result()
    raw = args.strip()
    parts = raw.split()
    if not parts and can_prompt(app):
        choices = [
            Choice("status", "查看伺服器狀態", value="status"),
            Choice("reload", "全部重載", "重新連線所有 MCP 伺服器", value="reload"),
        ]
        for sname in mgr.configs:
            choices.append(Choice(f"reconnect:{sname}", f"重連 {sname}", value=f"reconnect:{sname}"))
        picked = await ask(app.input_layer.ask_choice, "選擇 MCP 操作：", choices, default="status")
        if not picked:
            return Result()
        if picked == "reload":
            parts = ["reload"]
        elif picked.startswith("reconnect:"):
            parts = ["reconnect", picked.split(":", 1)[1]]
        else:
            parts = ["status"]
    if parts and parts[0].lower() in ("reconnect", "reload", "restart"):
        target = parts[1] if len(parts) > 1 else None
        statuses = await mgr.reconnect(app.agent.scope.tools, name=target)
        for st in statuses:
            if st.connected:
                c.print(Text(f"MCP {st.name} 已重新連線（{st.tool_count} 個延遲工具）", style="green"))
            else:
                c.print(Text(f"MCP {st.name} 連線失敗：{st.error}", style="red"))
        return Result()
    rows = []
    for st in mgr.status_list():
        rows.append([
            st.name,
            "connected" if st.connected else "disconnected",
            str(st.tool_count),
            st.error or "—",
        ])
    c.print(section(c, "MCP 伺服器狀態",
                    data_table(["名稱", "狀態", "工具數", "備註"], rows, align="left")))

@command("/mode", "", "切換權限模式", "perm")
async def cmd_mode(app: App, args: str) -> Result | None:
    c = app.console
    want = args.strip()
    if not want:
        if can_prompt(app):
            choices = [Choice(str(i), m, MODE_LABELS[m], value=m) for i, m in enumerate(MODES, 1)]
            want = await ask(app.input_layer.ask_choice, "選擇權限模式：", choices, default=app.agent.config.mode)
            if not want:
                return Result()
        else:
            c.print(f"目前權限模式：{app.agent.config.mode}")
            c.print(mode_table())
            return Result()
    try:
        mode = normalize_mode(want)
    except ValueError as e:
        c.print(Text(str(e), style="red"))
        c.print(mode_table())
        return Result()
    set_mode(app, mode, "/mode")
    screen = getattr(getattr(app, "input_layer", None), "screen", None)
    invalidate = getattr(screen, "invalidate_status", None)
    if callable(invalidate):
        invalidate()
    c.print(f"權限模式：{app.agent.config.mode}")

@command("/permissions", "", "列出權限模式與 allow / ask / deny 規則", "perm", aliases=("/perm", "/rules"))
def cmd_permissions(app: App, args: str) -> Result | None:
    p, c = app.agent.services.permissions, app.console
    mode = app.agent.config.mode
    c.print(f"權限模式：{mode}")
    c.print(Text(f"  {MODE_LABELS[mode]}", style="dim"))
    for label, rules in (("allow", p.allow), ("本次對話 allow", p.session_allow),
                         ("ask", p.ask), ("deny", p.deny)):
        c.print(f"  {label}：", end="")
        c.print((Text("、".join(r.with_source_label() for r in rules)) if rules else Text("無", style="dim")), soft_wrap=True)
    if p.local_settings:
        c.print(Text(f"「一律允許」寫入：{p.local_settings}", style="dim"))

def _add_permission_rule(app: App, raw: str, target: list, label: str, key: str, source: str) -> Result:
    try:
        rule = parse_rule(raw.strip(), "session")
    except ValueError as e:
        app.console.print(Text(str(e), style="red"))
        return Result()
    old = [str(r) for r in target]
    target.append(rule)
    record_setting(app, "session", key, old, [*old, str(rule)], source)
    app.console.print(f"本次對話{label}：{rule}")
    return Result()

@command("/allow", "<規則>", "本次對話一律允許，例：/allow Bash(git *)", "perm")
def cmd_allow(app: App, args: str) -> Result:
    return _add_permission_rule(app, args, app.agent.services.permissions.session_allow, "一律允許", "permissions.allow", "/allow")

@command("/deny", "<規則>", "本次對話一律拒絕，例：/deny Bash(rm *)", "perm")
def cmd_deny(app: App, args: str) -> Result:
    return _add_permission_rule(app, args, app.agent.services.permissions.deny, "一律拒絕", "permissions.deny", "/deny")

@command("/tools", "", "列出已註冊的工具", "perm")
def cmd_tools(app: App, args: str) -> Result | None:
    c = app.console
    tools = sorted(app.agent.scope.tools.tools.values(), key=lambda t: t.name)
    rows = [[t.name, "唯讀" if t.read_only else t.kind, t.description.splitlines()[0]] for t in tools]
    c.print(section(c, f"工具（{len(tools)} 個）",
                    data_table(["名稱", "種類", "說明"],
                               [[r[0], r[1], Text(r[2], style="dim")] for r in rows],
                               align="left", wrap_columns=(2,))))

@command("/context", "", "上下文用量分布：各來源佔多少 token，以及專案說明檔、Skill、記憶", "info")
def cmd_context(app: App, args: str) -> Result | None:
    flags = {tok.lower() for tok in args.split()}
    show_all = bool(flags & {"--all", "-a", "--verbose", "-v"})

    refresh_project(app)
    agent, session, c = app.agent, app.agent.scope.session, app.console
    window = effective_window(agent, app.cfg)
    panel = context_panel(
        c,
        context_parts(agent),
        window,
        agent.effective_compaction().summarize_at if window else 0,
        fact=window_fact(agent),
    )
    parts: list[Any] = [panel]

    msgs = session.messages
    by_role: dict[str, list[int]] = {}
    for m in session.model_messages():
        n_count = by_role.setdefault(m.get("role", "?"), [0, 0])
        n_count[0] += 1
        n_count[1] += estimate_tokens([m])
    sub = [[f"{role} × {by_role[role][0]}", fmt_n(by_role[role][1])]
           for role in ("user", "assistant", "tool", "system") if by_role.get(role)]
    if sub:
        parts.append(section(c, "對話訊息依角色", data_table(["角色", "tokens"], sub)))

    think_chars = sum(len(m.get("_thinking") or "") for m in msgs)
    notes = []
    if think_chars:
        notes.append(f"思考內容 {fmt_n(think_chars)} 字只存進對話存檔，不會送回模型")
    if agent.scope.usage.compactions:
        notes.append(f"已壓縮 {agent.scope.usage.compactions} 次（/compact 手動壓縮）")
    if notes:
        parts.append(section(c, "不在上下文裡", kv_table([("·", n) for n in notes])))

    p = agent.services.project
    detail: list[list] = []
    if p is not None:
        for path, text in p.instruction_sizes():
            detail.append([short(path, agent.scope.workdir), fmt_n(estimate_text(text))])
        if detail:
            parts.append(section(c, f"專案說明檔（{len(p.instructions)} 個，依優先度由低到高）",
                                 data_table(["檔案", "tokens"], detail)))
        total_skills = len(p.skills)
        if total_skills:
            skill_rows, hidden_skills = build_context_skill_rows(
                p.skills.values(),
                show_all=show_all,
                max_per_prefix=int_constant("SKILL_LISTING_MAX_PER_PREFIX"),
            )
            skill_title = (
                f"Skill（{total_skills} 個，只送名稱與說明；… +{hidden_skills} more）"
                if hidden_skills > 0
                else f"Skill（{total_skills} 個，只送名稱與說明）"
            )
            parts.append(section(c, skill_title, data_table(["名稱", "說明"], skill_rows, align="left")))
        if p.memory_stores:
            counts = (p.memory_counts_by_scope() if hasattr(p, "memory_counts_by_scope")
                      else {store.scope: len(store.headers()) for store in p.memory_stores})
            mem_rows = [[store.scope, store.source, f"{counts.get(store.scope, 0)} 個主題", short(store.root, agent.scope.workdir)]
                        for store in p.memory_stores]
            parts.append(section(c, "記憶", data_table(["層", "來源", "主題數", "資料夾"], mem_rows, align="left")))
    hints = [] if getattr(agent.services, "remote", None) is not None else legacy_memory_hints(agent.scope.workdir)
    if hints:
        print_all(app, parts)       # 搬移指令要整行複製：用 soft_wrap 印，不讓 rich 在中間插換行
        parts = []
        for hint in hints:
            c.print(Text(f"· {hint}", style="yellow"), soft_wrap=True)
    parts.append(section(c, "Hook", kv_table([("已載入", f"{agent.services.hooks.count()} 個（/hooks 查看）")])))

    print_all(app, parts)

@command("/hooks", "", "列出已載入的 hooks", "config")
def cmd_hooks(app: App, args: str) -> Result | None:
    c = app.console
    if not app.agent.services.hooks.specs:
        c.print("沒有設定任何 hook")
    for spec in app.agent.services.hooks.specs:
        m = f"[{spec.matcher}] " if spec.matcher else ""
        c.print(f"  {spec.event:<17} {m}{spec.name}  ({spec.source})", soft_wrap=True)
    return None

@command("/jobs", "", "開啟背景活動檢視器（檢視背景子代理、背景 Shell 與系統活動）", "config")
def cmd_jobs(app: App, args: str) -> Result | None:
    arg = args.strip().lower()
    c = app.console
    if arg:
        c.print(Text("未知的選項，請直接輸入 /jobs 開啟背景活動檢視器", style="yellow"))
        return Result(error=True)
    screen = getattr(getattr(app, "input_layer", None), "screen", None)
    open_viewer = getattr(screen, "open_activity_viewer", None)
    if callable(open_viewer) and open_viewer():
        return Result()
    now = time.monotonic()
    reg = getattr(app.agent.services, "agent_registry", None)
    jobs_mgr = getattr(app.agent.services, "jobs", None)
    reg_rows = [r for r in (reg.snapshot(now) if reg is not None else ()) if r.name != MAIN]
    sh_rows = project_shell_rows(jobs_mgr.jobs, now) if jobs_mgr is not None else []
    rows_all = [*reg_rows, *sh_rows]
    if not rows_all:
        c.print(Text("目前沒有背景活動紀錄", style="dim"))
        return Result()
    table_rows = [
        [r.title or r.name, r.kind, r.status, r.activity or "—"]
        for r in rows_all
    ]
    c.print(section(c, f"背景活動摘要（{len(table_rows)} 項）",
                    data_table(["名稱", "類型", "狀態", "活動"], table_rows, align="left", wrap_columns=(3,))))
    return Result()


@command("/agents", "", "列出所有具名代理（Named Agents）定義", "config")
def cmd_agents(app: App, args: str) -> Result | None:
    arg = args.strip().lower()
    c = app.console
    if arg not in ("", "list", "--defs"):
        c.print(Text("未知的選項，請輸入 /agents 列出具名代理，或輸入 /jobs 開啟背景活動檢視器", style="yellow"))
        return Result(error=True)
    refresh_project(app)
    defs = app.agent.services.agent_defs
    if defs is None or not (defs.agents or defs.errors):
        c.print("沒有任何具名 agent（放在 ~/.penna/agents 或 <專案>/.penna/agents 的 <名稱>.md，"
                "frontmatter 要有 description，name 缺省時使用檔名）")
        return Result()
    if defs.agents:
        labels = {"builtin": "內建", "user": "使用者", "project": "專案", "plugin": "外掛套件"}
        rows = [[a.name, labels.get(a.source, a.source), a.description] for a in (defs.agents[n] for n in defs.names())]
        c.print(section(c, f"具名 agent（{len(rows)} 個）",
                        data_table(["名稱", "來源", "說明"], rows, align="left", wrap_columns=(2,)),
                        subtitle="Agent 工具的 subagent_type 參數用名稱呼叫 · 已自動熱重載"))
    for err in defs.errors:
        c.print(Text(f"載入問題：{err}", style="yellow"), soft_wrap=True)
    return Result()

@command("/worktrees", "", "列出任務的 worktree", "config")
def cmd_worktrees(app: App, args: str) -> Result | None:
    c = app.console
    wt_mgr = app.agent.services.worktrees
    if wt_mgr is None:
        c.print("worktree 功能已關閉（AGENT_WORKTREES=false）")
        return Result()
    if not isinstance(wt_mgr, WorktreeManager):
        active = app.agent.scope.active_worktree
        if active is not None and active.is_remote:
            c.print(f"目前位於遠端 SSH worktree：{active.path}（分支 {active.branch}）")
        else:
            c.print("遠端 SSH worktree 可由 EnterWorktree / ExitWorktree / MergeWorktree 管理")
        return Result()
    wts = wt_mgr.list()
    if not wts:
        c.print("沒有任務 worktree" + ("" if wt_mgr.is_git() else "（工作目錄不是 git repo）"))
        return Result()
    rows = [[f"#{w.task_id}", w.branch, str(w.path)] for w in wts]
    c.print(section(c, f"任務 worktree（{len(wts)} 個）",
                    data_table(["任務", "分支", "路徑"], rows, align="left", wrap_columns=(2,))))
    return None

@command("/tasks", "", "列出任務清單", "plan")
def cmd_tasks(app: App, args: str) -> Result | None:
    if app.agent.services.tasks is None:
        app.console.print("這個工作階段尚未啟用任務清單。")
        return Result()
    app.console.print(app.agent.services.tasks.render(), soft_wrap=True)
    return None

@command("/session", "", "顯示對話存檔位置", "info")
def cmd_session(app: App, args: str) -> Result | None:
    app.console.print(str(app.agent.scope.session.path), soft_wrap=True)
    return None


@command("/trace", "", "管理本場 Execution Trace 錄製與匯出（SFT / ATIF）", "session")
async def cmd_trace(app: App, args: str) -> Result:
    c = app.console
    session = app.agent.scope.session
    trace = getattr(session, "trace", None)
    active = trace is not None

    if not can_prompt(app):
        if active:
            trace_root = getattr(trace, "root", "")
            c.print(Text(f"Execution Trace 錄製中：{trace_root}", style="green"), soft_wrap=True)
        else:
            c.print(Text("Execution Trace 目前未開啟", style="dim"))
        return Result()

    if not active:
        choices = [
            Choice("1", "從現在起開啟本場 Trace 錄製", "僅記錄開啟後的回合，存於 user 端", value="enable"),
            Choice("2", "取消", value="cancel"),
        ]
        picked = await ask(app.input_layer.ask_choice, "Execution Trace 狀態：未開啟", choices, default="cancel")
        if picked != "enable":
            return Result()
        enable_fn = getattr(session, "enable_trace", None)
        if not callable(enable_fn):
            c.print(Text("目前對話不支援動態開啟 Trace 錄製", style="yellow"))
            return Result(error=True)
        new_trace = enable_fn()
        trace_root = getattr(new_trace, "root", None) or getattr(getattr(session, "trace", None), "root", None)
        if trace_root is None:
            c.print(Text("目前對話無法開啟 Trace 錄製（可能為非持久化工作階段）", style="yellow"))
            return Result(error=True)
        c.print(Text(f"已開啟本場 Trace 錄製：{trace_root}", style="green"), soft_wrap=True)
        return Result()

    choices = [
        Choice("1", "匯出目前對話（SFT）", "OpenAI Chat JSONL，自動遮罩機密", value="export_sft"),
        Choice("2", "匯出目前對話（ATIF / RL）", "Harbor ATIF v2.0 NDJSON，保留完整步驟與失敗重試", value="export_atif"),
        Choice("3", "停止本場 Trace 錄製", value="disable"),
        Choice("4", "取消", value="cancel"),
    ]
    trace_root = getattr(trace, "root", None)
    prompt = f"Execution Trace 狀態：錄製中（{trace_root}）" if trace_root else "Execution Trace 狀態：錄製中"
    picked = await ask(app.input_layer.ask_choice, prompt, choices, default="cancel")
    if picked in ("export_sft", "export_atif"):
        fmt = "sft" if picked == "export_sft" else "atif"
        flush_fn = getattr(trace, "flush", None)
        if callable(flush_fn):
            flush_fn()
        if trace_root is None:
            c.print(Text("找不到目前的 Trace 目錄，無法匯出", style="red"))
            return Result(error=True)
        root_path = Path(trace_root)
        run_id = root_path.name or str(getattr(session, "id", "session")).split(".")[0]
        out_path = penna_home() / "exports" / f"{run_id}.{fmt}.jsonl"
        try:
            n = export_trace(root_path, out_path, fmt=fmt, redact=True)
        except (OSError, ValueError) as exc:
            c.print(Text(f"匯出失敗：{exc}", style="red"), soft_wrap=True)
            return Result(error=True)
        c.print(Text(f"已匯出 {n} 筆（{fmt.upper()}）到 {out_path}", style="green"), soft_wrap=True)
        return Result()
    if picked == "disable":
        disable_fn = getattr(session, "disable_trace", None)
        if not callable(disable_fn):
            c.print(Text("目前對話不支援停止 Trace 錄製", style="yellow"))
            return Result(error=True)
        disable_fn()
        c.print(Text("已停止本場 Trace 錄製（已寫入的紀錄保留於磁碟）", style="yellow"))
        return Result()
    return Result()

@command("/trust", "", "檢視或管理本專案資料夾的信任狀態（使用者層的 trust.json）", "perm")
async def cmd_trust(app: App, args: str) -> Result | None:
    sub = args.strip().lower()
    store = TrustStore.load()
    remote = getattr(app.agent.services, "remote", None)
    if remote is not None:
        trust_uri = remote.canonical_uri
        if not sub and can_prompt(app):
            trusted = store.is_trusted(trust_uri)
            state_label = "已信任" if trusted else "未信任"
            choices = [
                Choice("trust", "信任此遠端工作區", f"寫入 {trust_uri}", value="add"),
                Choice("untrust", "撤銷信任", f"移除 {trust_uri} 信任記錄", value="remove"),
                Choice("cancel", "取消", value="cancel"),
            ]
            sub = (await ask(
                app.input_layer.ask_choice,
                f"遠端工作區信任狀態：{state_label}（{trust_uri}）",
                choices,
                default="cancel" if trusted else "trust",
            )).lower()
            if not sub or sub == "cancel":
                return Result()
        if sub in ("add", "yes", "on"):
            ok = store.trust(trust_uri)
            if not ok:
                app.console.print(Text("寫入失敗", style="red"))
                return Result()
            app.cfg.restrict_project = False
            app.console.print(Text(f"已信任 {trust_uri} 並寫入 {store.path}。", style="green"), soft_wrap=True)
            return Result()
        if sub in ("remove", "rm", "revoke", "off"):
            ok = store.untrust(trust_uri)
            msg = f"已移除信任記錄（{store.path}）" if ok else "更新失敗"
            app.console.print(Text(msg, style="yellow" if ok else "red"))
            return Result()
        if sub:
            app.console.print(Text("無效的選項，請直接輸入 /trust 開啟選單", style="yellow"))
            return Result()
        trusted = store.is_trusted(trust_uri)
        rows = [
            ("遠端工作區", trust_uri),
            ("信任狀態", "已信任（持久化）" if trusted else "未持久化"),
            ("狀態檔位置", str(store.path)),
        ]
        app.console.print(section(app.console, "遠端工作區信任狀態", kv_table(rows)))
        return Result()
    workdir = app.agent.scope.workdir
    trust_root = project_trust_root(workdir)
    if not sub and can_prompt(app):
        trusted = store.is_trusted(workdir)
        state_label = "已信任" if trusted else "未信任"
        choices = [
            Choice("trust", "信任此工作區", f"寫入 {normalize_dir(trust_root)}", value="add"),
            Choice("untrust", "撤銷信任", f"移除 {normalize_dir(trust_root)} 信任記錄", value="remove"),
            Choice("cancel", "取消", value="cancel"),
        ]
        sub = (await ask(
            app.input_layer.ask_choice,
            f"工作區信任狀態：{state_label}（{normalize_dir(trust_root)}）",
            choices,
            default="cancel" if trusted else "trust",
        )).lower()
        if not sub or sub == "cancel":
            return Result()
    if sub in ("add", "yes", "on"):
        ok = store.trust(trust_root)
        if not ok:
            app.console.print(Text("寫入失敗", style="red"))
            return Result()
        app.cfg.restrict_project = False
        if callable(getattr(app.agent, "reconfigure", None)):
            app.agent.reconfigure(memory_read_only=False)
        project = app.agent.services.project
        if project is not None:
            loaded = settings_reload_inputs(project)
            if loaded is None:
                fresh = project.reloaded(trusted=True)
            else:
                skill_paths, plugin_paths, disabled_plugins = loaded
                fresh = project.reloaded(
                    skill_paths=skill_paths,
                    plugin_paths=plugin_paths,
                    disabled_plugins=disabled_plugins,
                    trusted=True,
                )
            app.agent.use_project(fresh)
            reload_agent_defs(app, fresh)
            sync_slash_commands(app, fresh)
        risks = scan_workspace_risks(workdir, cwd=workdir)
        restart_kinds = {item.kind for item in risks.items} & {"hook", "hooks", "mcp", "endpoint", "env", "permissions", "constants"}
        tail = "專案的 .env、hook、MCP 或端點設定要重新啟動 penna 才會載入。" if restart_kinds else ""
        msg = f"已信任 {normalize_dir(trust_root)} 並寫入 {store.path}；專案 Skill、Agent 與記憶已即時重載。{tail}"
        app.console.print(Text(msg, style="green"), soft_wrap=True)
        return Result()
    if sub in ("remove", "rm", "revoke", "off"):
        ok = store.untrust(trust_root)
        if normalize_dir(workdir) != normalize_dir(trust_root):
            ok = store.untrust(workdir) and ok
        msg = f"已移除信任記錄（{store.path}）" if ok else "更新失敗"
        app.console.print(Text(msg, style="yellow" if ok else "red"))
        return Result()
    if sub:
        app.console.print(Text("無效的選項，請直接輸入 /trust 開啟選單", style="yellow"))
        return Result()

    trusted = store.is_trusted(workdir)
    rows = [
        ("目前工作區", normalize_dir(workdir)),
        ("信任根目錄", normalize_dir(trust_root)),
        ("信任狀態", "已信任（持久化）" if trusted else "未持久化（沒有信任記錄；專案有風險資產時受限）"),
        ("狀態檔位置", str(store.path)),
    ]
    app.console.print(section(app.console, "工作區信任狀態", kv_table(rows)))
    return None
