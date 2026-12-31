/** Typed REST client and resilient multiplexed WebSocket client with SendWait reconnect queue. */

import type {
  BackgroundJobInfo,
  BrowseDirsPayload,
  FileEntry,
  FileReadPayload,
  GitDiffPayload,
  LoadedSkillRef,
  MemoryStorePayload,
  PermissionMode,
  PluginsPayload,
  ProjectEntry,
  QueuedTurn,
  RewindTimelinePayload,
  SessionDetailPayload,
  SessionSummary,
  SessionTaskInfo,
  SettingsViewPayload,
  SlashCatalogPayload,
  SlashExecResponse,
  SubagentDetail,
  SubagentRow,
  WebAttachment,
  WorkspaceTrustInfo,
  WsFrame,
} from "../types";
import { prepareAttachmentBlob } from "./imagePrep";

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

export async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers);
  if (init?.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const res = await fetch(url, { ...init, headers });
  const text = await res.text();
  let parsed: unknown = {};
  let jsonInvalid = false;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      jsonInvalid = true;
      parsed = { error: text };
    }
  }
  if (!res.ok) {
    const errMsg =
      typeof parsed === "object" && parsed !== null && "error" in parsed
        ? String((parsed as { error: unknown }).error)
        : `HTTP ${res.status}`;
    throw new ApiError(res.status, errMsg);
  }
  if (jsonInvalid) {
    throw new ApiError(
      res.status,
      "後端回傳非 JSON 格式回應（可能是 penna web 版本過舊，請重新啟動 penna web）。"
    );
  }
  return parsed as T;
}

