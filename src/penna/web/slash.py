"""Web Studio slash command catalog, skill expansion, and message projection helpers."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from penna.context.project import (
    ProjectContext,
    Skill,
    skill_command_message,
    skill_unmet,
)
from penna.context.session import Session
from penna.utils import events as ev

__all__ = [
    "WEB_SLASH_COMMANDS",
    "ExpandedSkillPrompt",
    "LoadedSkillMeta",
    "WebSlashCommand",
    "expand_web_skills",
    "extract_loaded_skills_from_user_text",
    "format_compact_slash_result",
    "format_skills_markdown",
    "serialize_project_skills",
    "serialize_slash_commands",
]

_INLINE_SLASH_RX = re.compile(
    r"(?:^|(?<![A-Za-z0-9._~:\\/-]))(/[^\s，。！？、；：（）【】「」『』,;!?'\"()\[\]{}]+)"
)
_TRAILING_PUNCT = ".:-"
_SKILL_BLOCK_HEADER_RX = re.compile(
    r"使用者用 (/[^\s]+) 載入了 skill「([^」]+)」"
    r"。照著這個 skill 做(?:；skill 後面是使用者這次的輸入。|。)"
    r"(?:\n注意：這個 skill 有條件目前不符（[^\n]*）。缺少的工具這次不能用；做不到的步驟要跟使用者說明。)?"
    r'\n\n<skill name="([^"]+)">'
)
_SKILL_BLOCK_CLOSE_RX = re.compile(r"(?:^|\n)</skill>(?=\n|$)")


@dataclass(frozen=True)
class WebSlashCommand:
    """Declarative metadata for a built-in Web Studio slash command."""

    name: str
    args: str
    description: str
    group: str
    aliases: tuple[str, ...] = ()
    execution: Literal["server", "client"] = "client"


WEB_SLASH_COMMANDS: tuple[WebSlashCommand, ...] = (
    # Server-executed
    WebSlashCommand(
        name="/compact",
        args="[重點]",
        description="壓縮目前對話脈絡以釋放 token 空間",
        group="對話",
        execution="server",
    ),
    WebSlashCommand(
        name="/recap",
        args="[重點]",
        description="整理目前對話的唯讀摘要（目標、動作、檔案與下一步）",
        group="對話",
        execution="server",
    ),
    WebSlashCommand(
        name="/skills",
        args="[關鍵字]",
        description="列出此工作區目前已載入的所有 Skills",
        group="資訊",
        execution="server",
    ),
    # Client-executed
    WebSlashCommand(
        name="/new",
        args="",
        description="在目前專案開啟新對話",
        group="對話",
        aliases=("/clear",),
        execution="client",
    ),
    WebSlashCommand(
        name="/mode",
        args="[default|acceptEdits|auto|plan]",
        description="切換權限模式（不帶參數時開啟模式選單）",
        group="權限",
        execution="client",
    ),
    WebSlashCommand(
        name="/plan",
        args="",
        description="快速切換為唯讀規劃模式（Plan）",
        group="權限",
        execution="client",
    ),
    WebSlashCommand(
        name="/model",
        args="[節點名稱]",
        description="切換模型節點（不帶參數時開啟模型選單）",
        group="設定",
        execution="client",
    ),
    WebSlashCommand(
        name="/artifact",
        args="",
        description="開啟或切換工作階段產出物抽屜",
        group="導覽",
        aliases=("/artifacts",),
        execution="client",
    ),
    WebSlashCommand(
        name="/files",
        args="",
        description="切換至工作區檔案瀏覽分頁",
        group="導覽",
        execution="client",
    ),
    WebSlashCommand(
        name="/rewind",
        args="",
        description="切換至 Checkpoint 與 Rewind 時間軸",
        group="導覽",
        execution="client",
    ),
    WebSlashCommand(
        name="/subagents",
        args="",
        description="切換至背景子代理監控分頁",
        group="導覽",
        execution="client",
    ),
    WebSlashCommand(
        name="/memory",
        args="",
        description="切換至持久記憶管理分頁",
        group="導覽",
        execution="client",
    ),
    WebSlashCommand(
        name="/plugins",
        args="",
        description="切換至外掛與 Skills 管理分頁",
        group="導覽",
        execution="client",
    ),
    WebSlashCommand(
        name="/trust",
        args="",
        description="開啟目前工作區的 Workspace Trust 信任設定",
        group="權限",
        execution="client",
    ),
    WebSlashCommand(
        name="/help",
        args="",
        description="顯示可用的 Slash 指令與 Skills 載入說明",
        group="資訊",
        execution="client",
    ),
)

_BUILTIN_COMMAND_NAMES: frozenset[str] = frozenset(
    token.lower()
    for cmd in WEB_SLASH_COMMANDS
    for token in (cmd.name, *cmd.aliases)
)


@dataclass(frozen=True)
class LoadedSkillMeta:
    """Lightweight metadata describing a Skill expanded into a user turn."""

    name: str
    command: str
    source: str


@dataclass(frozen=True)
class ExpandedSkillPrompt:
    """Result of expanding one or more `/skill` invocations in a user prompt."""

    model_prompt: str
    display_prompt: str
    skills: tuple[LoadedSkillMeta, ...]
    warnings: tuple[str, ...]


def _unmet_warning(name: str, unmet: Sequence[str]) -> str:
    tools: list[str] = []
    bits: list[str] = []
    for item in unmet:
        kind, _, value = item.partition(":")
        if kind == "requires-tools":
            tools.append(value.strip())
        elif kind == "platforms":
            bits.append(f"只適用 {value.strip()} 平台")
        else:
            bits.append(item)
    if tools:
        bits.insert(0, "缺少工具 " + "、".join(tools))
    return f"Skill「{name}」的條件目前不符（{'；'.join(bits)}）；仍照你的指令載入，需要這些條件的步驟可能做不到。"


def serialize_slash_commands() -> list[dict[str, object]]:
    """Serialize all built-in Web Studio slash commands for the composer menu."""
    return [
        {
            "kind": "command",
            "name": cmd.name,
            "args": cmd.args,
            "description": cmd.description,
            "group": cmd.group,
            "aliases": list(cmd.aliases),
            "execution": cmd.execution,
        }
        for cmd in WEB_SLASH_COMMANDS
    ]


def serialize_project_skills(
    project: ProjectContext | None,
    *,
    tool_names: Iterable[str] | None = None,
) -> list[dict[str, object]]:
    """Serialize discoverable project Skills, excluding collisions with built-in commands."""
    if project is None:
        return []
    tool_list = None if tool_names is None else list(tool_names)
    items: list[tuple[str, dict[str, object]]] = []
    for sk in project.skills.values():
        if any(ch.isspace() for ch in sk.name):
            continue
        cmd_name = f"/{sk.name}"
        if cmd_name.lower() in _BUILTIN_COMMAND_NAMES:
            continue
        items.append(
            (
                sk.name.casefold(),
                {
                    "kind": "skill",
                    "name": cmd_name,
                    "skillName": sk.name,
                    "description": " ".join(str(sk.description).split()),
                    "source": sk.source,
                    "unmet": skill_unmet(sk, tool_names=tool_list),
                },
            )
        )
    items.sort(key=lambda pair: pair[0])
    return [payload for _, payload in items]


def expand_web_skills(
    prompt: str,
    project: ProjectContext | None,
    session: Session,
    *,
    tool_names: Iterable[str] | None = None,
) -> ExpandedSkillPrompt | None:
    """Expand one or more known `/<skill>` tokens anywhere in a Web prompt."""
    if project is None or "/" not in prompt:
        return None
    stripped = prompt.strip()
    if not stripped:
        return None
    first = stripped.split(None, 1)[0]
    if first.startswith("/") and first.lower() in _BUILTIN_COMMAND_NAMES:
        return None

    matched_spans: list[tuple[int, int, str, Skill]] = []
    for match in _INLINE_SLASH_RX.finditer(prompt):
        raw_tok = match.group(1)
        if len(raw_tok) < 2:
            continue
        tok = raw_tok
        end_idx = match.end(1)
        sk = project.find_skill(tok[1:]) if tok.lower() not in _BUILTIN_COMMAND_NAMES else None
        if sk is None:
            trimmed = raw_tok.rstrip(_TRAILING_PUNCT)
            if len(trimmed) >= 2 and trimmed != raw_tok and trimmed.lower() not in _BUILTIN_COMMAND_NAMES:
                sk = project.find_skill(trimmed[1:])
                if sk is not None:
                    tok = trimmed
                    end_idx = match.start(1) + len(trimmed)
        if sk is None or tok.lower() in _BUILTIN_COMMAND_NAMES:
            continue
        matched_spans.append((match.start(1), end_idx, tok, sk))

    if not matched_spans:
        return None

    tool_list = None if tool_names is None else list(tool_names)

    # Single leading skill preserves the canonical skill_command_message format.
    if len(matched_spans) == 1 and stripped.startswith(matched_spans[0][2]):
        _, _, tok, sk = matched_spans[0]
        rest = stripped[len(tok) :].strip()
        unmet = skill_unmet(sk, tool_names=tool_list)
        warnings = (_unmet_warning(sk.name, unmet),) if unmet else ()
        model_prompt = skill_command_message(sk, tok, rest, unmet)
        project.record_skill_use(sk, via="slash")
        session.record(ev.SkillLoaded(name=sk.name, source=sk.source, path=str(sk.path), via="slash"))
        return ExpandedSkillPrompt(
            model_prompt=model_prompt,
            display_prompt=rest,
            skills=(LoadedSkillMeta(name=sk.name, command=tok, source=sk.source),),
            warnings=warnings,
        )

    blocks: list[str] = []
    loaded: list[LoadedSkillMeta] = []
    warnings_list: list[str] = []
    seen_names: set[str] = set()
    for _, _, tok, sk in matched_spans:
        if sk.name in seen_names:
            continue
        seen_names.add(sk.name)
        unmet = skill_unmet(sk, tool_names=tool_list)
        if unmet:
            warnings_list.append(_unmet_warning(sk.name, unmet))
        blocks.append(skill_command_message(sk, tok, "", unmet))
        loaded.append(LoadedSkillMeta(name=sk.name, command=tok, source=sk.source))
        project.record_skill_use(sk, via="slash")
        session.record(ev.SkillLoaded(name=sk.name, source=sk.source, path=str(sk.path), via="slash"))

    out_chars = list(prompt)
    for start, end, _, _ in reversed(matched_spans):
        rm_start, rm_end = start, end
        if (
            rm_start > 0
            and rm_end < len(out_chars)
            and out_chars[rm_start - 1] in (" ", "\t")
            and out_chars[rm_end] in (" ", "\t")
        ):
            rm_end += 1
        out_chars[rm_start:rm_end] = []
    display_prompt = "".join(out_chars).strip(" \t\r\n")
    if display_prompt:
        blocks.append(display_prompt)
    return ExpandedSkillPrompt(
        model_prompt="\n\n".join(blocks),
        display_prompt=display_prompt,
        skills=tuple(loaded),
        warnings=tuple(warnings_list),
    )


def extract_loaded_skills_from_user_text(text: str) -> tuple[str, list[dict[str, object]]]:
    """Strip canonical `skill_command_message` XML blocks and return clean text plus skill metadata."""
    if '載入了 skill「' not in text or '<skill name="' not in text:
        return text, []

    skills: list[dict[str, object]] = []
    spans: list[tuple[int, int]] = []
    pos = 0
    while pos < len(text):
        match = _SKILL_BLOCK_HEADER_RX.search(text, pos)
        if match is None:
            break
        start = match.start()
        if start > 0 and text[max(0, start - 2) : start] != "\n\n":
            pos = match.end()
            continue
        command = match.group(1)
        header_name = match.group(2)
        tag_name = match.group(3)
        if header_name != tag_name:
            pos = match.end()
            continue
        close_match = _SKILL_BLOCK_CLOSE_RX.search(text, match.end())
        if close_match is None:
            pos = match.end()
            continue
        end = close_match.end()
        if end < len(text) and text[end : end + 2] != "\n\n":
            pos = match.end()
            continue
        spans.append((start, end))
        skills.append({"name": header_name, "command": command})
        pos = end

    if not spans:
        return text, []

    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        chunk = text[cursor:start].strip()
        if chunk:
            parts.append(chunk)
        cursor = end
    tail = text[cursor:].strip()
    if tail:
        parts.append(tail)
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n\n".join(parts)).strip()
    return cleaned, skills


def format_skills_markdown(
    skills: Sequence[Mapping[str, object]],
    *,
    query: str = "",
    trusted: bool = True,
) -> str:
    """Format loaded Skills into a concise Markdown listing for `/skills [query]`."""
    needle = query.strip().casefold()
    filtered: list[Mapping[str, object]] = []
    for sk in skills:
        if needle:
            haystack = " ".join(
                str(sk.get(key) or "") for key in ("name", "skillName", "description", "source")
            ).casefold()
            if needle not in haystack:
                continue
        filtered.append(sk)

    lines: list[str] = []
    if not trusted:
        lines.append("> ⚠️ 此工作區尚未受信任（Restricted 模式），專案層 Skills 已被略過。執行 `/trust` 信任工作區後才會載入。")
        lines.append("")

    if needle:
        lines.append(f"符合 `{query.strip()}` 的 Skills：共 **{len(filtered)}** 個（全部 {len(skills)} 個）")
    else:
        lines.append(f"目前已載入的 Skills：共 **{len(filtered)}** 個")

    if not filtered:
        lines.append("")
        lines.append("找不到符合條件的 Skills。" if needle else "目前沒有已載入的 Skills。")
        return "\n".join(lines)

    lines.append("")
    lines.append("| 指令 | 來源 | 說明 |")
    lines.append("| --- | --- | --- |")
    for sk in filtered:
        name = " ".join(str(sk.get("name") or "").split()).replace("|", "\\|")
        source = " ".join(str(sk.get("source") or "").split()).replace("|", "\\|")
        desc = " ".join(str(sk.get("description") or "").split()).replace("|", "\\|")
        raw_unmet = sk.get("unmet")
        if isinstance(raw_unmet, list) and raw_unmet:
            unmet_txt = "；".join(str(u) for u in raw_unmet).replace("|", "\\|")
            desc = f"{desc}（⚠ {unmet_txt}）" if desc else f"⚠ {unmet_txt}"
        lines.append(f"| `{name}` | `{source}` | {desc} |")
    return "\n".join(lines)


def _is_compaction_failure_detail(detail: str) -> bool:
    low = detail.casefold()
    return "失敗" in detail or "error" in low or "timeout" in low or "exception" in low


def format_compact_slash_result(
    done_event: ev.CompactionDone | None,
    notices: Sequence[str],
    errors: Sequence[str],
) -> dict[str, object]:
    """Build the `/compact` SlashResultCard payload without misleading success copy or duplicate notices."""
    detail = done_event.detail.strip() if done_event is not None and done_event.detail else ""
    clean_notices = [n.strip() for n in notices if n and n.strip()]
    clean_errors = [err.strip() for err in errors if err and err.strip()]

    not_applied = done_event is not None and done_event.tokens_after >= done_event.tokens_before
    failed = bool(clean_errors) or (not_applied and _is_compaction_failure_detail(detail))

    lines: list[str] = []
    if done_event is not None:
        if not_applied:
            lines.append(f"脈絡壓縮未套用（約 `{done_event.tokens_before:,}` tokens）。")
        else:
            lines.append(
                f"已完成脈絡壓縮（{done_event.kind}）：約 `{done_event.tokens_before:,}` → `{done_event.tokens_after:,}` tokens。"
            )
        if detail:
            lines.append(detail)
    elif failed:
        lines.append("脈絡壓縮失敗。")

    seen = set(lines)
    notice_only: list[str] = []
    for n in clean_notices:
        if n not in seen:
            notice_only.append(n)
            seen.add(n)

    for msg in clean_errors:
        err_line = f"錯誤：{msg}"
        if err_line not in seen and msg not in seen:
            lines.append(err_line)
            seen.add(err_line)

    md = "\n\n".join(lines) if lines else "脈絡壓縮已完成。"
    notice_text = "\n".join(notice_only)
    return {
        "ok": not failed,
        "command": "/compact",
        "title": "脈絡壓縮",
        "markdown": md,
        "notice": notice_text,
        "refreshSession": True,
    }
