"""token 用量帳本（給 /usage 與 /status）。

伺服器只在串流結束時回報一次 usage，所以累計要自己存。
同一本帳本由 lead、子 agent、團隊成員共用（AgentContext.usage 指向同一個物件），
這樣 /usage 看到的才是「整個會話」的用量，而不只是 lead 自己的。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class AgentUsage:
    calls: int = 0            # 模型呼叫次數
    prompt_tokens: int = 0
    completion_tokens: int = 0
    requests: int = 0         # 使用者請求（一次 query()）
    turns: int = 0            # 模型輪數
    tool_calls: int = 0


@dataclass
class UsageLedger:
    by_agent: dict[str, AgentUsage] = field(default_factory=dict)
    last_request: dict = field(default_factory=dict)   # 最近一次 Done 的 usage 與 stop_reason
    last_prompt_tokens: int = 0                        # 最近一次伺服器回報的 prompt_tokens
    compactions: int = 0

    def agent(self, name: str) -> AgentUsage:
        u = self.by_agent.get(name)
        if u is None:
            u = self.by_agent[name] = AgentUsage()
        return u

    def call(self, agent: str, prompt_tokens: int, completion_tokens: int) -> None:
        u = self.agent(agent)
        u.calls += 1
        u.prompt_tokens += prompt_tokens or 0
        u.completion_tokens += completion_tokens or 0
        if prompt_tokens:
            self.last_prompt_tokens = prompt_tokens

    def tools(self, agent: str, n: int) -> None:
        self.agent(agent).tool_calls += n

    def request(self, agent: str, usage: dict, turns: int, stop_reason: str) -> None:
        u = self.agent(agent)
        u.requests += 1
        u.turns += turns
        self.last_request = {
            "agent": agent,
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            "last_prompt_tokens": usage.get("last_prompt_tokens", 0),
            "turns": turns,
            "stop_reason": stop_reason,
        }

    def compaction(self) -> None:
        self.compactions += 1

    def reset(self) -> None:
        """換了一段新對話（/new、/clear）時清掉累計。"""
        self.by_agent.clear()
        self.last_request = {}
        self.last_prompt_tokens = 0
        self.compactions = 0

    def totals(self) -> dict:
        out = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "requests": 0, "turns": 0, "tool_calls": 0}
        for u in self.by_agent.values():
            out["calls"] += u.calls
            out["prompt_tokens"] += u.prompt_tokens
            out["completion_tokens"] += u.completion_tokens
            out["requests"] += u.requests
            out["turns"] += u.turns
            out["tool_calls"] += u.tool_calls
        out["total_tokens"] = out["prompt_tokens"] + out["completion_tokens"]
        return out
