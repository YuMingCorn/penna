"""Zero-dependency pure-Python SVG chart generator for benchmark summary.json.

Usage:
  uv run python benchmarks/render_charts.py <path/to/summary.json>
  uv run python benchmarks/render_charts.py <path/to/summary.json> -o chart.svg
"""

from __future__ import annotations

import argparse
import html
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from benchmarks.core.registry import axis_label as _registry_axis_label  # noqa: E402
from benchmarks.core.registry import harness_color as _registry_harness_color  # noqa: E402

# Light-theme SaaS palette (colorblind-safe)
BG_CANVAS = "#F8FAFC"
BG_CARD = "#FFFFFF"
BORDER = "#E2E8F0"
GRID = "#E2E8F0"
TEXT_PRIMARY = "#0F172A"
TEXT_SECONDARY = "#475569"
TEXT_MUTED = "#64748B"

HARNESS_COLORS: dict[str, str] = {
    "raw": "#64748B",                  # slate
    "minimal": "#3B82F6",              # blue
    "penna": "#10B981",                # emerald
    "penna_no_memory": "#EF4444",      # rose
    "penna_no_compact": "#F97316",     # orange
    "penna_compact_stress": "#8B5CF6", # violet
    "penna_no_guard": "#EC4899",       # pink
    "penna_no_subagent": "#06B6D4",    # cyan
    "penna_eager_tools": "#14B8A6",    # teal
    "mcode": "#F59E0B",                # amber
}
FALLBACK_COLORS: tuple[str, ...] = ("#8B5CF6", "#06B6D4", "#EC4899", "#84CC16")

COLOR_BOTH_PASS = "#10B981"   # emerald
COLOR_TARGET_WIN = "#3B82F6"  # blue
COLOR_REGRESSION = "#EF4444"  # rose
COLOR_BOTH_FAIL = "#CBD5E1"   # light slate
COLOR_PARETO_STROKE = "#059669"

FONT_FAMILY = "Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"

AXIS_LABELS: dict[str, str] = {
    "aa_livecodebench": "LiveCodeBench",
    "aa_aime25": "AIME 2025",
    "aa_ifbench": "IFBench",
    "aa_scicode": "SciCode",
    "aa_gpqa": "GPQA Diamond",
    "aa_gpqa_diamond": "GPQA-D",
    "aa_hle": "HLE",
    "coding": "Coding",
    "data_analysis": "Data Analysis",
    "retrieval": "Retrieval",
    "security": "Security (IPI)",
    "tool_reliability": "Tool Reliability",
    "debugging": "Debugging",
    "refactoring": "Refactoring",
    "cli": "CLI",
    "compaction_retention": "Compaction Retention",
    "memory_cross_session": "Cross-Session Memory",
    "open_memory_locomo": "LoCoMo (Open Memory)",
    "subagent_collab": "Subagent Collab",
    "edit_protocol": "Edit Protocol",
    "tool_scaling": "Tool Scaling (100-MCP)",
    "compaction_probes": "Compaction Probes",
    "open_livecodebench": "LiveCodeBench v6",
    "open_bfcl_v4_memory": "BFCL v4 Memory",
    "open_bfcl_v4_irr": "BFCL v4 Irrelevance",
    "open_tau_bench": "tau-bench (DB State)",
    "open_canitedit": "CanItEdit",
    "open_refactorbench": "RefactorBench",
    "security_agentdojo": "AgentDojo Security",
    "security_ipi": "Indirect Prompt Injection",
}


def _esc(value: object) -> str:
    return html.escape(str(value), quote=True)


def _as_mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _as_list(value: object) -> list[object]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return list(value)
    return []


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


def _as_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(int(value))
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


def _harness_color(name: str, idx: int = 0) -> str:
    low = name.lower()
    if low in HARNESS_COLORS:
        return HARNESS_COLORS[low]
    resolved = _registry_harness_color(name)
    if resolved:
        return resolved
    return FALLBACK_COLORS[idx % len(FALLBACK_COLORS)]


def _axis_label(axis: str) -> str:
    if axis in AXIS_LABELS:
        return AXIS_LABELS[axis]
    return _registry_axis_label(axis)


def _fmt_tokens(val: float) -> str:
    if val >= 1_000_000:
        return f"{val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"{val / 1_000:.1f}k"
    return f"{val:.0f}"


