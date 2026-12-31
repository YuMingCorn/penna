"""Rich view builders for status, usage, history stats, context, and shell rows."""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Generic, NamedTuple, Protocol, TypeVar
from weakref import WeakKeyDictionary

from rich.console import Console, Group, RenderableType
from rich.text import Text

from penna.cli.render import (
    can_print,
    context_level,
    data_table,
    fmt_k,
    fmt_n,
    fmt_pct,
    fmt_s,
    kv_table,
    safe,
    section,
    usage_bar,
)
from penna.cli.theme import current_theme
from penna.config.primitives import mask_url_password
from penna.context.artifacts import ARTIFACT_MANIFEST_NAME, ArtifactError, ArtifactStore
from penna.context.compact import MessageTokenMemo, estimate_text, estimate_tokens
from penna.context.session import Session, list_session_layouts, sessions_dir
from penna.model.dialect import WindowFact
from penna.model.pricing import estimate_cost_usd, format_cost_usd, format_rate_per_mtok
from penna.utils.humanize import fmt_tokens_si

if TYPE_CHECKING:
    from penna.cli.commands import App
    from penna.context.compact import CompactionConfig
    from penna.runtime.agent.agent import Agent
    from penna.runtime.subagent.registry import AgentRow


class _SkillLike(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def description(self) -> str: ...


_SkillT = TypeVar("_SkillT", bound=_SkillLike)


_MESSAGE_ESTIMATES: WeakKeyDictionary[Session, MessageTokenMemo] = WeakKeyDictionary()


def _message_estimates(session: Session) -> MessageTokenMemo:
    memo = _MESSAGE_ESTIMATES.get(session)
    if memo is None:
        memo = _MESSAGE_ESTIMATES[session] = MessageTokenMemo(model_view=True)
    return memo


@lru_cache(maxsize=16)
def _system_prompt_tokens(sys_prompt: str) -> int:
    return estimate_tokens([{"role": "system", "content": sys_prompt}])


def context_estimate(agent: Agent) -> int:
    session = agent.scope.session
    est = _system_prompt_tokens(agent.system_prompt()) + _message_estimates(session).total(session.messages)
    reported = agent.scope.usage.last_prompt_tokens
    if reported:
        est = max(est, reported)
    return est


def effective_window(agent: Agent, cfg: object = None) -> int:
    return agent.window_tokens() or int(getattr(cfg, "context_tokens", 0) or 0)


def window_fact(agent: Agent) -> WindowFact | None:
    fact = getattr(agent.scope.model, "window", None)
    return fact if isinstance(fact, WindowFact) else None


def window_warnings(agent: Agent) -> list[str]:
    out: list[str] = []
    lead = window_fact(agent)
    if lead is not None and lead.warning:
        out.append(lead.warning)
    pool = agent.services.model_pool
    mine = getattr(agent.scope.model, "base", agent.scope.model)
    for name, m in pool.models.items():
        fact = getattr(m, "window", None)
        if m is not mine and isinstance(fact, WindowFact) and fact.warning:
            out.append(f"[{name}] {fact.warning}")
    return out


def single_slot_notice(agent: Agent) -> str | None:
    """One startup line when the precompute strategy runs on a server with a single slot: the background summary then
    waits for the main turn instead of running beside it. Precompute stays on."""
    if agent.config.compaction.strategy != "precompute":
        return None
    model = getattr(agent.scope.model, "base", agent.scope.model)
    if getattr(model, "max_concurrency", 0) != 1:
        return None
    return "· 這台模型伺服器只有一個 slot，背景摘要無法和主要回合同時進行（仍照設定使用 precompute 策略）。"


def _window(app: App) -> int:
    return effective_window(app.agent, app.cfg)


def _window_source(app: App, window: int) -> str:
    if not window:
        return ""
    fact = window_fact(app.agent)
    return f"{fmt_k(window)} = {fact.label}" if fact is not None else f"{fmt_k(window)} = AGENT_CONTEXT_TOKENS"


def _context_head(c: Console, cur: int, window: int, bar_width: int, comp: CompactionConfig) -> Text:
    level = context_level(cur, window, comp.clear_at, comp.summarize_at)
    head = Text()
    head.append(f"{fmt_k(cur)} / {fmt_k(window)} tokens", style="bold")
    head.append(f"  {fmt_pct(cur, window)}", style=level)
    head.append("  ")
    head.append_text(usage_bar(c, cur, window, width=bar_width, style=level))
    return head


def model_effort_levels(model: object) -> tuple[str, ...]:
    target = getattr(model, "base", model)
    fn = getattr(target, "effort_levels", None)
    return tuple(fn()) if callable(fn) else ()


def status_view(app: App, c: Console) -> list[RenderableType]:
    from penna import __version__

    agent = app.agent
    window = _window(app)
    cur = context_estimate(agent)
    client = getattr(agent.scope.model, "client", None)
    levels = model_effort_levels(agent.scope.model)
    active_effort = (getattr(app.cfg, "effort", None)
                     or getattr(getattr(agent.scope.model, "sampling", None), "effort", None))
    effort_text = (active_effort or "預設") if levels else "不支援"
    remote = getattr(agent.services, "remote", None)
    workdir_rows = (
        [("遠端目標", remote.target.display_label()), ("工作目錄", remote.cwd)]
        if remote is not None
        else [("工作目錄", str(agent.scope.workdir))]
    )
    rows = [
        ("版本", f"penna {__version__}"),
        ("模型", (agent.scope.model.name or "(未設定)") if agent.scope.model is not None else "未設定（輸入 /model 新增節點）"),
        ("推論程度", effort_text),
        ("服務位址", mask_url_password(str(client.base_url) if client else str(getattr(app.cfg, "base_url", "")))),
        ("權限模式", agent.config.mode),
        *workdir_rows,
        ("對話", f"{agent.scope.session.id}（{len(agent.scope.session.messages)} 則訊息）"),
        ("回覆語言", agent.config.language or "（未設定，用模型預設）"),
        ("工具", f"{len(agent.scope.tools.names())} 個"),
        ("專案說明檔 / Skill", f"{len(agent.services.project.instructions)} / {len(agent.services.project.skills)}"
         if agent.services.project else "0 / 0"),
        ("hook", f"{agent.services.hooks.count()} 個"),
        ("任務", f"{agent.services.tasks.open_count()} 個未完成" if agent.services.tasks else "無"),
    ]
    parts: list[RenderableType] = [kv_table(rows)]
    parts.append(section(c, "上下文", _context_head(c, cur, window, 24, agent.effective_compaction()), subtitle=_window_source(app, window)))
    fact = window_fact(agent)
    if fact is not None and fact.warning:
        parts.append(Text(fact.warning, style="yellow"))
    return [Group(*parts)]


def background_summary_label(agent: object) -> str | None:
    """狀態列上背景摘要的文字：寫的時候「背景摘要中」，寫好了「背景摘要已就緒」；沒有就不顯示。直接讀 agent.sidecar。"""
    sidecar = getattr(agent, "sidecar", None)
    if sidecar is None:
        return None
    return {"pending": "背景摘要中", "ready": "背景摘要已就緒"}.get(sidecar.state.value)


def usage_view(app: App, c: Console) -> list[RenderableType]:
    agent = app.agent
    window = _window(app)
    cur = context_estimate(agent)
    comp = agent.effective_compaction()
    usage = agent.scope.usage
    t = usage.totals()

    head = _context_head(c, cur, window, min(30, max(12, c.width - 46)), comp)
    rows = [
        ("壓縮門檻", f"背景寫摘要 ≥ {fmt_tokens_si(comp.precompute_at)}，換手 ≥ {fmt_tokens_si(comp.summarize_at)}（precompute 策略）"
                     if getattr(comp, "strategy", "sync") == "precompute" else
                     f"清除舊工具輸出 ≥ {fmt_tokens_si(comp.clear_at)}，摘要對話 ≥ {fmt_tokens_si(comp.summarize_at)}"),
        ("已壓縮", f"{usage.compactions} 次"),
    ]
    if usage.last_prompt_tokens:
        rows.append(("上次回報", f"伺服器 prompt_tokens = {fmt_n(usage.last_prompt_tokens)}（上下文估計以它為錨）"))
    out: list[RenderableType] = [section(c, "上下文", Group(head, kv_table(rows)),
                                         subtitle=_window_source(app, window))]

    lead_name = getattr(agent.lead_model, "name", "") or ""
    rate_text = format_rate_per_mtok(lead_name)
    total_cost_usd = usage.total.cost_usd
    if total_cost_usd <= 0 and lead_name and t["total_tokens"] > 0:
        est = estimate_cost_usd(lead_name, t["prompt_tokens"], t["completion_tokens"])
        if est is not None:
            total_cost_usd = est

    body = Text()
    body.append(f"{t['requests']} 次請求 · {t['turns']} 輪 · {t['calls']} 次模型呼叫 · {t['tool_calls']} 次工具\n",
                style="bold")
    body.append(f"輸入 {fmt_tokens_si(t['prompt_tokens'])} + 輸出 {fmt_tokens_si(t['completion_tokens'])} = ")
    body.append(f"{fmt_tokens_si(t['total_tokens'])} tokens", style="bold")
    if t["turns"]:
        body.append(f"   平均每輪 {fmt_tokens_si(t['prompt_tokens'] // t['turns'])} in", style="dim")
    body.append(f"\n單價：{rate_text}", style="dim")
    if total_cost_usd > 0:
        body.append(f"   估算費用 {format_cost_usd(total_cost_usd)}", style="bold")
    elif lead_name and estimate_cost_usd(lead_name, 0, 0) == 0.0:
        body.append(f"   估算費用 {format_cost_usd(0.0)}", style="dim")
    last = usage.last_request
    if last:
        dur = fmt_s(last.get("duration_s"))
        body.append(f"\n最近一次：{fmt_tokens_si(last['prompt_tokens'])} in / {fmt_tokens_si(last['completion_tokens'])} out · "
                    f"{last['turns']} 輪 · {last['stop_reason']}" + (f" · {dur}" if dur else ""))
    out.append(section(c, f"本會話（{agent.scope.name} 與其他 agent 合計）", body))

    breakdown = usage.breakdown()
    if len(breakdown) > 1:
        table_rows: list[list[str | Text]] = []
        for name, u in breakdown:
            cost_col = format_cost_usd(u.cost_usd) if u.cost_usd > 0 else "-"
            table_rows.append([name, fmt_tokens_si(u.prompt_tokens), fmt_tokens_si(u.completion_tokens),
                               fmt_tokens_si(u.prompt_tokens + u.completion_tokens), cost_col, str(u.calls), str(u.turns),
                               str(u.tool_calls)])
        total_cost = format_cost_usd(total_cost_usd) if total_cost_usd > 0 else "-"
        table_rows.append([Text(x, style="bold") for x in (
            "合計", fmt_tokens_si(t["prompt_tokens"]), fmt_tokens_si(t["completion_tokens"]), fmt_tokens_si(t["total_tokens"]),
            total_cost, str(t["calls"]), str(t["turns"]), str(t["tool_calls"]))])
        out.append(section(c, "依 agent", data_table(["agent", "輸入", "輸出", "合計", "費用", "呼叫", "輪", "工具"], table_rows)))
    return out


class LongestSession(NamedTuple):
    session: str
    requests: int


@dataclass
class HistoryStats:
    sessions: int = 0
    requests: int = 0
    turns: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    duration_s: float = 0.0
    tool_calls: int = 0
    days: Counter[str] = field(default_factory=Counter)
    tools: Counter[str] = field(default_factory=Counter)
    stops: Counter[str] = field(default_factory=Counter)
    longest: LongestSession = LongestSession("", 0)


def _session_day(stem: str) -> str | None:
    try:
        return dt.datetime.strptime(stem[:8], "%Y%m%d").date().isoformat()
    except ValueError:
        return None


def collect_stats(workdir: Path, *, workspace_key: str | None = None) -> HistoryStats:
    st = HistoryStats()
    d = sessions_dir(workdir, workspace_key=workspace_key)
    try:
        layouts = list_session_layouts(d)
    except OSError:
        return st
    for layout in layouts:
        path = layout.wal_path
        st.sessions += 1
        day, requests = _session_day(layout.session_id), 0
        try:
            with path.open("rb") as fh:
                for raw_line in fh:
                    if b'"done"' not in raw_line and b'"tool_calls"' not in raw_line:
                        continue
                    try:
                        rec = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    if rec.get("kind") == "message":
                        for call in (rec.get("message") or {}).get("tool_calls") or []:
                            st.tool_calls += 1
                            st.tools[((call or {}).get("function") or {}).get("name") or "?"] += 1
                        continue
                    e = rec.get("event") or {}
                    if rec.get("kind") != "event" or e.get("type") != "done":
                        continue
                    usage = e.get("usage") or {}
                    st.prompt_tokens += int(usage.get("prompt_tokens") or 0)
                    st.completion_tokens += int(usage.get("completion_tokens") or 0)
                    if e.get("agent", "lead") != "lead":
                        continue
                    requests += 1
                    st.turns += int(e.get("turns") or 0)
                    st.duration_s += float(e.get("duration_s") or 0.0)
                    st.stops[e.get("stop_reason") or "?"] += 1
        except OSError:
            continue
        st.requests += requests
        if day and requests:
            st.days[day] += requests
        if requests > st.longest.requests:
            st.longest = LongestSession(layout.session_id, requests)
    return st


HEAT_WEEKS = 16
_HEAT_STYLES = ("grey23", "#14532d", "#15803d", "#22c55e", "#86efac")


def _heat_level(n: int, peak: int) -> int:
    if n <= 0 or peak <= 0:
        return 0
    return min(4, 1 + (n * 4 - 1) // peak)


def activity_heatmap(c: Console, days: Counter[str], today: dt.date, weeks: int = HEAT_WEEKS) -> Text:
    cell = "■" if can_print(c, "■") else "#"
    start = today - dt.timedelta(days=today.weekday() + 7 * (weeks - 1))
    peak = max(days.values(), default=0)
    t = Text()
    month_row, last_month = [], None
    for w in range(weeks):
        day = start + dt.timedelta(days=7 * w)
        month_row.append(f"{day.month:<2}" if day.month != last_month else "  ")
        last_month = day.month
    t.append("    " + "".join(month_row).rstrip() + "  （月）\n", style="dim")
    for wd, label in enumerate(("一", "", "三", "", "五", "", "日")):
        t.append(label + "  " if label else "    ", style="dim")
        for w in range(weeks):
            day = start + dt.timedelta(days=7 * w + wd)
            if day > today:
                t.append("  ")
                continue
            t.append(cell + " ", style=_HEAT_STYLES[_heat_level(days.get(day.isoformat(), 0), peak)])
        t.append("\n")
    t.append("    少 ", style="dim")
    for s in _HEAT_STYLES:
        t.append(cell + " ", style=s)
    t.append("多", style="dim")
    return t


def stats_view(app: App, c: Console, *, today: dt.date | None = None) -> list[RenderableType]:
    ws_key = getattr(app.agent.scope.session, "workspace_key", None)
    st = collect_stats(app.agent.scope.workdir, workspace_key=ws_key)
    today = today or dt.date.today()
    if not st.sessions:
        return [section(c, "統計", Text("這個工作目錄還沒有對話存檔（~/.penna/projects/）", style="dim"))]
    total = st.prompt_tokens + st.completion_tokens
    active = len(st.days)
    streak, day = 0, today
    while st.days.get(day.isoformat()):
        streak += 1
        day -= dt.timedelta(days=1)
    rows = [
        ("對話", f"{st.sessions} 個 · {active} 天有活動 · 連續 {streak} 天"),
        ("請求", f"{st.requests} 次 · {st.turns} 輪 · {st.tool_calls} 次工具呼叫"),
        ("tokens", f"輸入 {fmt_k(st.prompt_tokens)} + 輸出 {fmt_k(st.completion_tokens)} = {fmt_k(total)}"),
    ]
    if st.requests:
        rows.append(("平均每次請求", f"{fmt_k(total // st.requests)} tokens · {fmt_s(st.duration_s / st.requests) or '-'}"))
    if st.longest.requests:
        rows.append(("最多請求的對話", f"{st.longest.session}（{st.longest.requests} 次）"))
    out: list[RenderableType] = [section(c, "總覽", kv_table(rows), subtitle="本工作目錄在 ~/.penna/projects/ 的存檔"),
                                 section(c, f"每日請求（最近 {HEAT_WEEKS} 週）", activity_heatmap(c, st.days, today))]
    if st.tools:
        top = st.tools.most_common(8)
        peak = top[0][1]
        tool_rows = [[name, fmt_n(n), Text("■" * max(1, round(n * 20 / peak)) if can_print(c, "■") else "#",
                                           style="#22c55e")] for name, n in top]
        out.append(section(c, "最常用的工具", data_table(["工具", "次數", ""], tool_rows, align="left")))
    if st.stops:
        out.append(section(c, "請求結束原因", kv_table([(k, f"{v} 次") for k, v in st.stops.most_common()])))
    return out


@dataclass(frozen=True)
class ContextPart:
    label: str
    tokens: int
    color: str


CONTEXT_CATEGORIES: tuple[str, ...] = (
    "系統提示", "系統工具", "MCP 工具", "專案說明檔與記憶", "Skill 清單", "其他系統上下文", "對話訊息",
)


def _block_part(name: str) -> str:
    if name.startswith(("專案說明檔", "記憶")):
        return "專案說明檔與記憶"
    if name.startswith("Skill 清單"):
        return "Skill 清單"
    if name.startswith("延遲載入工具目錄"):
        return "系統工具"
    if name.startswith("額外上下文"):
        return "其他系統上下文"
    return "系統提示"


def context_parts(agent: Agent) -> list[ContextPart]:
    colors = dict(zip(CONTEXT_CATEGORIES, current_theme().context_colors))
    sizes: dict[str, int] = {k: 0 for k in CONTEXT_CATEGORIES}
    for name, text in agent.system_prompt_blocks():
        sizes[_block_part(name)] += estimate_text(text)
    for schema in agent.scope.tools.schemas(include_deferred=False, hide=agent.hides_tool):
        fn = schema.get("function", schema)
        name = fn.get("name", "") if isinstance(fn, dict) else ""
        key = "MCP 工具" if str(name).startswith("mcp__") else "系統工具"
        sizes[key] += estimate_tokens([schema])
    session = agent.scope.session
    sizes["對話訊息"] = estimate_tokens(session.model_messages()) if session.messages else 0
    return [ContextPart(k, n, colors[k]) for k, n in sizes.items() if n > 0]


def _allocate(sizes: list[int], cells: int) -> list[int]:
    total = sum(sizes)
    if total <= 0 or cells <= 0:
        return [0] * len(sizes)
    exact = [s * cells / total for s in sizes]
    out = [max(1, int(x)) if s else 0 for s, x in zip(sizes, exact)]
    order = sorted(range(len(sizes)), key=lambda i: exact[i] - int(exact[i]), reverse=True)
    i = 0
    while sum(out) < cells and order:
        out[order[i % len(order)]] += 1
        i += 1
    while sum(out) > cells:
        j = max(range(len(out)), key=lambda k: out[k])
        out[j] -= 1
    return out


def fmt_tokens(n: int | None) -> str:
    return fmt_tokens_si(n)


def fmt_share(n: int, base: int) -> str:
    if base <= 0:
        return "-"
    pct = n * 100 / base
    return f"{pct:.1f}%" if round(pct, 1) < 1 else f"{round(pct)}%"


CONTEXT_TITLE = "依類別估計的 token 用量"


def context_panel(
    c: Console,
    parts: list[ContextPart],
    window: int,
    summarize_at: int,
    fact: WindowFact | None = None,
) -> RenderableType:
    t = current_theme()
    g_used = safe(c, "█")
    g_free = safe(c, "·")
    g_buf = safe(c, "░")
    g_swatch = safe(c, "■")

    used = sum(p.tokens for p in parts)
    buffer = max(0, window - summarize_at) if 0 < summarize_at < window else 0
    overflow = window > 0 and used > window
    free = max(0, window - used - buffer) if window > 0 and not overflow else 0

    body: list[RenderableType] = []
    if window > 0:
        body.append(Text.assemble(
            (f"{fmt_tokens(used)} / {fmt_tokens(window)} tokens", "bold"),
            ("  ", ""),
            (fmt_share(used, window), f"bold {context_level(used, window)}"),
        ))
    else:
        body.append(Text.assemble(
            (f"{fmt_tokens(used)} tokens", "bold"),
            ("（未知視窗上限）", "dim"),
        ))
    if fact is not None:
        body.append(Text(f"視窗 {fact.tokens:,} tokens（{fact.label}）", style="dim"))
        if fact.warning:
            body.append(Text(fact.warning, style="yellow"))
    if overflow:
        body.append(Text(f"估計用量已超出視窗上限 {fmt_tokens(used - window)} tokens", style="yellow"))

    bar_width = min(48, max(20, (c.width or 80) - 6))
    if window <= 0 or overflow:
        if not parts or used <= 0:
            n_used, n_buffer, n_free = [0] * len(parts), 0, bar_width
        else:
            n_used = _allocate([p.tokens for p in parts], bar_width)
            n_buffer, n_free = 0, 0
    else:
        n_used = [max(1, round(p.tokens * bar_width / window)) if p.tokens else 0 for p in parts]
        n_buffer = max(1, round(buffer * bar_width / window)) if buffer else 0
        if sum(n_used) + n_buffer > bar_width:
            n_buffer = min(n_buffer, max(0, bar_width - sum(n_used)))
            if sum(n_used) > bar_width:
                n_used = _allocate([p.tokens for p in parts], bar_width)
                n_buffer = 0
        n_free = max(0, bar_width - sum(n_used) - n_buffer)

    bar = Text()
    for p, n in zip(parts, n_used):
        if n > 0:
            bar.append(g_used * n, style=p.color)
    if n_free > 0:
        bar.append(g_free * n_free, style=t.rule)
    if n_buffer > 0:
        bar.append(g_buf * n_buffer, style=t.muted)
    body.append(bar)

    base = window if (window > 0 and not overflow) else used
    rows: list[list[str | Text]] = [
        [Text.assemble((g_swatch, p.color), f" {p.label}"), fmt_tokens(p.tokens), fmt_share(p.tokens, base)]
        for p in parts
    ]
    if window > 0 and not overflow:
        rows.append([Text.assemble((g_free, t.rule), " 剩餘空間"), fmt_tokens(free), fmt_share(free, window)])
        if buffer > 0:
            rows.append([Text.assemble((g_buf, t.muted), " 自動摘要保留區"), fmt_tokens(buffer), fmt_share(buffer, window)])
    body.append(data_table(["類別", "tokens", "佔比"], rows))
    return section(c, CONTEXT_TITLE, Group(*body))


UNGROUPED_SKILL_LABEL = "未分組"


@dataclass(frozen=True)
class SkillPrefixGroup(Generic[_SkillT]):
    prefix: str
    skills: tuple[_SkillT, ...]

    @property
    def label(self) -> str:
        return self.prefix or UNGROUPED_SKILL_LABEL


def skill_prefix(name: str) -> str:
    prefix, sep, _ = str(name).partition(":")
    return prefix.strip() if sep else ""


def group_skills_by_prefix(skills: Iterable[_SkillT]) -> list[SkillPrefixGroup[_SkillT]]:
    buckets: dict[str, list[_SkillT]] = {}
    for sk in skills:
        buckets.setdefault(skill_prefix(sk.name), []).append(sk)
    ordered = sorted((p for p in buckets if p), key=lambda p: (p.casefold(), p))
    if "" in buckets:
        ordered.append("")
    return [
        SkillPrefixGroup(
            prefix=prefix,
            skills=tuple(sorted(buckets[prefix], key=lambda s: (str(s.name).casefold(), str(s.name)))),
        )
        for prefix in ordered
    ]


def build_context_skill_rows(
    skills: Iterable[_SkillLike],
    *,
    show_all: bool = False,
    max_per_prefix: int = 3,
) -> tuple[list[list[str | Text]], int]:
    groups = group_skills_by_prefix(skills)
    if not groups:
        return [], 0

    limit = max(1, int(max_per_prefix))
    show_headers = (
        len(groups) > 1
        or groups[0].prefix != ""
        or (not show_all and len(groups[0].skills) > limit)
    )
    rows: list[list[str | Text]] = []
    hidden_count = 0

    for group in groups:
        count = len(group.skills)
        if show_headers:
            unit = "skill" if count == 1 else "skills"
            arrow = "▾ " if show_all else "▸ "
            rows.append([Text(f"{arrow}{group.label} ({count} {unit})", style="bold"), Text("", style="dim")])
        visible = group.skills if show_all else group.skills[:limit]
        indent = "  " if show_headers else ""
        for sk in visible:
            rows.append([f"{indent}{sk.name}", sk.description])
        if not show_all and count > limit:
            overflow = count - limit
            hidden_count += overflow
            rows.append([Text(f"{indent}... +{overflow} more", style="dim"), Text("", style="dim")])

    return rows, hidden_count


def project_shell_rows(
    jobs: Mapping[str, object],
    now: float,
    *,
    dismissed: Iterable[str] = (),
    mono_times: dict[str, tuple[float, float | None]] | None = None,
    wall_now: float | None = None,
    pause_eviction: bool = False,
) -> list[AgentRow]:
    """將 JobManager.jobs 投影為統一底部活動面板的 AgentRow（kind='shell'，long_lived=True）。"""
    import time

    from penna.runtime.subagent.registry import (
        DONE,
        DONE_VISIBLE_S,
        FAILED,
        RUNNING,
        STOPPED,
        AgentRow,
    )

    wnow = time.time() if wall_now is None else wall_now
    dismissed_set = set(dismissed)
    out: list[AgentRow] = []
    for job in sorted(jobs.values(), key=lambda j: getattr(j, "started_at", 0.0)):
        jid = str(getattr(job, "id", ""))
        if not jid:
            continue
        done = bool(getattr(job, "done", False))
        if done and jid in dismissed_set:
            continue
        started_wall = float(getattr(job, "started_at", wnow) or wnow)
        finished_wall = getattr(job, "finished_at", None)
        if mono_times is not None:
            cached = mono_times.get(jid)
            if cached is None:
                start_m = now - max(0.0, wnow - started_wall)
                fin_m = (
                    now - max(0.0, wnow - float(finished_wall))
                    if (done and finished_wall is not None)
                    else (now if done else None)
                )
                mono_times[jid] = (start_m, fin_m)
            else:
                start_m, fin_m = cached
                if done and fin_m is None:
                    fin_m = (
                        now - max(0.0, wnow - float(finished_wall))
                        if finished_wall is not None
                        else now
                    )
                    mono_times[jid] = (start_m, fin_m)
        else:
            start_m = now - max(0.0, wnow - started_wall)
            fin_m = (
                now - max(0.0, wnow - float(finished_wall))
                if (done and finished_wall is not None)
                else (now if done else None)
            )

        monitor = getattr(job, "monitor", None)
        stop_reason = str(getattr(monitor, "stop_reason", "") or "") if monitor is not None else ""
        proc = getattr(job, "proc", None)
        rc = getattr(proc, "returncode", None) if proc is not None else None
        if not done:
            status = RUNNING
        elif stop_reason:
            status = STOPPED
        elif rc == 0:
            status = DONE
        elif rc is None:
            status = STOPPED
        else:
            status = FAILED

        if not pause_eviction and status in (DONE, STOPPED, FAILED) and fin_m is not None and now > fin_m + DONE_VISIBLE_S:
            continue

        elapsed = max(0.0, (fin_m if fin_m is not None else now) - start_m)
        cmd_text = str(getattr(monitor, "description", "") if monitor is not None else getattr(job, "command", ""))
        summary = " ".join(cmd_text.split())[:80]
        if not done:
            act = f"監控中 · {summary}" if monitor is not None and summary else ("監控中" if monitor is not None else summary)
            desc = ""
        else:
            act = f"exit {rc}" if status == FAILED and rc is not None else stop_reason
            desc = summary
        out.append(AgentRow(
            id=jid,
            name=jid,
            title=(summary[:32] if monitor is not None and summary else jid),
            description=desc,
            model="",
            background=True,
            status=status,
            activity=act,
            since_wall=started_wall,
            elapsed_s=elapsed,
            prompt_tokens=0,
            completion_tokens=0,
            stoppable=not done,
            kind="monitor" if monitor is not None else "shell",
            long_lived=True,
            finished_at=fin_m,
        ))
    return out


_PENDING_ARTIFACTS_CACHE: dict[Path, tuple[tuple[int, int, int], int]] = {}


def cached_pending_artifacts(session: object | None) -> int:
    """Return pending-review artifact count cached by ``manifest.json`` stat signature."""
    if session is None:
        return 0
    use_layout = bool(getattr(session, "persist", False)) or bool(
        getattr(session, "controller_read_only", False)
    )
    artifacts_dir: Path | None
    if use_layout:
        layout = getattr(session, "layout", None)
        raw_dir = getattr(layout, "artifacts_dir", None) if layout is not None else None
        artifacts_dir = raw_dir if isinstance(raw_dir, Path) else None
    else:
        ephemeral = getattr(session, "ephemeral_root", None)
        artifacts_dir = (ephemeral / "artifacts") if isinstance(ephemeral, Path) else None
    if artifacts_dir is None:
        return 0
    manifest_path = artifacts_dir / ARTIFACT_MANIFEST_NAME
    try:
        st = manifest_path.stat()
    except OSError:
        _PENDING_ARTIFACTS_CACHE.pop(manifest_path, None)
        return 0
    stat_sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    cached = _PENDING_ARTIFACTS_CACHE.get(manifest_path)
    if cached is not None and cached[0] == stat_sig:
        return cached[1]
    try:
        count = ArtifactStore(artifacts_dir).pending_review_count()
    except (OSError, ArtifactError):
        count = 0
    if len(_PENDING_ARTIFACTS_CACHE) >= 32:
        _PENDING_ARTIFACTS_CACHE.clear()
    _PENDING_ARTIFACTS_CACHE[manifest_path] = (stat_sig, count)
    return count
