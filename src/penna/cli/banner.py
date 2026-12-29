"""Startup welcome banner rendering and segment caching for the terminal UI."""

from __future__ import annotations

from functools import lru_cache

from rich.console import Console, Group, RenderableType
from rich.padding import Padding
from rich.segment import Segment, Segments
from rich.table import Table
from rich.text import Text

from penna.cli.quill import quill
from penna.cli.render import kv_table, safe
from penna.cli.theme import current_theme
from penna.config.primitives import mask_url_password
from penna.utils.humanize import fmt_tokens_si

_TIPS = (
    ("/help", " 看指令"),
    ("/mode", " 切換權限"),
    ("?", " 快捷鍵"),
    ("Esc", " 中斷"),
    ("F2", " 選取"),
    ("Ctrl+C", " 中斷"),
)


def _fmt_tokens(n: int) -> str:
    return fmt_tokens_si(n)


def _brand_text(name: str = "penna") -> Text:
    colors = current_theme().brand_colors
    out = Text()
    for i, ch in enumerate(name):
        out.append(ch, style=f"bold {colors[i % len(colors)]}")
    return out


def _tips_line(encoding: str | None) -> Text:
    t = current_theme()
    sep = safe(encoding, " · ")
    tips = Text()
    for i, (key, desc) in enumerate(_TIPS):
        if i:
            tips.append(sep, style="dim")
        tips.append(key, style=t.highlight_fg)
        tips.append(desc, style="dim")
    return tips


UNCONFIGURED_MODEL_LABEL = "未設定（輸入 /model 新增節點）"


@lru_cache(maxsize=16)
def _welcome_cached(
    theme_name: str,
    encoding: str | None,
    version: str,
    model: str,
    base_url: str,
    context_tokens: int,
    workdir: str,
    mode: str,
    shell: str,
    session_id: str,
    resumed_messages: int,
    context_source: str,
    configured: bool,
    restricted: bool,
    sandbox: str = "",
    remote: str = "",
) -> RenderableType:
    # 框裡的符號（✻ 與 ·）也要降級：cp950 / ascii 終端機印不出 ✻，
    # 不處理的話 console.print 會直接 UnicodeEncodeError，整個啟動畫面崩掉。
    _ = theme_name
    t = current_theme()
    border = t.accent
    head = Text()
    head.append(safe(encoding, "✻ "), style=f"bold {t.highlight_fg}")
    head.append("Welcome to ", style="bold")
    head.append_text(_brand_text("penna"))
    head.append(f"  v{version}", style="dim")

    if configured and context_tokens > 0:
        ctx_val = Text()
        ctx_val.append(f"{_fmt_tokens(context_tokens)} tokens", style=t.highlight_fg)
        if context_source:
            ctx_val.append(f"（{context_source}）", style="dim")
    else:
        ctx_val = Text("—", style="dim")

    sess_val = Text(session_id, style=t.fg_secondary)
    if resumed_messages:
        sess_val.append(f"（接續，{resumed_messages} 則訊息）", style=t.info_alt)

    model_val = (Text(model or "(自動偵測)", style="bold") if configured
                 else Text(UNCONFIGURED_MODEL_LABEL, style=t.status_warn))
    service_val = (Text(mask_url_password(base_url), style=t.fg_secondary) if configured and base_url
                   else Text("—", style="dim"))

    mode_styles = {
        "plan": f"bold {t.mode_plan}",
        "acceptEdits": f"bold {t.mode_accept_edits}",
        "accept_edits": f"bold {t.mode_accept_edits}",
        "auto": f"bold {t.mode_auto}",
        "bypassPermissions": f"bold {t.status_warn}",
        "bypass": f"bold {t.status_warn}",
        "dontAsk": f"bold {t.status_warn}",
    }

    rows: list[tuple[str, str | Text]] = [
        ("模型", model_val),
        ("Shell", Text(shell, style=t.highlight_fg) if shell else ""),
        ("服務", service_val),
        ("上下文", ctx_val),
    ]
    if remote:
        rows.append(("遠端", Text(remote, style=f"bold {t.highlight_fg}")))
    rows.extend([
        ("工作目錄", Text(workdir, style=t.secondary)),
        ("權限模式", Text(mode, style=mode_styles.get(mode, f"bold {border}"))),
        ("對話", sess_val),
    ])
    if sandbox:
        sb_style = t.mode_auto if sandbox.startswith("hard") else t.status_warn
        rows.append(("沙盒", Text(sandbox, style=sb_style)))
    if restricted:
        rows.append(("信任狀態", Text("受限模式（專案設定/Skill/Agent 未載入，輸入 /trust 管理）", style=t.status_warn)))
    info = Group(head, Text(""), kv_table(rows))
    grid = Table.grid(padding=(0, 3))
    grid.add_column(no_wrap=True)
    grid.add_column(overflow="fold")
    grid.add_row(quill(encoding, ascii_style=f"bold {border}"), info)
    hairline = Text(safe(encoding, "─") * 48, style=t.rule)
    return Padding(Group(grid, Text(""), _tips_line(encoding), hairline), (1, 1, 0, 1))


