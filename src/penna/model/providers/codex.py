"""Native Codex (OpenAI Responses API) streaming provider.

codex provider：OpenAI Responses API（POST {base_url}/responses），用 API key 呼叫 Codex 系列模型。

只做 API key 認證（CODEX_API_KEY，其次 OPENAI_API_KEY）；ChatGPT 訂閱的 OAuth 不在這裡。

請求（官方文件 developers.openai.com/api/docs/guides/{function-calling,reasoning,prompt-caching}；
欄位型別對照 openai-python 的 src/openai/types/responses/，請求組法對照 codex-rs/core/src/client.rs）：
- instructions 放合併後的 system 文字；input 放 user／assistant／function_call／function_call_output 項目。
- stream=true、store=false（無狀態：不在伺服器留對話）、include=["reasoning.encrypted_content"]、
  parallel_tool_calls=true、reasoning={"summary": "auto"}。effort 不送，用模型預設；要設就走 extra_body。
- 取樣：penna 的 temperature 預設是 0.0，和「使用者明確設 0.0」分不出來，而推理模型不接受 temperature，
  所以 temperature 一律不從 Sampling.temperature 帶；要送就放進 extra_body（例如 {"temperature": 0.2}）。
  top_p 只在使用者設了才帶。top_k、min_p、presence_penalty、repetition_penalty、seed 是 Responses API 沒有的欄位，直接丟掉。
  max_tokens 對應 max_output_tokens（含推理 token）。
- extra_body 最後併進最上層；值是 dict 時和預設的 dict 逐鍵合併（{"reasoning": {"effort": "high"}} 不會洗掉 summary）；
  值是 None 代表移除這個預設欄位（{"reasoning": {"summary": None}}、{"parallel_tool_calls": None}、{"include": None}）。
- 不送 prompt_cache_key：官方文件說 GPT-5.6 以後的模型不需要它就能用快取；舊模型要用，自己放進 extra_body。

推理項目（reasoning item）的往返：無狀態（store=false）的多輪工具呼叫，要把這一輪的 reasoning 項目連同 function_call_output 一起送回去。
串流裡每個 reasoning 項目在 response.output_item.done 才有完整的 encrypted_content，所以：
- 收集已完成、帶 encrypted_content 的 reasoning 項目，在下一個 function_call 開始時（ToolCallStart）附在它的
  extra_content["openai"]["reasoning"]；通常就是這一輪的第一個工具呼叫。
- 下一輪重建 input 時，依模型當初輸出的順序：該呼叫的 reasoning 項目、assistant 文字、function_call。
- 沒有 encrypted_content 的 reasoning 項目不能重放（store=false 時伺服器查不到它的 id），直接丟掉。
- 沒有工具呼叫的回合帶不了 reasoning；官方文件只要求同一輪的工具呼叫要帶，已完成的回合可以丟。
- assistant 訊息的 phase（commentary／final_answer）：openai-python 的型別說明要求 gpt-5.3-codex 以後的模型照原樣送回。
  只送模型真的給過的值：串流裡 message 項目完成時帶的 phase，附在下一個工具呼叫的 extra_content["openai"]["phase"]。
  沒有工具呼叫的回合沒有地方可以帶，所以那種 assistant 訊息不送 phase。
"""
from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator

import httpx

from penna.model.client import (
    ModelContentError,
    ModelHTTPError,
    sse_chunks,
    usage_event,
)
from penna.model.providers.base import (
    ProviderModel,
    content_text,
    image_url_of,
    merge_dict,
    system_text,
)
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
)
from penna.utils.redact import scrub_error_text

EXTRA_KEY = "openai"       # 附在 tool call 的 extra_content 底下的鍵
CODEX_EFFORT_LEVELS: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh")
_IMAGE_DETAILS = ("low", "high", "auto", "original")
# OpenAI 文件列出的圖片格式（GIF 限非動畫）；bmp 等其他格式的 data URL 換成一行文字，免得整個請求被拒
_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_PHASES = ("commentary", "final_answer")


