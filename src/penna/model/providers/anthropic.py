"""Native Anthropic Messages API streaming provider.

anthropic provider：Anthropic Messages API（POST {base_url}/messages）的原生串流。

收 OpenAI 格式的訊息與工具定義，轉成 Messages API 的內容區塊；回應的 SSE 事件再轉回 penna 的事件。
- system 訊息 → 頂層 system 區塊；連續的 tool 訊息 → 同一則 user 訊息裡的 tool_result 區塊（排在文字前面）。
- prompt caching：system 結尾是權限模式區塊時切成靜態前綴與模式兩塊，各放一個 cache_control 斷點，
  最後一則訊息的最後一個區塊再放一個（共最多 3 個，API 上限 4 個）。/mode 切換只讓模式那塊失效。
  tools、system、messages 依序組成前綴，所以 system 的斷點同時涵蓋 tools。
- 思考區塊（thinking、redacted_thinking）：Opus 5.5 這類新模型預設一律開著思考，沒設定 thinking 也會回思考區塊；
  帶工具呼叫的回合必須把它們原樣送回，所以一律抓下來放進 ToolCallStart.extra_content["anthropic"]，下一輪再放回 tool_use 前面。
  想在畫面上看到思考文字，要在 extra_body 設 {"thinking": {"type": "adaptive", "display": "summarized"}}
  （新模型的 display 預設是 omitted：區塊只有簽章、沒有文字）。
- 取樣：目前的模型（Opus 4.7 起、Sonnet 5 起、Haiku 5.5、Fable、Mythos）對非預設的 temperature／top_p／top_k 一律回 400，
  所以只對白名單裡的舊模型送取樣參數；沒列到的模型一律不送。
- anthropic-version 固定 2023-06-01：2026-10-21 版起任何取樣參數都是 400。
"""
from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from typing import ClassVar, TypedDict

import httpx

from penna.config.primitives import FALLBACK_MODEL
from penna.model.client import (
    ModelHTTPError,
    RetryCallback,
    RetryStatus,
    emit_retry_status,
    iter_response_lines,
)
from penna.model.dialect import AUTO
from penna.model.json_repair import repair_tool_json
from penna.model.providers.base import (
    ProviderModel,
    content_text,
    image_url_of,
    merge_dict,
    parse_data_url,
    system_text,
)
from penna.model.repetition import RepetitionConfig
from penna.model.sampling import Sampling, sanitize_extra_body
from penna.model.structured import OutputSchema
from penna.utils.events import (
    Event,
    Notice,
    StreamDone,
    TextDelta,
    ThinkingDelta,
    ToolCallArgsDelta,
    ToolCallStart,
    Usage,
)
from penna.utils.json_text import loads_untrusted

_THINKING_KINDS = ("thinking", "redacted_thinking")
_CACHEABLE = frozenset({"text", "image", "tool_use", "tool_result", "document"})   # thinking 區塊與空文字區塊不能放 cache_control
_EPHEMERAL: dict[str, str] = {"type": "ephemeral"}
_NO_RESULT = "[no result recorded for this tool call; it may have been interrupted]"
_ID_CHARS = re.compile(r"[^A-Za-z0-9_-]")
_MODE_MARKER = "\n\nPermission mode: "   # system 文字以 \n\n 串接區塊；權限模式區塊永遠排在最後（agent.py、prompt.py）

# 舊的思考區塊和現在的對話對不上（或簽章壞了）時，API 回的 400 內文；結尾那句的措辭會變，只比對固定的片語
_THINKING_MISMATCH = ("bound to a different conversation", "cannot be modified",
                      "invalid `signature` in `thinking` block")   # 最後一句：簽章被截斷或改過，一樣靠拿掉區塊復原
_OVERLOAD_BACKOFF = (2.0, 5.0, 10.0)   # HTTP 529 overloaded：client.py 不重試這個碼，這裡自己退避重送

# 串流中 error 事件的 type → 等價的 HTTP 狀態碼（explain_model_error 靠它給出白話說明）
_ERROR_STATUS = {"overloaded_error": 529, "rate_limit_error": 429, "api_error": 500, "request_too_large": 413,
                 "authentication_error": 401, "permission_error": 403, "not_found_error": 404}

