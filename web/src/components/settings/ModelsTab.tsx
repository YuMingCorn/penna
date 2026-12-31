/** Model Nodes list with health probe actions and Role Routes binding selectors. */

import React from "react";
import { Activity, Plus, Trash2 } from "lucide-react";
import type { ModelNodeInfo } from "../../types";
import type { SettingsScope } from "./NodeEditorModal";

export interface ModelsTabProps {
  nodes: ModelNodeInfo[];
  roles: string[];
  routing: Record<string, { assigned: string; effective: string }>;
  scope: SettingsScope;
  probing: string | null;
  onAdd: () => void;
  onEdit: (node: ModelNodeInfo) => void;
  onDelete: (node: ModelNodeInfo) => void;
  onProbe: (name?: string) => void;
  onRouteChange: (role: string, nodeName: string) => void;
}

export const ModelsTab: React.FC<ModelsTabProps> = ({
  nodes,
  roles,
  routing,
  scope,
  probing,
  onAdd,
  onEdit,
  onDelete,
  onProbe,
  onRouteChange,
}) => (
  <>
    <div className="card">
      <div className="card-head">
        <span className="card-title">模型節點（{nodes.length}）</span>
        <div style={{ display: "flex", gap: 8 }}>
          <button
            type="button"
            className="btn"
            disabled={probing !== null}
            onClick={() => onProbe()}
          >
            <Activity size={13} /> {probing === "__all__" ? "探測中..." : "探測全部"}
          </button>
          <button type="button" className="btn btn-primary" onClick={onAdd}>
            <Plus size={14} /> 新增節點
          </button>
        </div>
      </div>

      {nodes.length === 0 ? (
        <div style={{ color: "var(--text-muted)", fontSize: 13 }}>
          尚未設定任何模型節點，請點擊「新增節點」新增本機或雲端端點。
        </div>
      ) : (
        <div className="flat-list">
          {nodes.map((node) => (
            <div key={node.name} className="flat-row">
              <div className="card-head" style={{ marginBottom: 4 }}>
                <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                  <strong style={{ fontSize: 13.5 }}>{node.name}</strong>
                  <span className="badge badge-info">{node.provider}</span>
                  <span className="badge badge-muted">{node.scope}</span>
                  {node.usable ? (
                    <span className="badge badge-ok">可用 ({node.circuit})</span>
                  ) : (
                    <span className="badge badge-danger">{node.circuit}</span>
                  )}
                  {node.hasApiKey && <span className="badge badge-ok">API Key ✓</span>}
                </div>
                <div style={{ display: "flex", gap: 6 }}>
                  <button
                    type="button"
                    className="btn"
                    disabled={probing !== null}
                    onClick={() => onProbe(node.name)}
                  >
                    <Activity size={12} /> {probing === node.name ? "探測中..." : "探測"}
                  </button>
                  <button type="button" className="btn" onClick={() => onEdit(node)}>
                    編輯
                  </button>
                  <button
                    type="button"
                    className="btn btn-danger"
                    onClick={() => onDelete(node)}
                    title="刪除節點"
                  >
                    <Trash2 size={12} />
                  </button>
                </div>
              </div>
              <div style={{ fontSize: 12.5, color: "var(--text-secondary)", fontFamily: "var(--font-mono)" }}>
                model={node.model || "(auto)"} · url={node.baseUrl || "(provider default)"} ·
                slots={node.slots} ({node.slotSource}) · ctx={node.contextTokens ? node.contextTokens : "auto"}
              </div>
              {node.lastProbe && (
                <div style={{ marginTop: 6, fontSize: 12 }}>
                  {node.lastProbe.healthy ? (
                    <span className="badge badge-ok">
                      健康 · {node.lastProbe.latencyMs.toFixed(0)} ms · engine=
                      {node.lastProbe.engine || "unknown"}
                      {node.lastProbe.slots ? ` · slots=${node.lastProbe.slots}` : ""}
                    </span>
                  ) : (
                    <span className="badge badge-danger">
                      探測失敗：{node.lastProbe.error || "unreachable"}
                    </span>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
    </div>

    <div className="card">
      <div className="card-head">
        <span className="card-title">角色路由（Role Routes）</span>
        <span className="badge badge-muted">寫入範圍：{scope}</span>
      </div>
      <div className="form-grid">
        {roles.map((role) => {
          const route = routing[role] ?? { assigned: "", effective: "" };
          return (
            <div key={role} className="form-field">
              <label>
                {role}（目前生效：{route.effective || "無"}）
              </label>
              <select
                className="select"
                value={route.assigned}
                onChange={(e) => onRouteChange(role, e.target.value)}
              >
                <option value="">（自動沿用 fallback）</option>
                {nodes.map((n) => (
                  <option key={n.name} value={n.name}>
                    {n.name} ({n.provider})
                  </option>
                ))}
              </select>
            </div>
          );
        })}
      </div>
    </div>
  </>
);
