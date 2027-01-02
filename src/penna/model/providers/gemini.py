"""Native Gemini API streaming provider.

gemini provider：Google Gemini API 的原生 generateContent（串流）。

請求：POST {base_url}/models/{model}:streamGenerateContent?alt=sse，金鑰放 x-goog-api-key 標頭。
訊息轉成 contents（user／model 兩種角色），system 放 systemInstruction，工具放 functionDeclarations。
回應的每個 SSE 事件都是一個完整的 GenerateContentResponse；函式呼叫通常整包一次到。

thought signature（Gemini 3 以後）：模型回的第一個 functionCall part 帶 thoughtSignature。
它放進該工具呼叫的 extra_content（{"google": {"thought_signature": ...}}，和 Gemini 的 OpenAI 相容端點同一個形狀），
下一輪原樣放回同一個 functionCall part。平行呼叫時只有第一個有簽章，不可複製到其他呼叫。
沒有簽章的歷史（換過 provider 或換過模型）在 Gemini 3／4 會被拒（400），所以本回合內第一個沒有簽章的呼叫
補上官方文件允許的略過值。

文件依據（2026-12-06 讀取；ai.google.dev 已轉址到 aistudio.google.com）：
  aistudio.google.com/docs/{function-calling,thought-signatures,thinking,models}.md?generate-content=true
  aistudio.google.com/api-reference/generate-content/stream-generate-content.md
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import ClassVar, TypedDict
from urllib.parse import quote

import httpx

from penna.model.client import (
    ModelContentError,
    ModelHTTPError,
    safe_token_count,
    sse_chunks,
    usage_event,
)
from penna.model.json_repair import repair_tool_json
from penna.model.providers.base import (
    ProviderModel,
    content_text,
    image_url_of,
    merge_dict,
    parse_data_url,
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

GEMINI3_EFFORT_LEVELS: tuple[str, ...] = ("minimal", "low", "medium", "high")
GEMINI25_EFFORT_BUDGETS: dict[str, int] = {"none": 0, "low": 2048, "medium": 8192, "high": 24576}

# 官方文件允許的略過值：給「不是 API 產生的」functionCall part（跨 provider 的歷史）跳過簽章檢查。
DUMMY_THOUGHT_SIGNATURE = "skip_thought_signature_validator"
# 伺服器沒給 functionCall id 時，penna 自己編的 id 用這個前綴；送回去時不帶 id，免得送出一個伺服器沒見過的 id。
GENERATED_ID_PREFIX = "gm_call_"
_WINDOW = 1_048_576          # gemini-4-hydrogen、gemini-4-carbon、gemini-3.8-flash 的文件值
_UNKNOWN_WINDOW = 128_000    # 不是 gemini-* 的名稱（例如 gemma）：沒有文件可查，取保守值
_VERSION_RX = re.compile(r"gemini-(\d+)(?:\.(\d+))?")
# 文件列出的圖片格式（另有 heic/heif，但 Penna 不會產生）；其他格式（gif、bmp）送了整個請求會被拒，改成一行文字
_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/heic", "image/heif"})
# 這些完成原因是正常結束（或只是被截斷）；其餘一律當錯誤丟出
_TRUNCATED = frozenset({"MAX_TOKENS", "CONTINUATION"})
_NORMAL_FINISH = frozenset({"", "STOP", "FINISH_REASON_UNSPECIFIED"}) | _TRUNCATED
_FINISH_EXPLAIN = {
    "SAFETY": "內容被安全過濾擋下",
    "RECITATION": "疑似大段照抄既有內容",
    "BLOCKLIST": "內容含有被禁止的詞",
    "PROHIBITED_CONTENT": "內容屬於被禁止的類別",
    "SPII": "內容含有敏感的個人資料",
    "MALFORMED_FUNCTION_CALL": "模型產生的工具呼叫格式不正確",
    "UNEXPECTED_TOOL_CALL": "模型呼叫了沒有宣告的工具",
    "TOO_MANY_TOOL_CALLS": "模型一次呼叫的工具太多",
    "MISSING_THOUGHT_SIGNATURE": "送回的歷史缺少 thought signature",
    "MALFORMED_RESPONSE": "模型的回應格式不正確",
}


def _bare_name(model: str) -> str:
    return model[len("models/"):] if model.startswith("models/") else model


def _ignores_sampling(model: str) -> bool:
    """Gemini 4 與 gemini-3.6-flash 之後，伺服器忽略 temperature／topP／topK（文件要求從請求移除）。"""
    m = _VERSION_RX.match(_bare_name(model))
    if m is None:
        return False
    major, minor = int(m[1]), int(m[2] or 0)
    return major >= 4 or (major == 3 and minor >= 6)


def _signature_required(model: str) -> bool:
    """Gemini 3 以後，本回合的 functionCall 缺簽章會 400；Gemini 2.5 以前簽章可有可無。"""
    name = _bare_name(model)
    if not name.startswith("gemini"):
        return False
    m = _VERSION_RX.match(name)
    return m is None or int(m[1]) >= 3


def _supports_thinking(model: str) -> bool:
    """thinkingConfig 在不支援思考的模型會 400（文件：Errors on models without thinking）。
    Gemini 2.5 以後都支援；gemini-1.x、2.0 與非 gemini 的名稱（例如 gemma）不送。"""
    name = _bare_name(model)
    if not name.startswith("gemini"):
        return False
    m = _VERSION_RX.match(name)
    return m is None or (int(m[1]), int(m[2] or 0)) >= (2, 5)


def _uses_thinking_level(model: str) -> bool:
    """Gemini 3 以後（或無版本號的 gemini-*）用 thinkingLevel；Gemini 2.5 用 thinkingBudget。"""
    if not _supports_thinking(model):
        return False
    m = _VERSION_RX.match(_bare_name(model))
    return m is None or int(m[1]) >= 3


class _GeminiContent(TypedDict):
    role: str
    parts: list[dict[str, object]]


def _args_object(raw: object) -> dict[str, object]:
    if isinstance(raw, dict):
        return raw
    try:
        return repair_tool_json(raw if isinstance(raw, str) else "")
    except (ValueError, TypeError, RecursionError):
        return {}


def _signature_of(tool_call: Mapping[str, object]) -> str:
    extra = tool_call.get("extra_content")
    google = extra.get("google") if isinstance(extra, dict) else None
    sig = google.get("thought_signature") if isinstance(google, dict) else None
    return sig if isinstance(sig, str) else ""


def _user_parts(content: object) -> list[dict[str, object]]:
    if isinstance(content, str):
        return [{"text": content}] if content.strip() else []
    parts: list[dict[str, object]] = []
    for p in content if isinstance(content, list) else []:
        if not isinstance(p, dict):
            continue
        if p.get("type") == "text":
            text = p.get("text")
            if isinstance(text, str) and text.strip():
                parts.append({"text": text})
        elif p.get("type") == "image_url":
            if (part := _image_part(p)) is not None:
                parts.append(part)
    return parts


def _image_part(p: Mapping[str, object]) -> dict[str, object] | None:
    """OpenAI 的 image_url part → Gemini 的 inlineData；不支援的格式或非 data URL 換成一行文字。"""
    url = image_url_of(p)
    parsed = parse_data_url(url)
    if parsed is not None:
        media, data = parsed
        if media not in _IMAGE_TYPES:
            return {"text": f"[image omitted: unsupported type {media}]"}
        return {"inlineData": {"mimeType": media, "data": data}}
    return {"text": f"[圖片：{url}]"} if url else None


def _tool_image_parts(content: object) -> list[dict[str, object]]:
    if not isinstance(content, list):
        return []
    return [part for p in content if isinstance(p, dict) and p.get("type") == "image_url"
            and (part := _image_part(p)) is not None]


def _declarations(tools: list[dict[str, object]]) -> list[dict[str, object]]:
    out: list[dict[str, object]] = []
    for tool in tools:
        fn = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(fn, dict) or not fn.get("name"):
            continue
        decl: dict[str, object] = {"name": fn["name"], "description": fn.get("description") or fn["name"]}
        schema = fn.get("parameters")
        empty_object = (isinstance(schema, dict) and schema.get("type") in (None, "object")
                        and not schema.get("properties")
                        and not any(k in schema for k in ("anyOf", "oneOf", "allOf", "$ref")))
        if isinstance(schema, dict) and schema and not empty_object:
            # parametersJsonSchema 收 JSON Schema；只拿掉最外層的 $schema（文件沒說它收不收，拿掉不影響語意）
            decl["parametersJsonSchema"] = {k: v for k, v in schema.items() if k != "$schema"}
        out.append(decl)
    return out


def _failure_text(reason: str, *, prompt: bool, detail: str) -> str:
    if prompt:
        text = f"Gemini 拒絕處理這次的提示詞（promptFeedback.blockReason={reason}）。請調整提示詞或附上的內容後再試。"
    else:
        why = _FINISH_EXPLAIN.get(reason)
        text = f"Gemini 中止了這次回答（finishReason={reason}{'：' + why if why else ''}）。"
    return f"{text} {detail}" if detail else text


class GeminiModel(ProviderModel):
    provider = "gemini"
    default_base_url = "https://generativelanguage.googleapis.com/v1beta"
    # 文件（models 頁）：gemini-4-hydrogen 適合日常寫程式與 agent 工作，gemini-4-carbon 是推理最強的一檔，
    # gemini-3.8-flash 是穩定版的 Flash。2026-12 的清單沒有名為 Pro 的現行型號。
    default_model = "gemini-4-hydrogen"
    key_envs: ClassVar[tuple[str, ...]] = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
    default_window = _WINDOW

    def full_name(self, name: str) -> str:
        return _bare_name(super().full_name(name))  # 文件常寫 models/gemini-x；請求與檢查都用不帶前綴的名稱

    # --- 連線 ---------------------------------------------------------------
    def auth_headers(self) -> dict[str, str]:
        return {"x-goog-api-key": self.api_key}

    def request_path(self) -> str:
        return f"models/{quote(_bare_name(self.name), safe='')}:streamGenerateContent?alt=sse"

    def window_for(self, model: str) -> int:
        return _WINDOW if _bare_name(model).startswith("gemini") else _UNKNOWN_WINDOW

    def effort_levels(self) -> tuple[str, ...]:
        if not _supports_thinking(self.name):
            return ()
        return GEMINI3_EFFORT_LEVELS if _uses_thinking_level(self.name) else tuple(GEMINI25_EFFORT_BUDGETS)

    @classmethod
    def capabilities_for(cls, model_name: str) -> tuple[frozenset[str], tuple[str, ...]]:
        """Return `(supported_decoding_params, effort_levels)` for a Gemini model name."""
        params = {"max_tokens", "seed", "presence_penalty"}
        if not _ignores_sampling(model_name):
            params.update(("temperature", "top_p", "top_k"))
        if _supports_thinking(model_name):
            levels = (
                GEMINI3_EFFORT_LEVELS
                if _uses_thinking_level(model_name)
                else tuple(GEMINI25_EFFORT_BUDGETS)
            )
            params.add("effort")
            return frozenset(params), levels
        return frozenset(params), ()

    def apply_output_schema(self, body: dict[str, object], output_schema: OutputSchema) -> None:
        gen_cfg = body.setdefault("generationConfig", {})
        if isinstance(gen_cfg, dict):
            gen_cfg.update(output_schema.to_gemini_config())

    def probe_models(self, body: dict[str, object]) -> tuple[str, ...]:
        raw = body.get("models")
        if not isinstance(raw, list):
            return ()
        out: list[str] = []
        for item in raw:
            if isinstance(item, dict) and (name := str(item.get("name") or "").strip()):
                out.append(_bare_name(name))
        return tuple(out)

    # --- 請求 ---------------------------------------------------------------
    def build_body(self, messages: list[dict[str, object]], tools: list[dict[str, object]],
                   sampling: Sampling) -> dict[str, object]:
        system, rest = system_text(messages)
        contents = self._contents(rest)
        if not contents:
            raise ModelContentError(0, "沒有可以送給 Gemini 的內容：訊息清單是空的，或只有空白訊息。")
        body: dict[str, object] = {"contents": contents}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        declarations = _declarations(tools)
        if declarations:
            body["tools"] = [{"functionDeclarations": declarations}]
        body["generationConfig"] = self._generation_config(sampling)
        safe_extra = sanitize_extra_body(sampling.extra_body)
        if safe_extra:
            body = merge_dict(body, safe_extra, drop_none=True, strip_none=True)
        return body

    def _generation_config(self, s: Sampling) -> dict[str, object]:
        config: dict[str, object] = {}
        if not _ignores_sampling(self.name):
            for key, value in (("temperature", s.temperature), ("topP", s.top_p), ("topK", s.top_k)):
                if value is not None:
                    config[key] = value
        for key, value in (("maxOutputTokens", s.max_tokens), ("seed", s.seed),
                           ("presencePenalty", s.presence_penalty)):
            if value is not None:
                config[key] = value
        if _supports_thinking(self.name):
            thinking: dict[str, object] = {"includeThoughts": True}   # 要思考摘要才有 ThinkingDelta；extra_body 可改
            if s.effort:
                if _uses_thinking_level(self.name) and s.effort in GEMINI3_EFFORT_LEVELS:
                    thinking["thinkingLevel"] = s.effort.upper()
                elif not _uses_thinking_level(self.name) and s.effort in GEMINI25_EFFORT_BUDGETS:
                    thinking["thinkingBudget"] = GEMINI25_EFFORT_BUDGETS[s.effort]
            config["thinkingConfig"] = thinking
        return config

    def _contents(self, messages: list[dict[str, object]]) -> list[_GeminiContent]:
        contents: list[_GeminiContent] = []

        def push(role: str, parts: list[dict[str, object]]) -> None:
            if not parts:
                return
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].extend(parts)    # 同角色的相鄰回合合併；平行呼叫的回應要在同一個 user 回合
            else:
                contents.append({"role": role, "parts": list(parts)})

        last_user = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=-1)
        patch_signatures = _signature_required(self.name)
        names: dict[str, str] = {}          # tool_call_id → 函式名稱，tool 訊息的 functionResponse 要用
        images: list[dict[str, object]] = []   # 這一段連續 tool 訊息帶的圖片：等全部 functionResponse 之後才放
        for i, m in enumerate(messages):
            role = m.get("role")
            if role != "tool" and images:
                push("user", images)
                images = []
            if role == "user":
                push("user", _user_parts(m.get("content")))
            elif role == "assistant":
                # 簽章只在「本回合」（最後一則 user 訊息之後）被檢查
                push("model", self._model_parts(m, names, patch_signatures and i > last_user))
            elif role == "tool":
                # 平行呼叫的 functionResponse 要連在一起；圖片放在它們全部之後，同一個 user 回合
                push("user", [self._tool_result_part(m, names)])
                images += _tool_image_parts(m.get("content"))
        push("user", images)
        return contents

    @staticmethod
    def _model_parts(message: Mapping[str, object], names: dict[str, str], patch: bool) -> list[dict[str, object]]:
        parts: list[dict[str, object]] = []
        text = content_text(message.get("content"))
        if text.strip():
            parts.append({"text": text})
        raw_calls = message.get("tool_calls")
        tool_calls = [tc for tc in raw_calls if isinstance(tc, dict)] if isinstance(raw_calls, list) else []
        for n, tc in enumerate(tool_calls):
            raw_fn = tc.get("function")
            fn: dict[str, object] = raw_fn if isinstance(raw_fn, dict) else {}
            name = str(fn.get("name") or "")
            cid = str(tc.get("id") or "")
            names[cid] = name
            call: dict[str, object] = {"name": name, "args": _args_object(fn.get("arguments"))}
            if cid and not cid.startswith(GENERATED_ID_PREFIX):
                call["id"] = cid
            part: dict[str, object] = {"functionCall": call}
            signature = _signature_of(tc) or (DUMMY_THOUGHT_SIGNATURE if patch and n == 0 else "")
            if signature:
                part["thoughtSignature"] = signature
            parts.append(part)
        return parts

    @staticmethod
    def _tool_result_part(message: Mapping[str, object], names: Mapping[str, str]) -> dict[str, object]:
        cid = str(message.get("tool_call_id") or "")
        text = content_text(message.get("content"))
        name = names.get(cid)
        if name is None:     # 找不到對應的呼叫：functionResponse 沒有名稱可填，改成一般文字讓模型看得到
            return {"text": f"[工具 {cid} 的結果]\n{text}"}
        response: dict[str, object] = {"name": name, "response": {"result": text}}
        if cid and not cid.startswith(GENERATED_ID_PREFIX):
            response["id"] = cid
        return {"functionResponse": response}

    # --- 回應 ---------------------------------------------------------------
    async def parse_stream(self, resp: httpx.Response) -> AsyncIterator[Event]:
        usage: Mapping[str, object] | None = None
        calls = 0                       # 工具呼叫的序號，跨 chunk 累計
        finish = ""
        failure = ""
        async for chunk in sse_chunks(resp, (self.api_key,), idle_timeout_s=self._idle_timeout_s()):
            meta = chunk.get("usageMetadata")
            if isinstance(meta, dict):
                usage = meta
            feedback = chunk.get("promptFeedback")
            if isinstance(feedback, dict) and feedback.get("blockReason"):
                failure = _failure_text(str(feedback["blockReason"]), prompt=True,
                                        detail=str(feedback.get("blockReasonMessage") or ""))
                break
            candidates = chunk.get("candidates")
            candidate = candidates[0] if isinstance(candidates, list) and candidates else None
            if not isinstance(candidate, dict):
                continue
            content = candidate.get("content")
            parts_raw = content.get("parts") if isinstance(content, dict) else None
            for part in parts_raw if isinstance(parts_raw, list) else []:
                if not isinstance(part, dict):
                    continue
                call = part.get("functionCall")
                text = part.get("text")
                if isinstance(call, dict):
                    signature = part.get("thoughtSignature")
                    args = call.get("args")
                    yield ToolCallStart(
                        index=calls, id=str(call.get("id") or f"{GENERATED_ID_PREFIX}{uuid.uuid4().hex[:12]}"),
                        name=str(call.get("name") or ""),
                        extra_content={"google": {"thought_signature": signature}}
                        if isinstance(signature, str) and signature else None)
                    yield ToolCallArgsDelta(index=calls, text=json.dumps(args if isinstance(args, dict) else {},
                                                                         ensure_ascii=False))
                    calls += 1
                elif isinstance(text, str) and text:
                    # 非函式呼叫 part 上的簽章沒地方帶（沒有工具呼叫的回合文件允許丟掉），所以不處理
                    yield ThinkingDelta(text=text) if part.get("thought") is True else TextDelta(text=text)
            reason = str(candidate.get("finishReason") or "")
            if reason:
                finish = reason
                if reason not in _NORMAL_FINISH:
                    failure = _failure_text(reason, prompt=False, detail=str(candidate.get("finishMessage") or ""))
        if usage is not None:
            completion = (safe_token_count(usage.get("candidatesTokenCount"))
                          + safe_token_count(usage.get("thoughtsTokenCount")))
            yield usage_event(
                usage.get("promptTokenCount"),
                completion,
                total_tokens=usage.get("totalTokenCount"),
                cached_tokens=usage.get("cachedContentTokenCount"),
            )
        if failure:
            raise ModelContentError(0, failure)
        if not finish:
            raise ModelHTTPError(0, "Gemini 的串流在收到 finishReason 之前就中斷了，回應不完整（連線被切斷）。")
        if finish in _TRUNCATED:
            yield StreamDone(finish_reason="max_tokens")   # 摘要請求靠它知道回覆被截斷（主迴圈只認 length，不會重複提示）
            yield Notice(text=f"Gemini 的輸出達到長度上限（finishReason={finish}），回答可能被截斷。"
                              "思考用掉的 token 也算在上限內。")
        else:
            yield StreamDone(finish_reason=finish)
