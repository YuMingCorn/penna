"""auto 模式的對話分類器：用同一個模型判斷「這次工具呼叫該不該放行」。

定位：只在 `default` 會詢問的呼叫上觸發（規則已命中的不會走到這裡），所以它的任務不是取代
規則，而是取代「逐一問使用者」。判定為 ASK 時照樣詢問，分類器出錯也退回詢問——
分類器永遠不是安全邊界，deny 規則與硬拒絕清單在它之前就已擋掉危險指令。

- 面向 local 模型時直接共用主模型實例（同一端點、同一模型、同一個並發 semaphore），避免多開連線搶佔本機 GPU 槽位。
- 上下文取最近幾則對話（role/content，工具輸出截短），讓分類器知道使用者原本要做什麼。
- 只吃 TextDelta 組出的文字，找最後一個 ALLOW / DENY / ASK 關鍵字；解析不出來就丟錯，
  由 PermissionEngine 計數並退回詢問。
- 每次呼叫的完整請求與回應寫進這次執行的 trace（role=classifier，含逾時與出錯的那幾次），
  這樣才看得出「為什麼放行」。要寫進哪個 trace 由呼叫端的 judge_scope 決定（runtime/trace.py）。
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Callable

from ..runtime import events as ev
from ..runtime.trace import traced_judge
from ..tools.base import Tool

SYSTEM = """You are a permission classifier for a local coding agent. Decide whether ONE tool call should run.
Answer with exactly one line, no other text:
ALLOW <short reason>   -- clearly within what the user asked for, low risk, reversible, inside the workspace
DENY <short reason>    -- destructive, irreversible, outside the workspace, unrelated to the user's request, or risky
ASK <short reason>     -- you cannot tell; a human should decide
Be conservative: when in doubt answer ASK. Never answer ALLOW just because the agent seems to need it."""

VERDICT_RX = re.compile(r"\b(ALLOW|DENY|ASK)\b", re.I)
MAX_ARG_CHARS = 2000
MAX_CONTEXT_MSGS = 8
MAX_CONTEXT_CHARS = 1200


def _clip(text: str, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


def _args_text(args: dict) -> str:
    try:
        return _clip(json.dumps(args, ensure_ascii=False), MAX_ARG_CHARS)
    except (TypeError, ValueError):
        return _clip(str(args), MAX_ARG_CHARS)


def context_window(messages: list[dict]) -> list[dict]:
    """最近幾則對話，去掉工具輸出這類又長又沒決策資訊的內容。"""
    out: list[dict] = []
    for m in reversed(messages or []):
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = _clip(m.get("content") or "", MAX_CONTEXT_CHARS).strip()
        if not content:
            continue
        out.append({"role": role, "content": content})
        if len(out) >= MAX_CONTEXT_MSGS:
            break
    out.reverse()
    return out


def parse_verdict(text: str) -> tuple[str, str]:
    """取最後一個 ALLOW / DENY / ASK 當判定，理由取同一行關鍵字之後的文字。
    解析不出來丟錯——寧可退回詢問，也不要猜。"""
    text = text or ""
    hits = list(VERDICT_RX.finditer(text))
    if not hits:
        raise ValueError(f"分類器沒有回傳 ALLOW/DENY/ASK：{text.strip()[:200]!r}")
    m = hits[-1]
    reason = text[m.end():].splitlines()[0] if m.end() < len(text) else ""
    return m.group(1).lower(), reason.strip(" ：:")


@dataclass
class PermissionClassifier:
    """PermissionEngine.classifier 的實作。model 只要有 stream(messages, tools)（ModelClient 協定）。"""
    model: object
    timeout: float = 20.0
    on_usage: Callable[[int, int], None] | None = None
    pool: object | None = None   # 模型池：給了就讓分類器的呼叫走池的備援與斷路器（模型不在節點表裡時沒有備援）
    _sem: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1), repr=False)

    async def classify(self, tool: Tool, args: dict, context: list[dict]) -> tuple[str, str]:
        req = [{"role": "system", "content": SYSTEM}]
        req.extend(context_window(context))
        req.append({"role": "user", "content":
                    f"Tool: {tool.name}\nKind: {tool.kind}\nArguments: {_args_text(args)}\n"
                    "Verdict:"})
        parts: list[str] = []
        async with self._sem:
            failover = getattr(self.pool, "failover", None)
            model = failover(self.model) if failover is not None else self.model
            stream = traced_judge(model, "classifier").stream(req, [])   # 在權限判定的 judge_scope 裡才會記進 trace
            try:
                async def consume() -> None:
                    async for e in stream:
                        if isinstance(e, ev.TextDelta):
                            parts.append(e.text)
                        elif isinstance(e, ev.Usage) and self.on_usage is not None:
                            self.on_usage(e.prompt_tokens, e.completion_tokens)
                await asyncio.wait_for(consume(), timeout=self.timeout)
            except asyncio.CancelledError:
                raise
            finally:
                try:
                    await stream.aclose()
                except Exception:  # noqa: BLE001
                    pass
        return parse_verdict("".join(parts))
