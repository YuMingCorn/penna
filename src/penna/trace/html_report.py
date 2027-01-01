"""Self-contained static HTML projection renderer for Execution Trace v2 runs."""

from __future__ import annotations

import html

from penna.trace.models import (
    CacheAttributionReport,
    TimelineEvent,
    TraceRun,
    is_loop_guard_text,
    preview_text,
    safe_int,
)
from penna.utils.redact import redact_secrets


def _esc(value: object, *, redact: bool, secrets: tuple[str, ...]) -> str:
    text = str(value if value is not None else "")
    if redact and text:
        text = redact_secrets(text, secrets)
    return html.escape(text, quote=True)


def _html_table(
    headers: list[str],
    rows: list[list[str]],
    *,
    redact: bool,
    secrets: tuple[str, ...],
    empty_msg: str = "None",
) -> str:
    if not rows:
        return f'<p class="muted">{_esc(empty_msg, redact=redact, secrets=secrets)}</p>'
    thead = "".join(f"<th>{_esc(h, redact=redact, secrets=secrets)}</th>" for h in headers)
    tbody = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in r) + "</tr>" for r in rows)
    return f"<table><thead><tr>{thead}</tr></thead><tbody>{tbody}</tbody></table>"


def _html_events_section(
    title: str,
    events: tuple[TimelineEvent, ...],
    *,
    redact: bool,
    secrets: tuple[str, ...],
) -> str:
    rows = [
        [
            _esc(e.seq, redact=redact, secrets=secrets),
            _esc(e.agent, redact=redact, secrets=secrets),
            f"<code>{_esc(e.event_type, redact=redact, secrets=secrets)}</code>",
            _esc(e.summary, redact=redact, secrets=secrets),
        ]
        for e in events
    ]
    return (
        f"<section><h2>{_esc(title, redact=redact, secrets=secrets)} ({len(events)})</h2>"
        f"{_html_table(['Seq', 'Agent', 'Type', 'Summary'], rows, redact=redact, secrets=secrets)}</section>"
    )


def _html_timeline_rows(run: TraceRun, *, redact: bool, secrets: tuple[str, ...]) -> str:
    parts: list[str] = []
    for row in run.events:
        etype = str(row.get("type") or "")
        if etype in ("obs", "tool_output", "request_file"):
            continue
        seq = safe_int(row.get("seq"))
        agent = str(row.get("agent") or "lead")
        detail = preview_text(
            row.get("name") or row.get("stop_reason") or row.get("text") or row.get("key") or row.get("model") or "",
            redact=redact,
            secrets=secrets,
            limit=120,
        )
        css_cls = (
            "err"
            if row.get("is_error") or row.get("error")
            else ("guard" if is_loop_guard_text(row.get("content") or row.get("text")) else "")
        )
        esc_agent = _esc(agent, redact=redact, secrets=secrets)
        parts.append(
            f'<tr data-agent="{esc_agent}" class="{css_cls}">'
            f"<td>{_esc(seq, redact=redact, secrets=secrets)}</td>"
            f'<td><span class="badge">{esc_agent}</span></td>'
            f"<td><code>{_esc(etype, redact=redact, secrets=secrets)}</code></td>"
            f"<td>{_esc(detail, redact=redact, secrets=secrets)}</td></tr>"
        )
    return "".join(parts)


def _html_cache_bars(cache: CacheAttributionReport, *, redact: bool, secrets: tuple[str, ...]) -> str:
    if not cache.entries:
        return '<p class="muted">No turn model_call records found.</p>'
    rows: list[list[str]] = []
    for entry in cache.entries:
        pct = round(entry.cache_hit_rate * 100, 1)
        cause_text = ", ".join(c.kind for c in entry.causes)
        bar = (
            f'<div class="bar"><span style="width:{min(100.0, max(0.0, pct))}%"></span></div> '
            f"{_esc(pct, redact=redact, secrets=secrets)}%"
        )
        rows.append([
            _esc(entry.seq, redact=redact, secrets=secrets),
            _esc(entry.agent, redact=redact, secrets=secrets),
            _esc(entry.turn_index, redact=redact, secrets=secrets),
            f"{_esc(entry.cached_tokens, redact=redact, secrets=secrets)} / {_esc(entry.prompt_tokens, redact=redact, secrets=secrets)}",
            bar,
            f"<code>{_esc(cause_text, redact=redact, secrets=secrets)}</code>",
        ])
    steady_pct = round(cache.steady_state_hit_rate * 100, 1)
    summary = (
        f'<p class="muted">Steady-state hit rate (Turn 2+): {_esc(steady_pct, redact=redact, secrets=secrets)}% '
        f"&middot; Unexpected busts: {_esc(cache.unexpected_busts, redact=redact, secrets=secrets)}</p>"
    )
    return summary + _html_table(
        ["Seq", "Agent", "Turn", "Cached / Prompt", "Hit Rate", "Cause"],
        rows,
        redact=redact,
        secrets=secrets,
    )


