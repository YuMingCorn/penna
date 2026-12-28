/** Inline harness status pills for memory lifecycle events, compaction boundary dividers, and live background activity. */

import React, { useState } from "react";
import {
  AlertTriangle,
  Brain,
  ChevronDown,
  ChevronRight,
  Database,
  Layers,
  Loader2,
  Minimize2,
  X,
} from "lucide-react";
import type {
  CompactionEventData,
  MemoryActivityItem,
  MemoryLifecycleEvent,
  SidecarStatusData,
} from "../../types";
import { formatTokensSI } from "../../utils/format";

export interface MemoryPillSummary {
  badge: string;
  label: string;
  count: number;
  isEmpty: boolean;
}

function formatFileSummary(verb: string, files: readonly string[]): string {
  if (files.length === 0) return "";
  if (files.length === 1) return `${verb} ${files[0]}`;
  return `${verb} ${files[0]} 等 ${files.length} 則`;
}

export function formatMemoryEventSummary(event: MemoryLifecycleEvent): MemoryPillSummary {
  if (event.kind === "selected") {
    const count = event.memories.length;
    return {
      badge: "MemoryRecall",
      label: `${count} 則`,
      count,
      isEmpty: count === 0,
    };
  }
  if (event.kind === "extracted") {
    const total = event.created.length + event.updated.length + event.deleted.length;
    if (total === 0) {
      return { badge: "MemoryExtract", label: "", count: 0, isEmpty: true };
    }
    const parts: string[] = [];
    if (event.created.length > 0 && event.updated.length === 0 && event.deleted.length === 0) {
      parts.push(formatFileSummary("新增", event.created));
    } else if (event.updated.length > 0 && event.created.length === 0 && event.deleted.length === 0) {
      parts.push(formatFileSummary("更新", event.updated));
    } else if (event.deleted.length > 0 && event.created.length === 0 && event.updated.length === 0) {
      parts.push(formatFileSummary("刪除", event.deleted));
    } else {
      if (event.created.length > 0) parts.push(`新增 ${event.created.length}`);
      if (event.updated.length > 0) parts.push(`更新 ${event.updated.length}`);
      if (event.deleted.length > 0) parts.push(`刪除 ${event.deleted.length}`);
    }
    return {
      badge: "MemoryExtract",
      label: parts.join(" · "),
      count: total,
      isEmpty: false,
    };
  }
  const total = event.updated.length + event.deleted.length;
  if (total === 0) {
    return { badge: "MemoryConsolidate", label: "", count: 0, isEmpty: true };
  }
  const parts: string[] = [];
  if (event.updated.length > 0) parts.push(`合併 ${event.updated.length} 則`);
  if (event.deleted.length > 0) parts.push(`清理 ${event.deleted.length} 則`);
  return {
    badge: "MemoryConsolidate",
    label: parts.join(" · "),
    count: total,
    isEmpty: false,
  };
}

export function formatCompactionLabel(data: CompactionEventData): string {
  const before = typeof data.tokensBefore === "number" && data.tokensBefore > 0 ? data.tokensBefore : 0;
  const after = typeof data.tokensAfter === "number" && data.tokensAfter >= 0 ? data.tokensAfter : null;

  if (data.status === "running") {
    if (data.reason === "overflow") {
      return before > 0
        ? `伺服器回報上下文超長，自動壓縮中（約 ${formatTokensSI(before)} tokens）…`
        : "伺服器回報上下文超長，自動壓縮中…";
    }
    return before > 0
      ? `脈絡壓縮中（約 ${formatTokensSI(before)} tokens）…`
      : "脈絡壓縮中…";
  }

  if (data.status === "failed" || data.applied === false) {
    const tokenPart = before > 0 ? `（${formatTokensSI(before)} tokens）` : "";
    const detailPart = data.detail ? ` · ${data.detail}` : "";
    return `脈絡壓縮未套用${tokenPart}${detailPart}`;
  }

  if (before > 0 && after !== null) {
    return `脈絡已壓縮 · ${formatTokensSI(before)} → ${formatTokensSI(after)} tokens`;
  }
  return "脈絡已壓縮";
}

export function formatSidecarLabel(status: SidecarStatusData): string {
  if (status.status === "started") {
    return status.tokensBefore && status.tokensBefore > 0
      ? `背景摘要中（約 ${formatTokensSI(status.tokensBefore)} tokens）…`
      : "背景摘要中…";
  }
  if (status.status === "waiting") {
    return "等待背景摘要完成…";
  }
  if (status.status === "ready") {
    return typeof status.seconds === "number" && status.seconds > 0
      ? `背景摘要已就緒（${status.seconds.toFixed(1)}s）`
      : "背景摘要已就緒";
  }
  return status.error ? `背景摘要失敗 · ${status.error}` : "背景摘要失敗";
}

