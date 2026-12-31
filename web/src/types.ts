/** Strict TypeScript data contracts matching Penna Web Backend REST & WebSocket APIs. */

export type ViewTab =
  | "chat"
  | "files"
  | "rewind"
  | "subagents"
  | "models"
  | "memory"
  | "plugins";

export type PermissionMode = "default" | "acceptEdits" | "auto" | "plan";

export interface SessionSummary {
  id: string;
  projectId: string;
  title: string;
  updatedAt: number;
  messageCount: number;
  sizeBytes: number;
  running: boolean;
  pendingCount: number;
}

export type TrustStatus = "trusted" | "session" | "open" | "restricted";

export interface WorkspaceRiskItem {
  kind: string;
  label: string;
  detail: string;
  source: string;
}

export interface TrustDowngradeInfo {
  restricted: boolean;
  downgraded: boolean;
  strippedProjectRules: number;
  clampedDefaultMode: string | null;
  clampedSessionMode: string | null;
  reason: string;
}

export interface WorkspaceTrustInfo {
  status: TrustStatus;
  restricted: boolean;
  trustRoot: string;
  hasRisks: boolean;
  risks: WorkspaceRiskItem[];
  trustFile: string;
  trustDowngrade?: TrustDowngradeInfo | null;
}

export interface BrowseDirEntry {
  name: string;
  path: string;
  isGit: boolean;
  hasPenna: boolean;
}

export interface BrowseDirsPayload {
  current: string;
  parent: string;
  breadcrumbs: { name: string; path: string }[];
  quickAccess: { label: string; path: string }[];
  entries: BrowseDirEntry[];
}

export interface ProjectEntry {
  id: string;
  name: string;
  path: string;
  exists: boolean;
  isGit: boolean;
  addedAt: number;
  lastOpenedAt: number;
  sessions: SessionSummary[];
  runningCount: number;
  pendingCount: number;
  trust?: WorkspaceTrustInfo;
}

export interface WebToolCall {
  id: string;
  name: string;
  args: Record<string, unknown>;
  startedAt?: number;
  progress?: string;
}

export interface WebAttachment {
  id: string;
  kind: "image" | "file";
  name: string;
  mediaType: string;
  byteSize: number;
  width?: number;
  height?: number;
  url?: string;
  path?: string;
  workspacePath?: string;
}

export interface LoadedSkillRef {
  name: string;
  command: string;
  source?: string;
}

export interface SlashCommandItem {
  kind: "command";
  name: string;
  args: string;
  description: string;
  group: string;
  aliases: string[];
  execution: "server" | "client";
}

export interface SlashSkillItem {
  kind: "skill";
  name: string;
  skillName: string;
  description: string;
  source: string;
  unmet: string[];
}

export interface SlashCatalogPayload {
  projectId: string;
  trusted: boolean;
  commands: SlashCommandItem[];
  skills: SlashSkillItem[];
  errors: string[];
}

export interface SlashExecResponse {
  ok: boolean;
  command: string;
  title: string;
  markdown: string;
  notice?: string;
  fallbackReason?: string;
  refreshSession?: boolean;
  skills?: SlashSkillItem[];
}

export interface SlashResultCardData {
  command: string;
  title: string;
  markdown: string;
  notice?: string;
  fallbackReason?: string;
  loading?: boolean;
}

export interface MemoryRecallEntry {
  scope: string;
  slug: string;
  name: string;
  path: string;
  modified?: string;
  age?: string;
}

export interface MemoryExtractedDetail {
  file: string;
  name: string;
  description: string;
}

export type MemoryLifecycleEvent =
  | {
      kind: "selected";
      id?: string;
      memories: MemoryRecallEntry[];
      candidates: number;
      method: string;
    }
  | {
      kind: "extracted";
      id?: string;
      created: string[];
      updated: string[];
      deleted: string[];
      boundary: string;
      model: string;
      details?: MemoryExtractedDetail[];
    }
  | {
      kind: "consolidated";
      id?: string;
      updated: string[];
      deleted: string[];
      trigger: string;
      model: string;
    };

