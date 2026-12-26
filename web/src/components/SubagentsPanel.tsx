/** Subagent & Background Activity History Inspector displaying structured SubagentTimeline and stop control. */

import React, { useCallback, useEffect, useState } from "react";
import { Bot, Loader2, RefreshCw, Square, Terminal } from "lucide-react";
import { api } from "../api/client";
import type { SubagentDetail, SubagentRow, TimelineItem } from "../types";
import { VirtualizedBlock } from "./VirtualizedBlock";

interface SubagentsPanelProps {
  projectId: string;
  sessionId: string;
  liveRows: SubagentRow[];
  onNotify: (msg: string, isError?: boolean) => void;
}

const renderTimelineItem = (item: TimelineItem, idx: number): React.ReactNode => {
  const kind = String(item.kind || "event");
  const text =
    typeof item.text === "string"
      ? item.text
      : typeof item.content === "string"
      ? item.content
      : typeof item.message === "string"
      ? item.message
      : "";
  const toolName = typeof item.tool === "string" ? item.tool : typeof item.name === "string" ? item.name : "";

  return (
    <div key={idx} className="flat-row">
      <div className="card-head" style={{ marginBottom: 6 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
          <span className="badge badge-info">{kind}</span>
          {toolName && <code style={{ fontSize: 12.5 }}>{toolName}</code>}
          {typeof item.status === "string" && (
            <span className="badge badge-muted">{item.status}</span>
          )}
        </div>
        {typeof item.turn === "number" && (
          <span style={{ fontSize: 11.5, color: "var(--text-muted)" }}>Turn {item.turn}</span>
        )}
      </div>
      {text ? (
        <VirtualizedBlock text={text} language={kind} maxHeight={200} />
      ) : (
        <VirtualizedBlock text={JSON.stringify(item, null, 2)} language="json" maxHeight={160} />
      )}
    </div>
  );
};

export const SubagentsPanel: React.FC<SubagentsPanelProps> = ({
  projectId,
  sessionId,
  liveRows,
  onNotify,
}) => {
  const [rows, setRows] = useState<SubagentRow[]>(liveRows);
  const [selectedId, setSelectedId] = useState("");
  const [detail, setDetail] = useState<SubagentDetail | null>(null);
  const [showRawLog, setShowRawLog] = useState(false);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (liveRows.length > 0) {
      setRows(liveRows);
    }
  }, [liveRows]);

  const refreshList = useCallback(async () => {
    if (!projectId || !sessionId) return;
    setLoading(true);
    try {
      const res = await api.listSubagents(projectId, sessionId);
      setRows(res.subagents);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "無法載入 Subagents", true);
    } finally {
      setLoading(false);
    }
  }, [projectId, sessionId, onNotify]);

  const loadDetail = useCallback(
    async (agentId: string) => {
      if (!projectId || !sessionId || !agentId) return;
      try {
        const res = await api.getSubagentDetail(projectId, sessionId, agentId);
        setDetail(res);
      } catch (err) {
        onNotify(err instanceof Error ? err.message : "讀取 Subagent 詳細紀錄失敗", true);
      }
    },
    [projectId, sessionId, onNotify]
  );

  useEffect(() => {
    setDetail(null);
    setSelectedId("");
    void refreshList();
  }, [refreshList]);

  useEffect(() => {
    if (selectedId) {
      void loadDetail(selectedId);
    }
  }, [selectedId, loadDetail, liveRows]);

  const handleStop = async (agentId: string) => {
    try {
      const res = await api.stopSubagent(projectId, sessionId, agentId);
      onNotify(res.stopped ? "已發送停止訊號給 Subagent" : "該任務已結束");
      await refreshList();
      if (selectedId === agentId) await loadDetail(agentId);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "停止 Subagent 失敗", true);
    }
  };

  if (!projectId || !sessionId) {
    return (
      <div className="main-pane">
        <div className="empty-pane-state">
          <Bot size={24} />
          <div className="empty-pane-title">尚未選擇對話</div>
          <div className="empty-pane-sub">從左側選擇一個對話以檢視背景 Subagents 與執行記錄。</div>
        </div>
      </div>
    );
  }

  return (
    <div className="main-pane">
      <div className="topbar">
        <div className="topbar-left">
          <Bot size={16} color="var(--accent)" />
          <span className="topbar-title">Subagents & 背景任務</span>
          <span className="badge badge-muted">{rows.length} 筆</span>
        </div>
        <div className="topbar-right">
          <button type="button" className="btn" onClick={() => void refreshList()} disabled={loading}>
            <RefreshCw size={13} /> 重新整理
          </button>
        </div>
      </div>

      <div className="split-pane">
        <div className="split-left">
          {rows.length === 0 ? (
            <div style={{ padding: "14px 8px", color: "var(--text-muted)", fontSize: 12.5 }}>
              目前此對話沒有執行中或已完成的 Subagent / 背景任務。
            </div>
          ) : (
            rows.map((row) => {
              const running = row.status === "running" || row.status === "waiting";
              return (
                <div
                  key={row.id}
                  className="card"
                  style={{
                    cursor: "pointer",
                    marginBottom: 8,
                    padding: "10px 12px",
                    borderColor: selectedId === row.id ? "var(--accent)" : undefined,
                  }}
                  onClick={() => setSelectedId(row.id)}
                >
                  <div className="card-head" style={{ marginBottom: 4 }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                      {running && <Loader2 size={13} className="spin" color="var(--accent)" />}
                      <strong style={{ fontSize: 13 }}>{row.title || row.name}</strong>
                    </div>
                    <span
                      className={`badge ${
                        row.status === "failed" || row.error
                          ? "badge-danger"
                          : running
                          ? "badge-info"
                          : "badge-ok"
                      }`}
                    >
                      {row.status}
                    </span>
                  </div>
                  <div style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 6 }}>
                    {row.description || row.activity || row.kind}
                  </div>
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      fontSize: 11.5,
                      color: "var(--text-muted)",
                    }}
                  >
                    <span>
                      {row.model || row.kind} · {row.elapsedS.toFixed(1)}s · ↑{row.promptTokens} ↓
                      {row.completionTokens}
                    </span>
                    {row.stoppable && running && (
                      <button
                        type="button"
                        className="btn btn-danger"
                        style={{ padding: "2px 8px", fontSize: 11.5 }}
                        onClick={(e) => {
                          e.stopPropagation();
                          void handleStop(row.id);
                        }}
                      >
                        <Square size={11} /> 停止
                      </button>
                    )}
                  </div>
                </div>
              );
            })
          )}
        </div>

        <div className="split-right">
          {!detail ? (
            <div className="empty-pane-state">
              <Bot size={24} />
              <div className="empty-pane-title">檢視 Subagent 執行軌跡</div>
              <div className="empty-pane-sub">
                點選左側任一 Subagent 或背景任務，即可檢視結構化 Timeline 與完整輸出。
              </div>
            </div>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
              <div className="card" style={{ marginBottom: 0 }}>
                <div className="card-head">
                  <div>
                    <h3 className="card-title">{detail.title || detail.name}</h3>
                    <div style={{ fontSize: 12.5, color: "var(--text-muted)", marginTop: 2 }}>
                      {detail.description || detail.activity}
                    </div>
                  </div>
                  <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                    <div className="subtabs">
                      <button
                        type="button"
                        className={`subtab${!showRawLog ? " active" : ""}`}
                        onClick={() => setShowRawLog(false)}
                      >
                        Timeline ({detail.timeline.items.length})
                      </button>
                      <button
                        type="button"
                        className={`subtab${showRawLog ? " active" : ""}`}
                        onClick={() => setShowRawLog(true)}
                      >
                        <Terminal size={12} /> Raw Log ({detail.log.length})
                      </button>
                    </div>
                    {detail.stoppable && detail.status === "running" && (
                      <button
                        type="button"
                        className="btn btn-danger"
                        onClick={() => void handleStop(detail.id)}
                      >
                        <Square size={12} /> 停止
                      </button>
                    )}
                  </div>
                </div>

                {detail.blockedReason && (
                  <div className="badge badge-warn" style={{ marginTop: 6 }}>
                    阻塞中：{detail.blockedReason}
                  </div>
                )}
                {detail.error && (
                  <div className="badge badge-danger" style={{ marginTop: 6 }}>
                    錯誤：{detail.error}
                  </div>
                )}
                {detail.timeline.finalResult && (
                  <div style={{ marginTop: 10 }}>
                    <div style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 4 }}>
                      最終回傳結果（{detail.timeline.finalStop || "completed"}）
                    </div>
                    <VirtualizedBlock
                      text={detail.timeline.finalResult}
                      language="markdown"
                      maxHeight={240}
                    />
                  </div>
                )}
              </div>

              {showRawLog ? (
                <VirtualizedBlock
                  text={detail.log.join("\n") || "(無原始日誌)"}
                  language="log"
                  maxHeight={520}
                />
              ) : (
                <div>
                  {detail.timeline.droppedCount > 0 && (
                    <div className="badge badge-muted" style={{ marginBottom: 8 }}>
                      已省略較早的 {detail.timeline.droppedCount} 筆時間軸事件
                    </div>
                  )}
                  {detail.timeline.items.length === 0 ? (
                    <div style={{ color: "var(--text-muted)", fontSize: 13 }}>尚無結構化 Timeline 事件。</div>
                  ) : (
                    <div className="flat-list">{detail.timeline.items.map(renderTimelineItem)}</div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
