/** Plugin Packs & Marketplaces manager: install, toggle enable, approve hooks/MCP, refresh marketplaces. */

import React, { useCallback, useEffect, useState } from "react";
import {
  Download,
  Puzzle,
  RefreshCw,
  ShieldCheck,
  Store,
  Trash2,
} from "lucide-react";
import { api } from "../api/client";
import type { PluginPackInfo, PluginsPayload } from "../types";

const DEFAULT_RESTART_NOTICE = "Start a new session to apply updated plugins.";

export function formatPluginRestartNotice(notice: string): string {
  return notice.trim() === DEFAULT_RESTART_NOTICE
    ? "請開啟新對話以套用更新後的插件。"
    : notice;
}

export interface PluginUpdateOutcomeLike {
  prefix: string;
  status: "updated" | "unchanged" | "skipped" | "error";
  message?: string;
  previousVersion?: string;
  newVersion?: string;
  execApprovalRevoked?: boolean;
}

export function formatPluginUpdateToast(res: {
  outcomes: readonly PluginUpdateOutcomeLike[];
  updatedCount: number;
  errorCount: number;
}): string {
  if (res.outcomes.length === 1) {
    const o = res.outcomes[0];
    if (o.status === "updated") {
      const ver =
        o.previousVersion && o.newVersion && o.previousVersion !== o.newVersion
          ? `（${o.previousVersion} → ${o.newVersion}）`
          : o.newVersion
          ? `（v${o.newVersion}）`
          : "";
      return o.execApprovalRevoked
        ? `已更新 ${o.prefix}${ver}，請重新核准 Hooks/MCP`
        : `已更新 ${o.prefix}${ver}`;
    }
    if (o.status === "unchanged") {
      return `${o.prefix} 已是最新版本`;
    }
    if (o.status === "skipped") {
      return `${o.prefix} 無法自動更新：未記錄安裝來源`;
    }
    return `更新 ${o.prefix} 失敗：${o.message || "未知錯誤"}`;
  }
  const revoked = res.outcomes.filter((o) => o.execApprovalRevoked).map((o) => o.prefix);
  const parts = [`已更新 ${res.updatedCount} 個套件`];
  if (res.errorCount > 0) parts.push(`${res.errorCount} 個失敗`);
  if (revoked.length > 0) parts.push(`請重新核准 ${revoked.join(", ")} 的 Hooks/MCP`);
  return parts.join("，");
}

export function isPackExecApproved(
  pack: Pick<PluginPackInfo, "hasHooks" | "hasMcp" | "hooksApproved" | "mcpApproved">
): boolean {
  if (!pack.hasHooks && !pack.hasMcp) return false;
  return (!pack.hasHooks || pack.hooksApproved) && (!pack.hasMcp || pack.mcpApproved);
}

interface PluginExecApprovalButtonProps {
  pack: Pick<PluginPackInfo, "prefix" | "hasHooks" | "hasMcp" | "hooksApproved" | "mcpApproved">;
  onToggle: (prefix: string, approved: boolean) => void | Promise<void>;
}

export function PluginExecApprovalButton({
  pack,
  onToggle,
}: PluginExecApprovalButtonProps): React.ReactElement | null {
  if (!pack.hasHooks && !pack.hasMcp) return null;
  const allExecApproved = isPackExecApproved(pack);
  return (
    <button
      type="button"
      className={`btn${allExecApproved ? " btn-ok" : ""}`}
      onClick={() => void onToggle(pack.prefix, !allExecApproved)}
    >
      <ShieldCheck size={13} /> {allExecApproved ? "已核准執行" : "核准 Hooks/MCP"}
    </button>
  );
}

interface PluginsPanelProps {
  projectId: string;
  onNotify: (msg: string, isError?: boolean) => void;
  onPluginsChanged?: () => void;
}