# （id 前綴, 上下文視窗, 最大輸出 token）。沒列到的 id 用 default_window 與 64K。
# 已退役的模型（Claude 3、Opus 4／4.1、Sonnet 4／4.5）不列：Anthropic 自己的 API 上已經叫不到了。
_LIMITS: tuple[tuple[str, int, int], ...] = (
    ("claude-fable", 1_000_000, 128_000), ("claude-mythos", 1_000_000, 128_000),
    ("claude-opus-5", 1_000_000, 128_000), ("claude-sonnet-5", 1_000_000, 128_000),
    ("claude-haiku-5", 1_000_000, 128_000),
    ("claude-opus-4-8", 1_000_000, 128_000), ("claude-opus-4-7", 1_000_000, 128_000),
    ("claude-opus-4-6", 1_000_000, 128_000), ("claude-sonnet-4-6", 1_000_000, 128_000),
    ("claude-opus-4-5", 200_000, 64_000), ("claude-haiku-4-5", 200_000, 64_000),
)
_DEFAULT_MAX_OUTPUT = 64_000
# 仍接受 temperature／top_p／top_k 的模型（4.6 以前）；其餘一律不送，不認得的模型也不送
_SAMPLING_PREFIXES = ("claude-opus-4-5", "claude-opus-4-6", "claude-sonnet-4-6", "claude-haiku-4-5")
ANTHROPIC_EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "max")
_EFFORT_PREFIXES = (
    "claude-fable", "claude-mythos",
    "claude-opus-5", "claude-sonnet-5", "claude-haiku-5",
    "claude-opus-4-8", "claude-opus-4-7", "claude-opus-4-6",
    "claude-sonnet-4-6", "claude-opus-4-5",
)
_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


def _model_key(model: str) -> str:
    return model.rsplit("/", 1)[-1].strip().lower()


def _has_prefix(key: str, prefixes: tuple[str, ...]) -> bool:
    """前綴後面必須是結尾或 `-`（日期後綴），免得 claude-opus-4-5 誤中假想中的 claude-opus-4-50。"""
    return any(key == p or key.startswith(p + "-") for p in prefixes)


def _limits(model: str) -> tuple[int, int] | None:
    key = _model_key(model)
    for prefix, window, max_out in _LIMITS:
        if _has_prefix(key, (prefix,)):
            return window, max_out
    return None


class _Ids:
    """tool_use 的 id 只能是英數、底線、連字號且全請求唯一；別家（或本機模型）可能在多輪重用相同的 id（例如每輪都是 call_0）。
    每次出現 tool_use（allocate）都發一個全請求唯一的 id，並放進該 raw id 的 FIFO 佇列；
    對應的 tool_result（resolve）依序從佇列取出，確保多輪同名 id 的 tool_use 與 tool_result 一對一對上。"""

    def __init__(self) -> None:
        self.queues: dict[str, list[str]] = {}
        self.used: set[str] = set()

    def allocate(self, raw: object) -> str:
        key = str(raw or "")
        base = _ID_CHARS.sub("_", key) or "toolu_unknown"
        safe, n = base, 1
        while safe in self.used:
            n += 1
            safe = f"{base}_{n}"
        self.used.add(safe)
        self.queues.setdefault(key, []).append(safe)
        return safe

    def resolve(self, raw: object) -> str:
        key = str(raw or "")
        queue = self.queues.get(key)
        if queue:
            return queue.pop(0)
        return self.allocate(raw)


class _AnthropicMessage(TypedDict):
    role: str
    content: list[dict[str, object]]


@dataclass(slots=True)
class _BlockState:
    type: str
    thinking: list[str] = field(default_factory=list)
    signature: str = ""
    data: str = ""
    tool: int = 0


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        return int(value) if value else default
    return default


def _block_key(block: Mapping[str, object]) -> str:
    return str(block.get("signature") or block.get("data") or "")


# --- 訊息轉換 ----------------------------------------------------------------------------

def _text_block(text: str) -> dict[str, object] | None:
    return {"type": "text", "text": text} if text.strip() else None   # 空白文字區塊會被 API 拒絕


