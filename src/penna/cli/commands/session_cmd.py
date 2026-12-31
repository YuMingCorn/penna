"""Session lifecycle, transcript, attachment, trace, and general slash commands."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Literal

from rich.console import Console
from rich.table import Table
from rich.text import Text

import penna.cli.clipboard as clipboard
from penna import __version__
from penna.cli.banner import print_welcome
from penna.cli.commands.context_cmd import (
    build_btw_messages,
    snapshot_prefix_messages,
    strip_incomplete_trailing_tool_group,
)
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
    restore_session_permission_mode,
)
from penna.cli.commands.workspace_cmd import (
    cmd_build,
    cmd_diff,
    cmd_init,
    cmd_worktrees,
)
from penna.cli.inbox_wiring import restore_recovered_inbox
from penna.cli.lifecycle import live_background_count
from penna.cli.pager import PagerPanel
from penna.cli.theme import current_theme
from penna.cli.tui_state import Choice
from penna.cli.views import effective_window, window_fact
from penna.config.primitives import penna_home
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
from penna.trace.export import export_trace
from penna.utils.async_ops import accepts_kwarg
from penna.utils.attachments import (
    AttachmentError,
    ImageAttachment,
    load_file_attachment,
)
from penna.utils.humanize import fmt_bytes
from penna.utils.shell import current_shell

logger = logging.getLogger(__name__)

__all__ = [
    "RECAP_RESUME_HINT",
    "cmd_attach",
    "cmd_build",
    "cmd_clear",
    "cmd_copy",
    "cmd_diff",
    "cmd_exit",
    "cmd_help",
    "cmd_init",
    "cmd_new",
    "cmd_pager",
    "cmd_resume",
    "cmd_select",
    "cmd_session",
    "cmd_sessions",
    "cmd_takeover",
    "cmd_trace",
    "cmd_worktrees",
    "last_assistant_code_block",
    "last_assistant_text",
    "print_help",
]

# Backward-compatible private aliases for existing direct session_cmd test imports.
_build_btw_messages = build_btw_messages
_snapshot_prefix_messages = snapshot_prefix_messages
_strip_incomplete_trailing_tool_group = strip_incomplete_trailing_tool_group


def print_help(console: Console) -> None:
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
    return None


@command("/exit", "", "離開（空白輸入框按 Ctrl-D 也行，全螢幕要連按兩次）", "general", aliases=("/quit", "/q"))
async def cmd_exit(app: App, args: str) -> Result:
    n = live_background_count(app.agent)
    layer = app.input_layer
    if n > 0 and layer is not None and bool(getattr(layer, "is_interactive_tty", False)):
        ans = await ask(
            layer.ask_choice,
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
    return None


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


def last_assistant_text(messages: Iterable[Mapping[str, object]]) -> str | None:
    """回傳對話裡最後一則非空白的助理回覆文字；沒有時回傳 None。"""
    for m in reversed(list(messages)):
        if m.get("role") != "assistant":
            continue
        body = _message_text(m.get("content")).strip()
        if body:
            return body
    return None


_FENCED_CODE_RX = re.compile(r"```[^\n`]*\n(.*?)```", re.DOTALL)


def last_assistant_code_block(messages: Iterable[Mapping[str, object]]) -> str | None:
    """回傳對話裡最後一段助理回覆中的 fenced code block 內容；沒有時回傳 None。"""
    for m in reversed(list(messages)):
        if m.get("role") != "assistant":
            continue
        body = _message_text(m.get("content"))
        matches = _FENCED_CODE_RX.findall(body)
        if matches:
            return str(matches[-1]).rstrip("\r\n")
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
    messages: list[dict[str, object]] = []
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


def _recent_replay_messages(
    messages: Sequence[Mapping[str, object]],
    max_turns: int = 4,
) -> tuple[list[tuple[str, str]], int]:
    """取出最近 max_turns 輪的 user／assistant 文字訊息，回傳 (清單, 前面略過的訊息數)。"""
    items: list[tuple[str, str]] = []
    for m in messages:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        body = _message_text(m.get("content")).strip()
        if not body:
            continue
        items.append((str(role), body))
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
    if old is not new and callable(release_fn := getattr(old, "release_controller", None)):
        try:
            release_fn()
        except OSError:
            logger.debug("old session controller lease release failed", exc_info=True)
    app.agent.adopt_session(new)
    restore_session_permission_mode(app, new)
    layer = app.input_layer
    set_session = getattr(layer, "set_session", None)
    if callable(set_session):
        set_session(new)
    if getattr(new, "persist", False) or getattr(new, "controller_read_only", False):
        if getattr(new, "controller_lease", None) is None and callable(acq_fn := getattr(new, "acquire_controller", None)):
            acq_fn("cli")
    if hasattr(app.renderer, "spills_dir"):
        new_layout = getattr(new, "layout", None)
        raw_spills = getattr(new_layout, "spills_dir", None) if getattr(new, "persist", False) else None
        app.renderer.spills_dir = raw_spills if isinstance(raw_spills, Path) else None
    screen = active_screen(app)
    if new.messages and screen is not None and callable(getattr(screen, "clear_transcript", None)):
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
    restore_recovered_inbox(new, layer, screen, app.console, emit_notices=False)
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
    return await _switch_session(app, Session.create(
        app.agent.scope.workdir,
        persist=old.persist,
        traces_root=old.traces_root,
        workspace_key=_session_workspace_key(app),
    ))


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

    if accepts_kwarg(session.replace, "defer_disk"):
        session.replace([], defer_disk=True)
    else:
        session.replace([])
    app.agent.scope.injected_memories.clear()
    app.agent.services.memory_extractor.reset(0)
    if accepts_kwarg(app.agent.discard_sidecar, "defer_disk"):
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
    except (AttributeError, TypeError):
        fact = None
    try:
        ctx_tokens = effective_window(app.agent, app.cfg) if configured else 0
    except (AttributeError, TypeError, ValueError):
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
            if accepts_kwarg(app.agent.end_session, "snapshot_messages"):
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
    return None


@command("/resume", "", "選擇並接續對話存檔", "session", interactive_empty=True)
async def cmd_resume(app: App, args: str) -> Result:
    ws_key = _session_workspace_key(app)
    target = args.strip()
    layer = app.input_layer
    if not target:
        if not can_prompt(app) or layer is None:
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
        target = await ask(layer.ask_choice, "選擇要接續的對話存檔：", choices)
        if not target:
            return Result()
    if target.removesuffix(".jsonl") == app.agent.scope.session.id:
        app.console.print(Text(f"已經在對話 {app.agent.scope.session.id} 中", style="dim"))
        return Result()
    try:
        s = Session.load(
            app.agent.scope.workdir,
            target,
            app.agent.scope.session.traces_root,
            workspace_key=ws_key,
        )
    except FileNotFoundError as e:
        app.console.print(Text(str(e), style="red"))
        return Result()
    return await _switch_session(app, s)


@command("/copy", "", "複製最後一則助理回覆或最後一段程式碼區塊", "session")
async def cmd_copy(app: App, args: str) -> Result | None:
    c = app.console
    raw = args.strip().lower()
    layer = app.input_layer
    if not raw and can_prompt(app) and layer is not None:
        choices = [
            Choice("last", "複製最後回覆", value="last"),
            Choice("code", "複製最後程式碼區塊", value="code"),
        ]
        mode = (await ask(layer.ask_choice, "選擇要複製的內容：", choices, default="last")).lower()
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
    layer = app.input_layer

    if not can_prompt(app) or layer is None:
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
        picked = await ask(layer.ask_choice, "Execution Trace 狀態：未開啟", choices, default="cancel")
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
    picked = await ask(layer.ask_choice, prompt, choices, default="cancel")
    if picked in ("export_sft", "export_atif"):
        fmt: Literal["sft", "atif"] = "sft" if picked == "export_sft" else "atif"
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
