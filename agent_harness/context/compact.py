"""上下文壓縮與 token 護欄。

三層（design.md §6；PreCompact 先以 Python 回呼介面預留，等 hooks 階段接上 settings.json）：
  1. 估計上下文 ≥ clear_at：把較舊的工具輸出換成一行佔位字（最近 keep_tool_results 筆保留）
  2. 估計上下文 ≥ summarize_at：先跑 PreCompact 回呼，再請同一個模型摘要整段對話，
     之後的對話只帶「摘要 + 目前的請求」
  3. 伺服器回報上下文超長：強制做第 2 層後重試一次

估計 token：ASCII 約 4 字元 1 token，非 ASCII（中文等）約 1 字 1 token。
有模型回報的 prompt_tokens 時，用「上次實際值 + 之後新增訊息的估計」，兩者取大。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Awaitable, Callable

from ..runtime import events as ev

CLEARED = "[舊的工具輸出已清除以節省上下文；需要的話請重新執行工具取得]"

SUMMARY_PROMPT = """Your context window is almost full, so this conversation will be compacted.
Write a summary that lets you continue the work without the original messages. Use the user's language.
Include, as short sections:
1. The user's requests and goals (quote exact wording of the current request).
2. Key decisions, constraints and preferences the user stated.
3. Files read, created or modified (full paths) and what changed.
4. Commands run and their important results or errors.
5. Current state: what is done, what is in progress.
6. Next steps to finish the current request.
Do not call tools. Output only the summary."""

# 伺服器「上下文太長」錯誤訊息裡常見的字樣（OpenAI、vLLM、llama.cpp、Strata 等）
OVERFLOW_MARKERS = ("context length", "context_length", "maximum context", "context size", "context window",
                    "prompt is too long", "too many tokens", "exceeds the", "n_ctx", "reduce the length",
                    "input is too long")

PreCompactHook = Callable[[str, list[dict]], Awaitable["str | None"]]


@dataclass
class CompactionConfig:
    clear_at: int = 64_000          # 第 1 層門檻
    summarize_at: int = 100_000     # 第 2 層門檻
    keep_tool_results: int = 3      # 第 1 層保留最近幾筆工具輸出
    keep_recent_turns: int = 2      # 第 2 層摘要後保留最近幾輪完整對話原文（避免遺忘剛改的檔與錯誤）
    max_query_tokens: int = 0       # 一次請求累計 token（prompt+completion）上限，0 = 不限
    repeat_failure_limit: int = 3   # 同一個呼叫失敗幾次後提醒模型換方法

    @classmethod
    def for_window(cls, context_tokens: int, clear_at: int = 64_000, summarize_at: int = 100_000,
                   max_query_tokens: int = 0) -> "CompactionConfig":
        """門檻不超過視窗的 50% / 80%，避免視窗設得比門檻小時永遠壓縮不到。"""
        if context_tokens > 0:
            clear_at = min(clear_at, context_tokens // 2)
            summarize_at = min(summarize_at, context_tokens * 4 // 5)
        return cls(clear_at=clear_at, summarize_at=max(summarize_at, clear_at),
                   max_query_tokens=max_query_tokens)


def estimate_text(text: str) -> int:
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    return ascii_chars // 4 + (len(text) - ascii_chars)


def estimate_tokens(messages: list[dict]) -> int:
    return sum(estimate_text(json.dumps(m, ensure_ascii=False)) + 4 for m in messages)


def clear_old_tool_outputs(messages: list[dict], keep: int) -> int:
    """就地把較舊的工具輸出換成佔位字。回傳清掉幾筆。"""
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    old = tool_idx[:-keep] if keep > 0 else tool_idx
    n = 0
    for i in old:
        content = messages[i].get("content") or ""
        if content != CLEARED and len(content) > 200:
            messages[i] = {**messages[i], "content": CLEARED}
            n += 1
    return n


def is_context_overflow(exc: BaseException) -> bool:
    if getattr(exc, "status_code", None) == 413:
        return True
    msg = str(exc).lower()
    return any(k in msg for k in OVERFLOW_MARKERS) and ("token" in msg or "context" in msg or "length" in msg)


async def summarize(model, system_prompt: str, messages: list[dict], extra_instructions: str = "",
                    on_usage: Callable[[int, int], None] | None = None) -> str:
    prompt = SUMMARY_PROMPT + (f"\n\nAdditional instructions:\n{extra_instructions}" if extra_instructions else "")
    # 避免 messages 以 user 結尾時再補一則 user 訊息，造成嚴格 chat template（Llama/Mistral/Qwen）報錯
    if messages and messages[-1].get("role") == "user":
        merged = dict(messages[-1])
        merged["content"] = f"{merged.get('content') or ''}\n\n{prompt}"
        req = [{"role": "system", "content": system_prompt}, *messages[:-1], merged]
    else:
        req = [{"role": "system", "content": system_prompt}, *messages, {"role": "user", "content": prompt}]
    parts: list[str] = []
    async for e in model.stream(req, []):
        if isinstance(e, ev.TextDelta):
            parts.append(e.text)
        elif isinstance(e, ev.Usage) and on_usage is not None:
            on_usage(e.prompt_tokens, e.completion_tokens)
    text = "".join(parts).strip()
    if not text:
        raise RuntimeError("模型回傳空白摘要")
    return text


def select_recent_tail(messages: list[dict], keep_turns: int, max_tokens: int = 0) -> list[dict]:
    """從對話尾端切出最近 keep_turns 輪完整（不拆散 tool_use / tool_result 配對）的訊息。"""
    if keep_turns <= 0 or not messages:
        return []
    # 以每個 user 訊息作為一輪起點（確保不會從 tool 或沒有 user 的中間切開）
    starts = [i for i, m in enumerate(messages) if m.get("role") == "user"]
    if len(starts) <= 1:
        return []
    # 永遠不把整段對話全部原樣保留（至少要留下前面的歷史給摘要）
    cut_candidates = starts[-keep_turns:]
    for start in cut_candidates:
        if start == 0:
            continue
        tail = [dict(m) for m in messages[start:]]
        if max_tokens > 0 and estimate_tokens(tail) > max_tokens:
            continue
        return tail
    return []


def summary_message(summary: str, current_request: str, tasks: str = "") -> dict:
    """摘要後唯一的一則訊息。tasks：目前的任務清單（有未完成任務時附上，避免摘要漏掉進度）。"""
    task_block = f"<current-tasks>\n{tasks}\n</current-tasks>\n\n" if tasks else ""
    return {"role": "user", "content":
            f"<conversation-summary>\n{summary}\n</conversation-summary>\n\n{task_block}"
            "The earlier conversation was compacted into the summary above to save context. "
            "Continue the current task from where it left off.\n"
            f"Current user request: {current_request}"}
