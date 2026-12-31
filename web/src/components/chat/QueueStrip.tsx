/** Compact strip displaying queued chat turns waiting to execute after the active turn. */

import React from "react";
import { Trash2, X } from "lucide-react";
import type { QueuedTurn } from "../../types";

export interface QueueStripProps {
  queuedTurns: readonly QueuedTurn[];
  onRemoveQueuedTurn?: (turnId: string) => void;
  onClearQueue?: () => void;
}

export const QueueStrip: React.FC<QueueStripProps> = React.memo(
  ({ queuedTurns, onRemoveQueuedTurn, onClearQueue }) => {
    if (queuedTurns.length === 0) return null;
    return (
      <div
        className="queue-strip"
        style={{
          display: "flex",
          flexDirection: "column",
          gap: 4,
          marginBottom: 8,
          padding: "6px 10px",
          borderRadius: 10,
          border: "1px solid var(--border)",
          background: "var(--bg-elevated, var(--surface))",
          fontSize: 12,
        }}
      >
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            color: "var(--text-muted)",
          }}
        >
          <span>已排隊 {queuedTurns.length} 則訊息（回合結束後依序送出）</span>
          {onClearQueue && queuedTurns.length > 1 && (
            <button
              type="button"
              className="btn"
              style={{ padding: "1px 6px", fontSize: 11 }}
              onClick={onClearQueue}
            >
              <Trash2 size={11} /> 清空
            </button>
          )}
        </div>
        {queuedTurns.map((q) => {
          const totalAttachments = q.attachments.length + (q.workspacePaths?.length ?? 0);
          return (
            <div
              key={q.id}
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 8,
                padding: "3px 6px",
                borderRadius: 6,
                background: "var(--bg-subtle, rgba(128,128,128,0.08))",
              }}
            >
              <span
                style={{
                  overflow: "hidden",
                  textOverflow: "ellipsis",
                  whiteSpace: "nowrap",
                }}
              >
                {q.prompt || `(${totalAttachments} 個附件)`}
              </span>
              {onRemoveQueuedTurn && (
                <button
                  type="button"
                  className="btn"
                  style={{ padding: "1px 4px", minWidth: 0 }}
                  title="取消排隊"
                  aria-label="取消排隊"
                  onClick={() => onRemoveQueuedTurn(q.id)}
                >
                  <X size={11} />
                </button>
              )}
            </div>
          );
        })}
      </div>
    );
  }
);

QueueStrip.displayName = "QueueStrip";
