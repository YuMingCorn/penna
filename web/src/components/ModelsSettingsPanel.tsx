/** Model Nodes CRUD + Health Probe + Role Routes, Layered Config Settings, and Operational Constants. */

import React, { useCallback, useEffect, useState } from "react";
import {
  Activity,
  Cpu,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Settings2,
  Sliders,
  Trash2,
  X,
} from "lucide-react";
import { api } from "../api/client";
import type { ConfigItem, ConstantItem, ModelNodeInfo, SettingsViewPayload } from "../types";

interface ModelsSettingsPanelProps {
  projectId: string;
  onNotify: (msg: string, isError?: boolean) => void;
  onModelsChanged: () => void;
}

type SubTab = "models" | "config" | "constants";
type Scope = "user" | "project" | "local";

interface NodeFormState {
  oldName: string;
  name: string;
  provider: string;
  baseUrl: string;
  model: string;
  engine: string;
  tier: string;
  contextTokens: string;
  maxConcurrency: string;
  timeoutS: string;
  temperature: string;
  apiKeyEnv: string;
  apiKey: string;
  scope: Scope;
}

const EMPTY_FORM: NodeFormState = {
  oldName: "",
  name: "",
  provider: "openai",
  baseUrl: "http://127.0.0.1:8080/v1",
  model: "",
  engine: "",
  tier: "",
  contextTokens: "",
  maxConcurrency: "",
  timeoutS: "",
  temperature: "",
  apiKeyEnv: "",
  apiKey: "",
  scope: "user",
};

