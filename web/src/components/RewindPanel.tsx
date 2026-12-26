/** Visual /rewind timeline pairing user turns with Git checkpoints and undo restore. */

import React, { useCallback, useEffect, useState } from "react";
import { GitCommitHorizontal, History, RefreshCw, RotateCcw, Undo2 } from "lucide-react";
import { api } from "../api/client";
import type { RewindTimelinePayload } from "../types";

interface RewindPanelProps {
  projectId: string;
  sessionId: string;
  onNotify: (msg: string, isError?: boolean) => void;
  onRewindCompleted: (restoredPrompt: string) => void;
}

export const RewindPanel: React.FC<RewindPanelProps> = ({
  projectId,
  sessionId,
  onNotify,
  onRewindCompleted,
}) => {
  const [data, setData] = useState<RewindTimelinePayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState("");

  const load = useCallback(async () => {
    if (!projectId || !sessionId) return;
    setLoading(true);
    try {
      const res = await api.getRewind(projectId, sessionId);
      setData(res);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "無法載入 Rewind 時間軸", true);
    } finally {
      setLoading(false);
    }
  }, [projectId, sessionId, onNotify]);

  useEffect(() => {
    void load();
  }, [load]);

  const execute = async (
    scope: "both" | "conversation" | "files",
    opts: { msgIndex?: number; checkpointId?: number }
  ) => {
    const confirmMsg =
      scope === "both"
        ? "確定要同時回溯對話紀錄與工作區檔案到此時間點嗎？（系統會先自動建立 Undo Checkpoint）"
        : scope === "files"
        ? "確定要還原工作區檔案到此 Checkpoint 嗎？（對話保留，並會先建立 Undo Checkpoint）"
        : "確定要回溯對話紀錄到此輪之前嗎？（工作區檔案不變）";
    if (!window.confirm(confirmMsg)) return;

    const key = `${scope}:${opts.msgIndex ?? ""}:${opts.checkpointId ?? ""}`;
    setBusyKey(key);
    try {
      const res = await api.executeRewind(projectId, sessionId, {
        scope,
        msgIndex: opts.msgIndex,
        checkpointId: opts.checkpointId,
      });
      onNotify(
        res.undoCheckpointId
          ? `已完成 Rewind（已保存 Undo Checkpoint #${res.undoCheckpointId}）`
          : "已完成 Rewind"
      );
      await load();
      onRewindCompleted(res.restoredPrompt || "");
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "Rewind 執行失敗", true);
    } finally {
      setBusyKey("");
    }
  };

  if (!projectId || !sessionId) {
    return (
      <div className="main-pane">
        <div className="chat-empty">請先在左側選擇對話以檢視 Rewind 時間軸。</div>
      </div>
    );
  }

  return (
    <div className="main-pane">
      <div className="topbar">
        <div className="topbar-left">
          <History size={16} color="var(--accent)" />
          <strong>視覺化 /rewind 時間軸</strong>
          {data && !data.isGit && (
            <span className="badge badge-warn">非 Git 專案：僅支援對話回溯</span>
          )}
        </div>
        <div className="topbar-right">
          <button type="button" className="btn" onClick={() => void load()} disabled={loading}>
            <RefreshCw size={13} /> 重新整理
          </button>
        </div>
      </div>

      <div className="panel-scroll">
        {data?.disabledReason && (
          <div className="card" style={{ borderColor: "var(--amber)" }}>
            <strong>檔案 Checkpoint 停用原因：</strong> {data.disabledReason}
          </div>
        )}

        <div className="card">
          <div className="card-head">
            <span className="card-title">對話輪次與對應檔案快照（{data?.points.length ?? 0}）</span>
          </div>
          {!data || data.points.length === 0 ? (
            <div style={{ color: "var(--text-muted)", fontSize: 13 }}>此對話尚無使用者輪次。</div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
              {data.points.map((pt) => (
                <div
                  key={pt.msgIndex}
                  className="card"
                  style={{ marginBottom: 0, background: "var(--bg-subtle)" }}
                >
                  <div className="card-head">
                    <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                      <span className="badge badge-info">訊息 #{pt.msgIndex}</span>
                      <strong>{pt.label}</strong>
                    </div>
                    {pt.checkpointId !== null ? (
                      <span className="badge badge-ok">
                        <GitCommitHorizontal size={12} /> Checkpoint #{pt.checkpointId}（
                        {pt.checkpointFiles} 檔）
                      </span>
                    ) : (
                      <span className="badge badge-muted">無檔案快照</span>
                    )}
                  </div>
                  {pt.files.length > 0 && (
                    <div
                      style={{
                        fontSize: 12,
                        color: "var(--text-muted)",
                        fontFamily: "var(--font-mono)",
                        marginBottom: 8,
                      }}
                    >
                      影響檔案：{pt.files.slice(0, 6).join(", ")}
                      {pt.files.length > 6 ? ` ... (+${pt.files.length - 6})` : ""}
                    </div>
                  )}
                  <div style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
                    {pt.checkpointId !== null && (
                      <button
                        type="button"
                        className="btn btn-primary"
                        disabled={Boolean(busyKey)}
                        onClick={() =>
                          void execute("both", {
                            msgIndex: pt.msgIndex,
                            checkpointId: pt.checkpointId ?? undefined,
                          })
                        }
                      >
                        <RotateCcw size={13} /> 同時回溯對話 + 檔案
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn"
                      disabled={Boolean(busyKey)}
                      onClick={() => void execute("conversation", { msgIndex: pt.msgIndex })}
                    >
                      僅回溯對話（取回 Prompt）
                    </button>
                    {pt.checkpointId !== null && (
                      <button
                        type="button"
                        className="btn"
                        disabled={Boolean(busyKey)}
                        onClick={() =>
                          void execute("files", { checkpointId: pt.checkpointId ?? undefined })
                        }
                      >
                        僅還原檔案
                      </button>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="card">
          <div className="card-head">
            <span className="card-title">
              所有 Git Checkpoints（含 Undo 快照：{data?.checkpoints.length ?? 0}）
            </span>
          </div>
          {!data || data.checkpoints.length === 0 ? (
            <div style={{ color: "var(--text-muted)", fontSize: 13 }}>尚未建立任何檔案 Checkpoint。</div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
              {data.checkpoints.map((cp) => (
                <div
                  key={cp.id}
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 10,
                    padding: "8px 10px",
                    border: "1px solid var(--border)",
                    borderRadius: 8,
                    background: "var(--bg-subtle)",
                  }}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                    <span className={`badge ${cp.undo ? "badge-warn" : "badge-muted"}`}>
                      {cp.undo ? <Undo2 size={11} /> : <GitCommitHorizontal size={11} />} #{cp.id}
                    </span>
                    <span style={{ fontSize: 13 }}>{cp.label || `Turn ${cp.turn}`}</span>
                    <code style={{ fontSize: 11.5, color: "var(--text-muted)" }}>
                      {cp.treeSha.slice(0, 10)}
                    </code>
                    <span className="badge badge-muted">{cp.fileCount} 檔</span>
                  </div>
                  <button
                    type="button"
                    className="btn"
                    disabled={Boolean(busyKey)}
                    onClick={() => void execute("files", { checkpointId: cp.id })}
                  >
                    還原檔案至此快照
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