export const api = {
  health: () =>
    requestJson<{ ok: boolean; version: string; wsClients: number; projectsCount: number }>("/api/health"),

  browseDirs: (path = "") =>
    requestJson<BrowseDirsPayload>(
      `/api/system/browse-dirs${path ? `?path=${encodeURIComponent(path)}` : ""}`
    ),

  pickFolder: () =>
    requestJson<{ cancelled: boolean; path: string }>("/api/system/pick-folder", {
      method: "POST",
    }),

  listProjects: () => requestJson<{ projects: ProjectEntry[] }>("/api/projects"),

  addProject: (path: string, name?: string) =>
    requestJson<{ project: ProjectEntry }>("/api/projects", {
      method: "POST",
      body: JSON.stringify({ path, name }),
    }),

  getProjectTrust: (projectId: string) =>
    requestJson<{ projectId: string; trust: WorkspaceTrustInfo }>(
      `/api/projects/${encodeURIComponent(projectId)}/trust`
    ),

  updateProjectTrust: (
    projectId: string,
    decision: "remember" | "session" | "restrict" | "revoke"
  ) =>
    requestJson<{ ok: boolean; projectId: string; trust: WorkspaceTrustInfo }>(
      `/api/projects/${encodeURIComponent(projectId)}/trust`,
      { method: "POST", body: JSON.stringify({ decision }) }
    ),

  removeProject: (projectId: string) =>
    requestJson<{ ok: boolean }>(`/api/projects/${encodeURIComponent(projectId)}`, {
      method: "DELETE",
    }),

  listSessions: (projectId: string) =>
    requestJson<{ sessions: SessionSummary[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions`
    ),

  createSession: (projectId: string) =>
    requestJson<SessionDetailPayload>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions`,
      { method: "POST" }
    ),

  getSession: (projectId: string, sessionId: string) =>
    requestJson<SessionDetailPayload>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}`
    ),

  deleteSession: (projectId: string, sessionId: string) =>
    requestJson<{ ok: boolean }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}`,
      { method: "DELETE" }
    ),

  patchSession: (
    projectId: string,
    sessionId: string,
    patch: { mode?: PermissionMode; modelNode?: string }
  ) =>
    requestJson<{ mode: PermissionMode; modelNode: string }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}`,
      { method: "PATCH", body: JSON.stringify(patch) }
    ),

  uploadAttachment: async (
    projectId: string,
    sessionId: string,
    file: File | Blob,
    filename?: string
  ): Promise<WebAttachment> => {
    const prepared = await prepareAttachmentBlob(file, filename);
    const url = `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(
      sessionId
    )}/attachments`;
    const res = await fetch(url, {
      method: "POST",
      headers: {
        "Content-Type": prepared.contentType || "application/octet-stream",
        "X-Attachment-Filename": encodeURIComponent(prepared.filename),
      },
      body: prepared.blob,
    });
    const text = await res.text();
    let parsed: unknown = {};
    if (text) {
      try {
        parsed = JSON.parse(text);
      } catch {
        parsed = { error: text };
      }
    }
    if (!res.ok) {
      const errMsg =
        typeof parsed === "object" && parsed !== null && "error" in parsed
          ? String((parsed as { error: unknown }).error)
          : `HTTP ${res.status}`;
      throw new ApiError(res.status, errMsg);
    }
    return parsed as WebAttachment;
  },

  sendMessage: (
    projectId: string,
    sessionId: string,
    payload: {
      text: string;
      optimisticId: string;
      mode?: PermissionMode;
      modelNode?: string;
      attachmentIds?: string[];
      workspacePaths?: string[];
    }
  ) =>
    requestJson<{
      status?: "queued" | "started";
      accepted: boolean;
      duplicate: boolean;
      optimisticId: string;
      attachments?: WebAttachment[];
      skills?: LoadedSkillRef[];
      displayContent?: string;
      queuedTurn?: QueuedTurn;
      queuedTurns?: QueuedTurn[];
    }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/messages`,
      { method: "POST", body: JSON.stringify(payload) }
    ),

  getQueue: (projectId: string, sessionId: string) =>
    requestJson<{ projectId: string; sessionId: string; queuedTurns: QueuedTurn[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/queue`
    ),

  removeQueuedTurn: (projectId: string, sessionId: string, turnId: string) =>
    requestJson<{ ok: boolean; removed: boolean; turnId: string; queuedTurns: QueuedTurn[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(
        sessionId
      )}/queue/${encodeURIComponent(turnId)}`,
      { method: "DELETE" }
    ),

  clearQueue: (projectId: string, sessionId: string) =>
    requestJson<{ ok: boolean; cleared: number; queuedTurns: QueuedTurn[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/queue`,
      { method: "DELETE" }
    ),

  getSlashCatalog: (projectId: string, sessionId?: string) =>
    requestJson<SlashCatalogPayload>(
      `/api/projects/${encodeURIComponent(projectId)}/slash${
        sessionId ? `?sessionId=${encodeURIComponent(sessionId)}` : ""
      }`
    ),

  execSlashCommand: (projectId: string, sessionId: string, command: string, args = "") =>
    requestJson<SlashExecResponse>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/slash`,
      { method: "POST", body: JSON.stringify({ command, args }) }
    ),

  stopSession: (projectId: string, sessionId: string) =>
    requestJson<{
      ok: boolean;
      stopped: boolean;
      sessionId: string;
      cancelledTurns?: QueuedTurn[];
    }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/stop`,
      { method: "POST" }
    ),

  dismissRecovery: (projectId: string, sessionId: string) =>
    requestJson<{ ok: boolean; dismissed: number; sessionId: string }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(
        sessionId
      )}/recovery/dismiss`,
      { method: "POST" }
    ),

  decideApproval: (
    requestId: string,
    action: "allow_once" | "allow_always" | "deny",
    note = ""
  ) =>
    requestJson<{ ok: boolean; resolvedIds: string[] }>(
      `/api/approvals/${encodeURIComponent(requestId)}/decide`,
      { method: "POST", body: JSON.stringify({ action, note }) }
    ),

  answerQuestion: (
    requestId: string,
    answers: { selected: string[]; text?: string; skipped?: boolean }[]
  ) =>
    requestJson<{ ok: boolean }>(
      `/api/questions/${encodeURIComponent(requestId)}/answer`,
      { method: "POST", body: JSON.stringify({ answers }) }
    ),

  readToolOutput: (path: string, offset = 0) =>
    requestJson<{
      path: string;
      offset: number;
      nextOffset: number;
      totalBytes: number;
      eof: boolean;
      content: string;
    }>(`/api/tool-output?path=${encodeURIComponent(path)}&offset=${offset}`),

  // Files & Git
  listFiles: (projectId: string, path = "") =>
    requestJson<{ path: string; entries: FileEntry[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/files/tree?path=${encodeURIComponent(path)}`
    ),

  readFile: (projectId: string, path: string) =>
    requestJson<FileReadPayload>(
      `/api/projects/${encodeURIComponent(projectId)}/files/read?path=${encodeURIComponent(path)}`
    ),

  writeFile: (projectId: string, path: string, content: string, expectedSha256?: string) =>
    requestJson<{ ok: boolean; path: string; size: number; mtime: number; sha256: string }>(
      `/api/projects/${encodeURIComponent(projectId)}/files/write`,
      { method: "PUT", body: JSON.stringify({ path, content, expectedSha256 }) }
    ),

  createEntry: (projectId: string, path: string, kind: "file" | "dir") =>
    requestJson<{ ok: boolean; path: string; kind: string }>(
      `/api/projects/${encodeURIComponent(projectId)}/files/create`,
      { method: "POST", body: JSON.stringify({ path, kind }) }
    ),

  renameEntry: (projectId: string, from: string, to: string) =>
    requestJson<{ ok: boolean; from: string; to: string }>(
      `/api/projects/${encodeURIComponent(projectId)}/files/rename`,
      { method: "POST", body: JSON.stringify({ from, to }) }
    ),

  deleteEntry: (projectId: string, path: string) =>
    requestJson<{ ok: boolean; path: string }>(
      `/api/projects/${encodeURIComponent(projectId)}/files/delete?path=${encodeURIComponent(path)}`,
      { method: "DELETE" }
    ),

  gitDiff: (projectId: string, path = "") =>
    requestJson<GitDiffPayload>(
      `/api/projects/${encodeURIComponent(projectId)}/git/diff?path=${encodeURIComponent(path)}`
    ),

  previewUrl: (projectId: string, subpath: string) =>
    `/api/projects/${encodeURIComponent(projectId)}/preview/${subpath
      .split("/")
      .map(encodeURIComponent)
      .join("/")}`,

  // Models & Settings
  getSettings: (projectId?: string) =>
    requestJson<SettingsViewPayload>(
      projectId ? `/api/settings?projectId=${encodeURIComponent(projectId)}` : "/api/settings"
    ),

  saveConfig: (key: string, value: unknown, scope: "user" | "project" | "local", projectId?: string) =>
    requestJson<{ ok: boolean }>("/api/settings/config", {
      method: "PUT",
      body: JSON.stringify({ key, value, scope, projectId }),
    }),

  resetConfig: (key: string, scope: "user" | "project" | "local", projectId?: string) =>
    requestJson<{ ok: boolean; changed: boolean }>(
      `/api/settings/config/${encodeURIComponent(key)}?scope=${scope}${
        projectId ? `&projectId=${encodeURIComponent(projectId)}` : ""
      }`,
      { method: "DELETE" }
    ),

  saveConstant: (name: string, value: number, scope: "user" | "project" | "local", projectId?: string) =>
    requestJson<{ ok: boolean; value: number }>(
      `/api/settings/constants/${encodeURIComponent(name)}`,
      { method: "PUT", body: JSON.stringify({ value, scope, projectId }) }
    ),

  resetConstant: (name: string, scope: "user" | "project" | "local", projectId?: string) =>
    requestJson<{ ok: boolean; changed: boolean; value: number }>(
      `/api/settings/constants/${encodeURIComponent(name)}?scope=${scope}${
        projectId ? `&projectId=${encodeURIComponent(projectId)}` : ""
      }`,
      { method: "DELETE" }
    ),

  upsertModelNode: (payload: Record<string, unknown>) =>
    requestJson<{ ok: boolean }>("/api/models/nodes", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  deleteModelNode: (name: string, scope?: string, projectId?: string) => {
    const qs = new URLSearchParams();
    if (scope) qs.set("scope", scope);
    if (projectId) qs.set("projectId", projectId);
    const tail = qs.toString() ? `?${qs.toString()}` : "";
    return requestJson<{ ok: boolean }>(
      `/api/models/nodes/${encodeURIComponent(name)}${tail}`,
      { method: "DELETE" }
    );
  },

  saveModelRoute: (role: string, nodeName: string, scope: "user" | "project" | "local", projectId?: string) =>
    requestJson<{ ok: boolean }>("/api/models/routes", {
      method: "PUT",
      body: JSON.stringify({ role, nodeName, scope, projectId }),
    }),

  probeModels: (name?: string, projectId?: string) =>
    requestJson<{ results: Record<string, unknown>; nodes: SettingsViewPayload["nodes"] }>(
      "/api/models/probe",
      { method: "POST", body: JSON.stringify({ name: name || "", projectId }) }
    ),

  // Memory
  listMemory: (projectId: string) =>
    requestJson<MemoryStorePayload>(`/api/projects/${encodeURIComponent(projectId)}/memory`),

  readMemory: (projectId: string, rel: string) =>
    requestJson<{ rel: string; content: string; sha256: string }>(
      `/api/projects/${encodeURIComponent(projectId)}/memory/entry?rel=${encodeURIComponent(rel)}`
    ),

  writeMemory: (projectId: string, rel: string, content: string, expectedSha256?: string) =>
    requestJson<{ ok: boolean; rel: string; sha256: string }>(
      `/api/projects/${encodeURIComponent(projectId)}/memory/entry`,
      { method: "PUT", body: JSON.stringify({ rel, content, expectedSha256 }) }
    ),

  deleteMemory: (projectId: string, rel: string) =>
    requestJson<{ ok: boolean }>(
      `/api/projects/${encodeURIComponent(projectId)}/memory/entry?rel=${encodeURIComponent(rel)}`,
      { method: "DELETE" }
    ),

  verifyMemory: (projectId: string) =>
    requestJson<{ ok: boolean; modified: string[]; untracked: string[]; missing: string[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/memory/verify`,
      { method: "POST" }
    ),

  rehashMemory: (projectId: string) =>
    requestJson<{ ok: boolean; count: number }>(
      `/api/projects/${encodeURIComponent(projectId)}/memory/rehash`,
      { method: "POST" }
    ),

  consolidateMemory: (projectId: string) =>
    requestJson<{
      ok: boolean;
      skippedReason: string;
      updated: string[];
      deleted: string[];
    }>(`/api/projects/${encodeURIComponent(projectId)}/memory/consolidate`, { method: "POST" }),

  // Plugins & Marketplaces
  listPlugins: (projectId: string) =>
    requestJson<PluginsPayload>(`/api/projects/${encodeURIComponent(projectId)}/plugins`),

  togglePlugin: (prefix: string, enabled: boolean) =>
    requestJson<{ ok: boolean }>(`/api/plugins/${encodeURIComponent(prefix)}/toggle`, {
      method: "POST",
      body: JSON.stringify({ enabled }),
    }),

  approvePluginExec: (prefix: string, approved: boolean, scope: string) =>
    requestJson<{ ok: boolean }>(`/api/plugins/${encodeURIComponent(prefix)}/approve-exec`, {
      method: "POST",
      body: JSON.stringify({ approved, scope }),
    }),

  installPlugin: (source: string, force = false) =>
    requestJson<{ ok: boolean; prefix: string; requiresNewSession?: boolean; notice?: string }>(
      "/api/plugins/install",
      {
        method: "POST",
        body: JSON.stringify({ source, force }),
      }
    ),

  updatePlugin: (prefix?: string, source?: string) =>
    requestJson<{
      ok: boolean;
      outcomes: {
        prefix: string;
        status: "updated" | "unchanged" | "skipped" | "error";
        message: string;
        previousVersion: string;
        newVersion: string;
        source: string;
        hooksChanged: boolean;
        mcpChanged: boolean;
        execApprovalRevoked: boolean;
        requiresNewSession: boolean;
      }[];
      updatedCount: number;
      errorCount: number;
      requiresNewSession: boolean;
      notice: string;
    }>("/api/plugins/update", {
      method: "POST",
      body: JSON.stringify(prefix ? { prefix, source } : { all: true }),
    }),

  removePlugin: (prefix: string) =>
    requestJson<{ ok: boolean; requiresNewSession?: boolean; notice?: string }>(
      `/api/plugins/${encodeURIComponent(prefix)}`,
      {
        method: "DELETE",
      }
    ),

  addMarketplace: (source: string, force = false) =>
    requestJson<{ ok: boolean; name: string; entries: number }>("/api/plugins/marketplaces", {
      method: "POST",
      body: JSON.stringify({ source, force }),
    }),

  removeMarketplace: (name: string) =>
    requestJson<{ ok: boolean }>(`/api/plugins/marketplaces/${encodeURIComponent(name)}`, {
      method: "DELETE",
    }),

  refreshMarketplaces: () =>
    requestJson<{ ok: boolean; refreshed: string[]; errors: string[] }>(
      "/api/plugins/marketplaces/refresh",
      { method: "POST" }
    ),

  // Rewind & Subagents
  getRewind: (projectId: string, sessionId: string) =>
    requestJson<RewindTimelinePayload>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/rewind`
    ),

  executeRewind: (
    projectId: string,
    sessionId: string,
    payload: { scope: "both" | "conversation" | "files"; msgIndex?: number; checkpointId?: number }
  ) =>
    requestJson<{
      ok: boolean;
      restoredPrompt: string;
      undoCheckpointId: number | null;
      restoredCheckpointId: number | null;
    }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/rewind`,
      { method: "POST", body: JSON.stringify(payload) }
    ),

  listSubagents: (projectId: string, sessionId: string) =>
    requestJson<{ subagents: SubagentRow[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/subagents`
    ),

  getSubagentDetail: (projectId: string, sessionId: string, agentId: string) =>
    requestJson<SubagentDetail>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(
        sessionId
      )}/subagents/${encodeURIComponent(agentId)}`
    ),

  stopSubagent: (projectId: string, sessionId: string, agentId: string) =>
    requestJson<{ ok: boolean; stopped: boolean }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(
        sessionId
      )}/subagents/${encodeURIComponent(agentId)}/stop`,
      { method: "POST" }
    ),

  listJobs: (projectId: string, sessionId: string) =>
    requestJson<{ projectId: string; sessionId: string; jobs: BackgroundJobInfo[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/jobs`
    ),

  stopJob: (projectId: string, sessionId: string, jobId: string) =>
    requestJson<{ ok: boolean; jobId: string; stopped: boolean; message: string }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(
        sessionId
      )}/jobs/${encodeURIComponent(jobId)}/stop`,
      { method: "POST" }
    ),

  listTasks: (projectId: string, sessionId: string) =>
    requestJson<{ projectId: string; sessionId: string; tasks: SessionTaskInfo[] }>(
      `/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/tasks`
    ),
};

export type WsStatus = "connecting" | "connected" | "reconnecting";

export class PennaWsClient {
  private ws: WebSocket | null = null;
  private reconnectAttempt = 0;
  private reconnectTimer: number | null = null;
  private closedManually = false;
  private onFrame: (frame: WsFrame) => void;
  private onStatus: (status: WsStatus) => void;
  private pendingSends: { frame: Record<string, unknown>; resolve: () => void; reject: (err: Error) => void; timer: number }[] = [];

  constructor(onFrame: (frame: WsFrame) => void, onStatus: (status: WsStatus) => void) {
    this.onFrame = onFrame;
    this.onStatus = onStatus;
  }

  connect(): void {
    this.closedManually = false;
    this.openSocket();
  }

  private openSocket(): void {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    const url = `${proto}//${window.location.host}/ws`;
    this.onStatus(this.reconnectAttempt === 0 ? "connecting" : "reconnecting");
    const ws = new WebSocket(url);
    this.ws = ws;

    ws.onopen = () => {
      this.reconnectAttempt = 0;
      this.onStatus("connected");
      const queued = this.pendingSends.splice(0);
      for (const item of queued) {
        window.clearTimeout(item.timer);
        try {
          ws.send(JSON.stringify(item.frame));
          item.resolve();
        } catch (err) {
          item.reject(err instanceof Error ? err : new Error("WebSocket send failed"));
        }
      }
    };

    ws.onmessage = (event) => {
      try {
        const parsed = JSON.parse(String(event.data)) as WsFrame;
        if (parsed && typeof parsed.type === "string") {
          this.onFrame(parsed);
        }
      } catch {
        // Ignore malformed frames
      }
    };

    ws.onclose = () => {
      if (this.ws === ws) {
        this.ws = null;
      }
      if (this.closedManually) return;
      this.onStatus("reconnecting");
      const delay = Math.min(8000, 400 * Math.pow(1.8, this.reconnectAttempt));
      this.reconnectAttempt += 1;
      this.reconnectTimer = window.setTimeout(() => this.openSocket(), delay);
    };

    ws.onerror = () => {
      // onclose handles reconnect
    };
  }

  /** Send a frame with a short reconnect wait buffer (used for user sends). */
  sendWithWait(frame: Record<string, unknown>, timeoutMs = 4500): Promise<void> {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(frame));
      return Promise.resolve();
    }
    return new Promise((resolve, reject) => {
      const timer = window.setTimeout(() => {
        const idx = this.pendingSends.findIndex((p) => p.timer === timer);
        if (idx >= 0) this.pendingSends.splice(idx, 1);
        reject(new Error("WebSocket reconnecting; send timed out."));
      }, timeoutMs);
      this.pendingSends.push({ frame, resolve, reject, timer });
    });
  }

  /** Send immediately if open (never queued across reconnect — used for stop/cancel). */
  sendImmediate(frame: Record<string, unknown>): boolean {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify(frame));
      return true;
    }
    return false;
  }

  close(): void {
    this.closedManually = true;
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    for (const item of this.pendingSends.splice(0)) {
      window.clearTimeout(item.timer);
      item.reject(new Error("WebSocket closed"));
    }
    if (this.ws) {
      this.ws.close();
      this.ws = null;
    }
  }
}
