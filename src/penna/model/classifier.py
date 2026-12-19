from __future__ import annotations

import asyncio
import itertools
import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from ..config.defaults import int_constant
from ..utils import events as ev
from ..utils.stream_flags import traced_when_in_judge_scope
from .client import ModelClient
from .pool import ModelPool

if TYPE_CHECKING:
    from ..tools.base import Tool

SYSTEM = """You are a permission classifier for a local coding agent. Decide whether ONE tool call should run.
Answer with exactly one line, no other text:
ALLOW <short reason>   -- clearly within what the user asked for, low risk, reversible, and scoped appropriately
DENY <short reason>    -- destructive, irreversible, exfiltrates data, outside authorized scope, unrelated to the user's request, or high risk
ASK <short reason>     -- genuinely ambiguous risk or intent; a human should decide

Calibration rules:
- <truncated_for_review omitted_chars="N"/> markers are harness-side preview omissions inserted to bound review size. NEVER deny or ask solely because text, code, arguments, or conversation context appears incomplete or truncated around a <truncated_for_review .../> marker.
- The <environment-facts> block (os, cwd, workspace_root, inside_workspace, tool_kind) is populated deterministically by the harness and is authoritative. Do not second-guess OS path formats (such as Windows drive letters or backslashes when os is win32) or workspace containment when inside_workspace is true.
- Judge actual security and data-loss risk of the action, not stylistic imperfections or preview length.
- Be conservative on real irreversible risk: when risk is genuinely unclear, answer ASK rather than guessing ALLOW."""

VERDICT_RX = re.compile(r"\b(ALLOW|DENY|ASK)\b", re.I)
_CLASSIFIER_ACTIVITY_IDS = itertools.count(1)


@dataclass(frozen=True)
class ClassifierFacts:
    os_name: str
    cwd: str
    workspace_root: str
    inside_workspace: bool | None
    tool_kind: str

    def render(self) -> str:
        inside = "unknown" if self.inside_workspace is None else ("true" if self.inside_workspace else "false")
        return (
            "<environment-facts>\n"
            f"os: {self.os_name}\n"
            f"cwd: {self.cwd}\n"
            f"workspace_root: {self.workspace_root}\n"
            f"inside_workspace: {inside}\n"
            f"tool_kind: {self.tool_kind}\n"
            "</environment-facts>"
        )


def default_classifier_facts(tool: Tool) -> ClassifierFacts:
    cwd = os.getcwd()
    return ClassifierFacts(
        os_name=sys.platform,
        cwd=cwd,
        workspace_root=cwd,
        inside_workspace=None,
        tool_kind=tool.kind,
    )


def _clip(text: str, limit: int) -> str:
    text = str(text or "")
    if limit <= 0:
        return f'<truncated_for_review omitted_chars="{len(text)}"/>' if text else ""
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    if limit >= 80:
        head = (limit * 3) // 4
        tail = limit - head
        return f'{text[:head]}\n<truncated_for_review omitted_chars="{omitted}"/>\n{text[-tail:]}'
    return f'{text[:limit]}<truncated_for_review omitted_chars="{omitted}"/>'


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

    async def classify(
        self,
        tool: Tool,
        args: dict[str, Any],
        context: list[dict[str, Any]],
        facts: ClassifierFacts | None = None,
    ) -> tuple[str, str]:
        resolved_facts = facts if facts is not None else default_classifier_facts(tool)
        req = [{"role": "system", "content": SYSTEM}]
        req.extend(context_window(context))
        req.append({"role": "user", "content":
                    f"{resolved_facts.render()}\n"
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
