from __future__ import annotations

import asyncio
import itertools
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable

from ..config.defaults import int_constant
from ..runtime import events as ev
from ..runtime.trace import traced_when_in_judge_scope
from ..tools.base import Tool
from .client import ModelClient
from .pool import ModelPool

SYSTEM = """You are a permission classifier for a local coding agent. Decide whether ONE tool call should run.
Answer with exactly one line, no other text:
ALLOW <short reason>   -- clearly within what the user asked for, low risk, reversible, inside the workspace
DENY <short reason>    -- destructive, irreversible, outside the workspace, unrelated to the user's request, or risky
ASK <short reason>     -- you cannot tell; a human should decide
Be conservative: when in doubt answer ASK. Never answer ALLOW just because the agent seems to need it."""

VERDICT_RX = re.compile(r"\b(ALLOW|DENY|ASK)\b", re.I)
_CLASSIFIER_ACTIVITY_IDS = itertools.count(1)


def _clip(text: str, limit: int) -> str:
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


def _args_text(args: dict[str, Any]) -> str:
    try:
        return _clip(json.dumps(args, ensure_ascii=False), int_constant("CLASSIFIER_MAX_ARG_CHARS"))
    except (TypeError, ValueError):
        return _clip(str(args), int_constant("CLASSIFIER_MAX_ARG_CHARS"))


def context_window(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in reversed(messages or []):
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = _clip(m.get("content") or "", int_constant("CLASSIFIER_MAX_CONTEXT_CHARS")).strip()
        if not content:
            continue
        out.append({"role": role, "content": content})
        if len(out) >= int_constant("CLASSIFIER_MAX_CONTEXT_MSGS"):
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
    model: ModelClient
    timeout: float = 20.0
    on_usage: Callable[[int, int], None] | None = None
    pool: ModelPool | None = None
    activity_registry: Any = field(default=None, repr=False)
    _sem: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1), repr=False)

    async def classify(self, tool: Tool, args: dict[str, Any], context: list[dict[str, Any]]) -> tuple[str, str]:
        req = [{"role": "system", "content": SYSTEM}]
        req.extend(context_window(context))
        req.append({"role": "user", "content":
                    f"Tool: {tool.name}\nKind: {tool.kind}\nArguments: {_args_text(args)}\n"
                    "Verdict:"})
        on_usage = self.on_usage
        record = None if on_usage is None else lambda u: on_usage(u.prompt_tokens, u.completion_tokens)
        async with self._sem:
            model = self.pool.failover(self.model, role="classifier") if self.pool is not None else self.model
            act_reg = self.activity_registry
            act_id = ""
            if act_reg is not None and hasattr(act_reg, "register_activity"):
                act_id = f"classifier-{next(_CLASSIFIER_ACTIVITY_IDS)}"
                cur_task = asyncio.current_task()

                def _cancel_clf(t: asyncio.Task[Any] | None = cur_task) -> None:
                    if t is not None and not t.done():
                        t.cancel()

                act_reg.register_activity(
                    act_id,
                    kind="classifier",
                    model=str(getattr(model, "name", "") or ""),
                    summary=f"審查 {tool.name}",
                    cancel_fn=_cancel_clf,
                )
            stream = traced_when_in_judge_scope(model, "classifier").stream(req, [])
            try:
                reply = await asyncio.wait_for(ev.stream_text(stream, record), timeout=self.timeout)
                verdict, reason = parse_verdict(reply)
            except asyncio.CancelledError:
                if act_reg is not None and act_id:
                    act_reg.finish_activity(act_id, status="stopped", summary="已取消")
                raise
            except Exception as exc:  # noqa: BLE001
                if act_reg is not None and act_id:
                    act_reg.finish_activity(act_id, status="failed", summary=f"{type(exc).__name__}: {exc}"[:80])
                raise
            else:
                if act_reg is not None and act_id:
                    done_summary = f"{verdict.upper()} · {reason[:40]}" if reason else verdict.upper()
                    act_reg.finish_activity(act_id, status="done", summary=done_summary)
            finally:
                try:
                    await stream.aclose()
                except Exception:  # noqa: BLE001
                    pass
        return verdict, reason