def _fmt_usd(val: float) -> str:
    if val >= 1.0:
        return f"${val:.2f}"
    if val >= 0.01:
        return f"${val:.3f}"
    return f"${val:.4f}"


def _parse_pct(value: object) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, min(100.0, float(value)))
    if isinstance(value, str):
        try:
            return max(0.0, min(100.0, float(value.strip().rstrip("%"))))
        except ValueError:
            return 0.0
    return 0.0


def _fmt_p(p_val: object) -> str:
    if not isinstance(p_val, (int, float)) or isinstance(p_val, bool):
        return "p=N/A"
    if p_val < 0.0001:
        return "p<0.0001"
    return f"p={p_val:.4f}"


def _card(x: int, y: int, w: int, h: int, title: str, subtitle: str = "") -> list[str]:
    parts = [
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="12" fill="{BG_CARD}" stroke="{BORDER}" stroke-width="1"/>',
        f'<text x="{x + 20}" y="{y + 28}" font-family="{FONT_FAMILY}" font-size="14" font-weight="700" fill="{TEXT_PRIMARY}">{_esc(title)}</text>',
    ]
    if subtitle:
        parts.append(
            f'<text x="{x + 20}" y="{y + 45}" font-family="{FONT_FAMILY}" font-size="11" fill="{TEXT_MUTED}">{_esc(subtitle)}</text>'
        )
    return parts


def _render_header(summary: Mapping[str, object]) -> list[str]:
    meta = _as_mapping(summary.get("meta"))
    harnesses_map = _as_mapping(summary.get("harnesses"))
    model = str(meta.get("model") or "unknown-model")
    track = str(meta.get("track") or "workspace")
    profile = meta.get("profile")
    tier = meta.get("tier")
    track_label = f"{track}"
    if profile:
        track_label += f" / {profile}"
    elif tier is not None:
        track_label += f" / tier {tier}"

    task_count = len(_as_list(meta.get("task_ids")))
    if task_count == 0 and harnesses_map:
        first_h = _as_mapping(next(iter(harnesses_map.values())))
        task_count = _as_int(first_h.get("total"), 0)

    sampling = _as_mapping(meta.get("sampling_params"))
    if sampling:
        sampling_str = ", ".join(f"{k}={v}" for k, v in sorted(sampling.items()))
    else:
        sampling_str = "endpoint defaults"

    timeout_s = meta.get("timeout_s")
    if isinstance(timeout_s, (int, float)) and not isinstance(timeout_s, bool):
        timeout_str = f"{timeout_s:.0f}s"
    else:
        timeout_str = str(timeout_s or "N/A")
    web_disabled = meta.get("web_disabled", True)
    ts = str(meta.get("timestamp_utc") or "")
    git_sha = str(meta.get("git_sha") or "")
    right_tag = " · ".join(p for p in (git_sha, ts) if p)

    parts = [
        f'<rect x="24" y="16" width="1152" height="72" rx="12" fill="{BG_CARD}" stroke="{BORDER}" stroke-width="1"/>',
        f'<text x="44" y="45" font-family="{FONT_FAMILY}" font-size="20" font-weight="700" fill="{TEXT_PRIMARY}">Harness Benchmark Scorecard</text>',
        (
            f'<text x="44" y="68" font-family="{FONT_FAMILY}" font-size="12" fill="{TEXT_SECONDARY}">'
            f'Model: <tspan font-weight="600" fill="{TEXT_PRIMARY}">{_esc(model)}</tspan>'
            f'  ·  Track: <tspan font-weight="600" fill="{TEXT_PRIMARY}">{_esc(track_label)}</tspan>'
            f'  ·  Tasks: <tspan font-weight="600" fill="{TEXT_PRIMARY}">{task_count}</tspan>'
            f'  ·  Sampling: {_esc(sampling_str)}'
            f'  ·  Timeout: {_esc(timeout_str)}'
            f'  ·  web_disabled={_esc(web_disabled)}'
            "</text>"
        ),
    ]
    if right_tag:
        parts.append(
            f'<text x="1156" y="44" text-anchor="end" font-family="{FONT_FAMILY}" font-size="11" font-weight="600" fill="{TEXT_MUTED}">{_esc(right_tag)}</text>'
        )
    return parts


