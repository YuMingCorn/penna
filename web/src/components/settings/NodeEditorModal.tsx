/** Add/Edit Model Node modal dialog and form state helpers for ModelsSettingsPanel. */

import React, { useEffect } from "react";
import { X } from "lucide-react";
import type { ModelNodeInfo } from "../../types";

export type SettingsScope = "user" | "project" | "local";

export interface NodeFormState {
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
  scope: SettingsScope;
}

export const EMPTY_FORM: NodeFormState = {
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

export function nodeToFormState(node: ModelNodeInfo): NodeFormState {
  return {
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
  };
}

export function formStateToUpsertPayload(form: NodeFormState, projectId?: string) {
  return {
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
  };
}

export interface NodeEditorModalProps {
  open: boolean;
  form: NodeFormState;
  providers: string[];
  saving: boolean;
  onChange: (next: NodeFormState) => void;
  onClose: () => void;
  onSubmit: (e: React.FormEvent) => void;
}

export const NodeEditorModal: React.FC<NodeEditorModalProps> = ({
  open,
  form,
  providers,
  saving,
  onChange,
  onClose,
  onSubmit,
}) => {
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

  if (!open) return null;

  const title = form.oldName ? `編輯節點：${form.oldName}` : "新增模型節點";

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div
        className="modal-card"
        style={{ width: 620 }}
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        aria-label={title}
      >
        <div className="card-head">
          <h3 className="modal-title">{title}</h3>
          <button type="button" className="btn-icon" onClick={onClose} title="關閉 (Esc)">
            <X size={16} />
          </button>
        </div>
        <form onSubmit={onSubmit} style={{ display: "flex", flexDirection: "column", gap: 12 }}>
          <div className="form-grid">
            <div className="form-field">
              <label>節點名稱 *</label>
              <input
                className="input"
                value={form.name}
                onChange={(e) => onChange({ ...form, name: e.target.value })}
                placeholder="例如 local-qwen 或 gemini-pro"
                required
              />
            </div>
            <div className="form-field">
              <label>Provider</label>
              <select
                className="select"
                value={form.provider}
                onChange={(e) => onChange({ ...form, provider: e.target.value })}
              >
                {providers.map((p) => (
                  <option key={p} value={p}>
                    {p}
                  </option>
                ))}
              </select>
            </div>
            <div className="form-field">
              <label>Base URL（openai 相容地端節點必填）</label>
              <input
                className="input"
                value={form.baseUrl}
                onChange={(e) => onChange({ ...form, baseUrl: e.target.value })}
                placeholder="http://127.0.0.1:8080/v1"
              />
            </div>
            <div className="form-field">
              <label>Model ID</label>
              <input
                className="input"
                value={form.model}
                onChange={(e) => onChange({ ...form, model: e.target.value })}
                placeholder="留空則由端點自動偵測"
              />
            </div>
            <div className="form-field">
              <label>API Key 環境變數名稱（選填）</label>
              <input
                className="input"
                value={form.apiKeyEnv}
                onChange={(e) => onChange({ ...form, apiKeyEnv: e.target.value })}
                placeholder="例如 GEMINI_API_KEY"
              />
            </div>
            <div className="form-field">
              <label>直接寫入 API Key 到 ~/.penna/.env（選填）</label>
              <input
                className="input"
                type="password"
                value={form.apiKey}
                onChange={(e) => onChange({ ...form, apiKey: e.target.value })}
                placeholder="僅存於本機 ~/.penna/.env，不寫入 settings.json"
              />
            </div>
            <div className="form-field">
              <label>Context Tokens（選填）</label>
              <input
                className="input"
                type="number"
                value={form.contextTokens}
                onChange={(e) => onChange({ ...form, contextTokens: e.target.value })}
              />
            </div>
            <div className="form-field">
              <label>Max Concurrency（選填）</label>
              <input
                className="input"
                type="number"
                value={form.maxConcurrency}
                onChange={(e) => onChange({ ...form, maxConcurrency: e.target.value })}
              />
            </div>
            <div className="form-field">
              <label>寫入層級</label>
              <select
                className="select"
                value={form.scope}
                onChange={(e) => onChange({ ...form, scope: e.target.value as SettingsScope })}
              >
                <option value="user">user</option>
                <option value="project">project</option>
                <option value="local">local</option>
              </select>
            </div>
          </div>
          <div style={{ display: "flex", justifyContent: "flex-end", gap: 8 }}>
            <button type="button" className="btn" onClick={onClose}>
              取消
            </button>
            <button type="submit" className="btn btn-primary" disabled={saving}>
              {saving ? "儲存中..." : "儲存節點"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
};