class CodexModel(ProviderModel):
    provider = "codex"
    default_base_url = "https://api.openai.com/v1"
    default_model = "gpt-6.2-sol"
    key_envs = ("CODEX_API_KEY", "OPENAI_API_KEY",)
    # API 文件列的上限是 1,050,000（輸入最多 922,000），但輸入超過 272K token 時整個請求改用長上下文價（輸入與快取費率加倍）。
    # 預設視窗取 272K：花費可預期，也是 Codex CLI 對多數模型的預設；要更大就在設定裡指定視窗。
    default_window = 272_000

    def auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    def request_path(self) -> str:
        return "responses"

    def effort_levels(self) -> tuple[str, ...]:
        return CODEX_EFFORT_LEVELS

    @classmethod
    def capabilities_for(cls, model_name: str) -> tuple[frozenset[str], tuple[str, ...]]:
        """Return `(supported_decoding_params, effort_levels)` for a Codex model name."""
        del model_name
        return frozenset({"max_tokens", "top_p", "effort"}), CODEX_EFFORT_LEVELS

    def apply_output_schema(self, body: dict[str, object], output_schema: OutputSchema) -> None:
        text_cfg = body.setdefault("text", {})
        if isinstance(text_cfg, dict):
            text_cfg["format"] = output_schema.to_codex_text_format()

    def build_body(self, messages: list[dict[str, object]], tools: list[dict[str, object]],
                   sampling: Sampling) -> dict[str, object]:
        instructions, rest = system_text(messages)
        reasoning: dict[str, object] = {"summary": "auto"}
        body: dict[str, object] = {"model": self.name, "stream": True, "store": False,
                                   "include": ["reasoning.encrypted_content"],
                                   "reasoning": reasoning}
        if instructions:
            body["instructions"] = instructions
        body["input"] = _input_items(rest)
        schemas = [_tool_schema(t) for t in tools if isinstance(t.get("function"), dict)]
        if schemas:
            body["tools"] = schemas
            body["parallel_tool_calls"] = True
        if sampling.max_tokens is not None:
            body["max_output_tokens"] = sampling.max_tokens
        if sampling.top_p is not None:
            body["top_p"] = sampling.top_p
        if sampling.effort and sampling.effort in self.effort_levels():
            reasoning["effort"] = sampling.effort
        safe_extra = sanitize_extra_body(sampling.extra_body)
        if safe_extra:
            body = merge_dict(body, safe_extra, drop_none=True)
        return body

    async def parse_stream(self, resp: httpx.Response) -> AsyncIterator[Event]:
        reader = _ResponseReader((self.api_key,))
        async for chunk in sse_chunks(resp, (self.api_key,), idle_timeout_s=self._idle_timeout_s()):
            for event in reader.feed(chunk):
                yield event
            if reader.failure is not None:
                raise reader.failure
            if reader.done:
                return
        raise ModelHTTPError(0, "串流在收到 response.completed 之前就結束了，這一輪的回應不完整。")


# --- 請求 ------------------------------------------------------------------------------

def _tool_schema(tool: dict[str, object]) -> dict[str, object]:
    raw_fn = tool["function"]
    fn = raw_fn if isinstance(raw_fn, dict) else {}
    return {"type": "function", "name": fn.get("name") or "", "description": fn.get("description") or "",
            "parameters": fn.get("parameters") or {"type": "object", "properties": {}}, "strict": False}


