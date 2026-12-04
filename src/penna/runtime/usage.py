"""token 用量帳本（給 /usage 與 /status）。

伺服器只在串流結束時回報一次 usage，所以累計要自己存。
同一本帳本由 lead、子 agent、團隊成員共用（AgentContext.usage 指向同一個物件），
這樣 /usage 看到的才是「整個會話」的用量，而不只是 lead 自己的。
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class AgentUsage:
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0   # prompt_tokens 裡伺服器從 KV cache 讀到的部分（沒回報就是 0）
    requests: int = 0
    turns: int = 0
    tool_calls: int = 0


@dataclass
class UsageLedger:
    by_agent: dict[str, AgentUsage] = field(default_factory=dict)
    last_request: dict = field(default_factory=dict)
    last_turn: dict = field(default_factory=dict)
    last_prompt_tokens: int = 0
    compactions: int = 0
    truncation_warned: set[str] = field(default_factory=set)   # 已提醒過「疑似被引擎截斷」的節點（每個節點每個會話一次）

    def agent(self, name: str) -> AgentUsage:
        u = self.by_agent.get(name)
        if u is None:
            u = self.by_agent[name] = AgentUsage()
        return u

    def call(self, agent: str, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0) -> None:
        u = self.agent(agent)
        u.calls += 1
        u.prompt_tokens += prompt_tokens or 0
        u.completion_tokens += completion_tokens or 0
        u.cached_tokens += cached_tokens or 0
        if prompt_tokens:
            self.last_prompt_tokens = prompt_tokens

    def tools(self, agent: str, n: int) -> None:
        self.agent(agent).tool_calls += n

    def turn(self, agent: str, usage: dict, *, turns: int, tool_calls: int, duration_s: float,
             stop_reason: str) -> None:
        """一輪結束時記錄該輪的 token 與耗時（usage 是該輪的增量，不是累計）。"""
        self.last_turn = {
            "agent": agent,
            "turn": turns - 1,
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
            "tool_calls": tool_calls,
            "duration_s": duration_s,
            "stop_reason": stop_reason,
        }

    def request(self, agent: str, usage: dict, turns: int, stop_reason: str, *,
                duration_s: float = 0.0) -> None:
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
            "duration_s": duration_s,
        }

    def compaction(self) -> None:
        self.compactions += 1

    def reset(self) -> None:
        """換了一段新對話（/new、/clear）時清掉累計。"""
        self.by_agent.clear()
        self.last_request = {}
        self.last_turn = {}
        self.last_prompt_tokens = 0
        self.compactions = 0

    def totals(self) -> dict:
        out = {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0, "requests": 0, "turns": 0,
               "tool_calls": 0}
        for u in self.by_agent.values():
            out["calls"] += u.calls
            out["prompt_tokens"] += u.prompt_tokens
            out["completion_tokens"] += u.completion_tokens
            out["cached_tokens"] += u.cached_tokens
            out["requests"] += u.requests
            out["turns"] += u.turns
            out["tool_calls"] += u.tool_calls
        out["total_tokens"] = out["prompt_tokens"] + out["completion_tokens"]
        return out

    def snapshot(self) -> dict:
        """回傳純資料的即時用量快照（給狀態列與 UI 使用，不依賴 Rich）。

        同一本帳本由 lead、子 agent、團隊成員共用（AgentContext.usage 指向同一個物件），
        因此快照反映的是整個會話跨 agent 的合計。
        """
        out = self.totals()
        out["last_turn"] = dict(self.last_turn)
        out["last_prompt_tokens"] = self.last_prompt_tokens
        return out
