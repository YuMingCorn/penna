"""token 用量（給 /usage、/status 與狀態列）：每個 agent 一個 UsageTracker，連成和 agent 樹一樣的樹。

伺服器只在串流結束時回報一次 usage，所以累計要自己存。
寫入時一路加到根（roll-up on write）：每個 tracker 的 `total` 是它自己加上底下所有 tracker 的合計，
所以根的 total 就是整個會話的用量，讀的時候不用走訪整棵樹。
自己的數字在 `own`；/usage 的逐 agent 明細來自 `breakdown()`。
不是 agent 的模型呼叫（權限分類器、prompt hook）記在根底下的具名 tracker（"classifier"、"hook"）。
遙測計數（例如提早開始的工具數、挑進上下文的記憶數）也照同樣方式往上加。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class AgentUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0   # prompt_tokens 裡伺服器從 KV cache 讀到的部分（沒回報就是 0）
    requests: int = 0
    turns: int = 0
    tool_calls: int = 0

    def as_dict(self) -> dict[str, int]:
        return {"calls": self.calls, "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
                "cached_tokens": self.cached_tokens, "requests": self.requests, "turns": self.turns,
                "tool_calls": self.tool_calls, "total_tokens": self.prompt_tokens + self.completion_tokens}


@dataclass(eq=False)
class UsageTracker:
    """一個 agent（或一種輔助模型呼叫）的用量。parent 是建立它的那個 agent 的 tracker；根的 parent 是 None。"""
    name: str = "lead"
    parent: UsageTracker | None = field(default=None, repr=False)
    own: AgentUsage = field(default_factory=AgentUsage)
    total: AgentUsage = field(default_factory=AgentUsage)
    children: dict[str, UsageTracker] = field(default_factory=dict, repr=False)
    telemetry: dict[str, int] = field(default_factory=dict)   # 自己加上底下所有 tracker 的合計
    last_request: dict[str, Any] = field(default_factory=dict)
    last_turn: dict[str, Any] = field(default_factory=dict)
    last_prompt_tokens: int = 0   # 這個 agent 自己上一次呼叫的 prompt_tokens（上下文估計的錨點）
    compactions: int = 0
    truncation_warned: set[str] = field(default_factory=set)   # 根才用：已提醒過「疑似被引擎截斷」的節點

    def child(self, name: str) -> UsageTracker:
        """底下名叫 name 的 tracker；沒有就建立。同名的 agent 共用一個（/usage 依名字列明細）。"""
        found = self.children.get(name)
        if found is None:
            found = self.children[name] = UsageTracker(name=name, parent=self)
        return found

    def root(self) -> UsageTracker:
        node = self
        while node.parent is not None:
            node = node.parent
        return node

    def _chain(self) -> list[UsageTracker]:
        chain: list[UsageTracker] = []
        node: UsageTracker | None = self
        while node is not None:
            chain.append(node)
            node = node.parent
        return chain

    def call(self, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0) -> None:
        """記一次模型呼叫。"""
        self.own.calls += 1
        self.own.prompt_tokens += prompt_tokens or 0
        self.own.completion_tokens += completion_tokens or 0
        self.own.cached_tokens += cached_tokens or 0
        if prompt_tokens:
            self.last_prompt_tokens = prompt_tokens
        for node in self._chain():
            node.total.calls += 1
            node.total.prompt_tokens += prompt_tokens or 0
            node.total.completion_tokens += completion_tokens or 0
            node.total.cached_tokens += cached_tokens or 0

    def tools(self, n: int) -> None:
        self.own.tool_calls += n
        for node in self._chain():
            node.total.tool_calls += n

    def count(self, key: str, n: int = 1) -> None:
        """遙測計數，往上加到根。"""
        for node in self._chain():
            node.telemetry[key] = node.telemetry.get(key, 0) + n

    def turn(self, usage: dict[str, int], *, turns: int, tool_calls: int, duration_s: float, stop_reason: str) -> None:
        """一輪結束時記錄該輪的 token 與耗時（usage 是該輪的增量，不是累計）。"""
        self.last_turn = {
            "agent": self.name,
            "turn": turns - 1,
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            "tool_calls": tool_calls,
            "duration_s": duration_s,
            "stop_reason": stop_reason,
        }

    def request(self, usage: dict[str, int], turns: int, stop_reason: str, *, duration_s: float = 0.0) -> None:
        self.own.requests += 1
        self.own.turns += turns
        for node in self._chain():
            node.total.requests += 1
            node.total.turns += turns
        self.last_request = {
            "agent": self.name,
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            "last_prompt_tokens": usage.get("last_prompt_tokens", 0),
            "turns": turns,
            "stop_reason": stop_reason,
            "duration_s": duration_s,
        }

    def compaction(self) -> None:
        self.compactions += 1
        self.count("compactions")

    def reset(self) -> None:
        """換了一段新對話（/new、/clear）時清掉這個 tracker 與底下所有 tracker 的累計。"""
        self.own = AgentUsage()
        self.total = AgentUsage()
        self.children.clear()
        self.telemetry.clear()
        self.last_request = {}
        self.last_turn = {}
        self.last_prompt_tokens = 0
        self.compactions = 0

    def totals(self) -> dict[str, int]:
        """自己加上底下所有 tracker 的合計。"""
        return self.total.as_dict()

    def breakdown(self) -> list[tuple[str, AgentUsage]]:
        """自己與底下每個 tracker 的 (名字, 自己的用量)，依名字排序。子 agent 的名字本來就帶著上層的名字（sub1.sub2）。"""
        rows: list[tuple[str, AgentUsage]] = []
        stack = [self]
        while stack:
            node = stack.pop()
            rows.append((node.name, node.own))
            stack.extend(node.children.values())
        return sorted(rows, key=lambda r: r[0])

    def snapshot(self) -> dict[str, Any]:
        """純資料的即時用量快照（給狀態列與 UI 使用，不依賴 Rich）：整棵樹的合計加上自己上一輪。"""
        out: dict[str, Any] = dict(self.totals())
        out["last_turn"] = dict(self.last_turn)
        out["last_prompt_tokens"] = self.last_prompt_tokens
        out["last_request_s"] = float(self.last_request.get("duration_s") or 0.0)   # 上一次請求花的秒數（finalize 記的，和 Done 同一個值）
        return out
