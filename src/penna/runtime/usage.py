"""Hierarchical token, request, tool call, and cost usage tracker."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TypedDict


class LastRequest(TypedDict, total=False):
    agent: str
    prompt_tokens: int
    completion_tokens: int
    last_prompt_tokens: int
    turns: int
    stop_reason: str
    duration_s: float


def _empty_last_request() -> LastRequest:
    return {}


@dataclass
class AgentUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    requests: int = 0
    turns: int = 0
    tool_calls: int = 0
    cost_usd: float = 0.0

    def as_dict(self) -> dict[str, int]:
        return {"calls": self.calls, "prompt_tokens": self.prompt_tokens, "completion_tokens": self.completion_tokens,
                "cached_tokens": self.cached_tokens, "requests": self.requests, "turns": self.turns,
                "tool_calls": self.tool_calls, "total_tokens": self.prompt_tokens + self.completion_tokens}


@dataclass(eq=False)
class UsageTracker:
    name: str = "lead"
    parent: UsageTracker | None = field(default=None, repr=False)
    own: AgentUsage = field(default_factory=AgentUsage)
    total: AgentUsage = field(default_factory=AgentUsage)
    children: dict[str, UsageTracker] = field(default_factory=dict, repr=False)
    telemetry: dict[str, int] = field(default_factory=dict)
    last_request: LastRequest = field(default_factory=_empty_last_request)
    last_prompt_tokens: int = 0
    compactions: int = 0
    truncation_warned: set[str] = field(default_factory=set)

    def child(self, name: str) -> UsageTracker:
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

    def call(self, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0, *,
             update_context: bool = True, cost_usd: float | None = None) -> None:
        self.own.calls += 1
        self.own.prompt_tokens += prompt_tokens or 0
        self.own.completion_tokens += completion_tokens or 0
        self.own.cached_tokens += cached_tokens or 0
        if cost_usd is not None and cost_usd > 0:
            self.own.cost_usd += cost_usd
        if prompt_tokens and update_context:
            self.last_prompt_tokens = prompt_tokens
        for node in self._chain():
            node.total.calls += 1
            node.total.prompt_tokens += prompt_tokens or 0
            node.total.completion_tokens += completion_tokens or 0
            node.total.cached_tokens += cached_tokens or 0
            if cost_usd is not None and cost_usd > 0:
                node.total.cost_usd += cost_usd

    def set_context_tokens(self, tokens: int) -> None:
        """壓縮之後把目前上下文的 token 數設成壓縮後的估計，上下文進度條不必等下一輪就會反映。"""
        self.last_prompt_tokens = max(0, int(tokens))

    def tools(self, n: int) -> None:
        self.own.tool_calls += n
        for node in self._chain():
            node.total.tool_calls += n

    def count(self, key: str, n: int = 1) -> None:
        for node in self._chain():
            node.telemetry[key] = node.telemetry.get(key, 0) + n

    def request(self, usage: Mapping[str, int], turns: int, stop_reason: str, *, duration_s: float = 0.0) -> None:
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
        self.own = AgentUsage()
        self.total = AgentUsage()
        self.children.clear()
        self.telemetry.clear()
        self.last_request = {}
        self.last_prompt_tokens = 0
        self.compactions = 0

    def totals(self) -> dict[str, int]:
        return self.total.as_dict()

    def breakdown(self) -> list[tuple[str, AgentUsage]]:
        rows: list[tuple[str, AgentUsage]] = []
        stack = [self]
        while stack:
            node = stack.pop()
            rows.append((node.name, node.own))
            stack.extend(node.children.values())
        return sorted(rows, key=lambda r: r[0])

    def snapshot(self) -> dict[str, int | float]:
        out: dict[str, int | float] = dict(self.totals())
        if self.total.cost_usd > 0:
            out["cost_usd"] = round(self.total.cost_usd, 6)
        out["last_prompt_tokens"] = self.last_prompt_tokens
        out["last_request_s"] = float(self.last_request.get("duration_s") or 0.0)
        return out