export interface CompactionEventData {
  status: "running" | "done" | "failed";
  tokensBefore?: number;
  tokensAfter?: number;
  reason?: string;
  stage?: string;
  detail?: string;
  applied?: boolean;
  restored?: boolean;
  summary?: string;
}

export interface SidecarStatusData {
  status: "started" | "ready" | "failed" | "waiting";
  tokensBefore?: number;
  snapshot?: number;
  seconds?: number;
  error?: string;
  updatedAt?: number;
}

export interface MemoryActivityItem {
  id: string;
  kind: "memory" | "recall" | string;
  status: string;
  activity: string;
  model: string;
  sinceWall?: number;
  elapsedS?: number;
}

export interface WebMessage {
  slotId: string;
  role: "user" | "assistant" | "tool" | "system";
  content: string;
  /** Inline harness event kind for system messages. */
  eventKind?: "compaction" | "memory" | "artifact";
  memoryEvents?: MemoryLifecycleEvent[];
  compactionBoundary?: CompactionEventData;
  artifactEvent?: ArtifactEventData;
  statusNotice?: "interrupted" | "error" | "crashed";
  skills?: LoadedSkillRef[];
  attachments?: WebAttachment[];
  thinking?: string;
  toolCalls?: WebToolCall[];
  toolCallId?: string;
  toolName?: string;
  isError?: boolean;
  exitCode?: number | null;
  durationS?: number;
  outputPath?: string;
  truncated?: boolean;
  fullLength?: number;
  optimisticId?: string;
  pending?: boolean;
  messageIndex?: number;
  steering?: boolean;
}

export interface PendingApproval {
  requestId: string;
  projectId: string;
  sessionId: string;
  toolCallId: string;
  tool: string;
  args: Record<string, unknown>;
  reason: string;
  suggestion: string[];
  source: string;
  agentName: string;
  destructive: boolean;
  allowAlwaysEligible: boolean;
  createdAt: number;
}

export interface QuestionOption {
  label: string;
  description: string;
}

export interface AskQuestionItem {
  header: string;
  question: string;
  options: QuestionOption[];
  multiSelect: boolean;
}

export interface PendingQuestion {
  requestId: string;
  projectId: string;
  sessionId: string;
  toolCallId: string;
  questions: AskQuestionItem[];
  createdAt: number;
}

export interface SubagentRow {
  id: string;
  name: string;
  title: string;
  description: string;
  model: string;
  background: boolean;
  status: string;
  activity: string;
  sinceWall: number;
  elapsedS: number;
  promptTokens: number;
  completionTokens: number;
  stoppable: boolean;
  kind: string;
  longLived: boolean;
  blockedReason: string;
  error: string;
  idleReason?: string;
  wakeCount?: number;
  hopCount?: number;
  worktreeId?: string;
  tombstoned?: boolean;
}

export interface TimelineItem {
  kind: string;
  [key: string]: unknown;
}

export interface SubagentDetail {
  id: string;
  name: string;
  title: string;
  description: string;
  model: string;
  kind: string;
  status: string;
  activity: string;
  blockedReason: string;
  error: string;
  stoppable: boolean;
  log: string[];
  timeline: {
    version: number;
    droppedCount: number;
    finalStop: string;
    finalResult: string;
    error: string;
    items: TimelineItem[];
  };
}

export interface UsageInfo {
  promptTokens: number;
  completionTokens: number;
  cachedTokens: number;
}

export interface QueuedTurn {
  id: string;
  seq?: number;
  prompt: string;
  attachments: string[];
  workspacePaths?: string[];
  createdAt: number | string;
  optimisticId?: string | null;
  source?: string;
}