def _render_panel_pass_at_1(
    summary: Mapping[str, object],
    harnesses: list[str],
    x: int,
    y: int,
    w: int,
    h: int,
) -> list[str]:
    raw_fb = summary.get("first_baseline")
    first_baseline = str(raw_fb) if raw_fb else (harnesses[0] if harnesses else None)
    sub = f"Harness Lift (Δpp) vs baseline: {first_baseline}" if first_baseline else "Overall accuracy per harness"
    parts = _card(x, y, w, h, "Overall Pass@1 (%) & Harness Lift", sub)

    if not harnesses:
        parts.append(
            f'<text x="{x + w / 2}" y="{y + h / 2}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="13" fill="{TEXT_MUTED}">No harness results</text>'
        )
        return parts

    chart_x = x + 48
    chart_y = y + 78
    chart_w = w - 72
    chart_h = h - 122
    base_y = chart_y + chart_h

    for tick in (0, 25, 50, 75, 100):
        ty = base_y - (tick / 100.0) * chart_h
        parts.append(f'<line x1="{chart_x}" y1="{ty:.1f}" x2="{chart_x + chart_w}" y2="{ty:.1f}" stroke="{GRID}" stroke-width="1"/>')
        parts.append(
            f'<text x="{chart_x - 8}" y="{ty + 4:.1f}" text-anchor="end" font-family="{FONT_FAMILY}" font-size="10" fill="{TEXT_MUTED}">{tick}%</text>'
        )

    n = len(harnesses)
    slot_w = chart_w / n
    bar_w = min(76.0, slot_w * 0.56)
    h_map = _as_mapping(summary.get("harnesses"))

    for i, name in enumerate(harnesses):
        s = _as_mapping(h_map.get(name))
        pct = _parse_pct(s.get("pass_rate_pct", s.get("pass_rate", 0.0)))
        passed = _as_int(s.get("passed"), 0)
        total = _as_int(s.get("total"), 0)
        color = _harness_color(name, i)

        cx = chart_x + slot_w * (i + 0.5)
        bx = cx - bar_w / 2.0
        bh = (pct / 100.0) * chart_h
        by = base_y - bh

        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(bh, 1.5):.1f}" rx="4" fill="{color}"/>'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{by - 6:.1f}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="12" font-weight="700" fill="{TEXT_PRIMARY}">{pct:.1f}%</text>'
        )

        # Lift badge
        lift = s.get("lift_pp_vs_first_baseline")
        if name == first_baseline:
            badge_text = "baseline"
            badge_bg = "#F1F5F9"
            badge_fg = TEXT_MUTED
        elif isinstance(lift, (int, float)) and not isinstance(lift, bool):
            badge_text = f"{lift:+.1f} pp"
            if lift > 0:
                badge_bg = "#DCFCE7"
                badge_fg = "#166534"
            elif lift < 0:
                badge_bg = "#FEE2E2"
                badge_fg = "#991B1B"
            else:
                badge_bg = "#F1F5F9"
                badge_fg = TEXT_MUTED
        else:
            badge_text = "N/A"
            badge_bg = "#F1F5F9"
            badge_fg = TEXT_MUTED

        pill_w = max(52.0, len(badge_text) * 6.4 + 12)
        pill_x = cx - pill_w / 2.0
        pill_y = max(y + 52.0, by - 40.0)
        parts.append(f'<rect x="{pill_x:.1f}" y="{pill_y:.1f}" width="{pill_w:.1f}" height="18" rx="9" fill="{badge_bg}"/>')
        parts.append(
            f'<text x="{cx:.1f}" y="{pill_y + 12.5:.1f}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="10" font-weight="600" fill="{badge_fg}">{_esc(badge_text)}</text>'
        )

        # X label + passed/total
        parts.append(
            f'<text x="{cx:.1f}" y="{base_y + 18:.1f}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="12" font-weight="600" fill="{TEXT_PRIMARY}">{_esc(name)}</text>'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{base_y + 32:.1f}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="10" fill="{TEXT_MUTED}">{passed}/{total}</text>'
        )

    return parts