export const MemoryEventPill: React.FC<{
  event: MemoryLifecycleEvent;
}> = React.memo(({ event }) => {
  const [expanded, setExpanded] = useState(false);
  const summary = formatMemoryEventSummary(event);
  if (summary.isEmpty) return null;

  const isRecall = event.kind === "selected";
  const Icon = isRecall ? Brain : Database;

  return (
    <div className={`harness-memory-wrap is-${event.kind}`}>
      <button
        type="button"
        className={`harness-memory-pill${expanded ? " is-open" : ""}`}
        onClick={() => setExpanded((v) => !v)}
        aria-expanded={expanded}
      >
        <Icon size={12} className="harness-pill-icon" aria-hidden="true" />
        <span className="harness-pill-badge">{summary.badge}</span>
        <span className="harness-pill-sep" aria-hidden="true">
          ·
        </span>
        <span className="harness-pill-label">{summary.label}</span>
        {expanded ? (
          <ChevronDown size={11} className="harness-pill-chev" aria-hidden="true" />
        ) : (
          <ChevronRight size={11} className="harness-pill-chev" aria-hidden="true" />
        )}
      </button>

      {expanded && (
        <div className="harness-memory-detail">
          {event.kind === "selected" && (
            <>
              <div className="harness-detail-meta">
                <span>
                  已召回 {event.memories.length} 則記憶
                  {event.candidates > event.memories.length
                    ? `（從 ${event.candidates} 則候選挑選）`
                    : ""}
                </span>
                {event.method && <span className="harness-detail-tag">{event.method}</span>}
              </div>
              <ul className="harness-detail-list">
                {event.memories.map((m, idx) => (
                  <li key={`${m.scope}:${m.path || m.slug || m.name}:${idx}`}>
                    <span className="harness-detail-name">{m.name || m.slug}</span>
                    {m.scope && <span className="harness-detail-scope">{m.scope}</span>}
                    {m.path && (
                      <span className="harness-detail-path mono" title={m.path}>
                        {m.slug || m.path}
                      </span>
                    )}
                    {m.age && <span className="harness-detail-age">{m.age}</span>}
                  </li>
                ))}
              </ul>
            </>
          )}

          {event.kind === "extracted" && (
            <>
              <div className="harness-detail-meta">
                <span>專案記憶萃取更新</span>
                {event.boundary && <span className="harness-detail-tag">{event.boundary}</span>}
                {event.model && <span className="harness-detail-tag mono">{event.model}</span>}
              </div>
              {event.details && event.details.length > 0 ? (
                <ul className="harness-detail-list">
                  {event.details.map((d, idx) => (
                    <li key={`${d.file}:${idx}`}>
                      <span className="harness-detail-path mono">{d.file}</span>
                      <span className="harness-detail-name">{d.name}</span>
                      {d.description && (
                        <span className="harness-detail-desc">{d.description}</span>
                      )}
                    </li>
                  ))}
                </ul>
              ) : (
                <ul className="harness-detail-list">
                  {event.created.map((f) => (
                    <li key={`c:${f}`}>
                      <span className="harness-detail-op is-add">新增</span>
                      <span className="harness-detail-path mono">{f}</span>
                    </li>
                  ))}
                  {event.updated.map((f) => (
                    <li key={`u:${f}`}>
                      <span className="harness-detail-op is-mod">更新</span>
                      <span className="harness-detail-path mono">{f}</span>
                    </li>
                  ))}
                  {event.deleted.map((f) => (
                    <li key={`d:${f}`}>
                      <span className="harness-detail-op is-del">刪除</span>
                      <span className="harness-detail-path mono">{f}</span>
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}

          {event.kind === "consolidated" && (
            <>
              <div className="harness-detail-meta">
                <span>專案記憶整合</span>
                {event.trigger && <span className="harness-detail-tag">{event.trigger}</span>}
                {event.model && <span className="harness-detail-tag mono">{event.model}</span>}
              </div>
              <ul className="harness-detail-list">
                {event.updated.map((f) => (
                  <li key={`cu:${f}`}>
                    <span className="harness-detail-op is-mod">合併</span>
                    <span className="harness-detail-path mono">{f}</span>
                  </li>
                ))}
                {event.deleted.map((f) => (
                  <li key={`cd:${f}`}>
                    <span className="harness-detail-op is-del">清理</span>
                    <span className="harness-detail-path mono">{f}</span>
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      )}
    </div>
  );
});

export const CompactionBoundaryDivider: React.FC<{
  data: CompactionEventData;
}> = React.memo(({ data }) => {
  const [expanded, setExpanded] = useState(false);
  const label = formatCompactionLabel(data);
  const statusClass =
    data.status === "running"
      ? "is-running"
      : data.status === "failed" || data.applied === false
      ? "is-failed"
      : "is-done";
  const hasDetails = Boolean(
    data.summary || data.detail || (data.stage && data.status !== "running")
  );
  const canToggle = data.status !== "running" && hasDetails;

  const icon =
    data.status === "running" ? (
      <Loader2 size={12} className="spin compaction-pill-icon" aria-hidden="true" />
    ) : statusClass === "is-failed" ? (
      <AlertTriangle size={12} className="compaction-pill-icon" aria-hidden="true" />
    ) : (
      <Minimize2 size={12} className="compaction-pill-icon" aria-hidden="true" />
    );

  return (
    <div className={`compaction-divider-block ${statusClass}`} role="separator">
      <div className="compaction-divider-row">
        <span className="compaction-hairline" aria-hidden="true" />
        {canToggle ? (
          <button
            type="button"
            className={`compaction-pill${expanded ? " is-open" : ""}`}
            onClick={() => setExpanded((v) => !v)}
            aria-expanded={expanded}
          >
            {icon}
            <span className="compaction-pill-label">{label}</span>
            {expanded ? (
              <ChevronDown size={11} className="compaction-pill-chev" aria-hidden="true" />
            ) : (
              <ChevronRight size={11} className="compaction-pill-chev" aria-hidden="true" />
            )}
          </button>
        ) : (
          <div className="compaction-pill is-static">
            {icon}
            <span className="compaction-pill-label">{label}</span>
          </div>
        )}
        <span className="compaction-hairline" aria-hidden="true" />
      </div>

      {expanded && hasDetails && (
        <div className="compaction-detail-card">
          <div className="compaction-detail-head">
            <span>
              {data.restored ? "歷史壓縮摘要預覽" : "脈絡壓縮詳情"}
            </span>
            {data.stage && <span className="harness-detail-tag">{data.stage}</span>}
          </div>
          {data.detail && <div className="compaction-detail-note">{data.detail}</div>}
          {data.summary && <pre className="compaction-summary-excerpt">{data.summary}</pre>}
        </div>
      )}
    </div>
  );
});

export const LiveHarnessActivityStrip: React.FC<{
  memoryActivities: readonly MemoryActivityItem[];
  sidecarStatus: SidecarStatusData | null;
  onDismissSidecar?: () => void;
}> = React.memo(({ memoryActivities, sidecarStatus, onDismissSidecar }) => {
  if (memoryActivities.length === 0 && !sidecarStatus) return null;

  return (
    <div className="live-harness-strip" role="status" aria-live="polite">
      {memoryActivities.map((act) => {
        const isRecall = act.kind === "recall";
        const Icon = isRecall ? Brain : Database;
        const text = act.activity || (isRecall ? "記憶召回中…" : "記憶整理中…");
        return (
          <div key={act.id} className="live-harness-pill is-memory">
            <Loader2 size={11} className="spin" aria-hidden="true" />
            <Icon size={11} aria-hidden="true" />
            <span>{text}</span>
            {act.model && <span className="live-harness-model mono">{act.model}</span>}
          </div>
        );
      })}

      {sidecarStatus && (
        <div className={`live-harness-pill is-sidecar is-${sidecarStatus.status}`}>
          {sidecarStatus.status === "started" || sidecarStatus.status === "waiting" ? (
            <Loader2 size={11} className="spin" aria-hidden="true" />
          ) : sidecarStatus.status === "failed" ? (
            <AlertTriangle size={11} aria-hidden="true" />
          ) : (
            <Layers size={11} aria-hidden="true" />
          )}
          <span>{formatSidecarLabel(sidecarStatus)}</span>
          {(sidecarStatus.status === "ready" || sidecarStatus.status === "failed") &&
            onDismissSidecar && (
              <button
                type="button"
                className="live-harness-dismiss"
                onClick={onDismissSidecar}
                title="隱藏提示"
                aria-label="隱藏提示"
              >
                <X size={10} />
              </button>
            )}
        </div>
      )}
    </div>
  );
});