export interface BackgroundJobInfo {
  id: string;
  command: string;
  status: "running" | "done";
  pid: number | null;
  startedAt: number;
  finishedAt: number | null;
  exitCode: number | null;
  isMonitor: boolean;
  tail: string;
  tailLines: string[];
}

export interface SessionTaskInfo {
  id: string;
  subject: string;
  status: string;
  owner: string;
  blockedBy: string[];
  updatedAt: string;
}

export type ArtifactReviewState =
  | "none"
  | "pending_review"
  | "approved"
  | "changes_requested";

export interface ArtifactSummary {
  id: string;
  title: string;
  kind: string;
  format: string;
  ext: string;
  filename: string;
  summary: string;
  version: number;
  sha256: string;
  sizeBytes: number;
  reviewState: ArtifactReviewState;
  reviewNote: string;
  createdAt: string;
  updatedAt: string;
  historyVersions: number[];
}

export interface ArtifactDetailResponse {
  artifact: ArtifactSummary;
  version: number;
  content: string | null;
  isBinary: boolean;
  previewUrl: string;
  readOnly: boolean;
}

export interface ArtifactListResponse {
  artifacts: ArtifactSummary[];
  pendingReviewCount: number;
  readOnly: boolean;
}

export interface ArtifactReviewResponse {
  artifact: ArtifactSummary;
  pendingReviewCount: number;
  feedbackQueued: boolean;
}

export interface ArtifactExportResponse {
  artifact: ArtifactSummary;
  exportPath: string;
}

export interface ArtifactDeleteResponse {
  deletedId: string;
  pendingReviewCount: number;
}

export interface ArtifactEventData {
  artifact: ArtifactSummary;
  created: boolean;
}

export interface SessionDetailPayload {
  projectId: string;
  sessionId: string;
  serverTime: number;
  running: boolean;
  mode: PermissionMode;
  modelNode: string;
  availableModels: string[];
  trustDowngrade?: TrustDowngradeInfo | null;
  messages: WebMessage[];
  pendingApprovals: PendingApproval[];
  pendingQuestions: PendingQuestion[];
  subagents: SubagentRow[];
  memoryActivities?: MemoryActivityItem[];
  queuedTurns?: QueuedTurn[];
  recoveryNotices?: string[];
  recoveredInbox?: QueuedTurn[];
  readOnly?: boolean;
  artifacts?: ArtifactSummary[];
  pendingArtifactReviews?: number;
  usage: UsageInfo;
}

export interface FileEntry {
  name: string;
  path: string;
  kind: "dir" | "file" | "symlink";
  size: number;
  mtime: number;
}

export interface FileReadPayload {
  path: string;
  content: string;
  size: number;
  mtime: number;
  sha256: string;
  truncated?: boolean;
  tooLarge?: boolean;
  isBinary?: boolean;
  previewable?: boolean;
  imagePreviewable?: boolean;
  previewKind?: "image" | "html" | "none";
}

export interface GitDiffPayload {
  isGit: boolean;
  branch: string;
  statusLines: string[];
  diff: string;
  truncated?: boolean;
}

export interface ProbeResult {
  healthy: boolean;
  engine: string;
  model: string;
  contextTokens: number;
  slots: number | null;
  latencyMs: number;
  error: string;
}

export interface ModelNodeInfo {
  name: string;
  provider: string;
  baseUrl: string;
  rawBaseUrl: string;
  model: string;
  apiKeyEnv: string;
  hasApiKey: boolean;
  engine: string;
  tier: string;
  contextTokens: number;
  maxConcurrency: number | null;
  timeoutS: number | null;
  temperature: number | null;
  scope: "user" | "project" | "local";
  slots: number;
  slotSource: string;
  circuit: string;
  usable: boolean;
  lastProbe: ProbeResult | null;
}

export interface ConfigItem {
  key: string;
  kind: "str" | "int" | "float" | "bool" | "json";
  group: string;
  description: string;
  choices: string[];
  minValue: number | null;
  maxValue: number | null;
  secret: boolean;
  optional: boolean;
  restartBound: boolean;
  value: unknown;
  displayValue: string;
  scope: string;
}