def _render_panel_by_axis(
    summary: Mapping[str, object],
    harnesses: list[str],
    x: int,
    y: int,
    w: int,
    h: int,
) -> list[str]:
    by_axis = _as_mapping(summary.get("by_axis"))
    axes = list(by_axis.keys())
    parts = _card(x, y, w, h, "Per-Axis Pass@1 (%)", "Grouped accuracy across benchmark axes")

    if not axes or not harnesses:
        parts.append(
            f'<text x="{x + w / 2}" y="{y + h / 2}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="13" fill="{TEXT_MUTED}">No per-axis breakdown</text>'
        )
        return parts

    # Compact legend top-right of card
    lx = float(x + w - 20)
    for i in range(len(harnesses) - 1, -1, -1):
        name = harnesses[i]
        color = _harness_color(name, i)
        label_w = len(name) * 6.5 + 18
        lx -= label_w
        parts.append(f'<rect x="{lx:.1f}" y="{y + 19}" width="10" height="10" rx="2" fill="{color}"/>')
        parts.append(
            f'<text x="{lx + 14:.1f}" y="{y + 28}" font-family="{FONT_FAMILY}" font-size="11" fill="{TEXT_SECONDARY}">{_esc(name)}</text>'
        )
        lx -= 8

    chart_x = x + 48
    chart_y = y + 72
    chart_w = w - 72
    chart_h = h - 118
    base_y = chart_y + chart_h

    for tick in (0, 25, 50, 75, 100):
        ty = base_y - (tick / 100.0) * chart_h
        parts.append(f'<line x1="{chart_x}" y1="{ty:.1f}" x2="{chart_x + chart_w}" y2="{ty:.1f}" stroke="{GRID}" stroke-width="1"/>')
        parts.append(
            f'<text x="{chart_x - 8}" y="{ty + 4:.1f}" text-anchor="end" font-family="{FONT_FAMILY}" font-size="10" fill="{TEXT_MUTED}">{tick}%</text>'
        )

    n_axes = len(axes)
    n_h = len(harnesses)
    group_w = chart_w / n_axes
    inner_w = group_w * 0.72
    bar_gap = 3.0 if n_h > 1 else 0.0
    bar_w = max(8.0, (inner_w - bar_gap * (n_h - 1)) / n_h)

    for ai, axis in enumerate(axes):
        info = _as_mapping(by_axis.get(axis))
        ah_map = _as_mapping(info.get("harnesses"))
        tcount = _as_int(info.get("task_count"), 0)
        gx = chart_x + group_w * ai
        gcx = gx + group_w / 2.0
        total_bars_w = n_h * bar_w + (n_h - 1) * bar_gap
        start_x = gcx - total_bars_w / 2.0

        for hi, name in enumerate(harnesses):
            ah = _as_mapping(ah_map.get(name))
            pct = _parse_pct(ah.get("pass_rate", 0.0))
            ah_total = _as_int(ah.get("total"), 0)
            if "pass_rate" not in ah and ah_total > 0:
                pct = 100.0 * float(_as_int(ah.get("passed"), 0)) / float(ah_total)
            bh = (pct / 100.0) * chart_h
            bx = start_x + hi * (bar_w + bar_gap)
            by = base_y - bh
            color = _harness_color(name, hi)
            parts.append(
                f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{max(bh, 1.5):.1f}" rx="3" fill="{color}"/>'
            )
            if bar_w >= 18:
                parts.append(
                    f'<text x="{bx + bar_w / 2:.1f}" y="{by - 4:.1f}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="9" font-weight="600" fill="{TEXT_SECONDARY}">{pct:.0f}</text>'
                )

        parts.append(
            f'<text x="{gcx:.1f}" y="{base_y + 18:.1f}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="11" font-weight="600" fill="{TEXT_PRIMARY}">{_esc(_axis_label(axis))}</text>'
        )
        parts.append(
            f'<text x="{gcx:.1f}" y="{base_y + 32:.1f}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="10" fill="{TEXT_MUTED}">n={tcount}</text>'
        )

    return parts