def _input_items(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for m in messages:
        role = m.get("role")
        if role == "user":
            items.append({"type": "message", "role": "user", "content": _user_parts(m.get("content"))})
        elif role == "assistant":
            items.extend(_assistant_items(m))
        elif role == "tool":
            items.append({"type": "function_call_output", "call_id": str(m.get("tool_call_id") or ""),
                          "output": _tool_output(m.get("content"))})
    return items


def _image_part(part: dict[str, object]) -> dict[str, object]:
    image = part.get("image_url")
    url = image_url_of(part)
    detail = image.get("detail") if isinstance(image, dict) else None
    head = url[:64].lower()
    if head.startswith("data:"):
        media = head[5:].split(";", 1)[0].split(",", 1)[0].strip().replace("image/jpg", "image/jpeg")
        if media not in _IMAGE_TYPES:
            return {"type": "input_text", "text": f"[image omitted: unsupported type {media}]"}
    return {"type": "input_image", "image_url": url,
            "detail": detail if detail in _IMAGE_DETAILS else "auto"}


def _user_parts(content: object) -> list[dict[str, object]]:
    if isinstance(content, str) or content is None:
        return [{"type": "input_text", "text": content or ""}]
    parts: list[dict[str, object]] = []
    for p in content if isinstance(content, list) else [content]:
        if isinstance(p, str):
            parts.append({"type": "input_text", "text": p})
        elif isinstance(p, dict) and p.get("type") == "text":
            parts.append({"type": "input_text", "text": str(p.get("text") or "")})
        elif isinstance(p, dict) and p.get("type") == "image_url":
            parts.append(_image_part(p))
    return parts or [{"type": "input_text", "text": ""}]


def _tool_output(content: object) -> str | list[dict[str, object]]:
    """工具結果：純文字就送字串；有圖才送 input_text／input_image 清單（function_call_output 的 output 兩種都收）。"""
    if isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in content):
        return _user_parts(content)
    return content_text(content)


def _args_text(arguments: object) -> str:
    if isinstance(arguments, str):
        return arguments or "{}"
    return "{}" if arguments is None else json.dumps(arguments, ensure_ascii=False)


def _carried(call: dict[str, object]) -> dict[str, object]:
    """工具呼叫的 extra_content 裡屬於這個 provider 的那一份。"""
    extra = call.get("extra_content")
    data = extra.get(EXTRA_KEY) if isinstance(extra, dict) else None
    return data if isinstance(data, dict) else {}


def _reasoning_of(call: dict[str, object]) -> list[dict[str, object]]:
    items = _carried(call).get("reasoning")
    return [dict(i) for i in items if isinstance(i, dict) and i.get("type") == "reasoning"] \
        if isinstance(items, list) else []


def _assistant_items(m: dict[str, object]) -> list[dict[str, object]]:
    raw_calls = m.get("tool_calls")
    calls = [tc for tc in raw_calls if isinstance(tc, dict)] if isinstance(raw_calls, list) else []
    text = content_text(m.get("content"))
    out: list[dict[str, object]] = _reasoning_of(calls[0]) if calls else []
    if text:
        message: dict[str, object] = {"type": "message", "role": "assistant",
                                      "content": [{"type": "output_text", "text": text}]}
        phase = _carried(calls[0]).get("phase") if calls else None
        if phase in _PHASES:
            message["phase"] = phase
        out.append(message)
    for i, call in enumerate(calls):
        if i:
            out.extend(_reasoning_of(call))
        raw_fn = call.get("function")
        fn = raw_fn if isinstance(raw_fn, dict) else {}
        out.append({"type": "function_call", "call_id": str(call.get("id") or ""),
                    "name": str(fn.get("name") or ""), "arguments": _args_text(fn.get("arguments"))})
    return out


# --- 串流 ------------------------------------------------------------------------------

def _replayable_reasoning(item: dict[str, object]) -> dict[str, object] | None:
    """只留得住重放的欄位。沒有 encrypted_content 的項目（store=false 時伺服器查不到 id）回傳 None。"""
    encrypted, item_id = item.get("encrypted_content"), item.get("id")
    if not isinstance(encrypted, str) or not encrypted or not isinstance(item_id, str) or not item_id:
        return None
    summary = item.get("summary")
    kept: dict[str, object] = {"type": "reasoning", "id": item_id, "encrypted_content": encrypted,
                               "summary": [s for s in summary if isinstance(s, dict)] if isinstance(summary, list) else []}
    content = item.get("content")
    if isinstance(content, list) and content:
        kept["content"] = content
    return kept


