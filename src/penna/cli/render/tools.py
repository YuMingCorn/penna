"""Tool-specific rendering registry, diff formatting, argument previews, and result summaries."""

from __future__ import annotations

import json
import os
import posixpath
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from rich.console import Console
from rich.text import Text

from penna.cli.render.primitives import UNPARSEABLE_ARGS_LABEL, fmt_n, glyph, safe
from penna.cli.theme import current_theme
from penna.cli.tui_state import ToolCard, ToolMeta
from penna.config.defaults import int_constant
from penna.tools.ask_user import call_headers, result_summary
from penna.tools.files import preview_file_change
from penna.utils import events as ev

_STYLE_EDIT = ("#a855f7", "bold #d8b4fe")
_STYLE_EXEC = ("#f59e0b", "bold #fde047")
_STYLE_AGENT = ("#ec4899", "bold #f9a8d4")
_STYLE_NET = ("#14b8a6", "bold #5eead4")
_STYLE_READ = ("#38bdf8", "bold #7dd3fc")
_STYLE_DEFAULT = ("#34d399", "bold #67e8f9")

_TOOL_STYLE_RULES: tuple[tuple[tuple[str, ...], tuple[str, str]], ...] = (
    (("edit", "write", "patch", "update", "create", "delete", "remove", "mkdir"), _STYLE_EDIT),
    (("bash", "shell", "exec", "command", "run_", "terminal", "job"), _STYLE_EXEC),
    (("task", "agent", "team", "worktree", "askuser", "ask_user"), _STYLE_AGENT),
    (("web", "browser", "fetch", "http", "url"), _STYLE_NET),
    (("read", "glob", "grep", "search", "find", "list", "ls", "symbol", "view", "stat", "diff", "git"), _STYLE_READ),
)

_GREP_OUTPUT_MODES = ("content", "files_with_matches", "count")
_GLOB_TRUNC_RX = re.compile(r"^\.\.\. \((\d+) more; narrow the pattern\)$")
_GREP_TRUNC_RX = re.compile(r"^\.\.\. \((\d+) more matches; continue with offset=\d+\)$")
_GREP_CONTENT_MATCH_RX = re.compile(r"^(.+?):(\d+):")
_GREP_CONTEXT_RX = re.compile(r"^(.+?)-(\d+)-")
_GREP_COUNT_RX = re.compile(r"^(.+):(\d+)$")
_READ_IMAGE_RX = re.compile(r"^\[Image:\s*.+\((image/[^,]+),\s*\d+\s*bytes(?:,\s*(\d+x\d+))?")
_READ_DIR_PAST_RX = re.compile(r"^\(offset \d+ is past the end: the directory has (\d+) entries\)")
_READ_FILE_PAST_RX = re.compile(r"^\(offset \d+ is past the end: the file has (\d+) lines\)")
_READ_PAGING_RX = re.compile(r"^\.\.\. \((\d+) more lines; continue with offset=\d+(?:, limit=\d+)?\)$")
_READ_NUMBERED_RX = re.compile(r"^\s*\d+\t")

_MODEL_QUANT_SUFFIX_RX = re.compile(
    r"(?:[-_.:](?:gguf|gptq|awq|exl2|fp16|fp8|bf16|f16|f32|int4|int8|"
    r"iq\d(?:_[a-z0-9]+)*|q\d(?:_[a-z0-9]+)*|mxfp\d))$",
    re.IGNORECASE,
)


class _FormatArgsFn(Protocol):
    def __call__(
        self,
        args: Mapping[str, object],
        workdir: Path | None,
        /,
        *,
        is_remote: bool = False,
        remote_cwd: str | None = None,
    ) -> str: ...


@dataclass(frozen=True)
class ToolRenderSpec:
    style: tuple[str, str] | None = None
    extract_meta: Callable[[Mapping[str, object]], ToolMeta | None] | None = None
    format_args: _FormatArgsFn | None = None
    summarize: Callable[[str, ToolMeta | None], str | None] | None = None
    preview_approval: Callable[[Console, ev.PermissionRequest, Path | None], bool] | None = None
    transform_result: Callable[[str], str] | None = None


def strip_diff_headers(lines: list[str]) -> list[str]:
    out, in_header = [], True
    for ln in lines:
        if ln.startswith("diff --git"):
            in_header = True
        elif ln.startswith("@@"):
            in_header = False
        elif in_header and ln.startswith(("--- ", "+++ ", "index ")):
            continue
        out.append(ln)
    return out


