/** Collapsible right-side Artifact Drawer with sandboxed iframe preview, version switching, and review actions. */

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Check,
  Code2,
  Download,
  Eye,
  Loader2,
  Lock,
  MessageSquarePlus,
  Trash2,
  X,
} from "lucide-react";
import {
  artifactPreviewUrl,
  deleteArtifact,
  exportArtifact,
  getArtifact,
  listArtifacts,
  reviewArtifact,
} from "../../api/artifacts";
import type { ArtifactDetailResponse, ArtifactSummary } from "../../types";
import { MarkdownContent, VirtualizedBlock } from "../VirtualizedBlock";
import { artifactFormatIcon, formatReviewBadge } from "./ArtifactCard";

export type ArtifactRenderMode = "markdown" | "sandbox_frame" | "image" | "code" | "binary";

export function artifactRenderMode(format: string, isBinary: boolean): ArtifactRenderMode {
  const fmt = format.toLowerCase();
  if (fmt === "png" || fmt === "webp" || fmt === "jpg" || fmt === "jpeg") {
    return "image";
  }
  if (fmt === "html" || fmt === "svg") {
    return "sandbox_frame";
  }
  if (isBinary) {
    return "binary";
  }
  if (fmt === "markdown" || fmt === "md") {
    return "markdown";
  }
  return "code";
}

export function buildExportDefaultPath(artifact: ArtifactSummary): string {
  const ext = artifact.ext ? (artifact.ext.startsWith(".") ? artifact.ext : `.${artifact.ext}`) : "";
  return `${artifact.id}${ext}`;
}

export function countPendingArtifactReviews(artifacts: readonly ArtifactSummary[]): number {
  let count = 0;
  for (const item of artifacts) {
    if (item.reviewState === "pending_review") count += 1;
  }
  return count;
}

export function resolveArtifactTargetVersion(
  activeArtifact: Pick<ArtifactSummary, "id" | "version"> | null,
  versionSelection: { artifactId: string; version: number } | null
): number | null {
  if (!activeArtifact) return null;
  if (versionSelection && versionSelection.artifactId === activeArtifact.id) {
    return versionSelection.version;
  }
  return activeArtifact.version;
}

function formatByteSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes < 1024) return `${Math.max(0, bytes)} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export interface ArtifactDrawerProps {
  open: boolean;
  projectId: string;
  sessionId: string;
  artifacts: readonly ArtifactSummary[];
  selectedId: string | null;
  initialDetail?: ArtifactDetailResponse | null;
  readOnly?: boolean;
  onSelectArtifact: (artifactId: string) => void;
  onClose: () => void;
  onArtifactChanged?: (artifact: ArtifactSummary) => void;
  onArtifactDeleted?: (deletedId: string) => void;
  onArtifactsSynced?: (artifacts: ArtifactSummary[]) => void;
  onNotify?: (text: string, isError?: boolean) => void;
}

export const ArtifactDrawer: React.FC<ArtifactDrawerProps> = ({
  open,
  projectId,
  sessionId,
  artifacts,
  selectedId,
  initialDetail = null,
  readOnly = false,
  onSelectArtifact,
  onClose,
  onArtifactChanged,
  onArtifactDeleted,
  onArtifactsSynced,
  onNotify,
}) => {
  const [detail, setDetail] = useState<ArtifactDetailResponse | null>(initialDetail);
  const [versionSelection, setVersionSelection] = useState<{
    artifactId: string;
    version: number;
  } | null>(
    initialDetail
      ? { artifactId: initialDetail.artifact.id, version: initialDetail.version }
      : null
  );
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState("");
  const [remoteReadOnly, setRemoteReadOnly] = useState(readOnly);
  const [showSource, setShowSource] = useState(false);

  const [busyAction, setBusyAction] = useState<string>("");
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const [feedbackNote, setFeedbackNote] = useState("");
  const [exportOpen, setExportOpen] = useState(false);
  const [exportPath, setExportPath] = useState("");
  const [exportOverwrite, setExportOverwrite] = useState(false);
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  const cancelDeleteRef = useRef<HTMLButtonElement | null>(null);

  const activeArtifact = useMemo(() => {
    if (artifacts.length === 0) return null;
    if (selectedId) {
      const matched = artifacts.find((a) => a.id === selectedId);
      if (matched) return matched;
    }
    return artifacts[0];
  }, [artifacts, selectedId]);

  const effectiveVersion = resolveArtifactTargetVersion(activeArtifact, versionSelection);

  const effectiveReadOnly = readOnly || remoteReadOnly || Boolean(detail?.readOnly);

  useEffect(() => {
    setRemoteReadOnly(readOnly);
  }, [readOnly]);

  useEffect(() => {
    if (!open || !projectId || !sessionId) return;
    let cancelled = false;
    void listArtifacts(projectId, sessionId)
      .then((res) => {
        if (cancelled) return;
        setRemoteReadOnly(Boolean(res.readOnly));
        onArtifactsSynced?.(res.artifacts);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        const msg = err instanceof Error ? err.message : String(err);
        onNotify?.(`同步產出物清單失敗：${msg}`, true);
      });
    return () => {
      cancelled = true;
    };
  }, [open, projectId, sessionId, onArtifactsSynced]);

  useEffect(() => {
    if (!activeArtifact) {
      setVersionSelection(
        initialDetail
          ? { artifactId: initialDetail.artifact.id, version: initialDetail.version }
          : null
      );
      setDetail(initialDetail);
      return;
    }
    if (selectedId !== activeArtifact.id) {
      onSelectArtifact(activeArtifact.id);
    }
    setVersionSelection({ artifactId: activeArtifact.id, version: activeArtifact.version });
    setShowSource(false);
    setFeedbackOpen(false);
    setFeedbackNote(activeArtifact.reviewNote || "");
    setExportOpen(false);
    setExportPath(buildExportDefaultPath(activeArtifact));
    setExportOverwrite(false);
    setConfirmDeleteOpen(false);
  }, [activeArtifact?.id, activeArtifact?.version, initialDetail, onSelectArtifact, selectedId]);

  useEffect(() => {
    if (confirmDeleteOpen) {
      cancelDeleteRef.current?.focus();
    }
  }, [confirmDeleteOpen]);

  useEffect(() => {
    if (!open || !projectId || !sessionId || !activeArtifact) return;
    const targetVersion = effectiveVersion ?? activeArtifact.version;
    if (
      initialDetail &&
      initialDetail.artifact.id === activeArtifact.id &&
      initialDetail.version === targetVersion
    ) {
      setDetail(initialDetail);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setLoadError("");
    void getArtifact(projectId, sessionId, activeArtifact.id, targetVersion)
      .then((res) => {
        if (cancelled) return;
        setDetail(res);
        setRemoteReadOnly(Boolean(res.readOnly));
      })
      .catch((err) => {
        if (cancelled) return;
        setLoadError(err instanceof Error ? err.message : "無法載入產出內容");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, projectId, sessionId, activeArtifact?.id, activeArtifact?.version, effectiveVersion, initialDetail]);

  const handleApprove = useCallback(async () => {
    if (!activeArtifact || effectiveReadOnly || busyAction) return;
    setBusyAction("approve");
    try {
      const res = await reviewArtifact(projectId, sessionId, activeArtifact.id, {
        state: "approved",
        note: "",
        enqueueFeedback: false,
      });
      onArtifactChanged?.(res.artifact);
      setDetail((prev) =>
        prev && prev.artifact.id === res.artifact.id
          ? { ...prev, artifact: res.artifact }
          : prev
      );
      onNotify?.(`已核准「${res.artifact.title || res.artifact.id}」`);
    } catch (err) {
      onNotify?.(err instanceof Error ? err.message : "核准失敗", true);
    } finally {
      setBusyAction("");
    }
  }, [activeArtifact, busyAction, effectiveReadOnly, onArtifactChanged, onNotify, projectId, sessionId]);

  const handleSubmitFeedback = useCallback(async () => {
    if (!activeArtifact || effectiveReadOnly || busyAction) return;
    const trimmed = feedbackNote.trim();
    if (!trimmed) {
      onNotify?.("請輸入修改回饋說明", true);
      return;
    }
    setBusyAction("feedback");
    try {
      const res = await reviewArtifact(projectId, sessionId, activeArtifact.id, {
        state: "changes_requested",
        note: trimmed,
        enqueueFeedback: true,
      });
      onArtifactChanged?.(res.artifact);
      setDetail((prev) =>
        prev && prev.artifact.id === res.artifact.id
          ? { ...prev, artifact: res.artifact }
          : prev
      );
      setFeedbackOpen(false);
      onNotify?.(
        res.feedbackQueued ? "已送出修改回饋並排入下一回合" : "已標記需修改並儲存回饋"
      );
    } catch (err) {
      onNotify?.(err instanceof Error ? err.message : "送出回饋失敗", true);
    } finally {
      setBusyAction("");
    }
  }, [
    activeArtifact,
    busyAction,
    effectiveReadOnly,
    feedbackNote,
    onArtifactChanged,
    onNotify,
    projectId,
    sessionId,
  ]);

  const handleExport = useCallback(async () => {
    if (!activeArtifact || effectiveReadOnly || busyAction) return;
    const targetPath = exportPath.trim();
    if (!targetPath) {
      onNotify?.("請輸入匯出檔案路徑", true);
      return;
    }
    setBusyAction("export");
    try {
      const res = await exportArtifact(projectId, sessionId, activeArtifact.id, {
        path: targetPath,
        overwrite: exportOverwrite,
      });
      onArtifactChanged?.(res.artifact);
      setExportOpen(false);
      onNotify?.(`已匯出至 ${res.exportPath}`);
    } catch (err) {
      onNotify?.(err instanceof Error ? err.message : "匯出失敗", true);
    } finally {
      setBusyAction("");
    }
  }, [
    activeArtifact,
    busyAction,
    effectiveReadOnly,
    exportOverwrite,
    exportPath,
    onArtifactChanged,
    onNotify,
    projectId,
    sessionId,
  ]);

  const handleDelete = useCallback(async () => {
    if (!activeArtifact || effectiveReadOnly || busyAction) return;
    setBusyAction("delete");
    try {
      const res = await deleteArtifact(projectId, sessionId, activeArtifact.id);
      setConfirmDeleteOpen(false);
      onArtifactDeleted?.(res.deletedId);
      onNotify?.(`已刪除產出「${activeArtifact.title || res.deletedId}」`);
    } catch (err) {
      onNotify?.(err instanceof Error ? err.message : "刪除失敗", true);
    } finally {
      setBusyAction("");
    }
  }, [activeArtifact, busyAction, effectiveReadOnly, onArtifactDeleted, onNotify, projectId, sessionId]);

  if (!open) return null;

  const versions = activeArtifact
    ? Array.from(
        new Set(
          activeArtifact.historyVersions.length > 0
            ? activeArtifact.historyVersions
            : [activeArtifact.version]
        )
      ).sort((a, b) => b - a)
    : [];

  const activeVersion = effectiveVersion ?? detail?.version ?? activeArtifact?.version ?? 1;
  const displayedArtifact =
    detail && activeArtifact && detail.artifact.id === activeArtifact.id
      ? { ...activeArtifact, ...detail.artifact }
      : activeArtifact;
  const badge = displayedArtifact ? formatReviewBadge(displayedArtifact.reviewState) : null;
  const renderMode = displayedArtifact
    ? artifactRenderMode(displayedArtifact.format, Boolean(detail?.isBinary))
    : "code";
  const previewSrc =
    detail?.previewUrl ||
    (displayedArtifact
      ? artifactPreviewUrl(projectId, sessionId, displayedArtifact.id, activeVersion)
      : "");

  return (
    <aside className="artifact-drawer" aria-label="產出預覽面板">
      <div className="artifact-drawer-head">
        <div className="artifact-drawer-title-group">
          <strong>Artifacts</strong>
          <span className="artifact-count-pill">{artifacts.length}</span>
        </div>
        <button
          type="button"
          className="btn-icon"
          onClick={onClose}
          title="收合產出面板"
          aria-label="收合產出面板"
        >
          <X size={15} />
        </button>
      </div>

      {artifacts.length > 0 && (
        <div className="artifact-selector-strip" role="tablist" aria-label="選擇產出">
          {artifacts.map((item) => {
            const isSelected = activeArtifact?.id === item.id;
            const itemPending = item.reviewState === "pending_review";
            return (
              <button
                key={item.id}
                type="button"
                role="tab"
                aria-selected={isSelected}
                className={`artifact-selector-tab${isSelected ? " active" : ""}`}
                onClick={() => onSelectArtifact(item.id)}
              >
                {artifactFormatIcon(item.format)}
                <span className="artifact-tab-label">{item.title || item.id}</span>
                <span className="mono artifact-tab-ver">v{item.version}</span>
                {itemPending && (
                  <span className="artifact-pending-dot" aria-label="待審閱" />
                )}
              </button>
            );
          })}
        </div>
      )}

      {!displayedArtifact ? (
        <div className="artifact-empty-state">
          <p>此對話目前尚無產出。</p>
          <span>當代理程式建立報告、HTML 預覽或圖表時，會自動顯示於此處。</span>
        </div>
      ) : (
        <>
          <div className="artifact-meta-bar">
            <div className="artifact-meta-info">
              <div className="artifact-meta-heading">
                <span className="artifact-meta-title">
                  {displayedArtifact.title || displayedArtifact.id}
                </span>
                {badge && (
                  <span className={`artifact-review-badge ${badge.className}`}>{badge.label}</span>
                )}
              </div>
              <div className="artifact-meta-sub mono">
                {displayedArtifact.id} · {displayedArtifact.kind}/{displayedArtifact.format} ·{" "}
                {formatByteSize(displayedArtifact.sizeBytes)}
              </div>
            </div>

            <div className="artifact-meta-controls">
              {renderMode === "sandbox_frame" && (
                <button
                  type="button"
                  className="btn artifact-mini-btn"
                  onClick={() => setShowSource((v) => !v)}
                >
                  {showSource ? <Eye size={12} /> : <Code2 size={12} />}
                  <span>{showSource ? "預覽" : "原始碼"}</span>
                </button>
              )}
              <select
                className="artifact-version-select mono"
                aria-label="選擇版本"
                value={String(activeVersion)}
                onChange={(e) => {
                  if (activeArtifact) {
                    setVersionSelection({
                      artifactId: activeArtifact.id,
                      version: Number(e.target.value),
                    });
                  }
                }}
              >
                {versions.map((v) => (
                  <option key={v} value={String(v)}>
                    v{v}
                  </option>
                ))}
              </select>
            </div>
          </div>

          {effectiveReadOnly && (
            <div className="artifact-readonly-notice" role="status">
              <Lock size={13} aria-hidden="true" />
              <span>唯讀模式：目前由其他介面持有 Session 控制鎖，已停用審閱、匯出與刪除。</span>
            </div>
          )}

          {displayedArtifact.reviewNote && !feedbackOpen && (
            <div className="artifact-review-note">
              <strong>審閱備註：</strong>
              <span>{displayedArtifact.reviewNote}</span>
            </div>
          )}

          <div className="artifact-body">
            {loading && (
              <div className="artifact-loading-state">
                <Loader2 size={16} className="spin" />
                <span>載入產出內容…</span>
              </div>
            )}
            {!loading && loadError && (
              <div className="artifact-error-state" role="alert">
                {loadError}
              </div>
            )}
            {!loading && !loadError && renderMode === "markdown" && (
              <div className="artifact-markdown-wrap">
                <MarkdownContent text={detail?.content ?? ""} />
              </div>
            )}
            {!loading && !loadError && renderMode === "sandbox_frame" && !showSource && (
              <iframe
                sandbox="allow-scripts"
                referrerPolicy="no-referrer"
                title={displayedArtifact.title || displayedArtifact.id}
                src={previewSrc}
                className="artifact-preview-frame"
              />
            )}
            {!loading && !loadError && renderMode === "sandbox_frame" && showSource && (
              <div className="artifact-code-wrap">
                <VirtualizedBlock
                  text={detail?.content ?? ""}
                  language={displayedArtifact.format}
                  maxHeight={560}
                  title={displayedArtifact.filename || displayedArtifact.id}
                />
              </div>
            )}
            {!loading && !loadError && renderMode === "image" && (
              <div className="artifact-image-wrap">
                <img
                  src={previewSrc}
                  alt={displayedArtifact.title || displayedArtifact.id}
                  className="artifact-preview-img"
                />
              </div>
            )}
            {!loading && !loadError && renderMode === "code" && (
              <div className="artifact-code-wrap">
                <VirtualizedBlock
                  text={detail?.content ?? ""}
                  language={displayedArtifact.format}
                  maxHeight={560}
                  title={displayedArtifact.filename || displayedArtifact.id}
                />
              </div>
            )}
            {!loading && !loadError && renderMode === "binary" && (
              <div className="artifact-empty-state">
                <p>二進位檔案無法直接預覽。</p>
                <span>
                  {displayedArtifact.filename} · {formatByteSize(displayedArtifact.sizeBytes)}
                </span>
              </div>
            )}
          </div>

          <div className="artifact-action-bar">
            <div className="artifact-action-row">
              <button
                type="button"
                className="btn artifact-btn-approve"
                disabled={effectiveReadOnly || Boolean(busyAction)}
                onClick={() => void handleApprove()}
              >
                <Check size={13} />
                <span>核准</span>
              </button>
              <button
                type="button"
                className="btn"
                disabled={effectiveReadOnly || Boolean(busyAction)}
                onClick={() => {
                  setFeedbackOpen((v) => !v);
                  setExportOpen(false);
                  setConfirmDeleteOpen(false);
                }}
              >
                <MessageSquarePlus size={13} />
                <span>回饋</span>
              </button>
              <button
                type="button"
                className="btn"
                disabled={effectiveReadOnly || Boolean(busyAction)}
                onClick={() => {
                  setExportOpen((v) => !v);
                  setFeedbackOpen(false);
                  setConfirmDeleteOpen(false);
                }}
              >
                <Download size={13} />
                <span>匯出</span>
              </button>
              <button
                type="button"
                className="btn artifact-btn-danger"
                disabled={effectiveReadOnly || Boolean(busyAction)}
                onClick={() => {
                  setConfirmDeleteOpen((v) => !v);
                  setFeedbackOpen(false);
                  setExportOpen(false);
                }}
              >
                <Trash2 size={13} />
                <span>刪除</span>
              </button>
            </div>

            {feedbackOpen && !effectiveReadOnly && (
              <div className="artifact-inline-panel">
                <textarea
                  className="artifact-inline-textarea"
                  rows={3}
                  placeholder="輸入需要修改的地方（送出後將排入下一回合）…"
                  value={feedbackNote}
                  onChange={(e) => setFeedbackNote(e.target.value)}
                />
                <div className="artifact-inline-actions">
                  <button
                    type="button"
                    className="btn"
                    onClick={() => setFeedbackOpen(false)}
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary"
                    disabled={Boolean(busyAction)}
                    onClick={() => void handleSubmitFeedback()}
                  >
                    送出回饋
                  </button>
                </div>
              </div>
            )}

            {exportOpen && !effectiveReadOnly && (
              <div className="artifact-inline-panel">
                <input
                  type="text"
                  className="artifact-inline-input mono"
                  aria-label="匯出路徑"
                  value={exportPath}
                  onChange={(e) => setExportPath(e.target.value)}
                />
                <label className="artifact-overwrite-label">
                  <input
                    type="checkbox"
                    checked={exportOverwrite}
                    onChange={(e) => setExportOverwrite(e.target.checked)}
                  />
                  <span>覆蓋既有檔案</span>
                </label>
                <div className="artifact-inline-actions">
                  <button
                    type="button"
                    className="btn"
                    onClick={() => setExportOpen(false)}
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary"
                    disabled={Boolean(busyAction)}
                    onClick={() => void handleExport()}
                  >
                    確認匯出
                  </button>
                </div>
              </div>
            )}

            {confirmDeleteOpen && !effectiveReadOnly && (
              <div className="artifact-inline-panel is-danger">
                <span className="artifact-confirm-text">
                  確定刪除「{displayedArtifact.title || displayedArtifact.id}」？
                </span>
                <div className="artifact-inline-actions">
                  <button
                    ref={cancelDeleteRef}
                    type="button"
                    className="btn"
                    onClick={() => setConfirmDeleteOpen(false)}
                  >
                    取消
                  </button>
                  <button
                    type="button"
                    className="btn artifact-btn-danger-solid"
                    disabled={Boolean(busyAction)}
                    onClick={() => void handleDelete()}
                  >
                    確認刪除
                  </button>
                </div>
              </div>
            )}
          </div>
        </>
      )}
    </aside>
  );
};
