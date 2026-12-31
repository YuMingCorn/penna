/** Model Nodes CRUD + Health Probe + Role Routes, Layered Config Settings, and Operational Constants. */

import React, { useCallback, useEffect, useState } from "react";
import { Cpu, RefreshCw, Settings2, Sliders } from "lucide-react";
import { api } from "../api/client";
import type { ConfigItem, ConstantItem, ModelNodeInfo, SettingsViewPayload } from "../types";
import {
  buildConfigDrafts,
  buildConstantDrafts,
  ConfigTab,
  ConstantsTab,
  parseConfigDraft,
  parseConstantDraft,
} from "./settings/ConfigConstantsTabs";
import { ModelsTab } from "./settings/ModelsTab";
import {
  EMPTY_FORM,
  formStateToUpsertPayload,
  NodeEditorModal,
  nodeToFormState,
  type NodeFormState,
  type SettingsScope,
} from "./settings/NodeEditorModal";

interface ModelsSettingsPanelProps {
  projectId: string;
  onNotify: (msg: string, isError?: boolean) => void;
  onModelsChanged: () => void;
}

type SubTab = "models" | "config" | "constants";

export const ModelsSettingsPanel: React.FC<ModelsSettingsPanelProps> = ({
  projectId,
  onNotify,
  onModelsChanged,
}) => {
  const [data, setData] = useState<SettingsViewPayload | null>(null);
  const [subTab, setSubTab] = useState<SubTab>("models");
  const [scope, setScope] = useState<SettingsScope>("user");
  const [loading, setLoading] = useState(false);
  const [probing, setProbing] = useState<string | null>(null);
  const [showForm, setShowForm] = useState(false);
  const [form, setForm] = useState<NodeFormState>(EMPTY_FORM);
  const [savingNode, setSavingNode] = useState(false);
  const [configDrafts, setConfigDrafts] = useState<Record<string, string>>({});
  const [constDrafts, setConstDrafts] = useState<Record<string, string>>({});
  const [filterText, setFilterText] = useState("");

  const notifyErr = useCallback(
    (err: unknown, fallback: string) => onNotify(err instanceof Error ? err.message : fallback, true),
    [onNotify]
  );

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await api.getSettings(projectId || undefined);
      setData(res);
      setConfigDrafts(buildConfigDrafts(res.config));
      setConstDrafts(buildConstantDrafts(res.constants));
    } catch (err) {
      notifyErr(err, "讀取設定失敗");
    } finally {
      setLoading(false);
    }
  }, [projectId, notifyErr]);

  useEffect(() => {
    void load();
  }, [load]);

  const runMutation = async (
    action: () => Promise<unknown>,
    successMsg: string,
    fallbackErr: string,
    refreshModels = false
  ) => {
    try {
      await action();
      onNotify(successMsg);
      await load();
      if (refreshModels) onModelsChanged();
    } catch (err) {
      notifyErr(err, fallbackErr);
    }
  };

  const submitNode = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!form.name.trim()) return;
    setSavingNode(true);
    try {
      await runMutation(
        async () => {
          await api.upsertModelNode(formStateToUpsertPayload(form, projectId));
          setShowForm(false);
        },
        `已儲存模型節點「${form.name.trim()}」`,
        "儲存模型節點失敗",
        true
      );
    } finally {
      setSavingNode(false);
    }
  };

  const handleDeleteNode = (node: ModelNodeInfo) => {
    if (!window.confirm(`確定要刪除模型節點「${node.name}」嗎？`)) return;
    void runMutation(() => api.deleteModelNode(node.name, node.scope, projectId || undefined), `已刪除模型節點「${node.name}」`, "刪除模型節點失敗", true);
  };

  const handleProbe = async (name?: string) => {
    setProbing(name || "__all__");
    try {
      const res = await api.probeModels(name, projectId || undefined);
      setData((prev) => (prev ? { ...prev, nodes: res.nodes } : prev));
      onNotify(name ? `已完成 ${name} 健康探測` : "已完成全部節點健康探測");
    } catch (err) {
      notifyErr(err, "健康探測失敗");
    } finally {
      setProbing(null);
    }
  };

  const handleSaveConfig = (item: ConfigItem) => {
    const parsed = parseConfigDraft(item, configDrafts[item.key] ?? "");
    if (!parsed.ok) return onNotify(parsed.error, true);
    void runMutation(() => api.saveConfig(item.key, parsed.value, scope, projectId || undefined), `已儲存設定 ${item.key}（${scope}）`, "儲存設定失敗");
  };

  const handleSaveConstant = (item: ConstantItem) => {
    const parsed = parseConstantDraft(item, constDrafts[item.name] ?? "");
    if (!parsed.ok) return onNotify(parsed.error, true);
    void runMutation(() => api.saveConstant(item.name, parsed.value, scope, projectId || undefined), `已儲存常數 ${item.name} = ${parsed.value}`, "儲存常數失敗");
  };

  return (
    <div className="main-pane">
      <div className="topbar">
        <div className="topbar-left">
          <span className="topbar-title">
            <Settings2 size={15} color="var(--accent)" />
            設定與模型
          </span>
          <div className="subtabs">
            {(
              [
                ["models", <Cpu size={13} key="c" />, "模型與路由"],
                ["config", <Settings2 size={13} key="s" />, "層級設定"],
                ["constants", <Sliders size={13} key="l" />, "運行常數"],
              ] as const
            ).map(([id, icon, label]) => (
              <button key={id} type="button" className={`subtab${subTab === id ? " active" : ""}`} onClick={() => setSubTab(id)}>
                {icon} {label}
              </button>
            ))}
          </div>
        </div>
        <div className="topbar-right">
          <span style={{ fontSize: 12, color: "var(--text-muted)" }}>層級</span>
          <select
            className="select"
            value={scope}
            title="設定寫入範圍：User (~/.penna/settings.json)、Project (.penna/settings.json)、Local (.penna/settings.local.json)"
            onChange={(e) => setScope(e.target.value as SettingsScope)}
          >
            <option value="user">User（全域）</option>
            <option value="project">Project（專案）</option>
            <option value="local">Local（本機）</option>
          </select>
          <button type="button" className="btn" onClick={() => void load()} disabled={loading}>
            <RefreshCw size={13} /> 重新載入
          </button>
        </div>
      </div>

      <div className="panel-scroll">
        {data && data.warnings.length > 0 && (
          <div className="card" style={{ borderColor: "var(--amber)" }}>
            <strong>設定警告：</strong>
            <ul style={{ margin: "6px 0 0 18px", fontSize: 12.5 }}>
              {data.warnings.map((w, i) => <li key={i}>{w}</li>)}
            </ul>
          </div>
        )}

        {subTab === "models" && data && (
          <ModelsTab
            nodes={data.nodes}
            roles={data.roles}
            routing={data.routing}
            scope={scope}
            probing={probing}
            onAdd={() => { setForm({ ...EMPTY_FORM, scope }); setShowForm(true); }}
            onEdit={(node) => { setForm(nodeToFormState(node)); setShowForm(true); }}
            onDelete={handleDeleteNode}
            onProbe={(name) => void handleProbe(name)}
            onRouteChange={(role, nodeName) => void runMutation(() => api.saveModelRoute(role, nodeName, scope, projectId || undefined), `已更新角色 ${role} 路由`, "更新角色路由失敗", true)}
          />
        )}

        {subTab === "config" && data && (
          <ConfigTab
            configGroups={data.configGroups}
            config={data.config}
            drafts={configDrafts}
            filterText={filterText}
            scope={scope}
            onFilterChange={setFilterText}
            onDraftChange={(key, value) => setConfigDrafts((p) => ({ ...p, [key]: value }))}
            onSave={handleSaveConfig}
            onReset={(key) => void runMutation(() => api.resetConfig(key, scope, projectId || undefined), `已重設 ${key}（${scope}）`, "重設設定失敗")}
          />
        )}

        {subTab === "constants" && data && (
          <ConstantsTab
            constantGroups={data.constantGroups}
            constants={data.constants}
            drafts={constDrafts}
            filterText={filterText}
            onFilterChange={setFilterText}
            onDraftChange={(name, value) => setConstDrafts((p) => ({ ...p, [name]: value }))}
            onSave={handleSaveConstant}
            onReset={(name) => void runMutation(() => api.resetConstant(name, scope, projectId || undefined), `已重設常數 ${name}`, "重設常數失敗")}
          />
        )}
      </div>

      <NodeEditorModal
        open={showForm}
        form={form}
        providers={data?.providers ?? ["openai", "anthropic", "gemini", "codex"]}
        saving={savingNode}
        onChange={setForm}
        onClose={() => setShowForm(false)}
        onSubmit={(e) => void submitNode(e)}
      />
    </div>
  );
};