def _image_block(url: str) -> dict[str, object] | None:
    parsed = parse_data_url(url)
    if parsed is not None:
        media, data = parsed
        if media not in _IMAGE_TYPES:     # API 只收這四種；送別的整個請求會 400，所以換成一行文字
            return {"type": "text", "text": f"[image omitted: unsupported type {media}]"}
        return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}
    if url.startswith(("http://", "https://")):
        return {"type": "image", "source": {"type": "url", "url": url}}
    return None


def _parts(content: object) -> list[dict[str, object]]:
    """OpenAI 的 content（字串或 parts 清單）→ Anthropic 的文字／圖片區塊（全是新的 dict，不和輸入共用）。"""
    if content is None:
        return []
    items: list[object] = content if isinstance(content, list) else [content]
    out: list[dict[str, object]] = []
    for item in items:
        block: dict[str, object] | None = None
        if isinstance(item, str):
            block = _text_block(item)
        elif isinstance(item, dict):
            kind = item.get("type")
            if kind == "text":
                block = _text_block(str(item.get("text") or ""))
            elif kind == "image_url":
                block = _image_block(image_url_of(item))
        if block is not None:
            out.append(block)
    return out


def _tool_input(arguments: object) -> dict[str, object]:
    if isinstance(arguments, dict):
        return dict(arguments)
    try:
        return repair_tool_json(str(arguments or ""))
    except ValueError:      # 壞掉又修不了的 JSON：送空物件，模型會從工具結果看到錯誤
        return {}


def _echo_thinking(block: object, stale: set[str]) -> dict[str, object] | None:
    """把先前抓到的思考區塊原樣還原（thinking 文字為空也要送，簽章才驗得過）；簽章遺失或已失效的就略過。"""
    if not isinstance(block, dict):
        return None
    kind = block.get("type")
    if kind == "thinking":
        sig = block.get("signature")
        if isinstance(sig, str) and sig and sig not in stale:
            return {"type": "thinking", "thinking": str(block.get("thinking") or ""), "signature": sig}
    elif kind == "redacted_thinking":
        data = block.get("data")
        if isinstance(data, str) and data and data not in stale:
            return {"type": "redacted_thinking", "data": data}
    return None


def _before_blocks(call: Mapping[str, object]) -> list[object]:
    extra = call.get("extra_content")
    mine = extra.get("anthropic") if isinstance(extra, dict) else None
    before = mine.get("before") if isinstance(mine, dict) else None
    return before if isinstance(before, list) else []


def _assistant_blocks(m: Mapping[str, object], stale: set[str], ids: _Ids) -> list[dict[str, object]]:
    text = content_text(m.get("content"))
    raw_calls = m.get("tool_calls")
    calls = [c for c in raw_calls if isinstance(c, dict)] if isinstance(raw_calls, list) else []
    blocks: list[dict[str, object]] = []
    text_pending = bool(text.strip())
    for call in calls:
        for b in _before_blocks(call):
            if isinstance(b, dict) and b.get("type") == "text":      # 文字原本在哪個位置（思考區塊前或後）
                if text_pending:
                    blocks.append({"type": "text", "text": text})
                    text_pending = False
            elif (echoed := _echo_thinking(b, stale)) is not None:
                blocks.append(echoed)
        if text_pending:                                              # 沒有位置記錄：文字放在第一個 tool_use 前面
            blocks.append({"type": "text", "text": text})
            text_pending = False
        raw_fn = call.get("function")
        fn: dict[str, object] = raw_fn if isinstance(raw_fn, dict) else {}
        blocks.append({"type": "tool_use", "id": ids.allocate(call.get("id")), "name": str(fn.get("name") or ""),
                       "input": _tool_input(fn.get("arguments"))})
    if text_pending:
        blocks.append({"type": "text", "text": text})
    return blocks


def _tool_result_block(m: Mapping[str, object], ids: _Ids) -> dict[str, object]:
    block: dict[str, object] = {"type": "tool_result", "tool_use_id": ids.resolve(m.get("tool_call_id"))}
    parts = _parts(m.get("content"))
    if parts:      # 沒有內容就省略 content 欄位（API 允許空的工具結果）
        block["content"] = "".join(str(p["text"]) for p in parts) if all(p["type"] == "text" for p in parts) else parts
    if m.get("is_error"):
        block["is_error"] = True
    return block


