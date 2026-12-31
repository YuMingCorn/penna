/** Layered Config Settings and Operational Constants editor tabs for ModelsSettingsPanel. */

import React from "react";
import { RotateCcw, Save } from "lucide-react";
import type { ConfigItem, ConstantItem } from "../../types";
import type { SettingsScope } from "./NodeEditorModal";

export function buildConfigDrafts(items: ConfigItem[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const item of items) {
    out[item.key] = item.secret
      ? ""
      : item.kind === "json"
        ? JSON.stringify(item.value ?? null)
        : item.value === null || item.value === undefined
          ? ""
          : String(item.value);
  }
  return out;
}

export function buildConstantDrafts(items: ConstantItem[]): Record<string, string> {
  const out: Record<string, string> = {};
  for (const item of items) out[item.name] = String(item.value);
  return out;
}

export function parseConfigDraft(
  item: ConfigItem,
  raw: string
): { ok: true; value: unknown } | { ok: false; error: string } {
  if (item.kind === "bool") return { ok: true, value: raw === "true" };
  if (item.kind === "int") return { ok: true, value: raw.trim() === "" ? null : parseInt(raw, 10) };
  if (item.kind === "float") return { ok: true, value: raw.trim() === "" ? null : parseFloat(raw) };
  if (item.kind === "json") {
    try {
      return { ok: true, value: raw.trim() ? JSON.parse(raw) : null };
    } catch {
      return { ok: false, error: `${item.key} 不是合法 JSON` };
    }
  }
  return { ok: true, value: raw };
}

export function parseConstantDraft(
  item: ConstantItem,
  raw: string
): { ok: true; value: number } | { ok: false; error: string } {
  const num = item.kind === "int" ? parseInt(raw, 10) : parseFloat(raw);
  if (Number.isNaN(num)) return { ok: false, error: `${item.name} 必須為有效數值` };
  return { ok: true, value: num };
}

export interface ConfigTabProps {
  configGroups: { id: string; title: string; description: string }[];
  config: ConfigItem[];
  drafts: Record<string, string>;
  filterText: string;
  scope: SettingsScope;
  onFilterChange: (value: string) => void;
  onDraftChange: (key: string, value: string) => void;
  onSave: (item: ConfigItem) => void;
  onReset: (key: string) => void;
}

export const ConfigTab: React.FC<ConfigTabProps> = ({
  configGroups,
  config,
  drafts,
  filterText,
  scope,
  onFilterChange,
  onDraftChange,
  onSave,
  onReset,
}) => {
  const q = filterText.trim().toLowerCase();
  return (
    <>
      <div style={{ marginBottom: 12 }}>
        <input
          className="input"
          style={{ width: "100%", maxWidth: 340 }}
          value={filterText}
          onChange={(e) => onFilterChange(e.target.value)}
          placeholder="搜尋設定鍵名或說明..."
        />
      </div>
      {configGroups
        .filter((g) => g.id !== "model")
        .map((group) => {
          const items = config.filter(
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
                          value={drafts[item.key] ?? "false"}
                          onChange={(e) => onDraftChange(item.key, e.target.value)}
                        >
                          <option value="true">true</option>
                          <option value="false">false</option>
                        </select>
                      ) : item.choices.length > 0 ? (
                        <select
                          className="select"
                          style={{ width: "100%" }}
                          value={drafts[item.key] ?? ""}
                          onChange={(e) => onDraftChange(item.key, e.target.value)}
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
                          value={drafts[item.key] ?? ""}
                          placeholder={item.secret ? item.displayValue : ""}
                          onChange={(e) => onDraftChange(item.key, e.target.value)}
                        />
                      )}
                    </div>

                    <div style={{ display: "flex", gap: 6 }}>
                      <button
                        type="button"
                        className="btn btn-primary"
                        onClick={() => onSave(item)}
                      >
                        <Save size={12} /> 儲存
                      </button>
                      <button
                        type="button"
                        className="btn"
                        title={`重設 ${scope} 層覆寫`}
                        onClick={() => onReset(item.key)}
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
  );
};

export interface ConstantsTabProps {
  constantGroups: { id: string; title: string }[];
  constants: ConstantItem[];
  drafts: Record<string, string>;
  filterText: string;
  onFilterChange: (value: string) => void;
  onDraftChange: (name: string, value: string) => void;
  onSave: (item: ConstantItem) => void;
  onReset: (name: string) => void;
}

export const ConstantsTab: React.FC<ConstantsTabProps> = ({
  constantGroups,
  constants,
  drafts,
  filterText,
  onFilterChange,
  onDraftChange,
  onSave,
  onReset,
}) => {
  const q = filterText.trim().toLowerCase();
  return (
    <>
      <div style={{ marginBottom: 12 }}>
        <input
          className="input"
          style={{ width: "100%", maxWidth: 340 }}
          value={filterText}
          onChange={(e) => onFilterChange(e.target.value)}
          placeholder="搜尋常數名稱或說明..."
        />
      </div>
      {constantGroups.map((group) => {
        const items = constants.filter(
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
                    value={drafts[item.name] ?? String(item.value)}
                    onChange={(e) => onDraftChange(item.name, e.target.value)}
                  />
                  <div style={{ display: "flex", gap: 6 }}>
                    <button
                      type="button"
                      className="btn btn-primary"
                      onClick={() => onSave(item)}
                    >
                      <Save size={12} /> 儲存
                    </button>
                    <button
                      type="button"
                      className="btn"
                      title="重設為預設值"
                      onClick={() => onReset(item.name)}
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
  );
};