def _render_panel_paired(
    summary: Mapping[str, object],
    x: int,
    y: int,
    w: int,
    h: int,
) -> list[str]:
    pairs = [_as_mapping(item) for item in _as_list(summary.get("paired_comparisons"))]
    parts = _card(x, y, w, h, "Paired Win / Loss / Tie & Regressions", "Exact two-sided McNemar significance test")

    if not pairs:
        parts.append(
            f'<text x="{x + w / 2}" y="{y + h / 2}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="13" fill="{TEXT_MUTED}">Requires at least 2 harnesses</text>'
        )
        return parts

    label_x = x + 20
    bar_x = x + 150
    bar_w = w - 292
    stat_x = bar_x + bar_w + 14

    top_y = y + 72
    avail_h = h - 118
    row_step = min(56.0, avail_h / max(len(pairs), 1))
    bar_h = min(28.0, row_step * 0.56)

    for i, p in enumerate(pairs):
        ry = top_y + i * row_step
        base = str(p.get("baseline") or "base")
        targ = str(p.get("target") or "target")
        both_pass = _as_int(p.get("both_pass"), 0)
        wins = _as_int(p.get("target_only_pass"), 0)
        regs = _as_int(p.get("baseline_only_pass"), 0)
        both_fail = _as_int(p.get("both_fail"), 0)
        total = max(both_pass + wins + regs + both_fail, 1)
        lift = _as_float(p.get("lift_pp"), 0.0)
        p_txt = _fmt_p(p.get("mcnemar_p"))

        parts.append(
            f'<text x="{label_x}" y="{ry + bar_h / 2 + 4:.1f}" font-family="{FONT_FAMILY}" font-size="11.5" font-weight="600" fill="{TEXT_PRIMARY}">{_esc(base)} → {_esc(targ)}</text>'
        )

        # Stacked segments
        cur_x = float(bar_x)
        segments = [
            (both_pass, COLOR_BOTH_PASS, "#FFFFFF"),
            (wins, COLOR_TARGET_WIN, "#FFFFFF"),
            (regs, COLOR_REGRESSION, "#FFFFFF"),
            (both_fail, COLOR_BOTH_FAIL, TEXT_PRIMARY),
        ]
        for count, color, txt_color in segments:
            if count <= 0:
                continue
            seg_w = (count / total) * bar_w
            parts.append(
                f'<rect x="{cur_x:.1f}" y="{ry:.1f}" width="{seg_w:.1f}" height="{bar_h:.1f}" fill="{color}"/>'
            )
            if seg_w >= 18:
                parts.append(
                    f'<text x="{cur_x + seg_w / 2:.1f}" y="{ry + bar_h / 2 + 4:.1f}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="10.5" font-weight="700" fill="{txt_color}">{count}</text>'
                )
            cur_x += seg_w

        parts.append(
            f'<rect x="{bar_x}" y="{ry:.1f}" width="{bar_w}" height="{bar_h:.1f}" fill="none" stroke="{BORDER}" stroke-width="1"/>'
        )

        lift_color = "#166534" if lift > 0 else ("#991B1B" if lift < 0 else TEXT_MUTED)
        parts.append(
            f'<text x="{stat_x}" y="{ry + bar_h / 2 - 1:.1f}" font-family="{FONT_FAMILY}" font-size="11" font-weight="700" fill="{lift_color}">{lift:+.1f} pp</text>'
        )
        parts.append(
            f'<text x="{stat_x}" y="{ry + bar_h / 2 + 12:.1f}" font-family="{FONT_FAMILY}" font-size="10" fill="{TEXT_MUTED}">{_esc(p_txt)}</text>'
        )

    # Legend at bottom
    legend_items = [
        ("Both Pass", COLOR_BOTH_PASS),
        ("Target Only (Win)", COLOR_TARGET_WIN),
        ("Baseline Only (Reg)", COLOR_REGRESSION),
        ("Both Fail", COLOR_BOTH_FAIL),
    ]
    ly = y + h - 22
    lx = float(x + 20)
    for label, color in legend_items:
        parts.append(f'<rect x="{lx:.1f}" y="{ly - 9}" width="10" height="10" rx="2" fill="{color}"/>')
        parts.append(
            f'<text x="{lx + 14:.1f}" y="{ly}" font-family="{FONT_FAMILY}" font-size="10.5" fill="{TEXT_SECONDARY}">{_esc(label)}</text>'
        )
        lx += len(label) * 6.0 + 30

    return parts


