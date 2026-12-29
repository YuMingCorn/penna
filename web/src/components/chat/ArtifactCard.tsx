/** Compact inline transcript card for Session Artifacts with review badge and click-to-open action. */

import React from "react";
import { Code2, FileText, Globe, Image as ImageIcon, ChevronRight } from "lucide-react";
import type { ArtifactReviewState, ArtifactSummary } from "../../types";

export interface ReviewBadgeInfo {
  label: string;
  className: string;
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
