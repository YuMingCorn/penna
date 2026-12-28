/** Consecutive read/search exploration tool grouping helpers and collapsible group component. */

import React, { useEffect, useState } from "react";
import { CheckCircle2, ChevronDown, ChevronRight, Loader2, XCircle } from "lucide-react";
import type { SessionLedgerEntry } from "../../state/ledger";
import type { WebMessage, WebToolCall } from "../../types";

export type SpineEntry =
  | { kind: "thinking"; key: string; text: string; durationS?: number }
  | { kind: "paired_tool"; key: string; tc: WebToolCall; result?: WebMessage }
  | { kind: "orphan_tool"; key: string; msg: WebMessage };

export type ExplorationGroupKind = "read" | "search";

export function classifyExplorationTool(name: string): ExplorationGroupKind | null {
  const lower = name.trim().toLowerCase();
  if (lower === "read") return "read";
  if (lower === "glob" || lower === "grep") return "search";
  return null;
}

export function formatExplorationGroupLabel(
  kind: ExplorationGroupKind,
  count: number
): string {
  return kind === "read" ? `Read ${count} files` : `Searched ${count} queries`;
}

export type GroupedSequenceItem<T> =
  | { kind: "single"; key: string; item: T }
  | {
      kind: "group";
      key: string;
      groupKind: ExplorationGroupKind;
      items: T[];
      hasError: boolean;
      hasPendingApproval: boolean;
      autoExpand: boolean;
    };

interface ExplorationMeta {
  key: string;
  toolName: string | null;
  isError?: boolean;
  pendingApproval?: boolean;
}

/**
 * Pure helper shared between historical transcript replay and live streaming tool steps.
 * Folds 2+ consecutive read-only exploration calls of the same category (`Read` or `Glob`/`Grep`)
 * into a single collapsible group. Single calls remain ungrouped.
 * If any item in a group has an error or pending approval, `autoExpand` is forced true.
 */
export function groupConsecutiveExploration<T>(
  items: readonly T[],
  getMeta: (item: T) => ExplorationMeta
): GroupedSequenceItem<T>[] {
  const out: GroupedSequenceItem<T>[] = [];
  let i = 0;

  while (i < items.length) {
    const firstItem = items[i];
    const firstMeta = getMeta(firstItem);
    const groupKind = firstMeta.toolName ? classifyExplorationTool(firstMeta.toolName) : null;

    if (!groupKind) {
      out.push({ kind: "single", key: firstMeta.key, item: firstItem });
      i += 1;
      continue;
    }

    const runItems: T[] = [firstItem];
    let hasError = Boolean(firstMeta.isError);
    let hasPendingApproval = Boolean(firstMeta.pendingApproval);
    let j = i + 1;

    while (j < items.length) {
      const nextItem = items[j];
      const nextMeta = getMeta(nextItem);
      const nextKind = nextMeta.toolName ? classifyExplorationTool(nextMeta.toolName) : null;
      if (nextKind !== groupKind) break;
      runItems.push(nextItem);
      if (nextMeta.isError) hasError = true;
      if (nextMeta.pendingApproval) hasPendingApproval = true;
      j += 1;
    }

    if (runItems.length >= 2) {
      out.push({
        kind: "group",
        key: `group:${groupKind}:${firstMeta.key}`,
        groupKind,
        items: runItems,
        hasError,
        hasPendingApproval,
        autoExpand: hasError || hasPendingApproval,
      });
    } else {
      out.push({ kind: "single", key: firstMeta.key, item: firstItem });
    }
    i = j;
  }

  return out;
}

export function groupTranscriptSteps(
  entries: readonly SpineEntry[],
  pendingApprovalToolCallIds?: ReadonlySet<string>
): GroupedSequenceItem<SpineEntry>[] {
  return groupConsecutiveExploration(entries, (entry) => {
    if (entry.kind === "paired_tool") {
      return {
        key: entry.key,
        toolName: entry.tc.name,
        isError: Boolean(entry.result?.isError),
        pendingApproval: Boolean(pendingApprovalToolCallIds?.has(entry.tc.id)),
      };
    }
    if (entry.kind === "orphan_tool") {
      return {
        key: entry.key,
        toolName: entry.msg.toolName ?? null,
        isError: Boolean(entry.msg.isError),
        pendingApproval: false,
      };
    }
    return {
      key: entry.key,
      toolName: null,
      isError: false,
      pendingApproval: false,
    };
  });
}

export function groupLiveToolSteps(
  toolCalls: readonly WebToolCall[],
  toolResults: SessionLedgerEntry["streamToolResults"],
  pendingApprovalToolCallIds?: ReadonlySet<string>
): GroupedSequenceItem<WebToolCall>[] {
  return groupConsecutiveExploration(toolCalls, (tc) => {
    const res = toolResults[tc.id];
    return {
      key: tc.id,
      toolName: tc.name,
      isError: Boolean(res?.isError),
      pendingApproval: Boolean(pendingApprovalToolCallIds?.has(tc.id)),
    };
  });
}

export const ExplorationToolGroup: React.FC<{
  groupKind: ExplorationGroupKind;
  count: number;
  hasError: boolean;
  hasPendingApproval: boolean;
  autoExpand: boolean;
  runningCount?: number;
  children: React.ReactNode;
}> = ({
  groupKind,
  count,
  hasError,
  hasPendingApproval,
  autoExpand,
  runningCount = 0,
  children,
}) => {
  const [expanded, setExpanded] = useState(autoExpand);

  useEffect(() => {
    if (autoExpand) {
      setExpanded(true);
    }
  }, [autoExpand]);

  const label = formatExplorationGroupLabel(groupKind, count);
  const statusText = hasError
    ? "error"
    : hasPendingApproval
      ? "approval"
      : runningCount > 0
        ? `running · ${runningCount}`
        : "ok";
  const statusClass = hasError
    ? " is-error"
    : hasPendingApproval
      ? " is-warn"
      : runningCount > 0
        ? " is-running"
        : " is-ok";

  return (
    <div className="spine-item spine-group">
      <button
        type="button"
        className={`spine-btn spine-group-btn${hasError ? " is-error" : hasPendingApproval ? " is-warn" : ""}`}
        aria-expanded={expanded}
        onClick={() => setExpanded((v) => !v)}
      >
        <span className="spine-main">
          {expanded ? (
            <ChevronDown size={13} color="var(--text-muted)" />
          ) : (
            <ChevronRight size={13} color="var(--text-muted)" />
          )}
          {hasError ? (
            <XCircle size={13} color="var(--rose)" />
          ) : hasPendingApproval ? (
            <span className="spine-group-dot is-warn" aria-hidden="true" />
          ) : runningCount > 0 ? (
            <Loader2 size={13} className="spin" color="var(--accent)" />
          ) : (
            <CheckCircle2 size={13} color="var(--emerald)" />
          )}
          <strong className={`spine-tool spine-group-label${hasError ? " is-error" : ""}`}>
            {label}
          </strong>
          {hasError && <span className="spine-group-badge is-error">has error</span>}
          {hasPendingApproval && (
            <span className="spine-group-badge is-warn">pending approval</span>
          )}
        </span>
        <span className={`spine-meta${statusClass}`}>[{statusText}]</span>
      </button>
      {expanded && <div className="spine-group-body">{children}</div>}
    </div>
  );
};