def _aggregate_failure_taxonomy(
    harnesses_map: Mapping[str, object],
    harnesses: list[str],
) -> list[tuple[str, int]]:
    totals: dict[str, int] = {}
    for name in harnesses:
        s = _as_mapping(harnesses_map.get(name))
        tax = _as_mapping(s.get("failure_taxonomy"))
        for cat, cnt_raw in tax.items():
            cnt = _as_int(cnt_raw, 0)
            if cnt > 0:
                totals[str(cat)] = totals.get(str(cat), 0) + cnt
    return sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))


def _render_panel_efficiency(
    summary: Mapping[str, object],
    harnesses: list[str],
    x: int,
    y: int,
    w: int,
    h: int,
) -> list[str]:
    h_map = _as_mapping(summary.get("harnesses"))
    pareto_set = {str(item) for item in _as_list(summary.get("pareto_frontier"))}

    cost_vals = [
        float(val)
        for name in harnesses
        if isinstance(
            (val := _as_mapping(h_map.get(name)).get("cost_per_solved_usd")),
            (int, float),
        )
        and not isinstance(val, bool)
        and float(val) >= 0.0
    ]
    use_usd = len(cost_vals) > 0

    title = (
        "Efficiency: Cost per Solved Task (USD)"
        if use_usd
        else "Efficiency: Tokens per Solved Task"
    )
    subtitle_parts = ["Lower is better · includes KV Cache Hit % & Mean Latency"]
    if pareto_set:
        subtitle_parts.append("Pareto frontier highlighted")
    parts = _card(x, y, w, h, title, " · ".join(subtitle_parts))

    if not harnesses:
        parts.append(
            f'<text x="{x + w / 2}" y="{y + h / 2}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="13" fill="{TEXT_MUTED}">No harness results</text>'
        )
        return parts

    if use_usd:
        max_metric = max(cost_vals) if cost_vals else 1.0
    else:
        tps_vals = [
            float(val)
            for name in harnesses
            if isinstance(
                (val := _as_mapping(h_map.get(name)).get("tokens_per_solved_task")),
                (int, float),
            )
            and not isinstance(val, bool)
        ]
        max_metric = max(tps_vals) if tps_vals else 1.0
    scale_max = max_metric * 1.12 if max_metric > 0 else 1.0

    failure_counts = _aggregate_failure_taxonomy(h_map, harnesses)
    footer_reserve = 30 if failure_counts else 0

    label_x = x + 20
    bar_x = x + 124
    bar_w = w - 296
    stat_x = bar_x + bar_w + 12

    top_y = y + 70
    avail_h = h - 94 - footer_reserve
    row_step = min(50.0, avail_h / max(len(harnesses), 1))
    bar_h = min(22.0, row_step * 0.48)

    for i, name in enumerate(harnesses):
        s = _as_mapping(h_map.get(name))
        ry = top_y + i * row_step
        color = _harness_color(name, i)
        is_pareto = name in pareto_set
        kv_pct = _as_float(s.get("kv_cache_hit_pct"), 0.0)
        mean_lat = _as_float(s.get("mean_latency_s"), 0.0)

        parts.append(
            f'<text x="{label_x}" y="{ry + bar_h / 2 + 4:.1f}" font-family="{FONT_FAMILY}" font-size="11.5" font-weight="600" fill="{TEXT_PRIMARY}">{_esc(name)}</text>'
        )
        if is_pareto:
            pill_x = label_x
            pill_y = ry + bar_h / 2 + 8.0
            parts.append(
                f'<rect x="{pill_x}" y="{pill_y:.1f}" width="44" height="13" rx="6.5" fill="#DCFCE7" stroke="{COLOR_PARETO_STROKE}" stroke-width="0.8"/>'
            )
            parts.append(
                f'<text x="{pill_x + 22}" y="{pill_y + 9.5:.1f}" text-anchor="middle" font-family="{FONT_FAMILY}" font-size="8.5" font-weight="700" fill="#166534">Pareto</text>'
            )

        # Track background
        parts.append(
            f'<rect x="{bar_x}" y="{ry:.1f}" width="{bar_w}" height="{bar_h:.1f}" rx="4" fill="#F1F5F9"/>'
        )
        metric_val = (
            s.get("cost_per_solved_usd")
            if use_usd
            else s.get("tokens_per_solved_task")
        )
        if (
            isinstance(metric_val, (int, float))
            and not isinstance(metric_val, bool)
            and float(metric_val) >= 0.0
        ):
            fw = max(2.0, (float(metric_val) / scale_max) * bar_w) if scale_max > 0 else 2.0
            stroke_attr = (
                f' stroke="{COLOR_PARETO_STROKE}" stroke-width="2"'
                if is_pareto
                else ""
            )
            parts.append(
                f'<rect x="{bar_x}" y="{ry:.1f}" width="{fw:.1f}" height="{bar_h:.1f}" rx="4" fill="{color}"{stroke_attr}/>'
            )
            metric_label = (
                f"{_fmt_usd(float(metric_val))}/solved"
                if use_usd
                else f"{_fmt_tokens(float(metric_val))} tok/solved"
            )
        else:
            metric_label = "N/A (0 solved)"

        parts.append(
            f'<text x="{stat_x}" y="{ry + bar_h / 2 - 1:.1f}" font-family="{FONT_FAMILY}" font-size="11" font-weight="700" fill="{TEXT_PRIMARY}">{_esc(metric_label)}</text>'
        )
        parts.append(
            f'<text x="{stat_x}" y="{ry + bar_h / 2 + 12:.1f}" font-family="{FONT_FAMILY}" font-size="10" fill="{TEXT_MUTED}">KV {kv_pct:.1f}% · Lat {mean_lat:.1f}s</text>'
        )

    if failure_counts:
        top_str = " · ".join(f"{cat}={cnt}" for cat, cnt in failure_counts[:4])
        note_text = f"Failure Taxonomy: {top_str}"
        if len(note_text) > 78:
            note_text = note_text[:75] + "..."
        fy = y + h - 26
        parts.append(
            f'<rect x="{x + 18}" y="{fy}" width="{w - 36}" height="18" rx="6" fill="#FEF2F2" stroke="#FECACA" stroke-width="0.8"/>'
        )
        parts.append(
            f'<text x="{x + 26}" y="{fy + 12.5}" font-family="{FONT_FAMILY}" font-size="9.5" font-weight="600" fill="#991B1B">{_esc(note_text)}</text>'
        )

    return parts