export const PluginsPanel: React.FC<PluginsPanelProps> = ({
  projectId,
  onNotify,
  onPluginsChanged,
}) => {
  const [data, setData] = useState<PluginsPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [installSource, setInstallSource] = useState("");
  const [marketplaceSource, setMarketplaceSource] = useState("");
  const [restartNotice, setRestartNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    if (!projectId) return;
    setLoading(true);
    try {
      const res = await api.listPlugins(projectId);
      setData(res);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "無法載入插件列表", true);
    } finally {
      setLoading(false);
    }
  }, [projectId, onNotify]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleInstall = async (source: string) => {
    if (!source.trim() || busy) return;
    setBusy(true);
    try {
      const res = await api.installPlugin(source.trim());
      setInstallSource("");
      const notice = res.notice || DEFAULT_RESTART_NOTICE;
      setRestartNotice(notice);
      onNotify(`已安裝插件套件：${res.prefix}`);
      onPluginsChanged?.();
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "安裝插件失敗", true);
    } finally {
      setBusy(false);
    }
  };

  const handleUpdate = async (prefix?: string) => {
    if (busy) return;
    setBusy(true);
    try {
      const res = await api.updatePlugin(prefix);
      const notice = res.requiresNewSession
        ? res.notice || DEFAULT_RESTART_NOTICE
        : "";
      if (notice) {
        setRestartNotice(notice);
      }
      onNotify(
        formatPluginUpdateToast(res),
        res.errorCount > 0 && res.updatedCount === 0
      );
      onPluginsChanged?.();
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "更新插件失敗", true);
    } finally {
      setBusy(false);
    }
  };

  const handleToggle = async (prefix: string, enabled: boolean) => {
    try {
      await api.togglePlugin(prefix, enabled);
      onNotify(`${enabled ? "已啟用" : "已停用"} ${prefix}`);
      onPluginsChanged?.();
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "切換插件狀態失敗", true);
    }
  };

  const handleApproveExec = async (prefix: string, approved: boolean) => {
    try {
      await api.approvePluginExec(prefix, approved, "both");
      onNotify(`${approved ? "已核准" : "已撤銷"} ${prefix} 的 Hooks/MCP 執行權限`);
      onPluginsChanged?.();
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "更新執行核准失敗", true);
    }
  };

  const handleRemovePack = async (prefix: string) => {
    if (!window.confirm(`確定要移除插件套件「${prefix}」嗎？`)) return;
    try {
      const res = await api.removePlugin(prefix);
      const notice = res.notice || DEFAULT_RESTART_NOTICE;
      setRestartNotice(notice);
      onNotify(`已移除插件套件：${prefix}`);
      onPluginsChanged?.();
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "移除插件失敗", true);
    }
  };

  const handleAddMarketplace = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!marketplaceSource.trim() || busy) return;
    setBusy(true);
    try {
      const res = await api.addMarketplace(marketplaceSource.trim());
      setMarketplaceSource("");
      onNotify(`已新增 Marketplace「${res.name}」（${res.entries} 個項目）`);
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "新增 Marketplace 失敗", true);
    } finally {
      setBusy(false);
    }
  };

  const handleRefreshMarketplaces = async () => {
    setBusy(true);
    try {
      const res = await api.refreshMarketplaces();
      onNotify(
        res.errors.length
          ? `已更新 ${res.refreshed.length} 個，錯誤：${res.errors.join("; ")}`
          : `已更新 ${res.refreshed.length} 個 Marketplace`,
        res.errors.length > 0
      );
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "更新 Marketplace 失敗", true);
    } finally {
      setBusy(false);
    }
  };

  const handleRemoveMarketplace = async (name: string) => {
    if (!window.confirm(`確定要移除 Marketplace「${name}」嗎？`)) return;
    try {
      await api.removeMarketplace(name);
      onNotify(`已移除 Marketplace ${name}`);
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "移除 Marketplace 失敗", true);
    }
  };

  if (!projectId) {
    return (
      <div className="main-pane">
        <div className="empty-pane-state">
          <Puzzle size={24} />
          <div className="empty-pane-title">尚未選擇專案</div>
          <div className="empty-pane-sub">從左側選擇專案以管理插件套件與 Marketplaces。</div>
        </div>
      </div>
    );
  }

  return (
    <div className="main-pane">
      <div className="topbar">
        <div className="topbar-left">
          <Puzzle size={16} color="var(--accent)" />
          <span className="topbar-title">插件與 Marketplaces</span>
          {data && <span className="badge badge-muted">{data.packs.length} 套件</span>}
        </div>
        <div className="topbar-right">
          <button
            type="button"
            className="btn"
            onClick={() => void handleUpdate()}
            disabled={busy || !data?.packs.some((p) => p.removable)}
          >
            <RefreshCw size={13} /> 更新全部套件
          </button>
          <button
            type="button"
            className="btn"
            onClick={() => void handleRefreshMarketplaces()}
            disabled={busy}
          >
            <RefreshCw size={13} /> 更新 Marketplaces
          </button>
          <button type="button" className="btn" onClick={() => void load()} disabled={loading}>
            重新整理
          </button>
        </div>
      </div>

      <div className="panel-scroll">
        {restartNotice && (
          <div className="card" style={{ borderColor: "rgba(251, 191, 36, 0.5)" }}>
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: 8, minWidth: 0, fontSize: 13 }}>
              <span style={{ minWidth: 0, flex: 1, overflowWrap: "anywhere" }}>
                <span className="badge badge-warn" style={{ marginRight: 8 }}>需要新對話</span>
                {formatPluginRestartNotice(restartNotice)}
              </span>
              <button type="button" className="btn" style={{ flexShrink: 0 }} onClick={() => setRestartNotice(null)}>
                知道了
              </button>
            </div>
          </div>
        )}
        {data && data.notices.length > 0 && (
          <div className="card" style={{ borderColor: "rgba(251, 191, 36, 0.4)" }}>
            <div className="card-head" style={{ marginBottom: 6 }}>
              <span className="card-title">插件載入通知</span>
            </div>
            <div style={{ display: "flex", flexDirection: "column", gap: 4, minWidth: 0, fontSize: 12.5, color: "var(--text-secondary)" }}>
              {data.notices.map((notice, idx) => (
                <div key={idx} style={{ minWidth: 0, overflowWrap: "anywhere" }}>
                  <span className="badge badge-warn" style={{ marginRight: 6 }}>{notice.severity}</span>
                  {notice.message}
                </div>
              ))}
            </div>
          </div>
        )}
        <div className="card">
          <div className="card-head">
            <span className="card-title">安裝插件套件</span>
          </div>
          <div style={{ display: "flex", gap: 8, minWidth: 0 }}>
            <input
              className="input"
              style={{ flex: 1, minWidth: 0 }}
              value={installSource}
              onChange={(e) => setInstallSource(e.target.value)}
              placeholder="輸入本機路徑、Git URL 或 name@marketplace..."
            />
            <button
              type="button"
              className="btn btn-primary"
              style={{ flexShrink: 0 }}
              disabled={busy || !installSource.trim()}
              onClick={() => void handleInstall(installSource)}
            >
              <Download size={14} /> 安裝
            </button>
          </div>
        </div>

        <div className="card">
          <div className="card-head">
            <span className="card-title">已安裝套件（{data?.packs.length ?? 0}）</span>
          </div>
          {!data || data.packs.length === 0 ? (
            <div style={{ color: "var(--text-muted)", fontSize: 13 }}>目前尚未安裝任何插件套件。</div>
          ) : (
            <div className="flat-list">
              {data.packs.map((pack) => (
                <div key={pack.prefix} className="flat-row">
                  <div className="card-head" style={{ marginBottom: 6 }}>
                    <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap", minWidth: 0 }}>
                      <strong style={{ overflowWrap: "anywhere" }}>{pack.name}</strong>
                      <code style={{ fontSize: 12, overflowWrap: "anywhere" }}>{pack.prefix}</code>
                      {pack.version && <span className="badge badge-muted">v{pack.version}</span>}
                      <span className={`badge ${pack.enabled ? "badge-ok" : "badge-muted"}`}>
                        {pack.enabled ? "已啟用" : "已停用"}
                      </span>
                      <span className="badge badge-muted">{pack.scope}</span>
                    </div>
                    <div style={{ display: "flex", gap: 6, flexWrap: "wrap", minWidth: 0 }}>
                      <button
                        type="button"
                        className="btn"
                        onClick={() => void handleToggle(pack.prefix, !pack.enabled)}
                      >
                        {pack.enabled ? "停用" : "啟用"}
                      </button>
                      <PluginExecApprovalButton pack={pack} onToggle={handleApproveExec} />
                      {pack.removable && (
                        <button
                          type="button"
                          className="btn"
                          disabled={busy}
                          onClick={() => void handleUpdate(pack.prefix)}
                        >
                          <RefreshCw size={12} /> 更新
                        </button>
                      )}
                      {pack.removable && (
                        <button
                          type="button"
                          className="btn btn-danger"
                          onClick={() => void handleRemovePack(pack.prefix)}
                        >
                          <Trash2 size={12} />
                        </button>
                      )}
                    </div>
                  </div>
                  {pack.description && (
                    <div style={{ fontSize: 12.5, color: "var(--text-secondary)", marginBottom: 6, minWidth: 0, overflowWrap: "anywhere" }}>
                      {pack.description}
                    </div>
                  )}
                  <div style={{ fontSize: 12, color: "var(--text-muted)", minWidth: 0, overflowWrap: "anywhere" }}>
                    Skills: {pack.skills.length} · Agents: {pack.agents.length} · Root: {pack.root}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        <div className="card">
          <div className="card-head">
            <span className="card-title" style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
              <Store size={14} color="var(--accent)" />
              Plugin Marketplaces（{data?.marketplaces.length ?? 0}）
            </span>
          </div>
          <form onSubmit={handleAddMarketplace} style={{ display: "flex", gap: 8, minWidth: 0, marginBottom: 12 }}>
            <input
              className="input"
              style={{ flex: 1, minWidth: 0 }}
              value={marketplaceSource}
              onChange={(e) => setMarketplaceSource(e.target.value)}
              placeholder="新增 Marketplace 路徑或 Git URL..."
            />
            <button
              type="submit"
              className="btn btn-primary"
              style={{ flexShrink: 0 }}
              disabled={busy || !marketplaceSource.trim()}
            >
              新增 Marketplace
            </button>
          </form>

          {!data || data.marketplaces.length === 0 ? (
            <div style={{ color: "var(--text-muted)", fontSize: 13 }}>
              尚未設定 Plugin Marketplace，可輸入 Git URL 或本機目錄新增來源。
            </div>
          ) : (
            <div className="flat-list">
              {data.marketplaces.map((mp) => (
                <div key={mp.name} className="flat-row">
                  <div className="card-head" style={{ marginBottom: 6 }}>
                    <div style={{ minWidth: 0, overflowWrap: "anywhere" }}>
                      <strong>{mp.name}</strong>
                      <span style={{ marginLeft: 8, fontSize: 12, color: "var(--text-muted)", overflowWrap: "anywhere" }}>
                        {mp.source}
                      </span>
                    </div>
                    <button
                      type="button"
                      className="btn btn-danger"
                      style={{ flexShrink: 0 }}
                      onClick={() => void handleRemoveMarketplace(mp.name)}
                    >
                      <Trash2 size={12} /> 移除
                    </button>
                  </div>
                  {mp.error && <div className="badge badge-danger" style={{ whiteSpace: "normal", overflowWrap: "anywhere" }}>{mp.error}</div>}
                  {mp.entries.length > 0 && (
                    <div style={{ display: "flex", flexDirection: "column", gap: 6, marginTop: 8, minWidth: 0 }}>
                      {mp.entries.map((entry) => (
                        <div
                          key={`${mp.name}:${entry.name}`}
                          style={{
                            display: "flex",
                            alignItems: "center",
                            justifyContent: "space-between",
                            gap: 8,
                            minWidth: 0,
                            fontSize: 12.5,
                          }}
                        >
                          <div style={{ minWidth: 0, overflowWrap: "anywhere" }}>
                            <strong>{entry.name}</strong>
                            {entry.version && <span className="badge badge-muted"> v{entry.version}</span>}
                            {entry.description && (
                              <span style={{ marginLeft: 8, color: "var(--text-muted)" }}>
                                {entry.description}
                              </span>
                            )}
                          </div>
                          <button
                            type="button"
                            className="btn"
                            style={{ flexShrink: 0 }}
                            disabled={busy}
                            onClick={() => void handleInstall(`${entry.name}@${mp.name}`)}
                          >
                            <Download size={12} /> 安裝
                          </button>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
        </div>
      </div>
    </div>
  );
};