export const ModelsSettingsPanel: React.FC<ModelsSettingsPanelProps> = ({
  projectId,
  onNotify,
  onModelsChanged,
}) => {
  const [data, setData] = useState<SettingsViewPayload | null>(null);
  const [subTab, setSubTab] = useState<SubTab>("models");
  const [scope, setScope] = useState<Scope>("user");
  const [loading, setLoading] = useState(false);
  const [probing, setProbing] = useState<string | null>(null);
  const [showForm, setShowForm] = useState(false);
  const [form, setForm] = useState<NodeFormState>(EMPTY_FORM);
  const [savingNode, setSavingNode] = useState(false);
  const [configDrafts, setConfigDrafts] = useState<Record<string, string>>({});
  const [constDrafts, setConstDrafts] = useState<Record<string, string>>({});
  const [filterText, setFilterText] = useState("");

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const res = await api.getSettings(projectId || undefined);
      setData(res);
      const cfgMap: Record<string, string> = {};
      for (const item of res.config) {
        cfgMap[item.key] =
          item.secret
            ? ""
            : item.kind === "json"
            ? JSON.stringify(item.value ?? null)
            : item.value === null || item.value === undefined
            ? ""
            : String(item.value);
      }
      setConfigDrafts(cfgMap);
      const cstMap: Record<string, string> = {};
      for (const item of res.constants) {
        cstMap[item.name] = String(item.value);
      }
      setConstDrafts(cstMap);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "讀取設定失敗", true);
    } finally {
      setLoading(false);
    }
  }, [projectId, onNotify]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    if (!showForm) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        setShowForm(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [showForm]);

  const openEditNode = (node: ModelNodeInfo) => {
    setForm({
      oldName: node.name,
      name: node.name,
      provider: node.provider || "openai",
      baseUrl: node.rawBaseUrl || node.baseUrl || "",
      model: node.model || "",
      engine: node.engine || "",
      tier: node.tier || "",
      contextTokens: node.contextTokens ? String(node.contextTokens) : "",
      maxConcurrency: node.maxConcurrency ? String(node.maxConcurrency) : "",
      timeoutS: node.timeoutS !== null ? String(node.timeoutS) : "",
      temperature: node.temperature !== null ? String(node.temperature) : "",
      apiKeyEnv: node.apiKeyEnv || "",
      apiKey: "",
      scope: node.scope || "user",
    });
    setShowForm(true);
  };

  const submitNode = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!form.name.trim()) return;
    setSavingNode(true);
    try {
      await api.upsertModelNode({
        name: form.name.trim(),
        oldName: form.oldName.trim() || undefined,
        provider: form.provider,
        baseUrl: form.baseUrl.trim(),
        model: form.model.trim(),
        engine: form.engine.trim(),
        tier: form.tier.trim(),
        contextTokens: form.contextTokens.trim(),
        maxConcurrency: form.maxConcurrency.trim(),
        timeoutS: form.timeoutS.trim(),
        temperature: form.temperature.trim(),
        apiKeyEnv: form.apiKeyEnv.trim(),
        apiKey: form.apiKey.trim(),
        scope: form.scope,
        projectId: projectId || undefined,
      });
      setShowForm(false);
      onNotify(`已儲存模型節點「${form.name.trim()}」`);
      await load();
      onModelsChanged();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "儲存模型節點失敗", true);
    } finally {
      setSavingNode(false);
    }
  };

  const handleDeleteNode = async (node: ModelNodeInfo) => {
    if (!window.confirm(`確定要刪除模型節點「${node.name}」嗎？`)) return;
    try {
      await api.deleteModelNode(node.name, node.scope, projectId || undefined);
      onNotify(`已刪除模型節點「${node.name}」`);
      await load();
      onModelsChanged();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "刪除模型節點失敗", true);
    }
  };

  const handleProbe = async (name?: string) => {
    setProbing(name || "__all__");
    try {
      const res = await api.probeModels(name, projectId || undefined);
      setData((prev) => (prev ? { ...prev, nodes: res.nodes } : prev));
      onNotify(name ? `已完成 ${name} 健康探測` : "已完成全部節點健康探測");
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "健康探測失敗", true);
    } finally {
      setProbing(null);
    }
  };

  const handleSaveRoute = async (role: string, nodeName: string) => {
    try {
      await api.saveModelRoute(role, nodeName, scope, projectId || undefined);
      onNotify(`已更新角色 ${role} 路由`);
      await load();
      onModelsChanged();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "更新角色路由失敗", true);
    }
  };

  const handleSaveConfig = async (item: ConfigItem) => {
    const raw = configDrafts[item.key] ?? "";
    let parsed: unknown = raw;
    if (item.kind === "bool") {
      parsed = raw === "true";
    } else if (item.kind === "int") {
      parsed = raw.trim() === "" ? null : parseInt(raw, 10);
    } else if (item.kind === "float") {
      parsed = raw.trim() === "" ? null : parseFloat(raw);
    } else if (item.kind === "json") {
      try {
        parsed = raw.trim() ? JSON.parse(raw) : null;
      } catch {
        onNotify(`${item.key} 不是合法 JSON`, true);
        return;
      }
    }
    try {
      await api.saveConfig(item.key, parsed, scope, projectId || undefined);
      onNotify(`已儲存設定 ${item.key}（${scope}）`);
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "儲存設定失敗", true);
    }
  };

  const handleResetConfig = async (key: string) => {
    try {
      await api.resetConfig(key, scope, projectId || undefined);
      onNotify(`已重設 ${key}（${scope}）`);
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "重設設定失敗", true);
    }
  };

  const handleSaveConstant = async (item: ConstantItem) => {
    const raw = constDrafts[item.name] ?? "";
    const num = item.kind === "int" ? parseInt(raw, 10) : parseFloat(raw);
    if (Number.isNaN(num)) {
      onNotify(`${item.name} 必須為有效數值`, true);
      return;
    }
    try {
      await api.saveConstant(item.name, num, scope, projectId || undefined);
      onNotify(`已儲存常數 ${item.name} = ${num}`);
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "儲存常數失敗", true);
    }
  };

  const handleResetConstant = async (name: string) => {
    try {
      await api.resetConstant(name, scope, projectId || undefined);
      onNotify(`已重設常數 ${name}`);
      await load();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "重設常數失敗", true);
    }
  };

  const q = filterText.trim().toLowerCase();

  return (
    <div className="main-pane">
      <div className="topbar">
        <div className="topbar-left">
          <span className="topbar-title">
            <Settings2 size={15} color="var(--accent)" />
            設定與模型
          </span>
          <div className="subtabs">
            <button
              type="button"
              className={`subtab${subTab === "models" ? " active" : ""}`}
              onClick={() => setSubTab("models")}
            >
              <Cpu size={13} /> 模型與路由
            </button>
            <button
              type="button"
              className={`subtab${subTab === "config" ? " active" : ""}`}
              onClick={() => setSubTab("config")}
            >
              <Settings2 size={13} /> 層級設定
            </button>
            <button
              type="button"
              className={`subtab${subTab === "constants" ? " active" : ""}`}
              onClick={() => setSubTab("constants")}
            >
              <Sliders size={13} /> 運行常數
            </button>
          </div>
        </div>
        <div className="topbar-right">
          <span style={{ fontSize: 12, color: "var(--text-muted)" }}>層級</span>
          <select
            className="select"
            value={scope}
            title="設定寫入範圍：User (~/.penna/settings.json)、Project (.penna/settings.json)、Local (.penna/settings.local.json)"
            onChange={(e) => setScope(e.target.value as Scope)}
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
              {data.warnings.map((w, i) => (
                <li key={i}>{w}</li>
              ))}
            </ul>
          </div>
        )}

        {subTab === "models" && data && (
          <>
            <div className="card">
              <div className="card-head">
                <span className="card-title">模型節點（{data.nodes.length}）</span>
                <div style={{ display: "flex", gap: 8 }}>
                  <button
                    type="button"
                    className="btn"
                    disabled={probing !== null}
                    onClick={() => void handleProbe()}
                  >
                    <Activity size={13} /> {probing === "__all__" ? "探測中..." : "探測全部"}
                  </button>
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() => {
                      setForm({ ...EMPTY_FORM, scope });
                      setShowForm(true);
                    }}
                  >
                    <Plus size={14} /> 新增節點
                  </button>
                </div>
              </div>

              {data.nodes.length === 0 ? (
                <div style={{ color: "var(--text-muted)", fontSize: 13 }}>
                  尚未設定任何模型節點，請點擊「新增節點」新增本機或雲端端點。
                </div>
              ) : (
                <div className="flat-list">
                  {data.nodes.map((node) => (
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
                            onClick={() => void handleProbe(node.name)}
                          >
                            <Activity size={12} /> {probing === node.name ? "探測中..." : "探測"}
                          </button>
                          <button type="button" className="btn" onClick={() => openEditNode(node)}>
                            編輯
                          </button>
                          <button
                            type="button"
                            className="btn btn-danger"
                            onClick={() => void handleDeleteNode(node)}
                            title="刪除節點"
                          >
                            <Trash2 size={12} />
                          </button>
                        </div>
                      </div>
                      <div style={{ fontSize: 12.5, color: "var(--text-secondary)", fontFamily: "var(--font-mono)" }}>
                        model={node.model || "(auto)"} · url={node.baseUrl || "(provider default)"} ·
                        slots={node.slots} ({node.slotSource}) · ctx={node.contextTokens}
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
                {data.roles.map((role) => {
                  const route = data.routing[role] ?? { assigned: "", effective: "" };
                  return (
                    <div key={role} className="form-field">
                      <label>
                        {role}（目前生效：{route.effective || "無"}）
                      </label>
                      <select
                        className="select"
                        value={route.assigned}
                        onChange={(e) => void handleSaveRoute(role, e.target.value)}
                      >
                        <option value="">（自動沿用 fallback）</option>
                        {data.nodes.map((n) => (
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
        )}

        {subTab === "config" && data && (
          <>
            <div style={{ marginBottom: 12 }}>
              <input
                className="input"
                style={{ width: "100%", maxWidth: 340 }}
                value={filterText}
                onChange={(e) => setFilterText(e.target.value)}
                placeholder="搜尋設定鍵名或說明..."
              />
            </div>
            {data.configGroups
              .filter((g) => g.id !== "model")
              .map((group) => {
                const items = data.config.filter(
                  (c) =>
                    c.group === group.id &&
                    (!q ||
                      c.key.toLowerCase().includes(q) ||
                      c.description.toLowerCase().includes(q))
                );
                if (items.length === 0) return null;
                return (
                  <div key={group.id} className="card">
                    <div className="card-head">
                      <div>
                        <span className="card-title">{group.title}</span>
                        <div style={{ fontSize: 12, color: "var(--text-muted)" }}>
                          {group.description}
                        </div>
                      </div>
                    </div>
                    <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                      {items.map((item) => (
                        <div
                          key={item.key}
                          style={{
                            display: "grid",
                            gridTemplateColumns: "minmax(220px, 1fr) minmax(240px, 1fr) auto",
                            gap: 10,
                            alignItems: "center",
                            paddingBottom: 8,
                            borderBottom: "1px solid var(--border)",
                          }}
                        >
                          <div>
                            <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                              <code style={{ fontSize: 12.5 }}>{item.key}</code>
                              <span className="badge badge-muted">{item.scope}</span>
                              {item.restartBound && (
                                <span className="badge badge-warn">需重啟生效</span>
                              )}
                            </div>
                            <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 2 }}>
                              {item.description}
                            </div>
                          </div>

                          <div>
                            {item.kind === "bool" ? (
                              <select
                                className="select"
                                style={{ width: "100%" }}
                                value={configDrafts[item.key] ?? "false"}
                                onChange={(e) =>
                                  setConfigDrafts((p) => ({ ...p, [item.key]: e.target.value }))
                                }
                              >
                                <option value="true">true</option>
                                <option value="false">false</option>
                              </select>
                            ) : item.choices.length > 0 ? (
                              <select
                                className="select"
                                style={{ width: "100%" }}
                                value={configDrafts[item.key] ?? ""}
                                onChange={(e) =>
                                  setConfigDrafts((p) => ({ ...p, [item.key]: e.target.value }))
                                }
                              >
                                {item.optional && <option value="">（預設）</option>}
                                {item.choices.map((ch) => (
                                  <option key={ch} value={ch}>
                                    {ch}
                                  </option>
                                ))}
                              </select>
                            ) : (
                              <input
                                className="input"
                                style={{ width: "100%" }}
                                type={item.secret ? "password" : "text"}
                                value={configDrafts[item.key] ?? ""}
                                placeholder={item.secret ? item.displayValue : ""}
                                onChange={(e) =>
                                  setConfigDrafts((p) => ({ ...p, [item.key]: e.target.value }))
                                }
                              />
                            )}
                          </div>

                          <div style={{ display: "flex", gap: 6 }}>
                            <button
                              type="button"
                              className="btn btn-primary"
                              onClick={() => void handleSaveConfig(item)}
                            >
                              <Save size={12} /> 儲存
                            </button>
                            <button
                              type="button"
                              className="btn"
                              title={`重設 ${scope} 層覆寫`}
                              onClick={() => void handleResetConfig(item.key)}
                            >
                              <RotateCcw size={12} />
                            </button>
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                );
              })}
          </>
        )}

        {subTab === "constants" && data && (
          <>
            <div style={{ marginBottom: 12 }}>
              <input
                className="input"
                style={{ width: "100%", maxWidth: 340 }}
                value={filterText}
                onChange={(e) => setFilterText(e.target.value)}
                placeholder="搜尋常數名稱或說明..."
              />
            </div>
            {data.constantGroups.map((group) => {
              const items = data.constants.filter(
                (c) =>
                  c.group === group.id &&
                  (!q ||
                    c.name.toLowerCase().includes(q) ||
                    c.description.toLowerCase().includes(q))
              );
              if (items.length === 0) return null;
              return (
                <div key={group.id} className="card">
                  <div className="card-head">
                    <span className="card-title">{group.title}</span>
                  </div>
                  <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                    {items.map((item) => (
                      <div
                        key={item.name}
                        style={{
                          display: "grid",
                          gridTemplateColumns: "minmax(240px, 1fr) 160px auto",
                          gap: 10,
                          alignItems: "center",
                          paddingBottom: 8,
                          borderBottom: "1px solid var(--border)",
                        }}
                      >
                        <div>
                          <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                            <code style={{ fontSize: 12.5 }}>{item.name}</code>
                            <span className="badge badge-muted">{item.scope}</span>
                            <span style={{ fontSize: 11.5, color: "var(--text-muted)" }}>
                              [{item.minimum} .. {item.maximum}] (default {item.default})
                            </span>
                          </div>
                          <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 2 }}>
                            {item.description}
                          </div>
                        </div>
                        <input
                          className="input"
                          type="number"
                          step={item.kind === "float" ? "any" : "1"}
                          min={item.minimum}
                          max={item.maximum}
                          value={constDrafts[item.name] ?? String(item.value)}
                          onChange={(e) =>
                            setConstDrafts((p) => ({ ...p, [item.name]: e.target.value }))
                          }
                        />
                        <div style={{ display: "flex", gap: 6 }}>
                          <button
                            type="button"
                            className="btn btn-primary"
                            onClick={() => void handleSaveConstant(item)}
                          >
                            <Save size={12} /> 儲存
                          </button>
                          <button
                            type="button"
                            className="btn"
                            title="重設為預設值"
                            onClick={() => void handleResetConstant(item.name)}
                          >
                            <RotateCcw size={12} />
                          </button>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              );
            })}
          </>
        )}
      </div>

      {showForm && (
        <div className="modal-backdrop" onClick={() => setShowForm(false)}>
          <div
            className="modal-card"
            style={{ width: 620 }}
            onClick={(e) => e.stopPropagation()}
            role="dialog"
            aria-modal="true"
            aria-label={form.oldName ? `編輯節點：${form.oldName}` : "新增模型節點"}
          >
            <div className="card-head">
              <h3 className="modal-title">{form.oldName ? `編輯節點：${form.oldName}` : "新增模型節點"}</h3>
              <button type="button" className="btn-icon" onClick={() => setShowForm(false)} title="關閉 (Esc)">
                <X size={16} />
              </button>
            </div>
            <form onSubmit={submitNode} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
              <div className="form-grid">
                <div className="form-field">
                  <label>節點名稱 *</label>
                  <input
                    className="input"
                    value={form.name}
                    onChange={(e) => setForm({ ...form, name: e.target.value })}
                    placeholder="例如 local-qwen 或 gemini-pro"
                    required
                  />
                </div>
                <div className="form-field">
                  <label>Provider</label>
                  <select
                    className="select"
                    value={form.provider}
                    onChange={(e) => setForm({ ...form, provider: e.target.value })}
                  >
                    {(data?.providers ?? ["openai", "anthropic", "gemini", "codex"]).map(
                      (p) => (
                        <option key={p} value={p}>
                          {p}
                        </option>
                      )
                    )}
                  </select>
                </div>
                <div className="form-field">
                  <label>Base URL（openai 相容地端節點必填）</label>
                  <input
                    className="input"
                    value={form.baseUrl}
                    onChange={(e) => setForm({ ...form, baseUrl: e.target.value })}
                    placeholder="http://127.0.0.1:8080/v1"
                  />
                </div>
                <div className="form-field">
                  <label>Model ID</label>
                  <input
                    className="input"
                    value={form.model}
                    onChange={(e) => setForm({ ...form, model: e.target.value })}
                    placeholder="留空則由端點自動偵測"
                  />
                </div>
                <div className="form-field">
                  <label>API Key 環境變數名稱（選填）</label>
                  <input
                    className="input"
                    value={form.apiKeyEnv}
                    onChange={(e) => setForm({ ...form, apiKeyEnv: e.target.value })}
                    placeholder="例如 GEMINI_API_KEY"
                  />
                </div>
                <div className="form-field">
                  <label>直接寫入 API Key 到 ~/.penna/.env（選填）</label>
                  <input
                    className="input"
                    type="password"
                    value={form.apiKey}
                    onChange={(e) => setForm({ ...form, apiKey: e.target.value })}
                    placeholder="僅存於本機 ~/.penna/.env，不寫入 settings.json"
                  />
                </div>
                <div className="form-field">
                  <label>Context Tokens（選填）</label>
                  <input
                    className="input"
                    type="number"
                    value={form.contextTokens}
                    onChange={(e) => setForm({ ...form, contextTokens: e.target.value })}
                  />
                </div>
                <div className="form-field">
                  <label>Max Concurrency（選填）</label>
                  <input
                    className="input"
                    type="number"
                    value={form.maxConcurrency}
                    onChange={(e) => setForm({ ...form, maxConcurrency: e.target.value })}
                  />
                </div>
                <div className="form-field">
                  <label>寫入層級</label>
                  <select
                    className="select"
                    value={form.scope}
                    onChange={(e) => setForm({ ...form, scope: e.target.value as Scope })}
                  >
                    <option value="user">user</option>
                    <option value="project">project</option>
                    <option value="local">local</option>
                  </select>
                </div>
              </div>
              <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
                <button type="button" className="btn" onClick={() => setShowForm(false)}>
                  取消
                </button>
                <button type="submit" className="btn btn-primary" disabled={savingNode}>
                  {savingNode ? "儲存中..." : "儲存節點"}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
};
