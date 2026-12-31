/** Workspace file explorer, direct editor with CAS save, Git Diff viewer, and Sandboxed Preview. */

import React, { useCallback, useEffect, useState } from "react";
import {
  ChevronDown,
  ChevronRight,
  Eye,
  FileCode2,
  FilePlus,
  Folder,
  FolderOpen,
  FolderPlus,
  GitBranch,
  Image as ImageIcon,
  Paperclip,
  Pencil,
  RefreshCw,
  Save,
  ShieldCheck,
  Trash2,
} from "lucide-react";
import { api } from "../api/client";
import { formatByteSize, isRasterImagePath } from "../api/imagePrep";
import type { FileEntry, FileReadPayload, GitDiffPayload } from "../types";
import { VirtualizedBlock } from "./VirtualizedBlock";

interface FilesViewProps {
  projectId: string;
  projectName: string;
  onNotify: (msg: string, isError?: boolean) => void;
  onAttachToChat?: (workspacePath: string) => void;
}

type RightTab = "editor" | "diff" | "preview";

export const FilesView: React.FC<FilesViewProps> = ({
  projectId,
  projectName,
  onNotify,
  onAttachToChat,
}) => {
  const [treeMap, setTreeMap] = useState<Record<string, FileEntry[]>>({});
  const [expanded, setExpanded] = useState<Record<string, boolean>>({ "": true });
  const [loadingDir, setLoadingDir] = useState<Record<string, boolean>>({});
  const [selectedPath, setSelectedPath] = useState("");
  const [fileData, setFileData] = useState<FileReadPayload | null>(null);
  const [editorText, setEditorText] = useState("");
  const [dirty, setDirty] = useState(false);
  const [saving, setSaving] = useState(false);
  const [rightTab, setRightTab] = useState<RightTab>("editor");
  const [gitDiff, setGitDiff] = useState<GitDiffPayload | null>(null);
  const [loadingDiff, setLoadingDiff] = useState(false);
  const [previewKey, setPreviewKey] = useState(0);

  const loadDir = useCallback(
    async (relPath: string) => {
      if (!projectId) return;
      setLoadingDir((prev) => ({ ...prev, [relPath]: true }));
      try {
        const res = await api.listFiles(projectId, relPath);
        setTreeMap((prev) => ({ ...prev, [relPath]: res.entries }));
      } catch (err) {
        onNotify(err instanceof Error ? err.message : "讀取目錄失敗", true);
      } finally {
        setLoadingDir((prev) => ({ ...prev, [relPath]: false }));
      }
    },
    [projectId, onNotify]
  );

  const loadGitDiff = useCallback(async () => {
    if (!projectId) return;
    setLoadingDiff(true);
    try {
      const res = await api.gitDiff(projectId);
      setGitDiff(res);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "讀取 Git Diff 失敗", true);
    } finally {
      setLoadingDiff(false);
    }
  }, [projectId, onNotify]);

  useEffect(() => {
    setTreeMap({});
    setExpanded({ "": true });
    setSelectedPath("");
    setFileData(null);
    setEditorText("");
    setDirty(false);
    setGitDiff(null);
    if (projectId) {
      void loadDir("");
      void loadGitDiff();
    }
  }, [projectId, loadDir, loadGitDiff]);

  const openFile = async (relPath: string) => {
    if (dirty && !window.confirm("目前檔案有未儲存的修改，確定要切換並捨棄變更嗎？")) {
      return;
    }
    setSelectedPath(relPath);
    try {
      const data = await api.readFile(projectId, relPath);
      setFileData(data);
      setEditorText(data.content);
      setDirty(false);
      if (data.previewable && rightTab === "preview") {
        setPreviewKey((k) => k + 1);
      } else if (!data.previewable && rightTab === "preview") {
        setRightTab("editor");
      }
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "讀取檔案失敗", true);
    }
  };

  const saveFile = useCallback(async () => {
    if (!fileData || !selectedPath || saving || fileData.isBinary || fileData.tooLarge || fileData.truncated) return;
    setSaving(true);
    try {
      const res = await api.writeFile(projectId, selectedPath, editorText, fileData.sha256);
      setFileData({
        ...fileData,
        content: editorText,
        size: res.size,
        mtime: res.mtime,
        sha256: res.sha256,
      });
      setDirty(false);
      setPreviewKey((k) => k + 1);
      onNotify(`已儲存 ${selectedPath}`);
      void loadGitDiff();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "儲存失敗", true);
    } finally {
      setSaving(false);
    }
  }, [fileData, selectedPath, saving, projectId, editorText, onNotify, loadGitDiff]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
        if (rightTab === "editor" && selectedPath && dirty && fileData && !fileData.isBinary && !fileData.tooLarge && !fileData.truncated) {
          e.preventDefault();
          void saveFile();
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [rightTab, selectedPath, dirty, fileData, saveFile]);

  const toggleDir = (relPath: string) => {
    const next = !expanded[relPath];
    setExpanded((prev) => ({ ...prev, [relPath]: next }));
    if (next && !treeMap[relPath]) {
      void loadDir(relPath);
    }
  };

  const handleCreate = async (kind: "file" | "dir") => {
    const promptText = kind === "file" ? "輸入新檔案相對路徑（例：src/demo.ts）" : "輸入新資料夾相對路徑";
    const rel = window.prompt(promptText);
    if (!rel || !rel.trim()) return;
    try {
      await api.createEntry(projectId, rel.trim(), kind);
      const parent = rel.trim().includes("/") ? rel.trim().slice(0, rel.trim().lastIndexOf("/")) : "";
      await loadDir(parent);
      if (parent !== "") await loadDir("");
      onNotify(`已建立 ${rel.trim()}`);
      if (kind === "file") {
        await openFile(rel.trim());
      }
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "建立失敗", true);
    }
  };

  const handleRename = async (entry: FileEntry) => {
    const target = window.prompt("輸入新路徑：", entry.path);
    if (!target || !target.trim() || target.trim() === entry.path) return;
    try {
      await api.renameEntry(projectId, entry.path, target.trim());
      const parent = entry.path.includes("/") ? entry.path.slice(0, entry.path.lastIndexOf("/")) : "";
      await loadDir(parent);
      await loadDir("");
      if (selectedPath === entry.path) {
        setSelectedPath(target.trim());
      }
      onNotify(`已重新命名為 ${target.trim()}`);
      void loadGitDiff();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "重新命名失敗", true);
    }
  };

  const handleDelete = async (entry: FileEntry) => {
    const label = entry.kind === "symlink" ? "符號連結" : entry.kind === "dir" ? "資料夾" : "檔案";
    if (!window.confirm(`確定要刪除${label}「${entry.path}」嗎？`)) return;
    try {
      await api.deleteEntry(projectId, entry.path);
      const parent = entry.path.includes("/") ? entry.path.slice(0, entry.path.lastIndexOf("/")) : "";
      await loadDir(parent);
      if (selectedPath === entry.path) {
        setSelectedPath("");
        setFileData(null);
        setEditorText("");
        setDirty(false);
      }
      onNotify(`已刪除 ${entry.path}`);
      void loadGitDiff();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "刪除失敗", true);
    }
  };

  const renderTree = (parentPath: string, depth = 0): React.ReactNode => {
    const entries = treeMap[parentPath] ?? [];
    if (loadingDir[parentPath] && entries.length === 0) {
      return (
        <div style={{ paddingLeft: 8 + depth * 14, fontSize: 12, color: "var(--text-muted)" }}>
          載入中...
        </div>
      );
    }
    return entries.map((entry) => {
      const isDir = entry.kind === "dir";
      const isOpen = Boolean(expanded[entry.path]);
      const isSel = selectedPath === entry.path;
      return (
        <div key={entry.path}>
          <div
            className={`tree-row${isSel ? " selected" : ""}`}
            style={{ paddingLeft: 8 + depth * 14 }}
            onClick={() => (isDir ? toggleDir(entry.path) : void openFile(entry.path))}
          >
            {isDir ? (
              isOpen ? (
                <ChevronDown size={13} />
              ) : (
                <ChevronRight size={13} />
              )
            ) : (
              <span style={{ width: 13 }} />
            )}
            {isDir ? (
              isOpen ? (
                <FolderOpen size={14} color="var(--amber)" />
              ) : (
                <Folder size={14} color="var(--amber)" />
              )
            ) : isRasterImagePath(entry.path) ? (
              <ImageIcon size={14} color="var(--accent)" />
            ) : (
              <FileCode2 size={14} color="var(--accent)" />
            )}
            <span
              style={{
                flex: 1,
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
              title={entry.path}
            >
              {entry.name}
              {entry.kind === "symlink" ? " →" : ""}
            </span>
            <span
              className="tree-row-actions"
              style={{ display: "inline-flex", gap: 2 }}
              onClick={(e) => e.stopPropagation()}
            >
              <button
                type="button"
                className="btn-icon"
                title="重新命名"
                onClick={() => void handleRename(entry)}
              >
                <Pencil size={11} />
              </button>
              <button
                type="button"
                className="btn-icon"
                title="刪除"
                onClick={() => void handleDelete(entry)}
              >
                <Trash2 size={11} />
              </button>
            </span>
          </div>
          {isDir && isOpen && renderTree(entry.path, depth + 1)}
        </div>
      );
    });
  };

  if (!projectId) {
    return (
      <div className="main-pane">
        <div className="empty-pane-state">
          <FolderOpen size={24} />
          <div className="empty-pane-title">尚未選擇專案</div>
          <div className="empty-pane-sub">從左側 Projects 清單選擇或開啟一個本機資料夾。</div>
        </div>
      </div>
    );
  }

  return (
    <div className="main-pane">
      <div className="topbar">
        <div className="topbar-left" title="手動編輯工作區檔案不受 AI 權限模式阻擋">
          <span className="topbar-title">{projectName}</span>
          {selectedPath ? (
            <span className="tag">{selectedPath}</span>
          ) : (
            <span className="topbar-subtitle">檔案與 Git Diff</span>
          )}
          {dirty && <span className="badge badge-warn">未儲存</span>}
        </div>
        <div className="topbar-right">
          <div className="subtabs">
            <button
              type="button"
              className={`subtab${rightTab === "editor" ? " active" : ""}`}
              onClick={() => setRightTab("editor")}
            >
              <FileCode2 size={13} /> 編輯器
            </button>
            <button
              type="button"
              className={`subtab${rightTab === "diff" ? " active" : ""}`}
              onClick={() => {
                setRightTab("diff");
                void loadGitDiff();
              }}
            >
              <GitBranch size={13} /> Git Diff
              {gitDiff && gitDiff.statusLines.length > 0 && ` (${gitDiff.statusLines.length})`}
            </button>
            <button
              type="button"
              className={`subtab${rightTab === "preview" ? " active" : ""}`}
              onClick={() => {
                setRightTab("preview");
                setPreviewKey((k) => k + 1);
              }}
              disabled={!fileData?.previewable}
              title={fileData?.previewable ? "沙盒預覽 HTML / SVG" : "請先選擇 .html / .svg 檔案"}
            >
              <Eye size={13} /> 沙盒預覽
            </button>
          </div>

          {selectedPath && onAttachToChat && (
            <button
              type="button"
              className="btn"
              onClick={() => onAttachToChat(selectedPath)}
              title="將目前選取的工作區檔案附加到對話"
            >
              <Paperclip size={13} /> 附加到對話
            </button>
          )}

          {rightTab === "editor" && fileData && !fileData.isBinary && (
            <button
              type="button"
              className="btn btn-primary"
              disabled={!dirty || saving || fileData.tooLarge || fileData.truncated}
              onClick={() => void saveFile()}
            >
              <Save size={14} /> {saving ? "儲存中..." : "儲存 (Ctrl+S)"}
            </button>
          )}
        </div>
      </div>

      <div className="split-pane">
        <div className="split-left">
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              marginBottom: 8,
              padding: "0 4px",
            }}
          >
            <span style={{ fontSize: 12, fontWeight: 600, color: "var(--text-muted)" }}>檔案樹</span>
            <div style={{ display: "flex", gap: 4 }}>
              <button
                type="button"
                className="btn-icon"
                title="新增檔案"
                onClick={() => void handleCreate("file")}
              >
                <FilePlus size={14} />
              </button>
              <button
                type="button"
                className="btn-icon"
                title="新增資料夾"
                onClick={() => void handleCreate("dir")}
              >
                <FolderPlus size={14} />
              </button>
              <button
                type="button"
                className="btn-icon"
                title="重新整理"
                onClick={() => void loadDir("")}
              >
                <RefreshCw size={13} />
              </button>
            </div>
          </div>
          {renderTree("")}
        </div>

        <div className="split-right">
          {rightTab === "editor" && (
            <>
              {!fileData ? (
                <div className="empty-pane-state">
                  <FileCode2 size={24} />
                  <div className="empty-pane-title">選擇檔案以檢視或編輯</div>
                  <div className="empty-pane-sub">
                    支援直接修改儲存（Ctrl+S）、圖片預覽以及 HTML / SVG <span className="nowrap-phrase">沙盒預覽</span>。
                  </div>
                </div>
              ) : fileData.imagePreviewable || isRasterImagePath(selectedPath) ? (
                <div className="image-preview-pane">
                  <div className="image-preview-meta">
                    <span className="mono">{selectedPath}</span>
                    <span className="mono" style={{ color: "var(--text-muted)" }}>
                      {formatByteSize(fileData.size)}
                    </span>
                  </div>
                  <div className="image-preview-stage">
                    <img
                      src={api.previewUrl(projectId, selectedPath)}
                      alt={selectedPath}
                      className="image-preview-img"
                    />
                  </div>
                </div>
              ) : fileData.isBinary ? (
                <div className="empty-pane-state">
                  <FileCode2 size={24} />
                  <div className="empty-pane-title">二進位檔案</div>
                  <div className="empty-pane-sub">
                    此檔案大小為 {(fileData.size / 1024).toFixed(1)} KB，不提供純文字編輯。
                  </div>
                </div>
              ) : fileData.tooLarge || fileData.truncated ? (
                <div className="empty-pane-state">
                  <FileCode2 size={24} />
                  <div className="empty-pane-title">檔案過大（唯讀）</div>
                  <div className="empty-pane-sub">
                    此檔案大小為 {formatByteSize(fileData.size)}，超過 2 MB 網頁編輯器直接編輯上限，已停用編輯與儲存以避免覆寫遺失資料。
                  </div>
                </div>
              ) : (
                <div style={{ display: "flex", flexDirection: "column", height: "100%", gap: 8 }}>
                  <textarea
                    className="code-editor"
                    value={editorText}
                    onChange={(e) => {
                      setEditorText(e.target.value);
                      setDirty(e.target.value !== fileData.content);
                    }}
                    spellCheck={false}
                  />
                </div>
              )}
            </>
          )}

          {rightTab === "diff" && (
            <div style={{ display: "flex", flexDirection: "column", gap: 12 }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <GitBranch size={15} color="var(--accent)" />
                  <strong>{gitDiff?.isGit ? `Branch: ${gitDiff.branch}` : "非 Git 儲存庫"}</strong>
                </div>
                <button
                  type="button"
                  className="btn"
                  onClick={() => void loadGitDiff()}
                  disabled={loadingDiff}
                >
                  <RefreshCw size={13} /> 重新整理
                </button>
              </div>

              {gitDiff?.isGit && (
                <>
                  <div className="card">
                    <div className="card-head">
                      <span className="card-title">
                        變更檔案（{gitDiff.statusLines.length}）
                      </span>
                    </div>
                    {gitDiff.statusLines.length === 0 ? (
                      <div style={{ color: "var(--text-muted)", fontSize: 13 }}>工作樹乾淨，無未提交修改。</div>
                    ) : (
                      <div style={{ fontFamily: "var(--font-mono)", fontSize: 12.5, display: "flex", flexDirection: "column", gap: 3 }}>
                        {gitDiff.statusLines.map((line, i) => (
                          <div key={i}>{line}</div>
                        ))}
                      </div>
                    )}
                  </div>

                  <div className="card">
                    <div className="card-head">
                      <span className="card-title">Unified Diff</span>
                      {gitDiff.truncated && <span className="badge badge-warn">已截斷至 48 KB</span>}
                    </div>
                    <VirtualizedBlock
                      text={gitDiff.diff || "(無 diff 差異)"}
                      language="diff"
                      isDiff
                      maxHeight={480}
                    />
                  </div>
                </>
              )}
            </div>
          )}

          {rightTab === "preview" && fileData?.previewable && (
            <div style={{ display: "flex", flexDirection: "column", height: "100%", gap: 10 }}>
              <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                  <ShieldCheck size={16} color="var(--emerald)" />
                  <span className="badge badge-ok">
                    Sandbox 隔離：allow-scripts（無 allow-same-origin · connect-src none）
                  </span>
                </div>
                <button
                  type="button"
                  className="btn"
                  onClick={() => setPreviewKey((k) => k + 1)}
                >
                  <RefreshCw size={13} /> 重新載入預覽
                </button>
              </div>
              <iframe
                key={`${selectedPath}:${previewKey}`}
                className="preview-frame"
                title={`Sandboxed preview of ${selectedPath}`}
                sandbox="allow-scripts"
                src={api.previewUrl(projectId, selectedPath)}
              />
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
