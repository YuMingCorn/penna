"""上下文壓縮與 token 護欄。

三層：
  1. 估計上下文 ≥ clear_at：把較舊的工具輸出換成一行佔位字（最近 keep_tool_results 筆保留；
     Skill 載入的全文與 AskUser 的回答不清，見 KEPT_TOOLS）
  2. 估計上下文 ≥ summarize_at：請模型摘要較早的對話，
     之後的對話帶「摘要（含原始紀錄的路徑）+ 最近幾輪 + 目前的請求」。最近幾輪以完整輪次切段，
     只有一則 user 訊息的長任務也會保留最近的工具呼叫；摘要失敗時最近幾輪仍在。
     每個 Skill 的最新全文與每一筆 AskUser 的問答原文放進摘要標頭的 <kept-context>（collect_kept、kept_context）
  3. 伺服器回報上下文超長：先把過長的訊息截成頭尾，再強制做第 2 層（尾段預算較小）後重試一次

估計 token：ASCII 約 4 字元 1 token，非 ASCII（中文等）約 1 字 1 token。
有模型回報的 prompt_tokens 時，用「上次實際值 + 之後新增訊息的估計」，兩者取大。
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from dataclasses import dataclass, replace
from itertools import islice
from typing import TYPE_CHECKING, Any, Callable

from ..runtime import events as ev
from ..utils.json_text import loads_untrusted

if TYPE_CHECKING:
    from ..model.client import ModelClient

CLEARED = "[舊的工具輸出已清除以節省上下文；需要的話請重新執行工具取得]"
_CLEARED_HEAD = "[舊的工具輸出已清除以節省上下文"


def cleared_placeholder(path: str = "") -> str:
    """清除後的佔位字；知道完整輸出存在哪裡時指向那個檔案，模型可以直接 Read，不必重跑工具。"""
    if not path:
        return CLEARED
    return f"{_CLEARED_HEAD}；完整輸出存在 {path}，需要時用 Read 讀取（可用 offset/limit 分段）]"


def is_cleared(content: str | list[Any] | None) -> bool:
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


@dataclass(frozen=True)
class WindowPolicy:
    """門檻怎麼從視窗算出來（比例與封頂）。CompactionConfig 帶著它，換了模型（視窗不同）就能重算，不必回頭找 Config。"""
    clear_ratio: float
    summary_ratio: float
    clear_cap: int
    summary_cap: int


@dataclass(frozen=True)
class CompactionConfig:
    clear_at: int = 64_000
    summarize_at: int = 100_000
    keep_tool_results: int = 3
    keep_recent_turns: int = 2
    policy: WindowPolicy | None = None   # for_window 建出來的才有：門檻跟著視窗走；直接寫死 clear_at／summarize_at 的就是固定值

    @classmethod
    def for_window(cls, context_tokens: int, clear_cap: int = 64_000, summary_cap: int = 100_000,
                   clear_ratio: float = DEFAULT_CLEAR_RATIO,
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
        return cls(clear_at=clear_at, summarize_at=max(summarize_at, clear_at),
                   policy=WindowPolicy(clear_ratio, summary_ratio, clear_cap, summary_cap))

    def at_window(self, context_tokens: int) -> "CompactionConfig":
        """同一套政策、另一個視窗的門檻（新物件）。固定值的設定（沒有 policy）或視窗未知時原樣回傳。"""
        if self.policy is None or context_tokens <= 0:
            return self
        p = self.policy
        fresh = CompactionConfig.for_window(context_tokens, p.clear_cap, p.summary_cap, clear_ratio=p.clear_ratio,
                                            summary_ratio=p.summary_ratio)
        return replace(self, clear_at=fresh.clear_at, summarize_at=fresh.summarize_at)


def estimate_text(text: str) -> int:
    ascii_chars = len(text.encode("ascii", "ignore"))
    return ascii_chars // 4 + (len(text) - ascii_chars)


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    return sum(_estimate_message(m) for m in messages)


def _estimate_message(message: dict[str, Any]) -> int:
    return estimate_text(json.dumps(message, ensure_ascii=False)) + 4


def _without_private_keys(message: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in message.items() if not k.startswith("_")}


class MessageTokenMemo:
    def __init__(self, *, model_view: bool = False) -> None:
        self._model_view = model_view
        self._entries: dict[int, tuple[dict[str, Any], int, Any, int]] = {}

    def clear(self) -> None:
        self._entries.clear()

    def total(self, messages: list[dict[str, Any]], start: int = 0) -> int:
        entries = self._entries
        total = 0
        for m in islice(messages, start, None):
            entry = entries.get(id(m))
            if entry is None or entry[0] is not m or entry[1] != len(m) or entry[2] is not m.get("content"):
                entry = entries[id(m)] = (m, len(m), m.get("content"), self._estimate(m))
            total += entry[3]
        if len(entries) > 2 * len(messages) + 64:
            self._forget_all_but(messages)
        return total

    def _estimate(self, message: dict[str, Any]) -> int:
        return _estimate_message(_without_private_keys(message) if self._model_view else message)

    def _forget_all_but(self, messages: list[dict[str, Any]]) -> None:
        live = {id(m) for m in messages}
        self._entries = {key: entry for key, entry in self._entries.items() if key in live}


# 清除舊工具輸出時不動、摘要時原文帶進標頭的工具：Skill 載入的指示全文（模型照著做，清了就不知道規則）、
# AskUser 的回答（使用者自己的話，重新執行不會得到同一個答案）。一律用工具名稱判斷，不看結果的格式
KEPT_TOOLS = ("Skill", "AskUser")


def _result_names(messages: list[dict[str, Any]]) -> dict[int, str]:
    """每則工具結果訊息（索引）-> 發出它的工具名稱：往前找最近一則帶同一個 id 的 assistant tool_calls。
    工具結果自己不帶名稱；本機模型常重用 call id（每輪都是 call_0），所以要依序解析，不能用一張全域的 id 對照表。"""
    bound: dict[str, str] = {}
    out: dict[int, str] = {}
    for i, m in enumerate(messages):
        if m.get("role") == "assistant":
            for tc in m.get("tool_calls") or []:
                bound[str(tc.get("id") or "")] = str((tc.get("function") or {}).get("name") or "")
        elif m.get("role") == "tool":
            out[i] = bound.get(str(m.get("tool_call_id") or ""), "")
    return out


def clear_old_tool_outputs(messages: list[dict[str, Any]], keep: int,
                           path_for: Callable[[str], str] | None = None,
                           protect: tuple[str, ...] = KEPT_TOOLS) -> list[str]:
    """就地把較舊的工具輸出換成佔位字。回傳被清掉的 tool_call_id（依序）。
    path_for(tool_call_id)：完整輸出檔的路徑（沒有就回 ""），寫進佔位字。
    protect：這些工具的結果不清（預設 Skill、AskUser；找不到對應呼叫的結果照舊可以清）。
    摘要那一層傳 ()：要摘要的輸入不需要它們，原文改由 collect_kept 從原始訊息帶進標頭。"""
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    old = tool_idx[:-keep] if keep > 0 else tool_idx
    names = _result_names(messages) if protect else {}
    cleared: list[str] = []
    for i in old:
        content = messages[i].get("content") or ""
        if is_cleared(content) or len(content) <= 200:
            continue
        call_id = str(messages[i].get("tool_call_id") or "")
        if names.get(i) in protect:
            continue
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


async def summarize(model: "ModelClient", system_prompt: str, messages: list[dict[str, Any]], extra_instructions: str = "",
                    on_usage: Callable[[int, int], None] | None = None) -> str:
    prompt = SUMMARY_PROMPT + (f"\n\nAdditional instructions:\n{extra_instructions}" if extra_instructions else "")
    # 避免 messages 以 user 結尾時再補一則 user 訊息，造成嚴格 chat template（Llama/Mistral/Qwen）報錯
    if messages and messages[-1].get("role") == "user":
        merged = dict(messages[-1])
        merged["content"] = f"{merged.get('content') or ''}\n\n{prompt}"
        req = [{"role": "system", "content": system_prompt}, *messages[:-1], merged]
    else:
        req = [{"role": "system", "content": system_prompt}, *messages, {"role": "user", "content": prompt}]
    record = None if on_usage is None else lambda u: on_usage(u.prompt_tokens, u.completion_tokens)
    text = (await ev.stream_text(model.stream(req, []), record)).strip()
    if not text:
        raise RuntimeError("模型回傳空白摘要")
    return text


def _turn_starts(messages: list[dict[str, Any]]) -> list[int]:
    """可以切段的位置（不含 0）：每則 user 或 assistant 訊息的開頭。工具結果跟在發出它的 assistant 後面，
    所以從這些位置切，永遠不會拆散 tool_calls 與工具結果的配對。"""
    return [i for i, m in enumerate(messages) if i > 0 and m.get("role") in ("user", "assistant")]


def _suffix_tokens(messages: list[dict[str, Any]]) -> list[int]:
    """suffix[i] = estimate_tokens(messages[i:])，一次算完，避免每個切點重算整段。"""
    suffix = [0] * (len(messages) + 1)
    for i in range(len(messages) - 1, -1, -1):
        suffix[i] = suffix[i + 1] + estimate_tokens([messages[i]])
    return suffix


def select_recent_tail(messages: list[dict[str, Any]], keep_turns: int, max_tokens: int = 0) -> list[dict[str, Any]]:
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


def shorten_message(message: dict[str, Any], head: int = SHRINK_HEAD_CHARS) -> dict[str, Any]:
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


def shrink_for_summary(messages: list[dict[str, Any]], max_tokens: int) -> list[dict[str, Any]]:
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


# ---- 摘要時原文帶過去的內容：Skill 全文、AskUser 問答 ----------------------------------

@dataclass(frozen=True)
class KeptItem:
    """kind skill：key 是 skill 名稱，text 是載入的全文；kind ask：key 是 tool_call_id，text 是使用者回答的原文。"""
    kind: str
    key: str
    text: str
    question: str = ""
    options: tuple[str, ...] = ()
    call_id: str = ""

    @property
    def slot(self) -> str:
        """去重用：一個 skill 名稱只留最新一份；每筆 AskUser 各自獨立（call id 可能重複，所以加上問答的雜湊）。"""
        if self.kind == "skill":
            return f"skill:{self.key}"
        digest = hashlib.sha1(f"{self.question}\0{self.text}".encode("utf-8"), usedforsecurity=False).hexdigest()
        return f"ask:{self.call_id}:{digest[:12]}"


_BLOCK_TAGS = "kept-skill|kept-answer|kept-context|question|answer|options"
_ESC = re.compile(rf"<(\\*)/({_BLOCK_TAGS})>")
_UNESC = re.compile(rf"<\\(\\*)/({_BLOCK_TAGS})>")
_SKILL_RX = re.compile(r'<kept-skill name="([^"]*)"(?: tool_call_id="([^"]*)")?>\n(.*?)\n</kept-skill>', re.S)
_ASK_RX = re.compile(r'<kept-answer tool_call_id="([^"]*)">\n<question>\n(.*?)\n</question>\n'
                     r'(?:<options>(.*?)</options>\n)?<answer>\n(.*?)\n</answer>\n</kept-answer>', re.S)
_COMMAND_SKILL_RX = re.compile(r'<skill name="([^"]*)">\n(.*?)\n</skill>', re.S)
_COMMAND_MARK = "載入了 skill「"   # skill_command_message（/<名稱>）的開頭用語


def _esc(text: str) -> str:
    """文字裡長得像區塊結尾的標籤（</answer> 等）加一個反斜線，才不會被當成區塊的結尾；_unesc 還原，來回逐字相同。"""
    return _ESC.sub(lambda m: f"<\\{m.group(1)}/{m.group(2)}>", text)


def _unesc(text: str) -> str:
    return _UNESC.sub(lambda m: f"<{m.group(1)}/{m.group(2)}>", text)


def _tool_args(raw: str | dict[str, Any] | None) -> dict[str, Any]:
    try:
        data = loads_untrusted(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def collect_kept(messages: list[dict[str, Any]]) -> list[KeptItem]:
    """從訊息找出要帶過壓縮的內容，依時間由舊到新：每個 Skill 的最新全文（Skill 工具的結果，或使用者用 /<名稱> 載入的
    <skill> 區塊；一個名稱一份）與每一筆 AskUser 的問題和回答。用工具名稱判斷，結果的內容原樣複製、不解析；
    失敗的 Skill 載入（Error: 開頭）不算。要用原始訊息呼叫（不是清除或截短之後的）。"""
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    items: dict[str, KeptItem] = {}

    def put(item: KeptItem) -> None:
        items.pop(item.slot, None)   # 重新載入：移到最後，內容換成最新的
        items[item.slot] = item

    for m in messages:
        role, content = m.get("role"), m.get("content")
        if role == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                calls[str(tc.get("id") or "")] = (str(fn.get("name") or ""), _tool_args(fn.get("arguments")))
        elif role == "tool" and isinstance(content, str):
            call_id = str(m.get("tool_call_id") or "")
            name, args = calls.get(call_id, ("", {}))
            if name == "Skill" and not content.startswith("Error:"):
                put(KeptItem("skill", str(args.get("name") or "").strip() or call_id, content, call_id=call_id))
            elif name == "AskUser":
                # 呼叫是 {questions: [{question, options: [{label}]}]}（tools/ask_user.py）；結果的 JSON 已含每題的問題與選了什麼，
                # 這裡另外記下問題原文與全部選項，讓摘要後的模型知道使用者是在哪些選項之間選的
                # 參數是模型給的、沒驗證過（格式錯的呼叫工具會回錯誤，但呼叫本身留在對話裡）：不是清單就當沒有
                qs = [q for q in _as_list(args.get("questions")) if isinstance(q, dict)]
                put(KeptItem("ask", call_id, content, question="\n".join(str(q.get("question") or "") for q in qs),
                             options=tuple(str(o.get("label") or "") for q in qs for o in _as_list(q.get("options"))
                                           if isinstance(o, dict)),
                             call_id=call_id))
        elif role == "user" and isinstance(content, str) and _COMMAND_MARK in content:
            for skill_name, body in _COMMAND_SKILL_RX.findall(content):
                put(KeptItem("skill", skill_name, body))
    return list(items.values())


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def parse_kept(messages: list[dict[str, Any]]) -> list[KeptItem]:
    """前一次摘要標頭（<conversation-summary> 開頭的 user 訊息）裡 <kept-context> 帶著的內容；再壓縮一次時從這裡接回來，
    不然第二次摘要就把它們丟了。別的 user 訊息裡長得像的區塊不採信。"""
    items: list[KeptItem] = []
    for m in messages:
        content = m.get("content")
        if m.get("role") != "user" or not isinstance(content, str) or not content.startswith("<conversation-summary>"):
            continue
        start, end = content.find("<kept-context>"), content.find("</kept-context>")
        if start == -1 or end == -1:
            continue
        block = content[start:end]
        found: list[tuple[int, KeptItem]] = []
        for hit in _SKILL_RX.finditer(block):
            found.append((hit.start(), KeptItem("skill", html.unescape(hit.group(1)), _unesc(hit.group(3)),
                                                call_id=html.unescape(hit.group(2) or ""))))
        for hit in _ASK_RX.finditer(block):
            options = tuple(json.loads(_unesc(hit.group(3)))) if hit.group(3) else ()
            found.append((hit.start(), KeptItem("ask", html.unescape(hit.group(1)), _unesc(hit.group(4)),
                                                question=_unesc(hit.group(2)), options=options,
                                                call_id=html.unescape(hit.group(1)))))
        items += [item for _, item in sorted(found, key=lambda t: t[0])]
    return items


def merge_kept(*groups: list[KeptItem]) -> list[KeptItem]:
    """由舊到新合併：同一個 slot 以後面的為準（重新載入的 skill 取代舊的），並移到最後。"""
    merged: dict[str, KeptItem] = {}
    for group in groups:
        for item in group:
            merged.pop(item.slot, None)
            merged[item.slot] = item
    return list(merged.values())


def _render_kept(item: KeptItem) -> str:
    if item.kind == "skill":
        call = f' tool_call_id="{html.escape(item.call_id, quote=True)}"' if item.call_id else ""
        return f'<kept-skill name="{html.escape(item.key, quote=True)}"{call}>\n{_esc(item.text)}\n</kept-skill>'
    options = f"<options>{_esc(json.dumps(list(item.options), ensure_ascii=False))}</options>\n" if item.options else ""
    return (f'<kept-answer tool_call_id="{html.escape(item.call_id, quote=True)}">\n'
            f"<question>\n{_esc(item.question)}\n</question>\n{options}<answer>\n{_esc(item.text)}\n</answer>\n"
            "</kept-answer>")


def _label(item: KeptItem) -> str:
    if item.kind == "skill":
        return f'skill "{item.key}"'
    return "the user's answer to \"" + (" ".join(item.question.split())[:60] or item.call_id) + "\""


KEPT_INTRO = ("The skill instructions that were loaded and the user's own answers to your questions are carried over "
              "word for word from the compacted conversation. Keep following them.")


def kept_context(items: list[KeptItem], budget: int, path_for: Callable[[str], str] | None = None,
                 sources: str = "") -> str:
    """<kept-context> 區塊：items（由舊到新）原文放進去，總量不超過 budget（估計 token）。單筆就超過預算的先丟，
    還超過就從最舊的開始丟；丟掉的在最後留一行說明；那一筆在 trace 裡有完整輸出檔就指出路徑（path_for(tool_call_id)），
    否則指向 sources（對話存檔與 trace 的位置，標頭另外會寫出來）。沒有東西要帶就回傳空字串。"""
    if not items:
        return ""
    blocks = [_render_kept(i) for i in items]
    costs = [estimate_text(b) for b in blocks]
    keep = [n for n, cost in enumerate(costs) if cost <= budget]   # 單筆就比預算大的永遠放不進去：先丟，不連累小的
    total = sum(costs[n] for n in keep)
    while keep and total > budget:                                  # 還超過就從最舊的開始丟
        total -= costs[keep.pop(0)]
    parts = ["<kept-context>", *([KEPT_INTRO, *(blocks[n] for n in keep)] if keep else [])]
    dropped = [item for n, item in enumerate(items) if n not in keep]
    if dropped:
        paths = [path_for(i.call_id) if path_for is not None and i.call_id else "" for i in dropped]
        shown = [f"{_label(i)} (full text: {p})" if p else _label(i) for i, p in zip(dropped, paths)]
        where = " The rest are in the original record named below." if sources and not all(paths) else ""
        parts.append(f"[{len(dropped)} item(s) did not fit the budget and were left out: "
                     f"{'; '.join(shown)}.{where}]")
    parts.append("</kept-context>")
    return "\n".join(parts)


def summary_message(summary: str, current_request: str, tasks: str = "", sources: str = "", kept: str = "") -> dict[str, Any]:
    """摘要後唯一的一則訊息。tasks：目前的任務清單（有未完成任務時附上，避免摘要漏掉進度）。
    sources：原始紀錄在哪裡（對話存檔與 trace 的路徑），模型缺細節時可以自己讀回來。
    kept：kept_context 的結果（Skill 全文、AskUser 問答原文），接在摘要後面。"""
    kept_block = f"{kept}\n\n" if kept else ""
    task_block = f"<current-tasks>\n{tasks}\n</current-tasks>\n\n" if tasks else ""
    source_note = f" {sources}" if sources else ""
    request = f"\nCurrent user request (verbatim):\n<current-request>\n{current_request}\n</current-request>" \
        if current_request else ""
    return {"role": "user", "content":
            f"<conversation-summary>\n{summary}\n</conversation-summary>\n\n{kept_block}{task_block}"
            "The earlier conversation was compacted into the summary above to save context."
            f"{source_note} Continue the current task from where it left off.{request}"}