def diff_line_style(line: str) -> str:
    if line.startswith("+"):
        return "green"
    if line.startswith("-"):
        return "red"
    if line.startswith("diff --git"):
        return "bold"
    return "cyan dim" if line.startswith("@@") else "dim"


def fmt_args(args: Mapping[str, object]) -> str:
    if not args:
        return ""
    if len(args) == 1:
        val = next(iter(args.values()))
        s = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
    else:
        s = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in args.items())
    s = s.replace("\n", "\\n")
    limit = int_constant("ARG_PREVIEW_CHARS")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _clip_arg(s: str) -> str:
    s = s.replace("\n", "\\n")
    limit = int_constant("ARG_PREVIEW_CHARS")
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _pos_int(val: object) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val if val > 0 else None
    if isinstance(val, str):
        s = val.strip()
        if s.isascii() and s.isdigit():
            n = int(s)
            return n if n > 0 else None
    return None


def _rel_if_inside(target: Path, base: Path) -> str | None:
    try:
        rel = target.relative_to(base)
        return "." if str(rel) == "." else rel.as_posix()
    except ValueError:
        pass
    if os.name == "nt":
        t_parts = target.parts
        b_parts = base.parts
        if (len(t_parts) >= len(b_parts)
                and tuple(p.casefold() for p in t_parts[:len(b_parts)]) == tuple(p.casefold() for p in b_parts)):
            tail = t_parts[len(b_parts):]
            return "." if not tail else "/".join(tail)
    return None


def _shorten_remote_posix(raw: str, remote_cwd: str | None = None) -> str:
    if not raw or not raw.strip() or not raw.startswith("/"):
        return raw
    if not remote_cwd or not remote_cwd.startswith("/"):
        return raw
    norm_cwd = posixpath.normpath(remote_cwd)
    if norm_cwd.startswith("//"):
        norm_cwd = "/" + norm_cwd.lstrip("/")
    norm_raw = posixpath.normpath(raw)
    if norm_raw.startswith("//"):
        norm_raw = "/" + norm_raw.lstrip("/")
    if norm_raw == norm_cwd:
        return "."
    prefix = "/" if norm_cwd == "/" else norm_cwd + "/"
    if norm_raw.startswith(prefix):
        return norm_raw[len(prefix):]
    return raw


