"""/recap：給使用者看的對話摘要。嚴格唯讀。

只讀 session.messages 與任務清單，產生新的字串；不改訊息、不寫 WAL、不動壓縮狀態，
也不記入 token 用量（那是對話狀態的一部分）。模型摘要失敗時改用本機的確定性摘要。
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..config.defaults import int_constant

# 讀完模型串流、回傳文字的函式（cli 層傳 runtime.events.stream_text 進來；context 層不往上 import runtime）
ReadText = Callable[[AsyncIterator[Any]], Awaitable[str]]

RECAP_TITLE = "對話摘要（Recap）"
SECTIONS = ("目標與主題", "已完成的動作", "決策與修改的檔案", "未完成任務", "下一步")
_OPEN = ("in_progress", "needs_attention", "blocked", "pending")

SYSTEM_PROMPT = (
    "You write a short recap of a conversation between a user and a coding agent, so the user can pick the work "
    "back up. Use only facts from the transcript and the facts block; never invent files, results or decisions. "
    "Write in the language the user writes in. Use exactly these Markdown headings, in this order, each with a few "
    "short bullet points (write 「無」 when a section has nothing): "
    + " / ".join(f"## {s}" for s in SECTIONS)
    + ". Do not call tools. Do not add a preamble or a closing remark."
)


@dataclass(frozen=True)
class RecapFacts:
    goal: str = ""
    latest: str = ""
    user_turns: int = 0
    tool_counts: tuple[tuple[str, int], ...] = ()
    files: tuple[str, ...] = ()
    open_tasks: tuple[str, ...] = ()
    next_task: str = ""
    last_reply: str = ""
    focus_hits: tuple[str, ...] = field(default=())


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return ""


def _one_line(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _calls(message: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    out: list[tuple[str, dict[str, Any]]] = []
    for call in message.get("tool_calls") or ():
        fn = (call.get("function") or {}) if isinstance(call, dict) else {}
        raw = fn.get("arguments")
        try:
            args = json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, dict) else {})
        except (ValueError, RecursionError):
            args = {}
        out.append((str(fn.get("name") or "?"), args if isinstance(args, dict) else {}))
    return out


def _task_line(task: Any) -> str:
    return f"#{task.id} {task.subject}（{task.status}）"


def gather(messages: Sequence[dict[str, Any]], tasks: Iterable[Any] = (), focus: str = "", *,
           edit_tools: Collection[str]) -> RecapFacts:
    """從訊息與任務整理出確定性的事實；只讀，不改任何輸入。edit_tools 是改檔工具的名稱（kind == "edit"，由呼叫端從工具登錄表取得：
    context 層不往上 import tools），這些工具呼叫過的檔案才列進「改了哪些檔」。"""
    users = [t for m in messages if m.get("role") == "user" and (t := _one_line(_text(m.get("content")), 300))]
    counts: Counter[str] = Counter()
    files: list[str] = []
    last_reply = ""
    for m in messages:
        if m.get("role") != "assistant":
            continue
        reply = _one_line(_text(m.get("content")), 300)
        if reply:
            last_reply = reply
        for name, args in _calls(m):
            counts[name] += 1
            path = args.get("file_path") or args.get("path")
            if name in edit_tools and isinstance(path, str) and path and path not in files:
                files.append(path)
    open_tasks = sorted((t for t in tasks if getattr(t, "status", "") in _OPEN),
                        key=lambda t: (_OPEN.index(t.status), int(t.id) if str(t.id).isdigit() else 10**9))
    hits: list[str] = []
    needle = focus.strip().lower()
    if needle:
        for m in messages:
            text = _one_line(_text(m.get("content")), 200)
            if needle in text.lower() and text not in hits:
                hits.append(text)
    return RecapFacts(
        goal=users[0] if users else "",
        latest=users[-1] if len(users) > 1 else "",
        user_turns=len(users),
        tool_counts=tuple(counts.most_common()),
        files=tuple(files),
        open_tasks=tuple(_task_line(t) for t in open_tasks),
        next_task=_task_line(open_tasks[0]) if open_tasks else "",
        last_reply=last_reply,
        focus_hits=tuple(hits[-5:]),
    )


def transcript(messages: Sequence[dict[str, Any]], budget: int | None = None) -> str:
    """把對話壓成純文字稿（不送 tool_calls 結構，哪個供應商都能讀）；太長時保留第一則使用者訊息與最新的部分。
    budget 沒給時用 RECAP_TRANSCRIPT_BUDGET（字元）。"""
    budget = int_constant("RECAP_TRANSCRIPT_BUDGET") if budget is None else budget
    rows: list[str] = []
    names: dict[str, str] = {}
    for m in messages:
        role = m.get("role")
        text = _text(m.get("content")).strip()
        if role == "user":
            rows.append(f"USER: {text[:4000]}")
        elif role == "assistant":
            if text:
                rows.append(f"ASSISTANT: {text[:3000]}")
            for call in m.get("tool_calls") or ():
                if isinstance(call, dict):
                    fn = call.get("function") or {}
                    names[str(call.get("id") or "")] = str(fn.get("name") or "?")
                    rows.append(f"TOOL CALL {fn.get('name', '?')}: {_one_line(str(fn.get('arguments') or ''), 300)}")
        elif role == "tool":
            name = names.get(str(m.get("tool_call_id") or ""), "tool")
            rows.append(f"TOOL RESULT {name}: {_one_line(text, 400)}")
    if not rows:
        return ""
    head = rows[0] if rows[0].startswith("USER:") else ""
    tail: list[str] = []
    used = len(head)
    for row in reversed(rows[1:] if head else rows):
        if used + len(row) + 1 > budget:
            tail.append("[… earlier messages left out …]")
            break
        tail.append(row)
        used += len(row) + 1
    return "\n".join(([head] if head else []) + tail[::-1])


def _facts_block(facts: RecapFacts) -> str:
    lines = [f"Files changed by Write/Edit tools: {', '.join(facts.files) or 'none'}",
             f"Open tasks from the task list: {'; '.join(facts.open_tasks) or 'none'}"]
    if facts.tool_counts:
        lines.append("Tool calls: " + ", ".join(f"{n} x{c}" for n, c in facts.tool_counts))
    return "\n".join(lines)


def recap_request(messages: Sequence[dict[str, Any]], facts: RecapFacts, focus: str = "") -> list[dict[str, Any]]:
    """新建的請求訊息；不含原本的訊息物件。"""
    ask = "Write the recap now."
    if focus.strip():
        ask = (f"Write the recap now, centred on this focus: {focus.strip()}. Put what relates to it first in each "
               "section and keep unrelated details short.")
    body = (f"<transcript>\n{transcript(messages)}\n</transcript>\n\n<facts>\n{_facts_block(facts)}\n</facts>\n\n{ask}")
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": body}]


async def model_recap(model: Any, messages: Sequence[dict[str, Any]], facts: RecapFacts, read_text: ReadText,
                      focus: str = "") -> str:
    text = (await read_text(model.stream(recap_request(messages, facts, focus), []))).strip()
    if not text:
        raise RuntimeError("模型回傳空白摘要")
    return text


def local_recap(facts: RecapFacts, focus: str = "") -> str:
    """不用模型的確定性摘要（Markdown），段落與模型版相同。"""
    def bullets(items: Iterable[str]) -> list[str]:
        out = [f"- {i}" for i in items]
        return out or ["- 無"]

    goal = [f"最初的需求：{facts.goal}"] if facts.goal else []
    if facts.latest:
        goal.append(f"最近的訊息：{facts.latest}")
    goal.append(f"共 {facts.user_turns} 則使用者訊息")
    if focus.strip():
        goal.append(f"重點：{focus.strip()}")
        goal += [f"相關：{h}" for h in facts.focus_hits] or ["相關：對話裡沒有直接提到這個重點的訊息"]
    actions = [f"{n} ×{c}" for n, c in facts.tool_counts[:10]]
    if facts.last_reply:
        actions.append(f"最後的回覆：{facts.last_reply}")
    files = list(facts.files[:20])
    if len(facts.files) > 20:
        files.append(f"…另外 {len(facts.files) - 20} 個檔案")
    if facts.next_task:
        nxt = [f"繼續任務 {facts.next_task}"]
    elif facts.latest or facts.goal:
        nxt = [f"接續最近的訊息：{facts.latest or facts.goal}"]
    else:
        nxt = []
    parts: list[str] = []
    for title, items in zip(SECTIONS, (goal, actions, files, list(facts.open_tasks), nxt)):
        parts += [f"## {title}", *bullets(items), ""]
    return "\n".join(parts).rstrip()


def pick_models(pool: Any, current: Any) -> list[Any]:
    """先用層級為 fast 的節點，再用目前的模型；同一個物件只出現一次。"""
    out: list[Any] = []
    configs = getattr(pool, "configs", None) or {}
    models = getattr(pool, "models", None) or {}
    for name, cfg in configs.items():
        if str(getattr(cfg, "tier", "")).lower() == "fast" and name in models:
            out.append(models[name])
            break
    if current is not None and all(m is not current for m in out):
        out.append(current)
    return out


@dataclass(frozen=True)
class Recap:
    text: str
    source: str              # 模型名稱；用本機摘要時是 ""
    fallback_reason: str = ""


async def build_recap(messages: Sequence[dict[str, Any]], tasks: Iterable[Any], models: Sequence[Any],
                      read_text: ReadText, focus: str = "", *, edit_tools: Collection[str]) -> Recap:
    facts = gather(messages, tasks, focus, edit_tools=edit_tools)
    reason = "沒有可用的模型"
    for model in models:
        try:
            text = await model_recap(model, messages, facts, read_text, focus)
            return Recap(text, str(getattr(model, "name", "") or "model"))
        except Exception as e:           # 任何模型錯誤都改用下一個，最後用本機摘要
            reason = _one_line(f"{type(e).__name__}: {e}", 160)
    return Recap(local_recap(facts, focus), "", reason)
