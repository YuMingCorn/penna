"""上下文壓縮與 token 護欄。

三層：
  1. 估計上下文 ≥ clear_at：把較舊的工具輸出換成一行佔位字（最近 keep_tool_results 筆保留）
  2. 估計上下文 ≥ summarize_at：先跑 PreCompact hooks，再請模型摘要較早的對話，
     之後的對話帶「摘要（含原始紀錄的路徑）+ 最近幾輪 + 目前的請求」。最近幾輪以完整輪次切段，
     只有一則 user 訊息的長任務也會保留最近的工具呼叫；摘要失敗時最近幾輪仍在
  3. 伺服器回報上下文超長：先把過長的訊息截成頭尾，再強制做第 2 層（尾段預算較小）後重試一次

估計 token：ASCII 約 4 字元 1 token，非 ASCII（中文等）約 1 字 1 token。
有模型回報的 prompt_tokens 時，用「上次實際值 + 之後新增訊息的估計」，兩者取大。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Callable

from ..runtime import events as ev

CLEARED = "[舊的工具輸出已清除以節省上下文；需要的話請重新執行工具取得]"
_CLEARED_HEAD = "[舊的工具輸出已清除以節省上下文"


def cleared_placeholder(path: str = "") -> str:
    """清除後的佔位字；知道完整輸出存在哪裡時指向那個檔案，模型可以直接 Read，不必重跑工具。"""
    if not path:
        return CLEARED
    return f"{_CLEARED_HEAD}；完整輸出存在 {path}，需要時用 Read 讀取（可用 offset/limit 分段）]"


def is_cleared(content) -> bool:
    return isinstance(content, str) and content.startswith(_CLEARED_HEAD)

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

OVERFLOW_MARKERS = ("context length", "context_length", "maximum context", "context size", "context window",
                    "prompt is too long", "too many tokens", "exceeds the", "n_ctx", "reduce the length",
                    "input is too long")


DEFAULT_CLEAR_RATIO = 0.5     # 清除舊工具輸出的點：視窗的一半
DEFAULT_SUMMARY_RATIO = 0.8   # 請模型摘要的點：視窗的 80%


@dataclass
class CompactionConfig:
    clear_at: int = 64_000
    summarize_at: int = 100_000
    keep_tool_results: int = 3
    keep_recent_turns: int = 2
    max_query_tokens: int = 0
    repeat_failure_limit: int = 3

    @classmethod
    def for_window(cls, context_tokens: int, clear_cap: int = 64_000, summary_cap: int = 100_000,
                   max_query_tokens: int = 0, clear_ratio: float = DEFAULT_CLEAR_RATIO,
                   summary_ratio: float = DEFAULT_SUMMARY_RATIO) -> "CompactionConfig":
        """門檻跟著視窗成比例：清除點 = 視窗 × clear_ratio，摘要點 = 視窗 × summary_ratio；各自再用 clear_cap／summary_cap
        封頂（封頂 <= 0 = 不封頂）。摘要點不低於清除點。視窗未知（<= 0）時沒有比例可算，直接用封頂，封頂也是 0 就用預設值。
        比例不在 (0, 1] 內（含 nan）退回預設比例。門檻不會是 0：0 會讓每一輪都壓縮。"""
        clear_ratio = clear_ratio if 0 < clear_ratio <= 1 else DEFAULT_CLEAR_RATIO
        summary_ratio = summary_ratio if 0 < summary_ratio <= 1 else DEFAULT_SUMMARY_RATIO
        defaults = cls()
        if context_tokens > 0:
            clear_at, summarize_at = (max(1, int(context_tokens * r)) for r in (clear_ratio, summary_ratio))
            if clear_cap > 0:
                clear_at = min(clear_at, clear_cap)
            if summary_cap > 0:
                summarize_at = min(summarize_at, summary_cap)
        else:
            clear_at = clear_cap if clear_cap > 0 else defaults.clear_at
            summarize_at = summary_cap if summary_cap > 0 else defaults.summarize_at
        return cls(clear_at=clear_at, summarize_at=max(summarize_at, clear_at), max_query_tokens=max_query_tokens)


def estimate_text(text: str) -> int:
    ascii_chars = len(text.encode("ascii", "ignore"))
    return ascii_chars // 4 + (len(text) - ascii_chars)


def estimate_tokens(messages: list[dict]) -> int:
    return sum(estimate_text(json.dumps(m, ensure_ascii=False)) + 4 for m in messages)


def clear_old_tool_outputs(messages: list[dict], keep: int,
                           path_for: Callable[[str], str] | None = None) -> list[str]:
    """就地把較舊的工具輸出換成佔位字。回傳被清掉的 tool_call_id（依序）。
    path_for(tool_call_id)：完整輸出檔的路徑（沒有就回 ""），寫進佔位字。"""
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    old = tool_idx[:-keep] if keep > 0 else tool_idx
    cleared: list[str] = []
    for i in old:
        content = messages[i].get("content") or ""
        if is_cleared(content) or len(content) <= 200:
            continue
        call_id = str(messages[i].get("tool_call_id") or "")
        placeholder = cleared_placeholder(path_for(call_id) if path_for is not None and call_id else "")
        if len(placeholder) < len(content):          # 佔位字（含很長的路徑）不能比原文還長
            messages[i] = {**messages[i], "content": placeholder}
            cleared.append(call_id)
    return cleared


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


def _turn_starts(messages: list[dict]) -> list[int]:
    """可以切段的位置（不含 0）：每則 user 或 assistant 訊息的開頭。工具結果跟在發出它的 assistant 後面，
    所以從這些位置切，永遠不會拆散 tool_calls 與工具結果的配對。"""
    return [i for i, m in enumerate(messages) if i > 0 and m.get("role") in ("user", "assistant")]


def _suffix_tokens(messages: list[dict]) -> list[int]:
    """suffix[i] = estimate_tokens(messages[i:])，一次算完，避免每個切點重算整段。"""
    suffix = [0] * (len(messages) + 1)
    for i in range(len(messages) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + estimate_tokens([messages[i]])
    return suffix


def select_recent_tail(messages: list[dict], keep_turns: int, max_tokens: int = 0) -> list[dict]:
    """從對話尾端切出最近的完整輪次（不拆散 tool_calls 與工具結果的配對），回傳複本；第一則訊息永遠不在尾段裡。
    先試最近 keep_turns 則 user 請求的完整內容。放不進 max_tokens，或只有一則 user 訊息（長任務）時，
    改從工具呼叫的輪次切：有預算時保留放得進預算的最多輪，沒有預算時保留最近 keep_turns 輪。"""
    if keep_turns <= 0 or not messages:
        return []
    suffix = _suffix_tokens(messages)

    def fits(start: int) -> bool:
        return max_tokens <= 0 or suffix[start] <= max_tokens

    user_starts = [i for i in _turn_starts(messages) if messages[i].get("role") == "user"]
    # 改從輪次切時只用 user 訊息與「發出工具呼叫的 assistant」：純文字的一問一答沒有必要保留原文，摘要已涵蓋
    turn_starts = [i for i in _turn_starts(messages)
                   if messages[i].get("role") == "user" or messages[i].get("tool_calls")]
    candidates = user_starts[-keep_turns:] + (turn_starts if max_tokens > 0 else turn_starts[-keep_turns:])
    start = next((i for i in candidates if fits(i)), None)   # 由舊到新：第一個放得進的就是最長的尾段
    return [] if start is None else [dict(m) for m in messages[start:]]


SHRINK_HEAD_CHARS = 2_000
SHRINK_TAIL_CHARS = 1_000


def _shorten_text(text: str, head: int = SHRINK_HEAD_CHARS, tail: int = SHRINK_TAIL_CHARS) -> str:
    if len(text) <= head + tail + 100:
        return text
    cut = len(text) - head - tail
    return f"{text[:head]}\n…[省略 {cut} 字]…\n{text[-tail:]}"


def shorten_message(message: dict, head: int = SHRINK_HEAD_CHARS) -> dict:
    """過長的文字只留頭（head 字）尾（head/2 字）。工具呼叫的參數改成一段仍是合法 JSON 的說明
    （本機模型的 chat template 會解析它）。"""
    m = dict(message)
    if isinstance(m.get("content"), str):
        m["content"] = _shorten_text(m["content"], head, head // 2)
    if m.get("tool_calls"):
        calls = []
        for c in m["tool_calls"]:
            fn = dict(c.get("function") or {})
            args = str(fn.get("arguments") or "")
            if len(args) > head:
                fn["arguments"] = json.dumps({"truncated_arguments": args[:head]}, ensure_ascii=False)
            calls.append({**c, "function": fn})
        m["tool_calls"] = calls
    return m


def shrink_for_summary(messages: list[dict], max_tokens: int) -> list[dict]:
    """讓要摘要的訊息放得進 max_tokens（上下文溢位時，原本的內容本身就送不出去）。先把過長的訊息截成頭尾；
    還放不下，就從最舊的輪次開始丟掉，換成一則說明；只剩最後一輪仍放不下（一輪裡有好幾個超長的工具呼叫），
    再把留下的訊息截得更短。不拆散 tool_calls 與工具結果；不修改 messages。"""
    if max_tokens <= 0 or estimate_tokens(messages) <= max_tokens:
        return messages
    out = [shorten_message(m) for m in messages]
    if estimate_tokens(out) <= max_tokens:
        return out
    suffix = _suffix_tokens(out)
    starts = _turn_starts(out)
    note_cost = 60
    start = next((i for i in starts if suffix[i] + note_cost <= max_tokens), starts[-1] if starts else 0)
    note = f"[較早的 {start} 則訊息太長，摘要時省略；完整內容在對話存檔]"
    rest = out[start:]
    for head in (SHRINK_HEAD_CHARS // 4, SHRINK_HEAD_CHARS // 20):
        if estimate_tokens(rest) + note_cost <= max_tokens:
            break
        rest = [shorten_message(m, head) for m in messages[start:]]
    if rest and rest[0].get("role") == "user":   # 不產生兩則連續的 user 訊息（嚴格的 chat template 會報錯）
        return [{**rest[0], "content": f"{note}\n\n{rest[0].get('content') or ''}"}, *rest[1:]]
    return [{"role": "user", "content": note}, *rest]


def summary_message(summary: str, current_request: str, tasks: str = "", sources: str = "") -> dict:
    """摘要後唯一的一則訊息。tasks：目前的任務清單（有未完成任務時附上，避免摘要漏掉進度）。
    sources：原始紀錄在哪裡（對話存檔與 trace 的路徑），模型缺細節時可以自己讀回來。"""
    task_block = f"<current-tasks>\n{tasks}\n</current-tasks>\n\n" if tasks else ""
    source_note = f" {sources}" if sources else ""
    request = f"\nCurrent user request (verbatim):\n<current-request>\n{current_request}\n</current-request>" \
        if current_request else ""
    return {"role": "user", "content":
            f"<conversation-summary>\n{summary}\n</conversation-summary>\n\n{task_block}"
            "The earlier conversation was compacted into the summary above to save context."
            f"{source_note} Continue the current task from where it left off.{request}"}
