/** IDE-style Open Folder dialog supporting both native OS folder picker and in-app visual filesystem browser. */

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowUp,
  ChevronRight,
  Folder,
  FolderGit2,
  FolderOpen,
  HardDrive,
  Loader2,
  Search,
  Shield,
  X,
} from "lucide-react";
import { api } from "../api/client";
import type { BrowseDirsPayload } from "../types";

interface FolderPickerModalProps {
  open: boolean;
  initialPath?: string;
  onClose: () => void;
  onSelectFolder: (path: string, name?: string) => Promise<void>;
}

export const FolderPickerModal: React.FC<FolderPickerModalProps> = ({
  open,
  initialPath = "",
  onClose,
  onSelectFolder,
}) => {
  const [data, setData] = useState<BrowseDirsPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [pickingNative, setPickingNative] = useState(false);
  const [opening, setOpening] = useState(false);
  const [pathInput, setPathInput] = useState("");
  const [filter, setFilter] = useState("");
  const [error, setError] = useState("");
  const folderListRef = useRef<HTMLDivElement | null>(null);

  const loadDir = useCallback(async (targetPath: string) => {
    setLoading(true);
    setError("");
    try {
      const res = await api.browseDirs(targetPath);
      setData(res);
      setPathInput(res.current);
      setFilter("");
    } catch (err) {
      setError(err instanceof Error ? err.message : "無法讀取資料夾清單");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!open) return;
    void loadDir(initialPath);
  }, [open, initialPath, loadDir]);

  useEffect(() => {
    if (folderListRef.current) {
      folderListRef.current.scrollTop = 0;
    }
  }, [data?.current]);

  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  const filteredEntries = useMemo(() => {
    if (!data) return [];
    const q = filter.trim().toLowerCase();
    if (!q) return data.entries;
    return data.entries.filter((entry) => entry.name.toLowerCase().includes(q));
  }, [data, filter]);

  if (!open) return null;

  const handleNativePicker = async () => {
    setPickingNative(true);
    setError("");
    try {
      const res = await api.pickFolder();
      if (!res.cancelled && res.path) {
        setOpening(true);
        await onSelectFolder(res.path);
        onClose();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "系統原生資料夾選擇器啟動失敗，請改用下方瀏覽器");
    } finally {
      setPickingNative(false);
      setOpening(false);
    }
  };

  const handleConfirmPath = async (targetPath: string) => {
    const cleaned = targetPath.trim();
    if (!cleaned) return;
    setOpening(true);
    setError("");
    try {
      await onSelectFolder(cleaned);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "無法開啟此資料夾");
    } finally {
      setOpening(false);
    }
  };

  const handlePathSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = pathInput.trim();
    if (!cleaned) {
      void loadDir("");
      return;
    }
    void loadDir(cleaned);
  };

  const canOpenCurrent = Boolean(pathInput.trim() || data?.current);

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div
        className="modal-card"
        style={{ width: 680 }}
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label="開啟本機資料夾"
      >
        <div className="card-head" style={{ marginBottom: 12 }}>
          <div style={{ display: "flex", alignItems: "center", gap: 9 }}>
            <FolderOpen size={18} color="var(--accent)" />
            <h3 className="modal-title">開啟專案資料夾</h3>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
            <button
              type="button"
              className="btn"
              onClick={() => void handleNativePicker()}
              disabled={pickingNative || opening}
              title="呼叫作業系統原生檔案總管選擇資料夾"
            >
              {pickingNative ? <Loader2 size={14} className="spin" /> : <FolderOpen size={14} />}
              系統原生選擇器
            </button>
            <button type="button" className="btn-icon" onClick={onClose} title="關閉 (Esc)">
              <X size={16} />
            </button>
          </div>
        </div>

        {/* Direct path bar */}
        <form onSubmit={handlePathSubmit} style={{ display: "flex", gap: 8, marginBottom: 8 }}>
          <input
            className="input"
            style={{ flex: 1, fontFamily: "var(--font-mono)", fontSize: 12.5 }}
            value={pathInput}
            onChange={(e) => setPathInput(e.target.value)}
            placeholder="貼上或輸入本機資料夾路徑（例如 D:\Projects\my_app）"
          />
          <button type="submit" className="btn" disabled={loading}>
            前往
          </button>
        </form>

        {/* Breadcrumbs + search filter */}
        <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          <div className="breadcrumb-bar" style={{ flex: 1, minWidth: 220 }}>
            <button
              type="button"
              className="breadcrumb-seg"
              onClick={() => void loadDir("")}
              title="所有磁碟機 / 根目錄"
            >
              <HardDrive size={12} style={{ verticalAlign: "-2px" }} />
            </button>
            {(data?.breadcrumbs ?? []).map((seg, idx) => (
              <React.Fragment key={`${seg.path}-${idx}`}>
                <ChevronRight size={11} color="var(--text-muted)" />
                <button
                  type="button"
                  className="breadcrumb-seg"
                  onClick={() => void loadDir(seg.path)}
                >
                  {seg.name}
                </button>
              </React.Fragment>
            ))}
          </div>

          <div style={{ position: "relative", width: 170 }}>
            <Search
              size={13}
              color="var(--text-muted)"
              style={{ position: "absolute", left: 9, top: "50%", transform: "translateY(-50%)" }}
            />
            <input
              className="input"
              style={{ width: "100%", paddingLeft: 28, fontSize: 12.5 }}
              value={filter}
              onChange={(e) => setFilter(e.target.value)}
              placeholder="篩選資料夾..."
            />
          </div>
        </div>

        {/* Two-column explorer */}
        <div className="folder-browser-grid">
          <div className="folder-quick">
            <div
              style={{
                fontSize: 11,
                fontWeight: 600,
                color: "var(--text-muted)",
                padding: "4px 6px",
                letterSpacing: "0.04em",
                textTransform: "uppercase",
              }}
            >
              快速存取
            </div>
            {(data?.quickAccess ?? []).map((qa) => (
              <button
                key={qa.path || "roots"}
                type="button"
                className={`tree-row${data?.current === qa.path ? " selected" : ""}`}
                style={{ border: "none", width: "100%", textAlign: "left" }}
                onClick={() => void loadDir(qa.path)}
                title={qa.path}
              >
                <HardDrive size={13} color="var(--text-muted)" />
                <span style={{ overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                  {qa.label}
                </span>
              </button>
            ))}
          </div>

          <div className="folder-list" ref={folderListRef}>
            {data?.current && (
              <div
                className="tree-row"
                onClick={() => void loadDir(data.parent)}
                title="回到上一層"
              >
                <ArrowUp size={14} color="var(--text-muted)" />
                <span>..（上一層）</span>
              </div>
            )}

            {loading ? (
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                  padding: 18,
                  color: "var(--text-muted)",
                  fontSize: 13,
                }}
              >
                <Loader2 size={14} className="spin" />
                正在讀取資料夾...
              </div>
            ) : filteredEntries.length === 0 ? (
              <div style={{ padding: 18, color: "var(--text-muted)", fontSize: 13 }}>
                {filter ? "沒有符合篩選條件的子資料夾" : "此目錄下沒有子資料夾"}
              </div>
            ) : (
              filteredEntries.map((entry) => (
                <div
                  key={entry.path}
                  className="tree-row"
                  style={{ justifyContent: "space-between" }}
                  onClick={() => void loadDir(entry.path)}
                  onDoubleClick={() => void handleConfirmPath(entry.path)}
                  title={`${entry.path}（點擊進入，雙擊直接開啟）`}
                >
                  <div style={{ display: "flex", alignItems: "center", gap: 7, minWidth: 0 }}>
                    {entry.isGit ? (
                      <FolderGit2 size={14} color="var(--accent)" />
                    ) : (
                      <Folder size={14} color="var(--text-secondary)" />
                    )}
                    <span
                      style={{
                        overflow: "hidden",
                        textOverflow: "ellipsis",
                        whiteSpace: "nowrap",
                      }}
                    >
                      {entry.name}
                    </span>
                  </div>
                  <div style={{ display: "flex", alignItems: "center", gap: 5, flexShrink: 0 }}>
                    {entry.isGit && <span className="badge badge-info">Git</span>}
                    {entry.hasPenna && (
                      <span className="badge badge-warn" title="此資料夾包含 .penna 設定">
                        <Shield size={10} /> .penna
                      </span>
                    )}
                  </div>
                </div>
              ))
            )}
          </div>
        </div>

        {error && (
          <div style={{ color: "var(--rose)", fontSize: 12.5, marginBottom: 8 }}>{error}</div>
        )}

        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 10,
            paddingTop: 4,
          }}
        >
          <span
            style={{
              fontSize: 12,
              color: "var(--text-muted)",
              overflow: "hidden",
              textOverflow: "ellipsis",
              whiteSpace: "nowrap",
            }}
          >
            開啟後會自動檢查 Workspace Trust（與 Penna TUI 共用 trust.json）
          </span>
          <div style={{ display: "flex", gap: 8, flexShrink: 0 }}>
            <button type="button" className="btn" onClick={onClose} disabled={opening}>
              取消
            </button>
            <button
              type="button"
              className="btn btn-primary"
              disabled={opening || !canOpenCurrent}
              onClick={() => void handleConfirmPath(pathInput.trim() || data?.current || "")}
            >
              {opening ? (
                <>
                  <Loader2 size={14} className="spin" /> 開啟中...
                </>
              ) : (
                "開啟此資料夾"
              )}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};
