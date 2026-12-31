/** Scoped Memory Store manager: MEMORY.md index, topic Markdown editor, hash verify/rehash, consolidate. */

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Brain,
  FilePlus,
  RefreshCw,
  Save,
  Search,
  ShieldCheck,
  Sparkles,
  Trash2,
} from "lucide-react";
import { api } from "../api/client";
import type { MemoryStorePayload } from "../types";

interface MemoryPanelProps {
  projectId: string;
  onNotify: (msg: string, isError?: boolean) => void;
}

export function formatMiddleTruncatedPath(rawPath: string, maxChars = 46): string {
  if (!rawPath || rawPath.length <= maxChars) return rawPath;
  const sep = rawPath.includes("\\") ? "\\" : "/";
  const parts = rawPath.split(/[\\/]+/).filter(Boolean);
  if (parts.length <= 2) {
    const tailLen = Math.max(12, maxChars - 10);
    return `${rawPath.slice(0, maxChars - tailLen - 1)}…${rawPath.slice(-tailLen)}`;
  }
  const hasLeadingSlash = rawPath.startsWith("/");
  const prefix = hasLeadingSlash ? `/${parts[0]}` : parts[0];
  let tail = parts.slice(-2).join(sep);
  if (prefix.length + tail.length + 3 > maxChars) {
    const lastSeg = parts[parts.length - 1];
    const parentSeg = parts[parts.length - 2];
    if (prefix.length + lastSeg.length + 3 <= maxChars) {
      const budgetForParent = maxChars - prefix.length - lastSeg.length - 5;
      tail =
        budgetForParent >= 6
          ? `${parentSeg.slice(-budgetForParent)}${sep}${lastSeg}`
          : lastSeg;
    } else {
      const tailBudget = Math.max(12, maxChars - prefix.length - 3);
      return `${prefix}${sep}…${tail.slice(-tailBudget)}`;
    }
  }
  return `${prefix}${sep}…${sep}${tail}`;
}