export interface ConstantItem {
  name: string;
  kind: "int" | "float";
  group: string;
  description: string;
  default: number;
  minimum: number;
  maximum: number;
  value: number;
  scope: string;
  restartBound: boolean;
}

export interface SettingsViewPayload {
  workdir: string;
  providers: string[];
  roles: string[];
  configGroups: { id: string; title: string; description: string }[];
  constantGroups: { id: string; title: string }[];
  config: ConfigItem[];
  constants: ConstantItem[];
  nodes: ModelNodeInfo[];
  routing: Record<string, { assigned: string; effective: string }>;
  fallbackOrder: string[];
  errors: string[];
  warnings: string[];
}

export interface MemoryTopic {
  rel: string;
  name: string;
  type: string;
  description: string;
  modified: string;
  age: string;
  mtime: number;
}

export interface MemoryStorePayload {
  root: string;
  source: string;
  index: {
    content: string;
    sha256: string;
    lineCount: number;
    byteCount: number;
    brokenLinks: string[];
    orphans: string[];
  };
  integrity: {
    modified: string[];
    untracked: string[];
    missing: string[];
  };
  topics: MemoryTopic[];
}

export interface PluginPackInfo {
  prefix: string;
  name: string;
  version: string;
  description: string;
  root: string;
  source: string;
  scope: string;
  enabled: boolean;
  removable: boolean;
  hasHooks: boolean;
  hasMcp: boolean;
  hooksApproved: boolean;
  mcpApproved: boolean;
  skills: { qualifiedName: string; description: string; kind: string }[];
  agents: { qualifiedName: string; description: string }[];
  notices: { code: string; severity: string; message: string }[];
}

export interface MarketplaceInfo {
  name: string;
  source: string;
  error: string;
  entries: { name: string; marketplace: string; version: string; description: string }[];
}

export interface PluginsPayload {
  pluginsDir: string;
  packs: PluginPackInfo[];
  notices: { code: string; severity: string; pack: string; message: string }[];
  marketplaces: MarketplaceInfo[];
}

export interface RewindPoint {
  msgIndex: number;
  label: string;
  checkpointId: number | null;
  checkpointLabel: string;
  checkpointTree: string;
  checkpointFiles: number;
  files: string[];
}

export interface CheckpointItem {
  id: number;
  treeSha: string;
  label: string;
  turn: number;
  msgIndex: number;
  fileCount: number;
  files: string[];
  undo: boolean;
}

export interface RewindTimelinePayload {
  projectId: string;
  sessionId: string;
  isGit: boolean;
  disabledReason: string;
  points: RewindPoint[];
  checkpoints: CheckpointItem[];
}

export interface RunningSnapshotPayload {
  serverTime: number;
  runningSessions: { projectId: string; sessionId: string; modelNode: string; mode: string }[];
  pendingApprovals: PendingApproval[];
  pendingQuestions: PendingQuestion[];
  subagentsBySession: Record<string, SubagentRow[]>;
  memoryActivitiesBySession?: Record<string, MemoryActivityItem[]>;
  queuedTurnsBySession?: Record<string, QueuedTurn[]>;
}

export interface ArtifactWrittenWsFrame {
  type: "artifact_written";
  projectId: string;
  sessionId: string;
  artifact: ArtifactSummary;
  created: boolean;
  pendingReviewCount: number;
}

export interface ArtifactUpdatedWsFrame {
  type: "artifact_updated";
  projectId: string;
  sessionId: string;
  artifactId: string;
  action: "review_changed" | "deleted" | "exported";
  artifact: ArtifactSummary | null;
  reviewState: ArtifactReviewState;
  reviewNote: string;
  exportPath: string;
  pendingReviewCount: number;
}

export interface WsFrame {
  type: string;
  seq?: number;
  [key: string]: unknown;
}