def shorten_path(
    raw: str,
    workdir: Path | None = None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    if not raw or not raw.strip():
        return raw
    if is_remote:
        return _shorten_remote_posix(raw, remote_cwd)
    candidate = Path(raw)
    if not candidate.is_absolute():
        return raw
    try:
        target = candidate.resolve(strict=False)
    except OSError:
        target = Path(os.path.normpath(raw))
    if workdir is not None:
        try:
            base = Path(workdir).resolve(strict=False)
        except OSError:
            base = Path(os.path.normpath(str(workdir)))
        rel = _rel_if_inside(target, base)
        if rel is not None:
            return rel
    try:
        home = Path.home().resolve(strict=False)
    except (RuntimeError, OSError):
        home = None
    if home is not None:
        rel = _rel_if_inside(target, home)
        if rel is not None:
            return "~" if rel == "." else f"~/{rel}"
    return raw


def short_model_label(model: str) -> str:
    s = model.strip()
    if not s:
        return ""
    if len(s) > 28 and "/" in s:
        s = s.rsplit("/", 1)[-1]
    while True:
        stripped = _MODEL_QUANT_SUFFIX_RX.sub("", s)
        if not stripped or stripped == s:
            break
        s = stripped
    if len(s) > 28:
        return s[:27] + "…"
    return s


def _extract_grep_meta(args: Mapping[str, object]) -> ToolMeta:
    raw_mode = args.get("output_mode")
    if isinstance(raw_mode, str) and raw_mode.strip():
        mode = raw_mode.strip()
        if mode not in _GREP_OUTPUT_MODES:
            mode = ""
    else:
        mode = "files_with_matches" if args.get("files_only") else "content"
    return ToolMeta(output_mode=mode)


def _fmt_ask_user_args(
    args: Mapping[str, object],
    _workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    return call_headers(args) or fmt_args(args)


def _fmt_glob_args(
    args: Mapping[str, object],
    workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    pattern = str(args.get("pattern") or "").strip()
    raw_path = str(args.get("path") or "").strip()
    path = shorten_path(raw_path, workdir, is_remote=is_remote, remote_cwd=remote_cwd) if raw_path else ""
    if not pattern:
        return fmt_args(args)
    return _clip_arg(f"{pattern} in {path}" if path and path != "." else pattern)


def _fmt_grep_args(
    args: Mapping[str, object],
    workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    pattern = str(args.get("pattern") or "")
    raw_path = str(args.get("path") or "").strip()
    path = shorten_path(raw_path, workdir, is_remote=is_remote, remote_cwd=remote_cwd) if raw_path else ""
    file_glob = str(args.get("glob") or "").strip()
    if not pattern:
        return fmt_args(args)
    result = pattern
    if path and path != ".":
        result += f" in {path}"
    if file_glob:
        result += f" ({file_glob})"
    return _clip_arg(result)


def _fmt_read_args(
    args: Mapping[str, object],
    workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    raw_path = str(args.get("file_path") or "").strip()
    if not raw_path:
        return fmt_args(args)
    file_path = shorten_path(raw_path, workdir, is_remote=is_remote, remote_cwd=remote_cwd)
    offset = _pos_int(args.get("offset"))
    limit = _pos_int(args.get("limit"))
    if offset is not None and limit is not None:
        suffix = f":{offset}-{offset + limit - 1}"
    elif offset is not None:
        suffix = f":{offset}+"
    elif limit is not None:
        suffix = f":1-{limit}"
    else:
        suffix = ""
    return _clip_arg(file_path + suffix)


def _fmt_file_path_args(
    args: Mapping[str, object],
    workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    raw_path = str(args.get("file_path") or "").strip()
    if raw_path:
        return _clip_arg(shorten_path(raw_path, workdir, is_remote=is_remote, remote_cwd=remote_cwd))
    return fmt_args(args)


def _fmt_list_mcp_resources_args(
    args: Mapping[str, object],
    _workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    server = str(args.get("server") or "").strip()
    return _clip_arg(server) if server else "all"


def _fmt_read_mcp_resource_args(
    args: Mapping[str, object],
    _workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    server = str(args.get("server") or "").strip()
    uri = str(args.get("uri") or "").strip()
    if server and uri:
        return _clip_arg(f"{server}: {uri}")
    if uri:
        return _clip_arg(uri)
    if server:
        return _clip_arg(server)
    return fmt_args(dict(args))


def _summarize_list_mcp_resources(content: str, _meta: ToolMeta | None) -> str | None:
    lines = [ln for ln in content.strip().splitlines() if ln.strip()]
    if not lines or lines[0] in ("(no resources available)", "(no resource-capable MCP servers connected)"):
        return "無可用資源"
    count = sum(1 for ln in lines if ln.startswith("- ["))
    if count > 0:
        return f"列出 {count} 個資源"
    return None


def _summarize_read_mcp_resource(content: str, _meta: ToolMeta | None) -> str | None:
    lines = [ln for ln in content.strip().splitlines() if ln.strip()]
    if not lines or lines[0] == "(empty resource)":
        return "空資源"
    first = lines[0].strip()
    if first.startswith("[Image:"):
        if m := _READ_IMAGE_RX.match(first):
            media = m.group(1).strip()
            dims = m.group(2)
            if dims:
                return f"讀取圖片（{media}，{dims}）"
            if media:
                return f"讀取圖片（{media}）"
        return "讀取圖片"
    if first.startswith("[binary resource:"):
        return first
    return None


def _summarize_glob(content: str, _meta: ToolMeta | None) -> str | None:
    lines = [ln for ln in content.strip().splitlines() if ln.strip()]
    if not lines or lines[0] == "(no matches)":
        return "無符合檔案"
    if lines[0].startswith("(no matches;"):
        return "無符合檔案（目標位於忽略目錄）"
    if _GLOB_TRUNC_RX.match(lines[-1]):
        shown = len(lines) - 1
        return f"找到 {shown}+ 個檔案" if shown > 0 else "無符合檔案"
    return f"找到 {len(lines)} 個檔案"


def _summarize_grep(content: str, meta: ToolMeta | None) -> str | None:
    raw_lines = content.strip().splitlines()
    if not raw_lines or raw_lines[0] == "(no matches)":
        return "無符合結果"
    if raw_lines[0].startswith("(no more matches:"):
        return "無更多符合結果"
    truncated = _GREP_TRUNC_RX.match(raw_lines[-1]) is not None
    body = raw_lines[:-1] if truncated else raw_lines
    if meta is not None and meta.output_mode in _GREP_OUTPUT_MODES:
        mode = meta.output_mode
    else:
        non_sep = [ln for ln in body if ln != "--"]
        if (non_sep and all(_GREP_COUNT_RX.match(ln) for ln in non_sep)
                and not any(_GREP_CONTENT_MATCH_RX.match(ln) for ln in non_sep)):
            mode = "count"
        elif (any(_GREP_CONTENT_MATCH_RX.match(ln) for ln in non_sep)
              or ((truncated or any(ln == "--" for ln in body))
                  and any(_GREP_CONTEXT_RX.match(ln) for ln in non_sep))):
            mode = "content"
        else:
            mode = "files_with_matches"
    if mode == "files_with_matches":
        count = sum(1 for ln in body if ln.strip())
        if count == 0:
            return "無符合結果"
        return f"找到 {count}+ 個符合檔案" if truncated else f"找到 {count} 個符合檔案"
    if mode == "count":
        files = 0
        total = 0
        for ln in body:
            if m := _GREP_COUNT_RX.match(ln):
                files += 1
                total += int(m.group(2))
        if files == 0:
            return "無符合結果"
        return f"{files}+ 個檔案共 {total}+ 處符合" if truncated else f"{files} 個檔案共 {total} 處符合"
    matched_files: set[str] = set()
    context_files: set[str] = set()
    match_count = 0
    for ln in body:
        if ln == "--":
            continue
        if m := _GREP_CONTENT_MATCH_RX.match(ln):
            matched_files.add(m.group(1))
            match_count += 1
        elif m := _GREP_CONTEXT_RX.match(ln):
            context_files.add(m.group(1))
    if match_count > 0:
        return (f"在 {len(matched_files)} 個檔案找到 {match_count}+ 處符合" if truncated
                else f"在 {len(matched_files)} 個檔案找到 {match_count} 處符合")
    if context_files:
        return f"顯示 {len(context_files)} 個檔案的上下文" + ("（另有更多符合）" if truncated else "")
    return "無符合結果"


def _summarize_read(content: str, _meta: ToolMeta | None) -> str | None:
    if not content.strip():
        return "空檔案"
    lines = content.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    first = lines[0].strip() if lines else ""
    if not lines or first == "(empty file)":
        return "空檔案"
    if first == "(empty directory)":
        return "空目錄"
    if first.startswith("[Image:"):
        if m := _READ_IMAGE_RX.match(first):
            media = m.group(1).strip()
            dims = m.group(2)
            if dims:
                return f"讀取圖片（{media}，{dims}）"
            if media:
                return f"讀取圖片（{media}）"
        return "讀取圖片"
    if first.startswith("[already in context:"):
        return "已在上下文中（未重讀）"
    if first.startswith("[loop breaker:"):
        return "重複讀取保護（僅顯示節錄）"
    if m := _READ_DIR_PAST_RX.match(first):
        return f"超出目錄範圍（共 {m.group(1)} 個項目）"
    if m := _READ_FILE_PAST_RX.match(first):
        return f"超出檔案範圍（共 {m.group(1)} 行）"
    body = list(lines)
    rest = 0
    if body and (m := _READ_PAGING_RX.match(body[-1])):
        rest = int(m.group(1))
        body.pop()
    while body and (
        body[-1].startswith("(decoded as ")
        or body[-1].startswith("(text extracted from ")
        or body[-1].startswith("(notebook parsed from ")
    ):
        body.pop()
    if body and _READ_NUMBERED_RX.match(body[0]):
        n = sum(1 for ln in body if _READ_NUMBERED_RX.match(ln))
        return f"讀取 {n} 行（另 {rest} 行）" if rest > 0 else f"讀取 {n} 行"
    n = sum(1 for ln in body if ln.strip())
    if n == 0:
        return "空目錄"
    return f"列出 {n} 個項目（另 {rest} 個）" if rest > 0 else f"列出 {n} 個項目"


def _preview_file_change(console: Console, req: ev.PermissionRequest, workdir: Path | None) -> bool:
    if workdir is None:
        return False
    preview = preview_file_change(req.tool, req.args, workdir)
    if preview is None:
        return False
    who = "" if req.agent == "lead" else f"[{req.agent}] "
    diff_text, omitted = preview
    file_path = str(req.args.get("file_path") or "")
    console.print(Text(f"  {who}{req.tool}({file_path})", style="yellow"), soft_wrap=True)
    for ln in diff_text.splitlines():
        console.print(Text(f"    {ln}", style=diff_line_style(ln)), soft_wrap=True)
    if omitted > 0:
        console.print(Text(f"  {glyph(console, '…')} 另 {omitted} 行", style="dim"), soft_wrap=True)
    return True


def _preview_bash(console: Console, req: ev.PermissionRequest, workdir: Path | None) -> bool:
    who = "" if req.agent == "lead" else f"[{req.agent}] "
    console.print(Text(f"  {who}Bash", style="yellow"), soft_wrap=True)
    cmd = req.args.get("command")
    if isinstance(cmd, str) and cmd:
        for ln in cmd.splitlines():
            console.print(Text(f"    {ln}", style="bold"), soft_wrap=True)
    elif req.args:
        console.print(Text(f"    {fmt_args(req.args)}", style="yellow"), soft_wrap=True)
    raw_cwd = req.args.get("cwd")
    cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else (str(workdir) if workdir is not None else "")
    if cwd:
        console.print(Text(f"    cwd: {cwd}", style="dim"), soft_wrap=True)
    return True


def _transform_ask_user_result(content: str) -> str:
    return result_summary(content) or content


def _fmt_notebook_edit_args(
    args: Mapping[str, object],
    workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    raw_path = str(args.get("notebook_path") or "")
    path_str = shorten_path(raw_path, workdir, is_remote=is_remote, remote_cwd=remote_cwd) if raw_path else ""
    edit_mode = str(args.get("edit_mode") or "replace")
    target = ""
    raw_cell_id = args.get("cell_id")
    raw_cell_num = args.get("cell_number")
    if isinstance(raw_cell_id, str) and raw_cell_id.strip():
        target = f"cell={raw_cell_id.strip()}"
    elif isinstance(raw_cell_num, int) and not isinstance(raw_cell_num, bool):
        target = f"cell#{raw_cell_num}"
    parts = [p for p in (path_str, edit_mode, target) if p]
    return _clip_arg(" ".join(parts))


def _fmt_enter_plan_mode_args(
    args: Mapping[str, object],
    _workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    raw_reason = args.get("reason")
    if isinstance(raw_reason, str) and raw_reason.strip():
        return _clip_arg(raw_reason.strip())
    return "plan"


def _fmt_exit_plan_mode_args(
    args: Mapping[str, object],
    _workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    raw_title = args.get("title")
    if isinstance(raw_title, str) and raw_title.strip():
        return _clip_arg(raw_title.strip())
    raw_plan = args.get("plan")
    if isinstance(raw_plan, str) and raw_plan.strip():
        lines = [ln.strip() for ln in raw_plan.strip().splitlines() if ln.strip()]
        first = lines[0].lstrip("#").strip() if lines else ""
        if first:
            return _clip_arg(f"{first} ({len(lines)} lines)")
        return f"{len(lines)} lines"
    return "plan"


def _summarize_plan_mode(content: str, _meta: ToolMeta | None) -> str | None:
    stripped = content.strip()
    if not stripped:
        return None
    first = stripped.splitlines()[0].strip()
    return first[:96] + ("…" if len(first) > 96 else "")


def _fmt_enter_worktree_args(
    args: Mapping[str, object],
    workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    raw_path = args.get("path")
    if isinstance(raw_path, str) and raw_path.strip():
        return _clip_arg(shorten_path(raw_path.strip(), workdir, is_remote=is_remote, remote_cwd=remote_cwd))
    raw_name = args.get("name")
    if isinstance(raw_name, str) and raw_name.strip():
        return _clip_arg(raw_name.strip())
    return "new"


def _fmt_exit_worktree_args(
    args: Mapping[str, object],
    _workdir: Path | None,
    *,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    action = str(args.get("action") or "keep")
    if args.get("discard_changes") is True:
        return f"{action} (discard)"
    return action


def _summarize_worktree(content: str, _meta: ToolMeta | None) -> str | None:
    stripped = content.strip()
    if not stripped:
        return None
    first = stripped.splitlines()[0].strip()
    return first[:96] + ("…" if len(first) > 96 else "")


TOOL_RENDER_SPECS: dict[str, ToolRenderSpec] = {
    "Read": ToolRenderSpec(
        style=_STYLE_READ,
        extract_meta=lambda args: ToolMeta(
            file_path=str(args.get("file_path") or ""),
            offset=_pos_int(args.get("offset")),
            limit=_pos_int(args.get("limit")),
        ),
        format_args=_fmt_read_args,
        summarize=_summarize_read,
    ),
    "Write": ToolRenderSpec(
        style=_STYLE_EDIT,
        format_args=_fmt_file_path_args,
        preview_approval=_preview_file_change,
    ),
    "Edit": ToolRenderSpec(
        style=_STYLE_EDIT,
        format_args=_fmt_file_path_args,
        preview_approval=_preview_file_change,
    ),
    "NotebookEdit": ToolRenderSpec(
        style=_STYLE_EDIT,
        format_args=_fmt_notebook_edit_args,
    ),
    "Bash": ToolRenderSpec(
        style=_STYLE_EXEC,
        preview_approval=_preview_bash,
    ),
    "Grep": ToolRenderSpec(
        style=_STYLE_READ,
        extract_meta=_extract_grep_meta,
        format_args=_fmt_grep_args,
        summarize=_summarize_grep,
    ),
    "Glob": ToolRenderSpec(
        style=_STYLE_READ,
        format_args=_fmt_glob_args,
        summarize=_summarize_glob,
    ),
    "AskUser": ToolRenderSpec(
        style=_STYLE_AGENT,
        format_args=_fmt_ask_user_args,
        transform_result=_transform_ask_user_result,
    ),
    "EnterPlanMode": ToolRenderSpec(
        style=_STYLE_AGENT,
        format_args=_fmt_enter_plan_mode_args,
        summarize=_summarize_plan_mode,
    ),
    "ExitPlanMode": ToolRenderSpec(
        style=_STYLE_AGENT,
        format_args=_fmt_exit_plan_mode_args,
        summarize=_summarize_plan_mode,
    ),
    "EnterWorktree": ToolRenderSpec(
        style=_STYLE_AGENT,
        format_args=_fmt_enter_worktree_args,
        summarize=_summarize_worktree,
    ),
    "ExitWorktree": ToolRenderSpec(
        style=_STYLE_AGENT,
        format_args=_fmt_exit_worktree_args,
        summarize=_summarize_worktree,
    ),
    "ListMcpResources": ToolRenderSpec(
        style=_STYLE_NET,
        format_args=_fmt_list_mcp_resources_args,
        summarize=_summarize_list_mcp_resources,
    ),
    "ReadMcpResource": ToolRenderSpec(
        style=_STYLE_NET,
        format_args=_fmt_read_mcp_resource_args,
        summarize=_summarize_read_mcp_resource,
    ),
}


def tool_style(name: str) -> tuple[str, str]:
    spec = TOOL_RENDER_SPECS.get(name)
    if spec is not None and spec.style is not None:
        return spec.style
    low = name.lower()
    if low.startswith("mcp"):
        return _STYLE_NET
    for keywords, style in _TOOL_STYLE_RULES:
        if any(k in low for k in keywords):
            return style
    return _STYLE_DEFAULT


def tool_head(console: Console, name: str, agent: str, summary: str, dot_style: str | None = None) -> Text:
    kind_dot, name_style = tool_style(name)
    t = Text()
    t.append(glyph(console, "⏺") + " ", style=dot_style or kind_dot)
    t.append(("" if agent == "lead" else f"[{agent}] ") + name, style=name_style)
    if summary == UNPARSEABLE_ARGS_LABEL:
        t.append(f"({UNPARSEABLE_ARGS_LABEL})", style="red")
    else:
        t.append("(", style="dim")
        t.append(summary, style=current_theme().fg_secondary)
        t.append(")", style="dim")
    return t


def extract_tool_meta(name: str, args: Mapping[str, object]) -> ToolMeta | None:
    if "_raw" in args:
        return None
    spec = TOOL_RENDER_SPECS.get(name)
    if spec is None or spec.extract_meta is None:
        return None
    return spec.extract_meta(args)


def fmt_tool_args(
    name: str,
    args: Mapping[str, object],
    *,
    workdir: Path | None = None,
    is_remote: bool = False,
    remote_cwd: str | None = None,
) -> str:
    if "_raw" in args:
        return UNPARSEABLE_ARGS_LABEL
    spec = TOOL_RENDER_SPECS.get(name)
    if spec is not None and spec.format_args is not None:
        return spec.format_args(args, workdir, is_remote=is_remote, remote_cwd=remote_cwd)
    return fmt_args(args)


def semantic_summary_for(name: str, content: str, *, is_error: bool = False,
                         meta: ToolMeta | None = None) -> str | None:
    if is_error or content.lstrip().startswith("Error:"):
        return None
    spec = TOOL_RENDER_SPECS.get(name)
    if spec is None or spec.summarize is None:
        return None
    return spec.summarize(content, meta)


def semantic_summary(card: ToolCard) -> str | None:
    if card.state != "success":
        return None
    return semantic_summary_for(card.name, card.content, is_error=False, meta=card.meta)


def render_approval_preview(
    console: Console,
    req: ev.PermissionRequest,
    workdir: Path | None = None,
    *,
    is_remote: bool = False,
) -> None:
    """在權限確認選項之前，輸出可審視的變更影響預覽（Edit/Write 彩色 diff、Bash 完整指令、memory 完整鍵值）。"""
    who = "" if req.agent == "lead" else f"[{req.agent}] "
    if req.source == "memory":
        console.print(Text(f"  {who}{req.tool}", style="yellow"), soft_wrap=True)
        for key, val in req.args.items():
            rendered = val if isinstance(val, str) else json.dumps(val, ensure_ascii=False)
            console.print(Text(f"    {key}: {rendered}", style="yellow"), soft_wrap=True)
        return
    preview_workdir = None if is_remote else workdir
    spec = TOOL_RENDER_SPECS.get(req.tool)
    if spec is not None and spec.preview_approval is not None and spec.preview_approval(console, req, preview_workdir):
        return
    console.print(Text(f"  {who}{req.tool}({fmt_args(req.args)})", style="yellow"), soft_wrap=True)


def classify_result(e: ev.ToolResult) -> tuple[str, bool]:
    spec = TOOL_RENDER_SPECS.get(e.name)
    content = spec.transform_result(e.content) if spec is not None and spec.transform_result is not None else e.content
    lines = content.strip().splitlines() or ["(no output)"]
    is_diff = (not e.is_error and any(ln.startswith("+++ ") for ln in lines[:4])
               and any(ln.startswith("@@") for ln in lines))
    return content, is_diff


def output_lines(content: str, is_diff: bool) -> list[str]:
    lines = content.strip().splitlines() or ["(no output)"]
    return strip_diff_headers(lines) if is_diff else lines


def result_rows(console: Console, lines: list[str], *, is_diff: bool, is_error: bool, limit: int,
                chars: int, left_out: str = "另 {n} 行",
                hint: str = "") -> tuple[list[tuple[str, str]], tuple[str, str] | None]:
    mark = safe(console, "✗ ") if is_error else ""
    rows = []
    for i, ln in enumerate(lines[:limit]):
        pre = f"  {glyph(console, '⎿')} " if i == 0 else "    "
        style = "red" if is_error else (diff_line_style(ln) if is_diff and i else "dim")
        rows.append((pre + mark + ln, style))
    more = None
    if len(lines) > limit:
        more = (f"    {glyph(console, '…')} {left_out.format(n=len(lines) - limit)}（共 {fmt_n(chars)} 字）{hint}", "dim")
    return rows, more


def is_cut(card: ToolCard, preview_lines: int | None = None, diff_lines: int | None = None) -> bool:
    preview_lines = int_constant("RESULT_PREVIEW_LINES") if preview_lines is None else preview_lines
    diff_lines = int_constant("DIFF_PREVIEW_LINES") if diff_lines is None else diff_lines
    if card.state not in ("success", "error"):
        return False
    if card.state == "success" and (card.summary or semantic_summary(card) is not None):
        return True
    line_count = card.total_lines or len(output_lines(card.content, card.is_diff))
    return line_count > (diff_lines if card.is_diff else preview_lines)