def render_html_document(
    run: TraceRun,
    cache: CacheAttributionReport,
    *,
    redact: bool = True,
    secrets: tuple[str, ...] = (),
) -> str:
    """Render a zero-I/O, escaped, secret-redacted static HTML document for a TraceRun and CacheAttributionReport."""
    def esc(val: object) -> str:
        return _esc(val, redact=redact, secrets=secrets)

    agent_rows = [
        [
            f'<span class="badge">{esc(s.agent)}</span>',
            esc(s.parent_agent or "-"),
            esc(s.turns),
            esc(s.tool_calls),
            esc(s.tool_errors),
            f"{esc(round(s.cache_hit_rate * 100, 1))}%",
            f"{esc(s.duration_s)}s",
            f"<code>{esc(s.stop_reason or '-')}</code>",
        ]
        for s in run.agent_summaries
    ]
    slow_rows = [
        [esc(t.seq), esc(t.agent), f"<code>{esc(t.name)}</code>", f"{esc(t.duration_s)}s", esc(t.exit_code), esc(t.is_error)]
        for t in run.slow_tools
    ]
    fail_rows = [
        [esc(t.seq), esc(t.agent), f"<code>{esc(t.name)}</code>", esc(t.exit_code), esc(t.content_preview)]
        for t in run.failing_tools
    ]
    anom_rows = [
        [
            esc(a.seq),
            f"<code>{esc(', '.join(a.anomalies))}</code>",
            esc(a.rss_bytes),
            esc(a.rss_delta_bytes),
            esc(a.handles),
            esc(a.active_children),
        ]
        for a in run.resource_anomalies
    ]
    agent_buttons = "".join(f'<button type="button" data-agent="{esc(a)}">{esc(a)}</button>' for a in run.agents)
    timeline_html = _html_timeline_rows(run, redact=redact, secrets=secrets)
    engine_label = esc(run.engine.get("name") or "-")
    hit_pct = round(run.cache_hit_rate * 100, 1)

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Penna Trace Report — {esc(run.run_id)}</title>
<style>
  :root {{ --bg:#0f172a; --card:#1e293b; --ink:#e2e8f0; --muted:#94a3b8; --accent:#38bdf8; --err:#f87171; --warn:#fbbf24; --border:#334155; }}
  body {{ margin:0; padding:24px; font-family:ui-sans-serif,system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--ink); }}
  h1 {{ margin:0 0 6px; font-size:22px; }}
  h2 {{ margin:0 0 10px; font-size:15px; color:var(--accent); }}
  .sub {{ color:var(--muted); font-size:13px; margin-bottom:20px; }}
  .cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:12px; margin-bottom:20px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:12px; }}
  .card .k {{ font-size:11px; color:var(--muted); text-transform:uppercase; }}
  .card .v {{ font-size:20px; font-weight:600; margin-top:4px; }}
  section {{ background:var(--card); border:1px solid var(--border); border-radius:8px; padding:16px; margin-bottom:16px; overflow-x:auto; }}
  table {{ width:100%; border-collapse:collapse; font-size:13px; }}
  th, td {{ text-align:left; padding:6px 8px; border-bottom:1px solid var(--border); vertical-align:top; }}
  th {{ color:var(--muted); font-weight:600; }}
  code {{ background:#0b1220; padding:1px 5px; border-radius:4px; font-size:12px; }}
  .badge {{ display:inline-block; background:#0c4a6e; color:#bae6fd; padding:1px 7px; border-radius:999px; font-size:12px; }}
  .muted {{ color:var(--muted); font-size:13px; margin:4px 0; }}
  .bar {{ display:inline-block; width:90px; height:8px; background:#0b1220; border-radius:4px; overflow:hidden; vertical-align:middle; margin-right:6px; }}
  .bar span {{ display:block; height:100%; background:var(--accent); }}
  tr.err td {{ color:var(--err); }}
  tr.guard td {{ color:var(--warn); }}
  .filters button {{ background:#0b1220; color:var(--ink); border:1px solid var(--border); border-radius:6px; padding:4px 10px; margin:0 6px 10px 0; cursor:pointer; font-size:12px; }}
  .filters button:hover {{ border-color:var(--accent); }}
</style>
</head>
<body>
  <h1>Penna Trace Report: {esc(run.run_id)}</h1>
  <div class="sub">Schema v{esc(run.schema)} &middot; Engine: {engine_label} &middot; Stop reason: <code>{esc(run.lead_stop_reason or '-')}</code> &middot; Redacted: {esc(redact)}</div>
  <div class="cards">
    <div class="card"><div class="k">Agents</div><div class="v">{esc(len(run.agents))}</div></div>
    <div class="card"><div class="k">Lead Turns</div><div class="v">{esc(run.lead_turns)}</div></div>
    <div class="card"><div class="k">Tool Errors</div><div class="v">{esc(len(run.failing_tools))} / {esc(len(run.tool_results))}</div></div>
    <div class="card"><div class="k">Cache Hit Rate</div><div class="v">{esc(hit_pct)}%</div></div>
    <div class="card"><div class="k">Prompt Tokens</div><div class="v">{esc(run.total_prompt_tokens)}</div></div>
    <div class="card"><div class="k">Duration</div><div class="v">{esc(run.total_duration_s)}s</div></div>
  </div>
  <section>
    <h2>Agents</h2>
    {_html_table(['Agent', 'Parent', 'Turns', 'Tools', 'Errors', 'Cache Hit', 'Duration', 'Stop Reason'], agent_rows, redact=redact, secrets=secrets)}
  </section>
  <section>
    <h2>Prompt Cache Attribution</h2>
    {_html_cache_bars(cache, redact=redact, secrets=secrets)}
  </section>
  <section>
    <h2>Slow Tools</h2>
    {_html_table(['Seq', 'Agent', 'Tool', 'Duration', 'Exit', 'Error'], slow_rows, redact=redact, secrets=secrets)}
  </section>
  <section>
    <h2>Failing Tools</h2>
    {_html_table(['Seq', 'Agent', 'Tool', 'Exit', 'Preview'], fail_rows, redact=redact, secrets=secrets)}
  </section>
  {_html_events_section('Tiered Loop Guard Events', run.loop_guard_events, redact=redact, secrets=secrets)}
  {_html_events_section('Compaction Events', run.compaction_events, redact=redact, secrets=secrets)}
  {_html_events_section('Rewind Events', run.rewind_events, redact=redact, secrets=secrets)}
  {_html_events_section('Memory Events', run.memory_events, redact=redact, secrets=secrets)}
  {_html_events_section('Skill Events', run.skill_events, redact=redact, secrets=secrets)}
  {_html_events_section('Setting Changes', run.setting_events, redact=redact, secrets=secrets)}
  <section>
    <h2>Resource Anomalies ({len(run.resource_anomalies)})</h2>
    {_html_table(['Seq', 'Anomalies', 'RSS Bytes', 'RSS Delta', 'Handles', 'Children'], anom_rows, redact=redact, secrets=secrets)}
  </section>
  <section>
    <h2>Timeline</h2>
    <div class="filters">
      <button type="button" data-agent="all">All</button>
      {agent_buttons}
    </div>
    <table>
      <thead><tr><th>Seq</th><th>Agent</th><th>Type</th><th>Detail</th></tr></thead>
      <tbody id="timeline-body">{timeline_html}</tbody>
    </table>
  </section>
<script>
function filterAgent(agent) {{
  var rows = document.querySelectorAll('#timeline-body tr');
  for (var i = 0; i < rows.length; i++) {{
    var show = agent === 'all' || rows[i].getAttribute('data-agent') === agent;
    rows[i].style.display = show ? '' : 'none';
  }}
}}
var filterButtons = document.querySelectorAll('.filters button[data-agent]');
for (var j = 0; j < filterButtons.length; j++) {{
  filterButtons[j].addEventListener('click', function () {{
    filterAgent(this.getAttribute('data-agent'));
  }});
}}
</script>
</body>
</html>
"""


__all__ = ["render_html_document"]