def _repair_tool_pairs(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    """Anthropic 要求每個 tool_use 在下一則 user 訊息裡都有 tool_result，且不能有找不到 tool_use 的 tool_result；
    被中斷或壓縮過的歷史可能不滿足，這裡補上缺的結果、丟掉孤兒。"""
    out: list[dict[str, object]] = []
    pending: list[str] = []
    answered: set[str] = set()

    def flush() -> None:
        out.extend({"role": "tool", "tool_call_id": tid, "content": _NO_RESULT, "is_error": True}
                   for tid in pending if tid not in answered)
        pending.clear()
        answered.clear()

    for m in messages:
        if m.get("role") == "tool":
            tid = str(m.get("tool_call_id") or "")
            if tid in pending and tid not in answered:
                answered.add(tid)
                out.append(m)
            continue
        flush()
        out.append(m)
        if m.get("role") == "assistant":
            raw_calls = m.get("tool_calls")
            if isinstance(raw_calls, list):
                pending.extend(str(c.get("id") or "") for c in raw_calls if isinstance(c, dict))
    flush()
    return out


def _system_blocks(system: str) -> list[dict[str, object]]:
    """system 文字 → 區塊。結尾是權限模式區塊（context/prompt.py 的 mode_blocks，以「Permission mode: 」開頭）時
    切成兩塊：靜態前綴一塊、模式區塊一塊，兩塊都放斷點，/mode 切換後靜態前綴的快取還能命中。"""
    if not system.strip():
        return []
    cut = system.rfind(_MODE_MARKER)
    if cut < 0 or not system[:cut].strip():
        return [{"type": "text", "text": system}]
    # 分隔的 \n\n 留在模式區塊開頭：兩塊接起來和原文一字不差，靜態前綴在每個模式下也完全相同
    return [{"type": "text", "text": system[:cut]}, {"type": "text", "text": system[cut:]}]


def _convert(messages: list[dict[str, object]], stale: set[str]) -> tuple[list[dict[str, object]], list[_AnthropicMessage]]:
    """OpenAI 格式訊息 → （system 區塊, Anthropic messages）。輸出全是新建的 dict，之後在上面放 cache_control 不會汙染輸入。"""
    system, rest = system_text(messages)
    system_blocks = _system_blocks(system)
    out: list[_AnthropicMessage] = []
    ids = _Ids()

    def push(role: str, blocks: list[dict[str, object]]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"].extend(blocks)
        else:
            out.append({"role": role, "content": list(blocks)})

    for m in _repair_tool_pairs(rest):
        role = m.get("role")
        if role == "assistant":
            push("assistant", _assistant_blocks(m, stale, ids))
        elif role == "tool":
            push("user", [_tool_result_block(m, ids)])
        elif role == "user":
            push("user", _parts(m.get("content")))
        if m.get("_cache_here") and out:   # 摘要請求：這則是各分片共用的最後一則，斷點放在它的最後一個區塊
            _mark_last_cacheable(out[-1]["content"])
    for msg in out:
        if msg["role"] == "user":     # tool_result 一定要排在同一則 user 訊息的文字前面
            blocks = msg["content"]
            msg["content"] = ([b for b in blocks if b["type"] == "tool_result"]
                              + [b for b in blocks if b["type"] != "tool_result"])
    return system_blocks, out


def _mark_last_cacheable(blocks: list[dict[str, object]]) -> None:
    """在最後一個能放斷點的區塊放 cache_control。precompute 策略的三個摘要請求共用同一段前綴，分片指示是各自的最後一則：
    共用前綴的最後一塊放一個斷點，三個請求才讀得到同一筆快取（滾動斷點只會停在各自的分片指示上）。"""
    for block in reversed(blocks):
        if block["type"] in _CACHEABLE:
            block["cache_control"] = dict(_EPHEMERAL)
            return


def _mark_cache(system_blocks: list[dict[str, object]], convo: list[_AnthropicMessage]) -> None:
    """每個 system 區塊各一個斷點（最多兩塊：靜態前綴與權限模式，連 tools 一起快取），
    以及最後一則訊息最後一個能放斷點的區塊（每回合往後滾）。共最多 3 個，API 上限 4 個。"""
    for block in system_blocks:
        block["cache_control"] = dict(_EPHEMERAL)
    if convo:
        for block in reversed(convo[-1]["content"]):
            if block["type"] in _CACHEABLE:
                block["cache_control"] = dict(_EPHEMERAL)
                break


def _manual_thinking(body: Mapping[str, object]) -> bool:
    thinking = body.get("thinking")
    return isinstance(thinking, dict) and thinking.get("type") == "enabled"


def _turn_in_progress_lacks_thinking(convo: list[_AnthropicMessage]) -> bool:
    """進行中的 assistant 回合 = 最後一則「不只是工具結果」的 user 訊息之後的整段工具迴圈；
    它的第一則 assistant 訊息要是不以思考區塊開頭，手動思考模式會回 400。"""
    first: _AnthropicMessage | None = None
    for msg in reversed(convo):
        if msg["role"] == "assistant":
            first = msg
        elif any(b["type"] != "tool_result" for b in msg["content"]):
            break
    return first is not None and first["content"][0]["type"] not in _THINKING_KINDS


def _tool_defs(tools: list[dict[str, object]]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for t in tools:
        inner = t.get("function")
        fn: dict[str, object] = inner if isinstance(inner, dict) else t
        name = str(fn.get("name") or "")
        if not name:
            continue
        params = fn.get("parameters")
        schema: dict[str, object] = dict(params) if isinstance(params, dict) else {}
        schema.setdefault("type", "object")
        definition: dict[str, object] = {"name": name, "input_schema": schema}
        if fn.get("description"):
            definition["description"] = str(fn["description"])
        out.append(definition)
    return out


# --- 串流解析 ----------------------------------------------------------------------------


def _int_fields(raw: object) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, int) and not isinstance(v, bool)}


class _Reader:
    """把 Messages API 的串流事件轉成 penna 事件。用量以 message_start 為底，message_delta 的欄位覆蓋上去（累計值，不相加）。"""

    def __init__(self, scrub: Callable[[str], str]) -> None:
        self.scrub = scrub
        self.blocks: dict[int, _BlockState] = {}
        self.before: list[_BlockState] = []     # 上一個 tool_use 之後收到的思考區塊（與文字位置記號），依序
        self.tool_count = 0
        self.seen_tool = False
        self.usage: dict[str, int] = {}
        self.stop_reason = ""
        self.stop_details: object = None
        self.stopped = False

    def feed(self, evt: Mapping[str, object]) -> list[Event]:
        kind = evt.get("type")
        out: list[Event] = []
        if kind == "message_start":
            started = evt.get("message")
            self.usage.update(_int_fields(started.get("usage") if isinstance(started, dict) else None))
        elif kind == "content_block_start":
            self._start(evt, out)
        elif kind == "content_block_delta":
            self._delta(evt, out)
        elif kind == "message_delta":
            top = evt.get("delta")
            delta: dict[str, object] = top if isinstance(top, dict) else {}
            if delta.get("stop_reason"):
                self.stop_reason = str(delta["stop_reason"])
                self.stop_details = delta.get("stop_details")
            self.usage.update(_int_fields(evt.get("usage")))
        elif kind == "message_stop":
            self.stopped = True
        elif kind == "error":
            raw_err = evt.get("error")
            err: dict[str, object] = raw_err if isinstance(raw_err, dict) else {"message": raw_err}
            etype = str(err.get("type") or "")
            message = str(err.get("message") or err or "unknown error")
            raise ModelHTTPError(_ERROR_STATUS.get(etype, 0), self.scrub(f"{message} ({etype})" if etype else message))
        return out                                    # ping 與不認得的事件：略過（API 說會新增事件型別）

    def _start(self, evt: Mapping[str, object], out: list[Event]) -> None:
        index = _as_int(evt.get("index"))
        raw_block = evt.get("content_block")
        block: dict[str, object] = raw_block if isinstance(raw_block, dict) else {}
        kind = str(block.get("type") or "")
        if kind == "text":
            self.blocks[index] = _BlockState(type="text")
            if not self.seen_tool:
                self.before.append(_BlockState(type="text"))
            if block.get("text"):
                out.append(TextDelta(text=str(block["text"])))
        elif kind == "thinking":
            initial = str(block.get("thinking") or "")
            held = _BlockState(
                type="thinking",
                thinking=[initial] if initial else [],
                signature=str(block.get("signature") or ""),
            )
            self.blocks[index] = held
            self.before.append(held)               # 同一個物件：之後的 thinking_delta／signature_delta 直接補在上面
            if initial:
                out.append(ThinkingDelta(text=initial))
            else:
                out.append(ThinkingDelta(text="", omitted=True))
        elif kind == "redacted_thinking":
            self.blocks[index] = _BlockState(type=kind)
            self.before.append(_BlockState(type=kind, data=str(block.get("data") or "")))
            out.append(ThinkingDelta(text="", omitted=True))
        elif kind == "tool_use":
            n = self.tool_count
            self.tool_count += 1
            self.blocks[index] = _BlockState(type=kind, tool=n)
            out.append(ToolCallStart(index=n, id=str(block.get("id") or f"toolu_{uuid.uuid4().hex[:20]}"),
                                     name=str(block.get("name") or ""), extra_content=self._take_before()))
        else:
            self.blocks[index] = _BlockState(type=kind)

    def _take_before(self) -> dict[str, object] | None:
        items, self.before = self.before, []
        self.seen_tool = True
        if not any(b.type in _THINKING_KINDS for b in items):
            return None                            # 沒有思考區塊就不需要記位置
        before: list[dict[str, object]] = []
        for b in items:
            if b.type == "thinking":
                before.append({"type": "thinking", "thinking": "".join(b.thinking), "signature": b.signature})
            elif b.type == "redacted_thinking":
                before.append({"type": "redacted_thinking", "data": b.data})
            else:
                before.append({"type": b.type})
        return {"anthropic": {"before": before}}

    def _delta(self, evt: Mapping[str, object], out: list[Event]) -> None:
        held = self.blocks.get(_as_int(evt.get("index")))
        delta = evt.get("delta")
        if held is None or not isinstance(delta, dict):
            return
        kind = delta.get("type")
        if kind == "text_delta" and delta.get("text"):
            out.append(TextDelta(text=str(delta["text"])))
        elif kind == "thinking_delta" and held.type == "thinking":
            text = str(delta.get("thinking") or "")
            if text:                               # display 為 omitted 時文字是空的：只有簽章，不送空事件
                held.thinking.append(text)
                out.append(ThinkingDelta(text=text))
        elif kind == "signature_delta" and held.type == "thinking":
            held.signature += str(delta.get("signature") or "")
        elif kind == "input_json_delta" and held.type == "tool_use" and delta.get("partial_json"):
            out.append(ToolCallArgsDelta(index=held.tool, text=str(delta["partial_json"])))

    def finish(self) -> list[Event]:
        if not self.stopped:
            raise ModelHTTPError(0, "Anthropic 的串流在 message_stop 之前就中斷了，回應不完整（連線被切斷）。")
        out: list[Event] = []
        reason = self.stop_reason
        if reason:
            out.append(StreamDone(finish_reason=reason))   # 摘要請求靠 max_tokens 知道回覆被截斷（主迴圈只認 length，不會重複提示）
        if reason == "max_tokens":
            out.append(Notice(text="Claude 的回應達到 max_tokens 上限而被截斷；可以在設定調高 max_tokens。"))
        elif reason == "model_context_window_exceeded":
            out.append(Notice(text="輸入加輸出超過模型的上下文視窗，回應被中止；請壓縮對話後再試。"))
        elif reason == "refusal":
            details = self.stop_details if isinstance(self.stop_details, dict) else {}
            category = str(details.get("category") or "未提供類別")
            explanation = str(details.get("explanation") or "")
            out.append(Notice(text=f"Claude 拒絕了這個請求（安全分類器：{category}）。{explanation}".rstrip()))
        u = self.usage
        if u:
            cached = u.get("cache_read_input_tokens", 0)
            prompt = u.get("input_tokens", 0) + cached + u.get("cache_creation_input_tokens", 0)
            completion = u.get("output_tokens", 0)
            out.append(Usage(prompt_tokens=prompt, completion_tokens=completion,
                             total_tokens=prompt + completion, cached_tokens=cached))
        return out


class AnthropicModel(ProviderModel):
    provider = "anthropic"
    default_base_url = "https://api.anthropic.com/v1"
    default_model = "claude-opus-5-5"
    key_envs = ("ANTHROPIC_API_KEY",)
    default_window = 200_000
    api_version: ClassVar[str] = "2023-06-01"
    aliases = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5",
               "fable": "claude-fable-5-2", "best": "claude-opus-5-5"}   # 和 Claude Code 的 /model 別名一致

    def __init__(
        self,
        *,
        base_url: str = "",
        api_key: str = "",
        model: str = "",
        temperature: float = 0.0,
        max_concurrency: int | None = None,
        fallback_model: str = FALLBACK_MODEL,
        engine: str = AUTO,
        repetition_config: RepetitionConfig | None = None,
        sampling: Sampling | None = None,
        inline_tool_calls: bool = False,
        timeout_s: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        on_retry: RetryCallback | None = None,
    ) -> None:
        super().__init__(
            base_url=base_url,
            api_key=api_key,
            model=model,
            temperature=temperature,
            max_concurrency=max_concurrency,
            fallback_model=fallback_model,
            engine=engine,
            repetition_config=repetition_config,
            sampling=sampling,
            inline_tool_calls=inline_tool_calls,
            timeout_s=timeout_s,
            transport=transport,
            on_retry=on_retry,
        )
        self._stale_blocks: set[str] = set()   # 已經對不上對話的思考區塊（簽章或 data）；之後不再送出

    def auth_headers(self) -> dict[str, str]:
        return {"x-api-key": self.api_key, "anthropic-version": self.api_version}

    def request_path(self) -> str:
        return "messages"

    def window_for(self, model: str) -> int:
        found = _limits(model)
        return found[0] if found else self.default_window

    def effort_levels(self) -> tuple[str, ...]:
        return ANTHROPIC_EFFORT_LEVELS if _has_prefix(_model_key(self.name), _EFFORT_PREFIXES) else ()

    def supports_structured_outputs(self) -> bool:
        return False

    def apply_output_schema(self, body: dict[str, object], output_schema: OutputSchema) -> None:
        self._inject_fallback_instruction(body, output_schema.prompt_instruction())

    def _inject_fallback_instruction(self, body: dict[str, object], instruction: str) -> None:
        if not instruction:
            return
        system = body.get("system")
        if isinstance(system, list):
            if not any(isinstance(b, dict) and instruction in str(b.get("text") or "") for b in system):
                system.append({"type": "text", "text": instruction})
        else:
            body["system"] = [{"type": "text", "text": instruction}]

    def default_max_tokens(self, model: str) -> int:
        """max_tokens 是必填。串流沒有逾時問題；思考也算在 max_tokens 裡，所以取 64K 與模型輸出上限的較小值。"""
        found = _limits(model)
        return min(_DEFAULT_MAX_OUTPUT, found[1]) if found else _DEFAULT_MAX_OUTPUT

    def _sampling_params(self, sampling: Sampling) -> dict[str, object]:
        if not _has_prefix(_model_key(self.name), _SAMPLING_PREFIXES):
            return {}
        thinking = (sampling.extra_body or {}).get("thinking")
        thinking_on = isinstance(thinking, dict) and thinking.get("type") in ("enabled", "adaptive")
        out: dict[str, object] = {}
        if sampling.temperature is not None and not thinking_on:      # 思考開著時 temperature、top_k 不能用
            out["temperature"] = sampling.temperature
        if sampling.top_k is not None and not thinking_on:
            out["top_k"] = sampling.top_k
        # 思考時 top_p 只能 0.95~1；另外 temperature 與 top_p 同時送會被這個模型系列拒絕（client.py 記錄的伺服器訊息），兩個都有時留 temperature
        if (sampling.top_p is not None and "temperature" not in out
                and (not thinking_on or 0.95 <= sampling.top_p <= 1.0)):
            out["top_p"] = sampling.top_p
        return out

    def build_body(self, messages: list[dict[str, object]], tools: list[dict[str, object]],
                   sampling: Sampling) -> dict[str, object]:
        system_blocks, convo = _convert(messages, self._stale_blocks)
        _mark_cache(system_blocks, convo)
        body: dict[str, object] = {"model": self.name, "max_tokens": sampling.max_tokens or self.default_max_tokens(self.name),
                                   "stream": True, "messages": convo}
        if system_blocks:
            body["system"] = system_blocks
        if tools:
            body["tools"] = _tool_defs(tools)
        body.update(self._sampling_params(sampling))   # min_p、presence_penalty、repetition_penalty、seed 這家沒有
        if sampling.effort and sampling.effort in self.effort_levels():
            body["output_config"] = {"effort": sampling.effort}
        for key, value in sanitize_extra_body(sampling.extra_body).items():
            existing_output_config = body.get("output_config")
            if key == "output_config" and isinstance(value, dict) and isinstance(existing_output_config, dict):
                body["output_config"] = merge_dict(existing_output_config, value)
            else:
                body[key] = value
        if _manual_thinking(body) and _turn_in_progress_lacks_thinking(convo):
            del body["thinking"]    # 手動思考模式要求進行中的回合以思考區塊開頭；歷史裡沒有時（別家產生的、簽章遺失）這一次不開思考
        return body

    async def parse_stream(self, resp: httpx.Response) -> AsyncIterator[Event]:
        reader = _Reader(self._without_key)
        async for line in iter_response_lines(resp):
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if not data or data == "[DONE]":
                continue
            evt = loads_untrusted(data)
            if isinstance(evt, dict):
                for event in reader.feed(evt):
                    yield event
        for event in reader.finish():
            yield event

    def _strip_stale_thinking(self, body: dict[str, object]) -> int:
        """從請求本體拿掉所有思考區塊，並記下它們：之後的請求不再送這些區塊（新產生的區塊不受影響）。"""
        removed = 0
        raw_messages = body.get("messages")
        if isinstance(raw_messages, list):
            for msg in raw_messages:
                content = msg.get("content") if isinstance(msg, dict) else None
                if not isinstance(content, list):
                    continue
                kept = []
                for block in content:
                    if isinstance(block, dict) and block.get("type") in _THINKING_KINDS:
                        self._stale_blocks.add(_block_key(block))
                        removed += 1
                    else:
                        kept.append(block)
                if len(kept) != len(content):
                    msg["content"] = kept
        if removed and _manual_thinking(body):
            del body["thinking"]    # 手動思考模式不能讓進行中的回合少了開頭的思考區塊，這一次改成不開思考
        return removed

    async def _open_stream(self, body: dict[str, object], path: str = "messages", *,
                           on_retry: RetryCallback | None = None,
                           fallback_instruction: str = "") -> httpx.Response:
        overloaded = 0
        stripped = False
        retry_fallback = on_retry or self.on_retry
        while True:
            try:
                return await super()._open_stream(
                    body, path, on_retry=on_retry, fallback_instruction=fallback_instruction
                )
            except ModelHTTPError as exc:
                text = str(exc).lower()
                if exc.status_code == 529 and overloaded < len(_OVERLOAD_BACKOFF):
                    wait = _OVERLOAD_BACKOFF[overloaded]
                    overloaded += 1
                    emit_retry_status(RetryStatus(
                        attempt=overloaded, max_attempts=len(_OVERLOAD_BACKOFF), wait_s=wait, reason="HTTP 529",
                    ), fallback=retry_fallback)
                    await asyncio.sleep(wait)
                    continue
                if (exc.status_code == 400 and not stripped and any(k in text for k in _THINKING_MISMATCH)
                        and (n := self._strip_stale_thinking(body))):
                    stripped = True
                    self.pending_notices.append(Notice(
                        text=f"Claude 說先前的思考區塊和現在的對話內容對不上（對話被壓縮，或系統提示被換過）；"
                             f"已略過 {n} 個舊的思考區塊後重送，這些區塊之後都不會再送出。"))
                    continue
                raise