_WELCOME_SEGMENTS_CACHE: dict[
    tuple[int, int, str, bool, bool, str | None, bool],
    tuple[RenderableType, tuple[Segment, ...]],
] = {}


def clear_welcome_cache() -> None:
    _welcome_cached.cache_clear()
    _WELCOME_SEGMENTS_CACHE.clear()


def welcome(*, encoding: str | None = "utf-8", version: str, model: str = "", base_url: str = "",
            context_tokens: int = 0, workdir: str, mode: str, shell: str = "", session_id: str,
            resumed_messages: int = 0, context_source: str = "",
            model_configured: bool | None = None, restricted: bool = False,
            sandbox: str = "", remote: str = "") -> RenderableType:
    theme_name = current_theme().name
    configured = bool((model or "").strip() or (base_url or "").strip()) if model_configured is None else bool(model_configured)
    return _welcome_cached(
        theme_name,
        encoding,
        version,
        model,
        base_url,
        context_tokens,
        workdir,
        mode,
        shell,
        session_id,
        resumed_messages,
        context_source,
        configured,
        bool(restricted),
        sandbox,
        remote,
    )


def print_welcome(
    console: Console,
    *,
    version: str,
    model: str = "",
    base_url: str = "",
    context_tokens: int = 0,
    workdir: str,
    mode: str,
    shell: str = "",
    session_id: str,
    resumed_messages: int = 0,
    context_source: str = "",
    model_configured: bool | None = None,
    restricted: bool = False,
    sandbox: str = "",
    remote: str = "",
) -> None:
    renderable = welcome(
        encoding=console.encoding,
        version=version,
        model=model,
        base_url=base_url,
        context_tokens=context_tokens,
        workdir=workdir,
        mode=mode,
        shell=shell,
        session_id=session_id,
        resumed_messages=resumed_messages,
        context_source=context_source,
        model_configured=model_configured,
        restricted=restricted,
        sandbox=sandbox,
        remote=remote,
    )
    opts = console.options
    key = (
        id(renderable),
        opts.max_width,
        opts.encoding,
        opts.legacy_windows,
        opts.ascii_only,
        console.color_system,
        console.no_color,
    )
    entry = _WELCOME_SEGMENTS_CACHE.get(key)
    if entry is not None and entry[0] is renderable:
        segs = entry[1]
    else:
        segs = tuple(console.render(renderable, opts))
        if len(_WELCOME_SEGMENTS_CACHE) >= 16:
            _WELCOME_SEGMENTS_CACHE.pop(next(iter(_WELCOME_SEGMENTS_CACHE)))
        _WELCOME_SEGMENTS_CACHE[key] = (renderable, segs)
    console.print(Segments(segs), end="")
