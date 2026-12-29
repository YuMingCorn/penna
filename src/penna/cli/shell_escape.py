"""Local and remote shell escape execution with secret redaction and context formatting."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console
from rich.text import Text

from penna.cli.history import mask_command_secrets
from penna.cli.render import (
    CARD_STATE_STYLE,
    fmt_s,
    output_lines,
    result_rows,
    tool_head,
)
from penna.cli.tui_state import Activity, CardState, ToolCard, idle
from penna.config.defaults import int_constant
from penna.config.primitives import env_copy, is_placeholder_api_key, mask_url_password
from penna.tools.remote import RemoteError
from penna.utils.humanize import fmt_bytes
from penna.utils.redact import MIN_LITERAL_SECRET_CHARS, redact_secrets
from penna.utils.shell import (
    CAPTURE_LIMIT,
    MAX_STREAM_BYTES,
    PIPE_CLOSE_GRACE_S,
    PROGRESS_INTERVAL_S,
    PROGRESS_STEP_BYTES,
    HeadAndTail,
    decode,
    spawn,
    wait_exited,
)

if TYPE_CHECKING:
    from penna.cli.commands import App
    from penna.tools.remote import RemoteWorkspace
    from penna.utils.shell import ProcessTreeLike

USER_SHELL_USAGE = "用法：!<指令> 直接執行本機 Shell 並將輸出納入上下文"
USER_SHELL_ACTIVITY = "執行本機 Shell…"
USER_REMOTE_SHELL_ACTIVITY = "執行遠端 Shell…"


@dataclass(frozen=True)
class UserShellResult:
    command: str
    exit_code: int | None
    output: str
    truncated: bool
    cancelled: bool
    duration_s: float


def _known_secrets(app: object) -> tuple[str, ...]:
    secrets: list[str] = []
    agent = getattr(app, "agent", None)
    services = getattr(agent, "services", None)
    child_env = getattr(services, "child_env", None)
    if child_env is not None:
        for cred in getattr(child_env, "credentials", ()) or ():
            if isinstance(cred, str) and len(cred) >= MIN_LITERAL_SECRET_CHARS:
                secrets.append(cred)
    for holder in (getattr(app, "cfg", None), getattr(agent, "lead_model", None)):
        key = getattr(holder, "api_key", None)
        if isinstance(key, str) and not is_placeholder_api_key(key) and len(key.strip()) >= MIN_LITERAL_SECRET_CHARS:
            secrets.append(key.strip())
    return tuple(dict.fromkeys(secrets))


def _scrub(text: str, known_secrets: Iterable[str] = ()) -> str:
    masked = mask_command_secrets(text)
    masked = mask_url_password(masked)
    return redact_secrets(masked, known_secrets)


_SHELL_TAG_RX = re.compile(r"<(/?)(user-shell-command)", re.IGNORECASE)


def _escape_tag(text: str) -> str:
    return _SHELL_TAG_RX.sub(r"<\\\1\2", text)


def _trim_body(body: str, room: int) -> str:
    if room <= 0:
        return ""
    if len(body) <= room:
        return body
    marker = "\n... [omitted] ...\n"
    if room <= len(marker) + 20:
        return body[:room]
    keep = room - len(marker)
    head = keep * 2 // 3
    tail = keep - head
    return body[:head] + marker + (body[-tail:] if tail > 0 else "")


def format_user_shell_context(
    res: UserShellResult,
    *,
    max_chars: int | None = None,
    known_secrets: Iterable[str] = (),
) -> str:
    """將本機 `!` Shell 執行結果格式化為密鑰遮罩且受字數上限約束的上下文區塊。"""
    limit = int_constant("USER_SHELL_CONTEXT_CHARS") if max_chars is None else max(1, int(max_chars))
    masked_cmd = _escape_tag(_scrub(res.command, known_secrets)).replace("\r\n", "\n").replace("\r", "\n").strip()
    redacted_out = _escape_tag(_scrub(res.output, known_secrets)).replace("\r\n", "\n").replace("\r", "\n").strip()
    code_str = "cancelled" if res.cancelled and res.exit_code is None else str(res.exit_code)

    header_lines = [
        "<user-shell-command>",
        f"$ {masked_cmd}",
        f"exit_code: {code_str}",
    ]
    if res.cancelled:
        header_lines.append("cancelled: true")
    header = "\n".join(header_lines)
    footer = "\n</user-shell-command>"

    body = redacted_out or ("(cancelled)" if res.cancelled else "(no output)")
    trunc_suffix = "\n(truncated)"
    raw_full = f"{header}\n{body}{footer}"
    if not res.truncated and len(raw_full) <= limit:
        return raw_full

    room = limit - len(header) - 1 - len(trunc_suffix) - len(footer)
    if room < 0:
        avail_for_cmd = limit - (len(header) - len(masked_cmd)) - 1 - len("(truncated)") - len(footer)
        if avail_for_cmd <= 0:
            masked_cmd = ""
        elif avail_for_cmd == 1:
            masked_cmd = "…"
        elif avail_for_cmd < len(masked_cmd):
            masked_cmd = masked_cmd[: avail_for_cmd - 1] + "…"
        header_lines[1] = f"$ {masked_cmd}"
        header = "\n".join(header_lines)
        room = max(0, limit - len(header) - 1 - len(trunc_suffix) - len(footer))

    if len(body) > room:
        body = _trim_body(body, room)
    body_part = f"{body}{trunc_suffix}" if body else "(truncated)"
    result = f"{header}\n{body_part}{footer}"
    if len(result) > limit:
        return result[:limit]
    return result


def _cmd_summary(masked_cmd: str) -> str:
    single = masked_cmd.replace("\r\n", "\\n").replace("\n", "\\n").strip()
    limit = int_constant("ARG_PREVIEW_CHARS")
    return single if len(single) <= limit else single[: limit - 1] + "…"


def _render_console_result(
    console: Console,
    res: UserShellResult,
    masked_cmd: str,
    *,
    spill_path: str = "",
) -> None:
    state = "canceled" if res.cancelled else ("error" if res.exit_code not in (0, None) else "success")
    head = tool_head(console, "!Shell", "lead", _cmd_summary(masked_cmd), CARD_STATE_STYLE[state])
    meta: list[str] = []
    if res.cancelled:
        meta.append("cancelled")
    elif res.exit_code is not None:
        meta.append(f"exit {res.exit_code}")
    dur = fmt_s(res.duration_s)
    if dur:
        meta.append(dur)
    if meta:
        head.append(f" ({' · '.join(meta)})", style="dim")
    console.print(head, soft_wrap=True)

    text = res.output.strip()
    if text:
        lines = output_lines(text, False)
        hint = f" · 完整輸出已存至 {spill_path}（/pager 檢視）" if spill_path else ""
        rows, more = result_rows(
            console,
            lines,
            is_diff=False,
            is_error=(state == "error"),
            limit=int_constant("RESULT_PREVIEW_LINES"),
            chars=len(text),
            hint=hint,
        )
        for row_text, style in rows:
            console.print(Text(row_text, style=style), soft_wrap=True)
        if more is not None:
            console.print(Text(more[0], style=more[1]), soft_wrap=True)
    elif not res.cancelled:
        rows, _ = result_rows(
            console,
            ["(no output)"],
            is_diff=False,
            is_error=(state == "error"),
            limit=1,
            chars=0,
        )
        for row_text, style in rows:
            console.print(Text(row_text, style=style), soft_wrap=True)

    if res.cancelled:
        console.print(Text("· 已中斷", style="dim"))


def _uncancel_current() -> None:
    cur = asyncio.current_task()
    if cur is not None:
        while cur.cancelling():
            cur.uncancel()


async def _run_remote_user_shell(
    remote: RemoteWorkspace,
    command: str,
    *,
    card: ToolCard | None,
    on_card: Callable[[ToolCard], None] | None,
) -> tuple[int | None, str, bool, bool, str, ToolCard | None]:
    total_bytes = 0
    reported_bytes = 0
    reported_at = time.perf_counter() - PROGRESS_INTERVAL_S
    active_card = card

    def _on_chunk(chunk: str) -> None:
        nonlocal total_bytes, reported_bytes, reported_at, active_card
        total_bytes += len(chunk.encode("utf-8", errors="replace"))
        if active_card is not None and on_card is not None and total_bytes - reported_bytes >= PROGRESS_STEP_BYTES:
            now = time.perf_counter()
            if now - reported_at >= PROGRESS_INTERVAL_S:
                reported_bytes, reported_at = total_bytes, now
                active_card = replace(active_card, progress=f"已讀取 {fmt_bytes(total_bytes)}")
                on_card(active_card)

    try:
        res = await remote.run_bash(
            command,
            max_stream_bytes=MAX_STREAM_BYTES,
            on_chunk=_on_chunk,
        )
    except asyncio.CancelledError:
        _uncancel_current()
        return None, "", False, True, "", active_card
    except RemoteError as err:
        return 1, "", False, False, f"Error: {err}", active_card

    out = res.output
    if res.timed_out and not out.strip():
        out = "Error: remote command timed out"
    return res.exit_code, out, res.output_truncated, res.cancelled, "", active_card


async def run_user_shell(command: str, app: App) -> UserShellResult:
    """在本地端或遠端 SSH 直接執行使用者以 `!` 觸發的 Shell 指令。

    繞過 PermissionEngine 與 Plan Mode（因屬人類直接操作），更新活動列、
    支援 Esc / Task 取消並清除整棵子行程樹、密鑰遮罩輸出並寫入 Session WAL。
    """
    agent = app.agent
    scope = getattr(agent, "scope", None)
    workdir = Path(getattr(scope, "workdir", None) or Path.cwd())
    services = getattr(agent, "services", None)
    remote: RemoteWorkspace | None = getattr(services, "remote", None)
    child_env = getattr(services, "child_env", None)
    env = child_env.environ_without_secrets() if child_env is not None else env_copy()
    known = _known_secrets(app)
    masked_cmd = _scrub(command, known)
    renderer = getattr(app, "renderer", None)
    ui_store = getattr(renderer, "ui_store", None)
    card_sink = getattr(renderer, "card_sink", None)

    started = time.monotonic()
    card: ToolCard | None = None
    activity_label = USER_REMOTE_SHELL_ACTIVITY if remote is not None else USER_SHELL_ACTIVITY
    if ui_store is not None:
        ui_store.update(lambda s: replace(s, activity=Activity(activity_label), request_started=started))
    if renderer is not None and card_sink is not None:
        renderer._card_seq += 1
        card = ToolCard(f"shell{renderer._card_seq}", "!Shell", "lead", _cmd_summary(masked_cmd), state="running")
        renderer._set_card(card)

    buf = HeadAndTail(CAPTURE_LIMIT)
    total_bytes = 0
    reported_bytes = 0
    reported_at = time.perf_counter() - PROGRESS_INTERVAL_S
    stream_truncated = False
    cancelled = False
    exit_code: int | None = None
    spawn_error = ""
    remote_output: str | None = None

    proc: asyncio.subprocess.Process | None = None
    tree: ProcessTreeLike | None = None
    reader: asyncio.Task[None] | None = None

    try:
        if remote is not None:
            exit_code, remote_output, stream_truncated, cancelled, spawn_error, card = await _run_remote_user_shell(
                remote,
                command,
                card=card,
                on_card=renderer._set_card if renderer is not None else None,
            )
        else:
            try:
                proc, tree = await spawn(command, workdir, env=env)
            except OSError as exc:
                spawn_error = f"Error: {exc}"
            else:
                async def _read_output() -> None:
                    nonlocal total_bytes, reported_bytes, reported_at, stream_truncated, card
                    if proc is None or tree is None:
                        raise RuntimeError("shell process was not started")
                    stream = proc.stdout
                    if stream is None:
                        return
                    while chunk := await stream.read(65536):
                        if stream_truncated:
                            continue
                        if total_bytes + len(chunk) > MAX_STREAM_BYTES:
                            chunk = chunk[: MAX_STREAM_BYTES - total_bytes]
                            stream_truncated = True
                            tree.kill()
                        buf.add(chunk)
                        total_bytes += len(chunk)
                        if card is not None and renderer is not None and total_bytes - reported_bytes >= PROGRESS_STEP_BYTES:
                            now = time.perf_counter()
                            if now - reported_at >= PROGRESS_INTERVAL_S:
                                reported_bytes, reported_at = total_bytes, now
                                card = replace(card, progress=f"已讀取 {fmt_bytes(total_bytes)}")
                                renderer._set_card(card)

                reader = asyncio.create_task(_read_output())
                try:
                    await wait_exited(proc)
                    try:
                        async with asyncio.timeout(PIPE_CLOSE_GRACE_S):
                            await asyncio.shield(reader)
                    except TimeoutError:
                        tree.kill()
                except asyncio.CancelledError:
                    cancelled = True
                    _uncancel_current()
                    try:
                        await tree.terminate()
                    except asyncio.CancelledError:
                        _uncancel_current()
                        tree.kill()
                finally:
                    tree.kill()
                    if reader is not None:
                        try:
                            async with asyncio.timeout(PIPE_CLOSE_GRACE_S):
                                await reader
                        except (TimeoutError, asyncio.CancelledError, OSError, ValueError):
                            reader.cancel()
                            await asyncio.gather(reader, return_exceptions=True)
                    try:
                        async with asyncio.timeout(PIPE_CLOSE_GRACE_S):
                            await proc.wait()
                    except (TimeoutError, asyncio.CancelledError, OSError, ValueError):
                        pass
                    exit_code = proc.returncode
    finally:
        if ui_store is not None:
            ui_store.update(idle)

    duration_s = max(0.0, time.monotonic() - started)
    if spawn_error:
        raw_output = spawn_error
    elif remote_output is not None:
        raw_output = remote_output
    else:
        raw_output = decode(buf.value())
    redacted_output = _scrub(raw_output, known)
    max_chars = int_constant("USER_SHELL_CONTEXT_CHARS")
    truncated = stream_truncated or bool(buf._omitted) or len(redacted_output) > max_chars

    result = UserShellResult(
        command=masked_cmd,
        exit_code=exit_code,
        output=redacted_output,
        truncated=truncated,
        cancelled=cancelled,
        duration_s=duration_s,
    )

    spill_title = f"!{_cmd_summary(masked_cmd)}"
    if card is not None and renderer is not None:
        card_state: CardState = (
            "canceled" if cancelled else ("error" if exit_code not in (0, None) or spawn_error else "success")
        )
        card_content = redacted_output.strip() or "(no output)"
        if card_state == "error" and exit_code is not None and not spawn_error:
            card_content = f"[exit code {exit_code}]\n{card_content}"
        spill_path = renderer.maybe_spill(spill_title, card_content, is_diff=False)
        renderer._set_card(
            replace(
                card,
                state=card_state,
                content=card_content,
                progress="",
                duration_s=duration_s,
                spill_path=spill_path,
            )
        )
        if cancelled:
            app.console.print(Text("· 已中斷", style="dim"))
    else:
        text = result.output.strip()
        spill_path = renderer.maybe_spill(spill_title, text, is_diff=False) if renderer is not None and text else ""
        _render_console_result(app.console, result, masked_cmd, spill_path=spill_path)

    session = getattr(scope, "session", None)
    record_fn = getattr(session, "record_user_shell", None)
    if callable(record_fn):
        record_fn(format_user_shell_context(result, max_chars=max_chars, known_secrets=known))

    return result