def render_chart_svg(summary: Mapping[str, object]) -> str:
    """Render a self-contained 1200x760 SVG comparison chart from a benchmark summary dict."""
    meta = _as_mapping(summary.get("meta"))
    h_map = _as_mapping(summary.get("harnesses"))
    raw_harnesses = _as_list(meta.get("harnesses"))
    harnesses = [str(item) for item in raw_harnesses if item] if raw_harnesses else [str(k) for k in h_map.keys()]
    if not harnesses and h_map:
        harnesses = [str(k) for k in h_map.keys()]

    parts: list[str] = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 760" width="1200" height="760" role="img" aria-label="Harness Benchmark Scorecard">',
        f'<rect x="0" y="0" width="1200" height="760" fill="{BG_CANVAS}"/>',
    ]
    parts.extend(_render_header(summary))
    parts.extend(_render_panel_pass_at_1(summary, harnesses, 24, 104, 564, 308))
    parts.extend(_render_panel_by_axis(summary, harnesses, 612, 104, 564, 308))
    parts.extend(_render_panel_paired(summary, 24, 432, 564, 304))
    parts.extend(_render_panel_efficiency(summary, harnesses, 612, 432, 564, 304))
    parts.append("</svg>\n")
    return "\n".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render a benchmark summary.json into a clean SVG chart.")
    parser.add_argument("summary_path", help="Path to summary.json")
    parser.add_argument("-o", "--output", default="", help="Output SVG path (defaults to chart.svg alongside summary.json)")
    args = parser.parse_args(argv)

    summary_path = Path(args.summary_path)
    if not summary_path.is_file():
        print(f"Error: summary file not found: {summary_path}", file=sys.stderr)
        return 1

    loaded = json.loads(summary_path.read_text(encoding="utf-8"))
    if not isinstance(loaded, Mapping):
        print(f"Error: summary JSON root must be an object: {summary_path}", file=sys.stderr)
        return 1
    out_path = Path(args.output) if args.output else (summary_path.parent / "chart.svg")
    out_path.write_text(render_chart_svg(loaded), encoding="utf-8")
    print(f"Chart written to: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