export const MemoryPanel: React.FC<MemoryPanelProps> = ({ projectId, onNotify }) => {
  const [store, setStore] = useState<MemoryStorePayload | null>(null);
  const [selectedRel, setSelectedRel] = useState("MEMORY.md");
  const [content, setContent] = useState("");
  const [sha256, setSha256] = useState("");
  const [dirty, setDirty] = useState(false);
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [busyAction, setBusyAction] = useState("");
  const [filterQuery, setFilterQuery] = useState("");
  const selectedRelRef = useRef("MEMORY.md");
  const prevProjectIdRef = useRef(projectId);

  useEffect(() => {
    selectedRelRef.current = selectedRel;
  }, [selectedRel]);

  const loadEntry = useCallback(
    async (rel: string) => {
      if (!projectId) return;
      if (dirty && !window.confirm("目前記憶檔有未儲存的修改，確定要切換並捨棄變更嗎？")) {
        return;
      }
      try {
        const res = await api.readMemory(projectId, rel);
        selectedRelRef.current = res.rel;
        setSelectedRel(res.rel);
        setContent(res.content);
        setSha256(res.sha256);
        setDirty(false);
      } catch (err) {
        onNotify(err instanceof Error ? err.message : "讀取記憶檔失敗", true);
      }
    },
    [dirty, projectId, onNotify]
  );

  const loadStore = useCallback(async (preferredRel?: string) => {
    if (!projectId) return;
    setLoading(true);
    const projectChanged = prevProjectIdRef.current !== projectId;
    if (projectChanged) {
      prevProjectIdRef.current = projectId;
      selectedRelRef.current = "MEMORY.md";
      setFilterQuery("");
    }
    const targetRel = projectChanged
      ? "MEMORY.md"
      : (preferredRel ?? (selectedRelRef.current || "MEMORY.md"));
    try {
      const res = await api.listMemory(projectId);
      setStore(res);
      const stillExists =
        targetRel !== "MEMORY.md" && res.topics.some((t) => t.rel === targetRel);
      if (stillExists) {
        try {
          const entry = await api.readMemory(projectId, targetRel);
          selectedRelRef.current = entry.rel;
          setSelectedRel(entry.rel);
          setContent(entry.content);
          setSha256(entry.sha256);
          setDirty(false);
          return;
        } catch {
          // Fall back to MEMORY.md if the topic disappeared during refresh.
        }
      }
      selectedRelRef.current = "MEMORY.md";
      setSelectedRel("MEMORY.md");
      setContent(res.index.content);
      setSha256(res.index.sha256);
      setDirty(false);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "無法載入記憶儲存區", true);
    } finally {
      setLoading(false);
    }
  }, [projectId, onNotify]);

  useEffect(() => {
    void loadStore();
  }, [loadStore]);

  const handleSave = useCallback(async () => {
    if (!projectId || !selectedRel || saving) return;
    setSaving(true);
    try {
      const res = await api.writeMemory(projectId, selectedRel, content, sha256 || undefined);
      setSha256(res.sha256);
      setDirty(false);
      onNotify(`已儲存記憶檔 ${selectedRel}`);
      const refreshed = await api.listMemory(projectId);
      setStore(refreshed);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "儲存記憶檔失敗", true);
    } finally {
      setSaving(false);
    }
  }, [content, onNotify, projectId, saving, selectedRel, sha256]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && dirty) {
        e.preventDefault();
        void handleSave();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [dirty, handleSave]);

  const handleCreateTopic = async () => {
    if (dirty && !window.confirm("目前記憶檔有未儲存的修改，確定要建立新主題並捨棄變更嗎？")) {
      return;
    }
    const raw = window.prompt("輸入新記憶主題檔名（例：conventions.md）");
    if (!raw || !raw.trim()) return;
    const rawName = raw.trim().replace(/\\/g, "/");
    if (rawName.includes("/") || rawName.includes("..")) {
      onNotify("主題檔名不可包含路徑分隔符號", true);
      return;
    }
    const rel = rawName.toLowerCase().endsWith(".md") ? rawName : `${rawName}.md`;
    if (rel.toLowerCase() === "memory.md") {
      onNotify("不可從新增主題建立或覆寫 MEMORY.md", true);
      return;
    }
    if (store?.topics.some((t) => t.rel.toLowerCase() === rel.toLowerCase())) {
      onNotify(`記憶主題「${rel}」已存在，請直接選擇編輯`, true);
      return;
    }
    const title = rel.replace(/\.md$/i, "");
    const template = `---\nname: ${title}\ndescription: Describe when this memory applies\ntype: project\n---\n\n# ${title}\n\n`;
    try {
      const res = await api.writeMemory(projectId, rel, template);
      selectedRelRef.current = res.rel;
      setSelectedRel(res.rel);
      setContent(template);
      setSha256(res.sha256);
      setDirty(false);
      onNotify(`已建立記憶主題 ${res.rel}`);
      const refreshed = await api.listMemory(projectId);
      setStore(refreshed);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "建立主題失敗", true);
    }
  };

  const handleDelete = async (rel: string) => {
    if (rel.toLowerCase() === "memory.md") return;
    const confirmMsg =
      dirty && rel === selectedRel
        ? `「${rel}」有未儲存的修改，確定要刪除嗎？`
        : dirty
          ? `目前有未儲存的修改，確定要刪除「${rel}」並可能捨棄變更嗎？`
          : `確定要刪除記憶檔「${rel}」嗎？`;
    if (!window.confirm(confirmMsg)) return;
    try {
      await api.deleteMemory(projectId, rel);
      onNotify(`已刪除記憶檔 ${rel}`);
      await loadStore(rel === selectedRel ? "MEMORY.md" : undefined);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "刪除記憶檔失敗", true);
    }
  };

  const runAction = async (kind: "verify" | "rehash" | "consolidate") => {
    setBusyAction(kind);
    try {
      if (kind === "verify") {
        const res = await api.verifyMemory(projectId);
        onNotify(
          res.ok
            ? "Hash Manifest 驗證通過（無異常）"
            : `發現差異：修改 ${res.modified.length}、未追蹤 ${res.untracked.length}、遺失 ${res.missing.length}`,
          !res.ok
        );
      } else if (kind === "rehash") {
        const res = await api.rehashMemory(projectId);
        onNotify(`已重建 Hash Manifest（共 ${res.count} 個檔案）`);
      } else {
        const res = await api.consolidateMemory(projectId);
        onNotify(
          res.skippedReason
            ? `記憶整併已略過：${res.skippedReason}`
            : `記憶整併完成：更新 ${res.updated.length} 筆、移除 ${res.deleted.length} 筆`
        );
      }
      await loadStore();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "記憶操作失敗", true);
    } finally {
      setBusyAction("");
    }
  };

  const filteredTopics = useMemo(() => {
    const all = store?.topics ?? [];
    const q = filterQuery.trim().toLowerCase();
    if (!q) return all;
    return all.filter(
      (topic) =>
        topic.rel.toLowerCase().includes(q) ||
        topic.name.toLowerCase().includes(q) ||
        topic.description.toLowerCase().includes(q) ||
        topic.type.toLowerCase().includes(q)
    );
  }, [filterQuery, store?.topics]);

  if (!projectId) {
    return (
      <div className="main-pane">
        <div className="empty-pane-state">
          <Brain size={24} />
          <div className="empty-pane-title">尚未選擇專案</div>
          <div className="empty-pane-sub">從左側選擇專案以管理持久化記憶與主題索引。</div>
        </div>
      </div>
    );
  }

  const integrityIssues = store
    ? store.integrity.modified.length +
      store.integrity.untracked.length +
      store.integrity.missing.length
    : 0;

  return (
    <div className="main-pane">
      <div className="topbar">
        <div className="topbar-left">
          <Brain size={16} color="var(--accent)" />
          <span className="topbar-title">專案記憶</span>
          {store && <span className="badge badge-muted">{store.topics.length} 主題</span>}
          {integrityIssues > 0 ? (
            <span className="badge badge-warn">雜湊差異：{integrityIssues}</span>
          ) : (
            <span className="badge badge-ok">完整性正常</span>
          )}
        </div>
        <div className="topbar-right">
          <button
            type="button"
            className="btn"
            disabled={Boolean(busyAction)}
            onClick={() => void runAction("verify")}
          >
            <ShieldCheck size={13} /> 驗證
          </button>
          <button
            type="button"
            className="btn"
            disabled={Boolean(busyAction)}
            onClick={() => void runAction("rehash")}
          >
            重算雜湊
          </button>
          <button
            type="button"
            className="btn"
            disabled={Boolean(busyAction)}
            onClick={() => void runAction("consolidate")}
          >
            <Sparkles size={13} /> {busyAction === "consolidate" ? "整理中..." : "整理合併"}
          </button>
          <button
            type="button"
            className="btn"
            onClick={() => void loadStore()}
            disabled={loading}
            title="重新整理"
          >
            <RefreshCw size={13} />
          </button>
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
            }}
          >
            <span style={{ fontSize: 12, fontWeight: 600, color: "var(--text-muted)" }}>
              記憶索引與主題
            </span>
            <button
              type="button"
              className="btn-icon"
              title="新增記憶主題"
              onClick={() => void handleCreateTopic()}
            >
              <FilePlus size={14} />
            </button>
          </div>

          <div
            style={{
              position: "relative",
              marginBottom: 8,
            }}
          >
            <Search
              size={12}
              style={{
                position: "absolute",
                left: 8,
                top: "50%",
                transform: "translateY(-50%)",
                color: "var(--text-muted)",
                pointerEvents: "none",
              }}
            />
            <input
              type="text"
              className="input"
              value={filterQuery}
              onChange={(e) => setFilterQuery(e.target.value)}
              placeholder="篩選記憶主題…"
              aria-label="篩選記憶主題"
              style={{ width: "100%", paddingLeft: 26, fontSize: 12 }}
            />
          </div>

          <div
            className={`tree-row${selectedRel === "MEMORY.md" ? " selected" : ""}`}
            onClick={() => void loadEntry("MEMORY.md")}
          >
            <strong style={{ flex: 1 }}>MEMORY.md（索引）</strong>
            {store && (
              <span className="badge badge-muted">{store.index.lineCount} 行</span>
            )}
          </div>

          {filteredTopics.map((topic) => (
            <div
              key={topic.rel}
              className={`tree-row${selectedRel === topic.rel ? " selected" : ""}`}
              onClick={() => void loadEntry(topic.rel)}
            >
              <div style={{ flex: 1, minWidth: 0 }}>
                <div
                  style={{
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    whiteSpace: "nowrap",
                  }}
                >
                  {topic.name || topic.rel}
                </div>
                <div style={{ fontSize: 11, color: "var(--text-muted)" }}>
                  {topic.type} · {topic.age}
                </div>
              </div>
              <button
                type="button"
                className="btn-icon tree-row-actions"
                title="刪除主題"
                onClick={(e) => {
                  e.stopPropagation();
                  void handleDelete(topic.rel);
                }}
              >
                <Trash2 size={12} />
              </button>
            </div>
          ))}

          {filterQuery.trim() && filteredTopics.length === 0 && (
            <div style={{ fontSize: 12, color: "var(--text-muted)", padding: "8px 6px" }}>
              無符合「{filterQuery.trim()}」的記憶主題
            </div>
          )}
        </div>

        <div className="split-right" style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12 }}>
            <div style={{ display: "flex", alignItems: "center", gap: 8, minWidth: 0 }}>
              <span className="tag">{selectedRel}</span>
              {dirty && <span className="badge badge-warn">未儲存</span>}
              {store?.root && (
                <span
                  className="topbar-subtitle mono"
                  style={{ fontSize: 11.5 }}
                  title={store.root}
                >
                  {formatMiddleTruncatedPath(store.root)}
                </span>
              )}
            </div>
            <button
              type="button"
              className="btn btn-primary"
              style={{ flexShrink: 0 }}
              disabled={!dirty || saving}
              onClick={() => void handleSave()}
            >
              <Save size={14} /> {saving ? "儲存中..." : "儲存 (Ctrl+S)"}
            </button>
          </div>

          {store && (store.index.brokenLinks.length > 0 || store.index.orphans.length > 0) && (
            <div className="card" style={{ marginBottom: 0, borderColor: "rgba(251, 191, 36, 0.4)", fontSize: 12.5 }}>
              {store.index.brokenLinks.length > 0 && (
                <div>失效連結：{store.index.brokenLinks.join(", ")}</div>
              )}
              {store.index.orphans.length > 0 && (
                <div>未索引主題：{store.index.orphans.join(", ")}</div>
              )}
            </div>
          )}

          <textarea
            className="code-editor"
            value={content}
            onChange={(e) => {
              setContent(e.target.value);
              setDirty(true);
            }}
            placeholder="在此撰寫專案記憶索引或主題說明（支援 Markdown 與 Ctrl+S 儲存）…"
            spellCheck={false}
          />
        </div>
      </div>
    </div>
  );
};
