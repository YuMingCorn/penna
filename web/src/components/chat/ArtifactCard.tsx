/** Compact inline transcript card for Session Artifacts with review badge and click-to-open action. */

import React from "react";
import { Code2, FileText, Globe, Image as ImageIcon, ChevronRight } from "lucide-react";
import type { ArtifactReviewState, ArtifactSummary, WebToolCall } from "../../types";

export interface ReviewBadgeInfo {
  label: string;
  className: string;
}

export interface ToolStepArtifactCardData {
  artifact: ArtifactSummary;
  created: boolean;
}

function isValidReviewState(value: unknown): value is ArtifactReviewState {
  return (
    value === "none" ||
    value === "pending_review" ||
    value === "approved" ||
    value === "changes_requested"
  );
}

/**
 * Resolve the immutable step-version ArtifactCard data for a WriteArtifact or ExitPlanMode tool step.
 * Preserves the exact version written by that step while reflecting live reviewState/reviewNote from `latestArtifacts`.
 */
export function resolveToolStepArtifact(
  tc: WebToolCall,
  resultContent: string,
  isError: boolean,
  latestArtifacts?: readonly ArtifactSummary[]
): ToolStepArtifactCardData | null {
  if (isError || !resultContent) return null;
  if (tc.name === "ExitPlanMode") {
    if (!resultContent.includes("Plan saved to:")) return null;
    const plan = latestArtifacts?.find((item) => item.id === "plan");
    return plan ? { artifact: plan, created: false } : null;
  }
  if (tc.name !== "WriteArtifact") return null;

  let parsed: Record<string, unknown>;
  try {
    const raw: unknown = JSON.parse(resultContent);
    if (typeof raw !== "object" || raw === null || Array.isArray(raw)) return null;
    parsed = raw as Record<string, unknown>;
  } catch {
    return null;
  }

  const id = typeof parsed.id === "string" ? parsed.id.trim() : "";
  const version = typeof parsed.version === "number" && Number.isFinite(parsed.version)
    ? parsed.version
    : null;
  if (!id || version === null) return null;

  const args = tc.args ?? {};
  const latest = latestArtifacts?.find((item) => item.id === id);
  const kind =
    typeof parsed.kind === "string" && parsed.kind
      ? parsed.kind
      : typeof args.kind === "string" && args.kind
        ? args.kind
        : latest?.kind ?? "report";
  const format =
    typeof parsed.format === "string" && parsed.format
      ? parsed.format
      : typeof args.format === "string" && args.format
        ? args.format
        : latest?.format ?? "markdown";
  const title =
    typeof args.title === "string" && args.title.trim()
      ? args.title.trim()
      : latest?.title ?? id;
  const summary =
    typeof args.summary === "string" ? args.summary : latest?.summary ?? "";
  const sizeBytes =
    typeof parsed.size_bytes === "number" && Number.isFinite(parsed.size_bytes)
      ? parsed.size_bytes
      : latest?.sizeBytes ?? 0;
  const reviewState: ArtifactReviewState = latest
    ? latest.reviewState
    : isValidReviewState(parsed.review_state)
      ? parsed.review_state
      : "none";
  const sha256 =
    typeof parsed.sha256 === "string" ? parsed.sha256 : latest?.sha256 ?? "";

  return {
    created: Boolean(parsed.created),
    artifact: {
      id,
      title,
      kind,
      format,
      ext: latest?.ext ?? "",
      filename: latest?.filename ?? "",
      summary,
      version,
      sha256,
      sizeBytes,
      reviewState,
      reviewNote: latest?.reviewNote ?? "",
      createdAt: latest?.createdAt ?? "",
      updatedAt: latest?.updatedAt ?? "",
      historyVersions: latest?.historyVersions ?? [version],
    },
  };
}

export function formatReviewBadge(state: ArtifactReviewState): ReviewBadgeInfo | null {
  switch (state) {
    case "pending_review":
      return { label: "待審閱", className: "is-pending" };
    case "approved":
      return { label: "已核准", className: "is-approved" };
    case "changes_requested":
      return { label: "需修改", className: "is-changes" };
    case "none":
      return null;
  }
}

export function artifactFormatIcon(format: string): React.ReactNode {
  const fmt = format.toLowerCase();
  if (fmt === "html" || fmt === "svg") {
    return <Globe size={14} aria-hidden="true" />;
  }
  if (fmt === "png" || fmt === "webp" || fmt === "jpg" || fmt === "jpeg") {
    return <ImageIcon size={14} aria-hidden="true" />;
  }
  if (fmt === "code" || fmt === "json" || fmt === "yaml" || fmt === "toml") {
    return <Code2 size={14} aria-hidden="true" />;
  }
  return <FileText size={14} aria-hidden="true" />;
}

export interface ArtifactCardProps {
  artifact: ArtifactSummary;
  created?: boolean;
  onOpenArtifact?: (artifactId: string) => void;
}

export const ArtifactCard: React.FC<ArtifactCardProps> = React.memo(
  ({ artifact, created = false, onOpenArtifact }) => {
    const badge = formatReviewBadge(artifact.reviewState);
    const metaLabel = [artifact.kind, artifact.format].filter(Boolean).join(" / ");

    return (
      <button
        type="button"
        className="artifact-card"
        onClick={() => onOpenArtifact?.(artifact.id)}
        data-artifact-id={artifact.id}
      >
        <span className="artifact-card-icon">{artifactFormatIcon(artifact.format)}</span>
        <span className="artifact-card-body">
          <span className="artifact-card-top">
            <strong className="artifact-card-title">{artifact.title || artifact.id}</strong>
            <span className="artifact-card-version mono">v{artifact.version}</span>
            {badge && (
              <span className={`artifact-review-badge ${badge.className}`}>{badge.label}</span>
            )}
          </span>
          <span className="artifact-card-meta">
            <span className="mono">{artifact.id}</span>
            {metaLabel && (
              <>
                <span aria-hidden="true">·</span>
                <span>{metaLabel}</span>
              </>
            )}
            <span aria-hidden="true">·</span>
            <span>{created ? "已建立" : "已更新"}</span>
          </span>
          {artifact.summary && (
            <span className="artifact-card-summary">{artifact.summary}</span>
          )}
        </span>
        <ChevronRight size={14} className="artifact-card-chev" aria-hidden="true" />
      </button>
    );
  }
);

ArtifactCard.displayName = "ArtifactCard";
