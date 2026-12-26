/** VS Code & Penna TUI parity Workspace Trust inspection and decision modal. */

import React, { useEffect, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Loader2,
  ShieldAlert,
  ShieldCheck,
  ShieldOff,
  X,
} from "lucide-react";
import type { ProjectEntry } from "../types";

interface WorkspaceTrustModalProps {
  project: ProjectEntry | null;
  onClose: () => void;
  onDecide: (
    projectId: string,
    decision: "remember" | "session" | "restrict" | "revoke"
  ) => Promise<void>;
}

export const WorkspaceTrustModal: React.FC<WorkspaceTrustModalProps> = ({
  project,
  onClose,
  onDecide,
}) => {
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!project) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [project, onClose]);

  if (!project || !project.trust) return null;

  const trust = project.trust;
  const isRestricted = trust.restricted;
  const isPermanentlyTrusted = trust.status === "trusted";

  const handleAction = async (decision: "remember" | "session" | "restrict" | "revoke") => {
    setBusy(true);
    try {
      await onDecide(project.id, decision);
      onClose();
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div
        className="modal-card"
        style={{ width: 600 }}
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label="工作區信任設定 (Workspace Trust)"
      >
        <div className="card-head" style={{ marginBottom: 10 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 9 }}>
            {isRestricted ? (
              <ShieldAlert size={20} color="var(--amber)" />
            ) : (
              <ShieldCheck size={20} color="var(--emerald)" />
            )}
            <div>
              <h3 className="card-title" style={{ fontSize: 15.5 }}>
                {isRestricted ? "你信任此工作區的作者嗎？" : "Workspace Trust 工作區信任狀態"}
              </h3>
              <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 1 }}>
                {project.name}
              </div>
            </div>
          </div>
          <button type="button" className="btn-icon" onClick={onClose} title="關閉 (Esc)">
            <X size={16} />
          </button>
        </div>

        {/* Status summary bar */}
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 10,
            padding: "9px 12px",
            borderRadius: "var(--radius-md)",
            background: isRestricted ? "var(--amber-soft)" : "var(--emerald-soft)",
            border: `1px solid ${
              isRestricted
                ? "color-mix(in srgb, var(--amber) 40%, var(--border))"
                : "color-mix(in srgb, var(--emerald) 40%, var(--border))"
            }`,
            marginBottom: 10,
          }}
        >
          <div style={{ minWidth: 0 }}>
            <div
              style={{
                fontSize: 12.5,
                fontWeight: 600,
                color: isRestricted ? "var(--amber)" : "var(--emerald)",
              }}
            >
              {trust.status === "trusted" && "已永久信任（已寫入本機 trust.json，與 TUI 同步）"}
              {trust.status === "session" && "僅本次工作階段信任（重啟 Penna 後恢復受限）"}
              {trust.status === "open" && "開放（此資料夾未偵測到專案層級可執行設定）"}
              {trust.status === "restricted" &&
                "受限模式（已停用此專案的 Hooks、MCP、自訂端點與自動放行規則）"}
            </div>
            <div
              style={{
                fontSize: 11.5,
                fontFamily: "var(--font-mono)",
                color: "var(--text-secondary)",
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
                marginTop: 2,
              }}
              title={trust.trustRoot}
            >
              信任根目錄：{trust.trustRoot}
            </div>
          </div>
        </div>

        {/* Risk items */}
        {trust.hasRisks ? (
          <>
            <div style={{ fontSize: 13, color: "var(--text-secondary)" }}>
              Penna 在此資料夾偵測到以下 <strong>{trust.risks.length}</strong>{" "}
              項專案層級設定，僅在你信任作者時才應載入：
            </div>
            <div className="risk-list">
              {trust.risks.map((item, idx) => (
                <div key={`${item.kind}-${item.source}-${idx}`} className="risk-row">
                  <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                    <AlertTriangle size={13} color="var(--amber)" />
                    <strong style={{ fontSize: 13, color: "var(--text-primary)" }}>
                      {item.label}
                    </strong>
                    <span className="badge badge-muted">{item.kind}</span>
                  </div>
                  <div style={{ fontSize: 12.5, color: "var(--text-secondary)" }}>
                    {item.detail}
                  </div>
                  <div
                    style={{
                      fontSize: 11.5,
                      fontFamily: "var(--font-mono)",
                      color: "var(--text-muted)",
                    }}
                  >
                    來源：{item.source}
                  </div>
                </div>
              ))}
            </div>
          </>
        ) : (
          <div
            style={{
              padding: "12px 14px",
              borderRadius: 9,
              background: "var(--bg-canvas)",
              border: "1px solid var(--border)",
              fontSize: 13,
              color: "var(--text-secondary)",
              marginBottom: 14,
            }}
          >
            目前此資料夾內沒有專案層級的 <code>.penna/settings.json</code> Hooks、MCP Server、
            <code>.env</code> 端點覆寫或自訂規則。
            你仍可提前將此資料夾加入信任清單，未來若新增專案設定時會直接生效。
          </div>
        )}

        <div
          style={{
            fontSize: 11.5,
            color: "var(--text-muted)",
            fontFamily: "var(--font-mono)",
            marginBottom: 14,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
          title={trust.trustFile}
        >
          設定檔：{trust.trustFile}
        </div>

        {/* Action footer */}
        <div
          style={{
            display: "flex",
            flexWrap: "wrap",
            alignItems: "center",
            justifyContent: "flex-end",
            gap: 8,
          }}
        >
          {isPermanentlyTrusted ? (
            <button
              type="button"
              className="btn btn-danger"
              disabled={busy}
              onClick={() => void handleAction("revoke")}
            >
              {busy ? <Loader2 size={14} className="spin" /> : <ShieldOff size={14} />}
              撤銷永久信任
            </button>
          ) : (
            <>
              <button
                type="button"
                className="btn"
                disabled={busy}
                onClick={() => void handleAction("restrict")}
              >
                {isRestricted ? "保持受限模式" : "切換為受限模式"}
              </button>
              <button
                type="button"
                className="btn"
                disabled={busy}
                onClick={() => void handleAction("session")}
              >
                僅本次工作階段信任
              </button>
              <button
                type="button"
                className="btn btn-primary"
                disabled={busy}
                onClick={() => void handleAction("remember")}
              >
                {busy ? <Loader2 size={14} className="spin" /> : <CheckCircle2 size={14} />}
                信任並記住此資料夾
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
};
