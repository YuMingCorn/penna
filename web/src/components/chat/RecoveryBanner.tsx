/** Banner displaying crash-recovery notices and unclaimed Session Inbox items for explicit restore or dismissal. */

import React from "react";
import { RotateCcw, ShieldAlert, X } from "lucide-react";
import type { QueuedTurn } from "../../types";

export interface RecoveryBannerProps {
  notices: readonly string[];
  recoveredInbox: readonly QueuedTurn[];
  onRestore?: () => void;
  onDismiss?: () => void;
}

export const RecoveryBanner: React.FC<RecoveryBannerProps> = React.memo(
  ({ notices, recoveredInbox, onRestore, onDismiss }) => {
    if (notices.length === 0 && recoveredInbox.length === 0) return null;
    const uniqueNotices = Array.from(
      new Set(notices.map((n) => n.trim()).filter((n) => n.length > 0))
    );
    const hasInbox = recoveredInbox.length > 0;
    const mentionsRecoveredInbox = uniqueNotices.some(
      (n) => n.includes("排隊訊息") || /\binbox\b/i.test(n)
    );
    return (
      <div
        className="recovery-banner"
        role="status"
        style={{
          display: "flex",
          flexDirection: "column",
          gap: 6,
          padding: "8px 14px",
          borderBottom: "1px solid var(--border)",
          background: "rgba(251, 191, 36, 0.08)",
          fontSize: 12.5,
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "flex-start",
            justifyContent: "space-between",
            gap: 12,
          }}
        >
          <div style={{ display: "flex", alignItems: "flex-start", gap: 8, minWidth: 0 }}>
            <ShieldAlert
              size={14}
              color="var(--amber)"
              style={{ flexShrink: 0, marginTop: 2 }}
              aria-hidden="true"
            />
            <div style={{ display: "flex", flexDirection: "column", gap: 2, minWidth: 0 }}>
              {uniqueNotices.map((notice, idx) => (
                <span key={idx}>{notice}</span>
              ))}
              {hasInbox && !mentionsRecoveredInbox && (
                <span>
                  偵測到 {recoveredInbox.length} 則未執行的排隊訊息（不會自動送出）
                </span>
              )}
            </div>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 6, flexShrink: 0 }}>
            {hasInbox && onRestore && (
              <button
                type="button"
                className="btn"
                style={{ height: 26, padding: "0 9px", fontSize: 12 }}
                onClick={onRestore}
              >
                <RotateCcw size={12} /> 還原至輸入框
              </button>
            )}
            {onDismiss && (
              <button
                type="button"
                className="btn"
                style={{ height: 26, padding: "0 9px", fontSize: 12 }}
                onClick={onDismiss}
              >
                <X size={12} /> 略過
              </button>
            )}
          </div>
        </div>
        {hasInbox && (
          <div style={{ display: "flex", flexDirection: "column", gap: 3, paddingLeft: 22 }}>
            {recoveredInbox.map((item) => {
              const totalAtts =
                item.attachments.length + (item.workspacePaths?.length ?? 0);
              return (
                <div
                  key={item.id}
                  style={{
                    color: "var(--text-secondary)",
                    fontSize: 12,
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  }}
                >
                  • {item.prompt || `(${totalAtts} 個附件)`}
                </div>
              );
            })}
          </div>
        )}
      </div>
    );
  }
);

RecoveryBanner.displayName = "RecoveryBanner";