def _message_text(item: dict[str, object]) -> str:
    content = item.get("content")
    parts = content if isinstance(content, list) else []
    return "".join(str(p.get("text") or p.get("refusal") or "") for p in parts
                   if isinstance(p, dict) and p.get("type") in ("output_text", "refusal"))


class _ResponseReader:
    """一次 Responses 串流的狀態：把伺服器事件翻成 penna 的事件。出錯時設 failure（由呼叫端丟出），收到結尾設 done。"""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        self.secrets = secrets
        self.done = False
        self.failure: ModelHTTPError | None = None
        self.calls = 0                          # 已開始的工具呼叫數（penna 的 index 只算工具呼叫，不算 reasoning／文字項目）
        self.by_item: dict[str, int] = {}       # function_call 項目 id（fc_…）→ penna index
        self.by_output: dict[int, int] = {}     # output_index → penna index；事件沒帶 item_id 時用
        self.args_seen: set[int] = set()        # 已經送過引數文字的呼叫
        self.text_items: set[str] = set()       # 已經串流過文字的 message 項目
        self.pending: list[dict[str, object]] = [] # 已完成、還沒附到工具呼叫上的 reasoning 項目
        self.phase = ""                         # 最近一則完成的 message 項目帶的 phase，還沒附到工具呼叫上
        self.thinking_started = False

    def feed(self, ev: dict[str, object]) -> list[Event]:
        kind = ev.get("type")
        if kind in ("response.output_text.delta", "response.refusal.delta"):
            return self._text(ev)
        if kind == "response.output_item.added":
            item = ev.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                return self._start_call(item, ev.get("output_index"))
        elif kind == "response.function_call_arguments.delta":
            return self._args(ev, ev.get("delta"))
        elif kind == "response.function_call_arguments.done":
            return self._args(ev, ev.get("arguments"), only_if_empty=True)
        elif kind == "response.output_item.done":
            return self._item_done(ev)
        elif kind in ("response.reasoning_summary_text.delta", "response.reasoning_text.delta"):
            text = ev.get("delta")
            if isinstance(text, str) and text:
                self.thinking_started = True
                return [ThinkingDelta(text=text)]
        elif kind == "response.reasoning_summary_part.added":
            return [ThinkingDelta(text="\n\n")] if self.thinking_started else []   # 摘要的段落之間隔一行
        elif kind == "response.completed":
            self.done = True
            return [*self._usage(ev), StreamDone(finish_reason="stop")]
        elif kind == "response.incomplete":
            return self._incomplete(ev)
        elif kind == "response.failed":
            response = ev.get("response")
            error = response.get("error") if isinstance(response, dict) else None
            self._fail(error if isinstance(error, dict) else {}, "response.failed")
        elif kind == "error":     # 帶巢狀 error 物件的版本，_sse_chunks 在更前面就丟出去了；這裡收文件寫的頂層 code／message
            self._fail(ev, "error")
        return []

    def _text(self, ev: dict[str, object]) -> list[Event]:
        text = ev.get("delta")
        if not isinstance(text, str) or not text:
            return []
        self.text_items.add(str(ev.get("item_id") or ""))
        return [TextDelta(text=text)]

    def _slot(self, ev: dict[str, object]) -> int | None:
        item_id, output_index = ev.get("item_id"), ev.get("output_index")
        if isinstance(item_id, str) and item_id in self.by_item:
            return self.by_item[item_id]
        if isinstance(output_index, int) and output_index in self.by_output:
            return self.by_output[output_index]
        return None

    def _take_carried(self) -> dict[str, object] | None:
        """下一個工具呼叫要帶走的資料：已完成的 reasoning 項目與 message 的 phase。沒有就是 None。"""
        carried: dict[str, object] = {}
        if self.pending:
            carried["reasoning"], self.pending = self.pending, []
        if self.phase:
            carried["phase"], self.phase = self.phase, ""
        return {EXTRA_KEY: carried} if carried else None

    def _start_call(self, item: dict[str, object], output_index: object) -> list[Event]:
        item_id = str(item.get("id") or "")
        index, self.calls = self.calls, self.calls + 1
        if item_id:
            self.by_item[item_id] = index
        if isinstance(output_index, int):
            self.by_output[output_index] = index
        call_id = str(item.get("call_id") or item_id or f"call_{uuid.uuid4().hex[:12]}")
        events: list[Event] = [ToolCallStart(index=index, id=call_id, name=str(item.get("name") or ""),
                                             extra_content=self._take_carried())]
        arguments = item.get("arguments")
        if isinstance(arguments, str) and arguments:
            self.args_seen.add(index)
            events.append(ToolCallArgsDelta(index=index, text=arguments))
        return events

    def _args(self, ev: dict[str, object], text: object, *, only_if_empty: bool = False) -> list[Event]:
        index = self._slot(ev)
        if index is None or not isinstance(text, str) or not text:
            return []
        if only_if_empty and index in self.args_seen:
            return []
        self.args_seen.add(index)
        return [ToolCallArgsDelta(index=index, text=text)]

    def _item_done(self, ev: dict[str, object]) -> list[Event]:
        item = ev.get("item")
        if not isinstance(item, dict):
            return []
        kind = item.get("type")
        if kind == "reasoning":
            kept = _replayable_reasoning(item)
            if kept is not None:
                self.pending = [r for r in self.pending if r["id"] != kept["id"]] + [kept]
        elif kind == "function_call":
            index = self._slot({"item_id": item.get("id"), "output_index": ev.get("output_index")})
            if index is None:     # 沒收到 added 事件：整個呼叫從這裡開始
                return self._start_call(item, ev.get("output_index"))
            return self._args({"item_id": item.get("id"), "output_index": ev.get("output_index")},
                              item.get("arguments"), only_if_empty=True)
        elif kind == "message":
            if item.get("phase") in _PHASES:
                self.phase = str(item["phase"])
            streamed = "" in self.text_items or str(item.get("id") or "") in self.text_items   # "" ＝ delta 沒帶 item_id
            text = "" if streamed else _message_text(item)     # 沒收到文字 delta 的伺服器：整段文字從完成的項目補
            return [TextDelta(text=text)] if text else []
        return []

    def _usage(self, ev: dict[str, object]) -> list[Event]:
        response = ev.get("response")
        usage = response.get("usage") if isinstance(response, dict) else None
        if not isinstance(usage, dict):
            return []
        details = usage.get("input_tokens_details")
        return [usage_event(
            usage.get("input_tokens"),
            usage.get("output_tokens"),
            total_tokens=usage.get("total_tokens"),
            cached_tokens=details.get("cached_tokens") if isinstance(details, dict) else None,
        )]

    def _incomplete(self, ev: dict[str, object]) -> list[Event]:
        response = ev.get("response")
        details = response.get("incomplete_details") if isinstance(response, dict) else None
        reason = str(details.get("reason") or "") if isinstance(details, dict) else ""
        if reason == "max_output_tokens":
            self.done = True
            return [
                *self._usage(ev),
                StreamDone(finish_reason="max_tokens"),
                Notice(text="回應在完成前被截斷：已達 max_output_tokens 上限（推理 token 也算在內）。"),
            ]
        if reason == "content_filter":
            message = "回應被內容過濾器中止（content_filter）。"
            self.failure = ModelContentError(0, scrub_error_text(message, self.secrets))
            return self._usage(ev)
        message = f"回應沒有完成（incomplete：{reason or '原因不明'}）。"
        self.failure = ModelHTTPError(0, scrub_error_text(message, self.secrets))
        return self._usage(ev)     # 失敗前先把用量送出去，花掉的 token 還是要記帳

    def _fail(self, error: dict[str, object], kind: str) -> None:
        message, code = str(error.get("message") or ""), str(error.get("code") or "")
        text = f"{message}（{code}）" if message and code else message or code or f"{kind}：伺服器沒有說明原因"
        self.failure = ModelHTTPError(0, scrub_error_text(text, self.secrets))
