"""Hooks：在 Agent 迴圈的特定時點執行外部指令或 Python 函式，可觀察或改變該時點的行為。

兩種來源，語意相同：
  1. settings.json 的 shell 指令（格式與 Claude Code 相容）
       "hooks": {"PreToolUse": [{"matcher": "Bash|Edit", "hooks": [{"type": "command", "command": "...", "timeout": 60}]}]}
     - stdin 收到一個 JSON（session_id、transcript_path、cwd、hook_event_name，加上各事件的欄位）
     - exit 0：成功。stdout 若是 JSON 物件就依欄位處理（見 HookOutcome）；否則 UserPromptSubmit / SessionStart
       的 stdout 會當成額外上下文
     - exit 2：阻擋。stderr 是理由（PreToolUse 擋下工具並告訴模型；Stop 讓模型繼續；UserPromptSubmit 擋下這次輸入）
     - 其他 exit code 或逾時：不阻擋的錯誤，只顯示給使用者
  2. Python 函式：HookManager.add(event, func, matcher=...)；func(payload) 可回傳 None、字串（額外上下文）
     或 HookOutcome。

同一事件符合 matcher 的 hooks 會並行執行，結果依註冊順序合併。
matcher 是正規表示式（完整比對），空字串或 "*" 代表全部；PreToolUse/PostToolUse 比對工具名稱，
PreCompact 比對 trigger（manual / auto），SessionStart 比對 source（startup / resume / compact），
SessionEnd 比對 reason；其他事件忽略 matcher。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..tools.shell import decode, kill_tree, spawn

EVENTS = ("PreToolUse", "PostToolUse", "UserPromptSubmit", "Stop", "SubagentStop", "PreCompact",
          "SessionStart", "SessionEnd", "Notification", "TaskCompleted")
# 哪個 payload 欄位拿來比對 matcher
MATCH_FIELD = {"PreToolUse": "tool_name", "PostToolUse": "tool_name", "PreCompact": "trigger",
               "SessionStart": "source", "SessionEnd": "reason"}
DEFAULT_TIMEOUT = 60
OUTPUT_LIMIT = 10_000


@dataclass
class HookOutcome:
    """一個 hook 的結果（Python hook 直接回傳；shell hook 由 exit code 與 stdout JSON 轉成）。"""
    block: bool = False                    # exit 2 或 {"decision": "block"}
    reason: str = ""                       # 阻擋理由（給模型或使用者）
    additional_context: str = ""           # 加進上下文的文字
    permission_decision: str | None = None  # PreToolUse：allow | deny | ask
    stop: bool = False                     # {"continue": false}：整個請求停止
    stop_reason: str = ""
    error: str = ""                        # 不阻擋的錯誤
    output: str = ""                       # 原始 stdout（顯示用）


Func = Callable[[dict], "Awaitable[HookOutcome | str | None] | HookOutcome | str | None"]


@dataclass
class HookSpec:
    event: str
    matcher: str = ""
    command: str | None = None
    func: Func | None = None
    timeout: int = DEFAULT_TIMEOUT
    name: str = ""
    source: str = ""                       # 來自哪個 settings 檔，或 "python"

    def matches(self, value: str | None) -> bool:
        if self.event not in MATCH_FIELD or self.matcher in ("", "*"):
            return True
        try:
            return value is not None and re.fullmatch(self.matcher, value) is not None
        except re.error:
            return value == self.matcher


@dataclass
class HookRun:
    spec: HookSpec
    outcome: HookOutcome
    exit_code: int | None
    duration_ms: int


@dataclass
class HookResults:
    """同一事件所有 hooks 的合併結果。"""
    runs: list[HookRun] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return any(r.outcome.block for r in self.runs)

    @property
    def reason(self) -> str:
        return "\n".join(r.outcome.reason for r in self.runs if r.outcome.block and r.outcome.reason)

    @property
    def additional_context(self) -> str:
        return "\n".join(r.outcome.additional_context for r in self.runs if r.outcome.additional_context)

    @property
    def stop(self) -> HookOutcome | None:
        return next((r.outcome for r in self.runs if r.outcome.stop), None)

    @property
    def permission_decision(self) -> tuple[str, str] | None:
        """多個 hook 給出不同決定時：deny > ask > allow。"""
        found = [(r.outcome.permission_decision, r.outcome.reason) for r in self.runs if r.outcome.permission_decision]
        for want in ("deny", "ask", "allow"):
            for d, why in found:
                if d == want:
                    return d, why
        return None


def parse_outcome(event: str, exit_code: int | None, stdout: str, stderr: str) -> HookOutcome:
    """把 shell hook 的 exit code 與輸出轉成 HookOutcome（Claude Code 相容）。"""
    out = HookOutcome(output=stdout[:OUTPUT_LIMIT])
    if exit_code == 2:
        out.block, out.reason = True, (stderr.strip() or f"{event} hook 以 exit code 2 阻擋")
        return out
    if exit_code != 0:
        out.error = stderr.strip() or f"exit code {exit_code}"
        return out
    data: Any = None
    text = stdout.strip()
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
    if not isinstance(data, dict):
        if event in ("UserPromptSubmit", "SessionStart") and text:
            out.additional_context = text
        return out
    if data.get("continue") is False:
        out.stop, out.stop_reason = True, str(data.get("stopReason") or "")
    if data.get("decision") == "block":
        out.block, out.reason = True, str(data.get("reason") or "")
    elif data.get("decision") == "approve" and event == "PreToolUse":
        out.permission_decision, out.reason = "allow", str(data.get("reason") or "")
    specific = data.get("hookSpecificOutput") or {}
    if isinstance(specific, dict):
        if specific.get("permissionDecision") in ("allow", "deny", "ask"):
            out.permission_decision = specific["permissionDecision"]
            out.reason = str(specific.get("permissionDecisionReason") or out.reason)
        if specific.get("additionalContext"):
            out.additional_context = str(specific["additionalContext"])
    return out


def _coerce(result: Any) -> HookOutcome:
    if result is None:
        return HookOutcome()
    if isinstance(result, HookOutcome):
        return result
    if isinstance(result, str):
        return HookOutcome(additional_context=result)
    raise TypeError(f"Python hook 必須回傳 None、str 或 HookOutcome，收到 {type(result).__name__}")


@dataclass
class HookManager:
    specs: list[HookSpec] = field(default_factory=list)
    workdir: Path | None = None        # 專案目錄；第一個掛上這個 HookManager 的 AgentContext 設定
    errors: list[str] = field(default_factory=list)   # 設定檔中格式錯誤的條目

    # ---- 註冊 -----------------------------------------------------------

    @property
    def project_dir(self) -> Path:
        return self.workdir or Path.cwd()

    def add(self, event: str, func: Func, matcher: str = "", name: str = "") -> HookSpec:
        if event not in EVENTS:
            raise ValueError(f"unknown hook event {event!r}; choose from {', '.join(EVENTS)}")
        spec = HookSpec(event, matcher, func=func, name=name or getattr(func, "__name__", "python"), source="python")
        self.specs.append(spec)
        return spec

    def add_command(self, event: str, command: str, matcher: str = "", timeout: int = DEFAULT_TIMEOUT,
                    source: str = "") -> HookSpec:
        if event not in EVENTS:
            raise ValueError(f"unknown hook event {event!r}")
        spec = HookSpec(event, matcher, command=command, timeout=timeout, name=command, source=source)
        self.specs.append(spec)
        return spec

    def load_settings(self, blocks: list[tuple[str, dict]]) -> None:
        """blocks：[(來源路徑, settings.json 的 "hooks" 物件), ...]，依讀取順序全部加入。"""
        for source, hooks in blocks:
            if not isinstance(hooks, dict):
                self.errors.append(f"{source}: hooks 必須是物件")
                continue
            for event, groups in hooks.items():
                if event not in EVENTS:
                    self.errors.append(f"{source}: 不支援的 hook 事件 {event!r}")
                    continue
                for group in groups if isinstance(groups, list) else []:
                    if not isinstance(group, dict):
                        continue
                    matcher = str(group.get("matcher") or "")
                    for h in group.get("hooks") or []:
                        if not isinstance(h, dict) or h.get("type", "command") != "command" or not h.get("command"):
                            self.errors.append(f"{source}: {event} 有無法使用的 hook 條目 {h!r}")
                            continue
                        self.add_command(event, str(h["command"]), matcher,
                                         int(h.get("timeout") or DEFAULT_TIMEOUT), source)

    def count(self, event: str | None = None) -> int:
        return sum(1 for s in self.specs if event is None or s.event == event)

    # ---- 執行 -----------------------------------------------------------
    async def run(self, event: str, payload: dict) -> HookResults:
        value = payload.get(MATCH_FIELD.get(event, ""))
        specs = [s for s in self.specs if s.event == event and s.matches(value)]
        if not specs:
            return HookResults()
        full = {"cwd": str(self.project_dir), "hook_event_name": event, **payload}
        runs = await asyncio.gather(*(self._run_one(s, full) for s in specs))
        return HookResults(list(runs))

    async def _run_one(self, spec: HookSpec, payload: dict) -> HookRun:
        t0 = time.monotonic()
        if spec.func is not None:
            try:
                res = spec.func(payload)
                if inspect.isawaitable(res):
                    res = await res
                outcome, code = _coerce(res), 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                outcome, code = HookOutcome(error=f"{type(e).__name__}: {e}"), None
        else:
            outcome, code = await self._run_command(spec, payload)
        return HookRun(spec, outcome, code, int((time.monotonic() - t0) * 1000))

    async def _run_command(self, spec: HookSpec, payload: dict) -> tuple[HookOutcome, int | None]:
        env = {**os.environ, "GIGA_PROJECT_DIR": str(self.project_dir), "AGENT_PROJECT_DIR": str(self.project_dir)}
        try:
            proc = await spawn(spec.command, self.project_dir, stdin_pipe=True, separate_stderr=True, env=env)
        except OSError as e:
            return HookOutcome(error=f"無法執行：{e}"), None
        # 用 ASCII 跳脫：Windows 上的 hook 程式常以 cp950 讀 stdin，非 ASCII 字元會解碼失敗
        data = json.dumps(payload, ensure_ascii=True).encode("ascii")
        try:
            out, err = await asyncio.wait_for(proc.communicate(data), spec.timeout)
        except asyncio.TimeoutError:
            kill_tree(proc)
            await proc.wait()
            return HookOutcome(error=f"逾時（{spec.timeout} 秒）"), None
        except asyncio.CancelledError:
            kill_tree(proc)
            raise
        return parse_outcome(spec.event, proc.returncode, decode(out or b""), decode(err or b"")), proc.returncode
