export type OutputLayout = "sidecar" | "centralized";
export type SWExecutionMode = "local" | "cloud" | "remote";
export type AIEngine = "antigravity_cli" | "codex_cli" | "gemini_api" | "openai_api";
export type RepairMode = "rebuild_3d" | "reannotate_2d";
export type ViewportTab =
  | "blueprint"
  | "3d"
  | "2d"
  | "split"
  | "split-v"
  | "split-2d"
  | "triple";
export type UpdateSource = "auto" | "relay" | "github";

export type PanelId = "tasks" | "inspector" | "logs";
export type PanelDockMode = "docked" | "floating" | "collapsed";
export type LogDockSide = "bottom" | "right";

export interface PanelFloatRect {
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface PanelState {
  mode: PanelDockMode;
  dockSize: number;
  floatRect: PanelFloatRect;
  dockSide?: LogDockSide;
}

export interface WorkspacePanelsState {
  tasks: PanelState;
  inspector: PanelState;
  logs: PanelState & { dockSide: LogDockSide };
}

export type BatchAction = "analyze" | "build" | "qa" | "pipeline";
export type QueueSortMode = "complexity_asc" | "complexity_desc" | "filename";

export const BLUEPRINT_FILE_EXTENSIONS: readonly string[] = [
  "wmf",
  "emf",
  "pdf",
  "png",
  "jpg",
  "jpeg",
  "bmp",
  "tif",
  "tiff",
  "webp",
  "dwg",
  "dxf",
  "dwf",
  "dwfx",
];

const NON_RASTER_BLUEPRINT_EXTENSIONS = new Set([
  ".wmf",
  ".emf",
  ".pdf",
  ".dwg",
  ".dxf",
  ".dwf",
  ".dwfx",
]);

export function isNonRasterBlueprintPath(filePath: string): boolean {
  const cleaned = (filePath || "").split(/[?#]/, 1)[0].trim().toLowerCase();
  if (!cleaned) return false;
  const slashIdx = Math.max(cleaned.lastIndexOf("/"), cleaned.lastIndexOf("\\"));
  const dotIdx = cleaned.lastIndexOf(".");
  if (dotIdx <= slashIdx) return false;
  return NON_RASTER_BLUEPRINT_EXTENSIONS.has(cleaned.slice(dotIdx));
}

export interface AIEngineOption {
  id: AIEngine;
  displayName: string;
  subtitle: string;
}

export interface ModelPresetOption {
  value: string;
  label: string;
}

export const AI_ENGINE_OPTIONS: readonly AIEngineOption[] = [
  { id: "antigravity_cli", displayName: "Antigravity CLI", subtitle: "订阅套餐自动并发" },
  { id: "codex_cli", displayName: "Codex CLI", subtitle: "ChatGPT 订阅自动并发" },
  { id: "gemini_api", displayName: "Gemini API", subtitle: "Google AI Studio API Key" },
  { id: "openai_api", displayName: "OpenAI 兼容 API", subtitle: "官方 / 中转 / 本地服务" },
];

export const ENGINE_MODEL_PRESETS: Record<AIEngine, readonly ModelPresetOption[]> = {
  antigravity_cli: [
    { value: "auto", label: "auto（自动挡 · 按复杂度选型）" },
    { value: "gemini-helium-medium", label: "gemini-helium-medium（轻量推荐）" },
    { value: "gemini-helium-low", label: "gemini-helium-low（极速）" },
    { value: "gemini-4-neon-low", label: "gemini-4-neon-low" },
    { value: "gemini-4-neon-medium", label: "gemini-4-neon-medium（均衡推荐）" },
    { value: "gemini-4-neon-high", label: "gemini-4-neon-high（高精）" },
    { value: "gemini-4-carbon-medium", label: "gemini-4-carbon-medium" },
    { value: "gemini-4-carbon-high", label: "gemini-4-carbon-high（复杂件高精）" },
    { value: "gemini-4-hydrogen-medium", label: "gemini-4-hydrogen-medium" },
  ],
  codex_cli: [
    { value: "auto", label: "auto（自动挡）" },
    { value: "gpt-5.4", label: "gpt-5.4" },
    { value: "gpt-5.3-codex", label: "gpt-5.3-codex" },
    { value: "gpt-5.2", label: "gpt-5.2" },
    { value: "o4-mini", label: "o4-mini" },
  ],
  gemini_api: [
    { value: "auto", label: "auto（自动挡）" },
    { value: "gemini-4-neon", label: "gemini-4-neon" },
    { value: "gemini-4-carbon", label: "gemini-4-carbon" },
    { value: "gemini-helium", label: "gemini-helium" },
    { value: "gemini-3.5-flash-lite", label: "gemini-3.5-flash-lite" },
  ],
  openai_api: [
    { value: "auto", label: "auto（自动挡）" },
    { value: "gpt-5.4", label: "gpt-5.4" },
    { value: "gpt-5.2", label: "gpt-5.2" },
    { value: "gpt-4.1", label: "gpt-4.1" },
    { value: "gpt-4.1-mini", label: "gpt-4.1-mini" },
    { value: "gpt-4o", label: "gpt-4o" },
    { value: "o4-mini", label: "o4-mini" },
  ],
};

export interface BridgeStatus {
  running: boolean;
  mode: string;
  executable: string;
  repo_root: string;
  port: number | null;
  pid: number | null;
  error: string;
}

export interface LocalHealth {
  ok: boolean;
  app_version: string;
  python_version: string;
  agy_cli_path: string;
  codex_cli_path: string;
  active_jobs: number;
  platform: string;
  local_sw_supported: boolean;
  log_dir?: string;
  log_file_path?: string;
}

export interface BridgeConfig {
  sw_execution_mode: SWExecutionMode;
  sw_headless_mode: boolean;
  sw_close_on_exit: boolean;
  sw_remote_url: string;
  sw_remote_token: string;
  sw_remote_timeout_sec: number;
  cloud_relay_url: string;
  cloud_user_id: string;
  cloud_user_name: string;
  cloud_user_email: string;
  cloud_node_id: string;
  cloud_share_local_sw: boolean;
  cloud_local_node_id: string;
  output_layout: OutputLayout;
  output_dir: string;
  max_ai_workers: number;
  recent_input_dirs: string[];
  last_workspace_paths: string[];
  export_sldprt: boolean;
  export_step: boolean;
  export_slddrw: boolean;
  export_pdf: boolean;
  export_dwg: boolean;
  ai_engine: AIEngine;
  model: string;
  script_model: string;
  qa_model: string;
  gemini_api_key: string;
  openai_api_key: string;
  openai_base_url: string;
  agy_cli_path: string;
  codex_cli_path: string;
  auto_qa_after_sw: boolean;
  update_source: UpdateSource;
  auto_check_updates: boolean;
  include_prereleases: boolean;
  ignored_update_version: string;
}

export const DEFAULT_BRIDGE_CONFIG: BridgeConfig = {
  sw_execution_mode: "remote",
  sw_headless_mode: true,
  sw_close_on_exit: true,
  sw_remote_url: "",
  sw_remote_token: "",
  sw_remote_timeout_sec: 600,
  cloud_relay_url: "https://sw.oaktechz.com",
  cloud_user_id: "",
  cloud_user_name: "",
  cloud_user_email: "",
  cloud_node_id: "",
  cloud_share_local_sw: false,
  cloud_local_node_id: "",
  output_layout: "sidecar",
  output_dir: "",
  max_ai_workers: 3,
  recent_input_dirs: [],
  last_workspace_paths: [],
  export_sldprt: true,
  export_step: true,
  export_slddrw: true,
  export_pdf: true,
  export_dwg: false,
  ai_engine: "antigravity_cli",
  model: "auto",
  script_model: "",
  qa_model: "",
  gemini_api_key: "",
  openai_api_key: "",
  openai_base_url: "",
  agy_cli_path: "",
  codex_cli_path: "",
  auto_qa_after_sw: true,
  update_source: "auto",
  auto_check_updates: true,
  include_prereleases: false,
  ignored_update_version: "",
};

function sanitizeStringArray(raw: unknown, maxItems: number): string[] {
  if (!Array.isArray(raw)) return [];
  const seen = new Set<string>();
  const out: string[] = [];
  for (const item of raw) {
    if (typeof item !== "string") continue;
    const trimmed = item.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
    if (out.length >= maxItems) break;
  }
  return out;
}

function sanitizeMaxAiWorkers(raw: unknown): number {
  if (typeof raw !== "number" || !Number.isFinite(raw)) {
    return DEFAULT_BRIDGE_CONFIG.max_ai_workers;
  }
  return Math.max(1, Math.min(6, Math.round(raw)));
}

export function sanitizeBridgeConfig(raw: Partial<BridgeConfig> | null | undefined): BridgeConfig {
  const safe: Record<string, unknown> = { ...(raw ?? {}) };
  delete safe.cloud_access_token;
  return {
    ...DEFAULT_BRIDGE_CONFIG,
    ...(safe as Partial<BridgeConfig>),
    output_dir: typeof safe.output_dir === "string" ? safe.output_dir.trim() : DEFAULT_BRIDGE_CONFIG.output_dir,
    max_ai_workers: sanitizeMaxAiWorkers(safe.max_ai_workers),
    recent_input_dirs: sanitizeStringArray(safe.recent_input_dirs, 10),
    last_workspace_paths: sanitizeStringArray(safe.last_workspace_paths, 200),
    script_model:
      typeof safe.script_model === "string"
        ? safe.script_model.trim()
        : DEFAULT_BRIDGE_CONFIG.script_model,
    qa_model:
      typeof safe.qa_model === "string" ? safe.qa_model.trim() : DEFAULT_BRIDGE_CONFIG.qa_model,
  };
}

export interface CloudUser {
  user_id: string;
  display_name: string;
  email: string;
}

export interface CloudNode {
  node_id: string;
  user_id: string;
  hostname: string;
  display_name: string;
  platform: string;
  app_version: string;
  protocol_version: string;
  sw_connected: boolean;
  sw_message: string;
  parallel: number;
  capabilities: Record<string, unknown>;
  running_jobs: number;
  queued_jobs: number;
  last_seen_at: number;
  online_flag: boolean;
  online: boolean;
  updated_at: number;
}

export interface CloudShareStatus {
  running: boolean;
  connected: boolean;
  node_id: string;
  display_name: string;
  last_error: string;
  running_jobs: number;
  completed_jobs: number;
  failed_jobs: number;
}

export interface CloudStatusResponse {
  logged_in: boolean;
  relay_url: string;
  user: CloudUser | null;
  selected_node_id: string;
  share_local_sw: boolean;
  share_supported: boolean;
  share_status: CloudShareStatus;
}

export interface CloudLoginStartResponse {
  login_id: string;
  poll_secret: string;
  auth_url: string;
  expires_in: number;
  relay_url: string;
}

export interface CloudLoginPollResponse {
  status: string;
  user: CloudUser | null;
  nodes: CloudNode[];
  selected_node_id: string;
  config: BridgeConfig;
}

export interface CloudNodesResponse {
  ok: boolean;
  nodes: CloudNode[];
  selected_node_id: string;
  error: string;
}

export interface CloudSelectNodeResponse {
  ok: boolean;
  config: BridgeConfig;
  probe: RemoteProbeResponse;
}

export interface CloudLogoutResponse {
  ok: boolean;
  status: CloudStatusResponse;
  config: BridgeConfig;
}

export interface CloudShareToggleResponse {
  ok: boolean;
  status: CloudStatusResponse;
  config: BridgeConfig;
}

export interface LocalSWTestResponse {
  ok: boolean;
  supported: boolean;
  version: string;
  message: string;
}

export interface UpdateReleaseInfo {
  version: string;
  tag_name: string;
  name: string;
  published_at: string;
  is_prerelease: boolean;
  release_notes: string;
  html_url: string;
  asset_name: string;
  asset_size: number;
  sha256: string;
  download_url: string;
  github_download_url: string;
  sha256_url: string;
  app: string;
  platform: string;
  source: string;
}

export interface UpdateCheckResponse {
  ok: boolean;
  has_update: boolean;
  ignored: boolean;
  current_version: string;
  source_used: string;
  fallback_used: boolean;
  message: string;
  latest: UpdateReleaseInfo | null;
}

export interface UpdateStatusResponse {
  status: string;
  progress_pct: number;
  downloaded_bytes: number;
  total_bytes: number;
  stage: string;
  error: string;
  target_version: string;
  can_auto_apply: boolean;
  staged_file: string;
}

export interface UpdateApplyResponse {
  ok: boolean;
  should_quit: boolean;
  mode: string;
  staged_file?: string;
  message: string;
}

export interface HostAppInfo {
  pid: number;
  exe_path: string;
}

export function formatUpdateSourceLabel(source: string): string {
  const norm = (source || "").trim().toLowerCase();
  if (norm === "relay") return "Con01 加速源";
  if (norm === "github") return "GitHub Releases";
  return (source || "").trim() || "未知来源";
}

export interface RemoteCapabilities {
  stl_preview: boolean;
  dwg_ingest: boolean;
  parallel_max: number;
  relay_ready: boolean;
}

export interface RemoteHealth {
  ok: boolean;
  app_version: string;
  protocol_version: string;
  server_mode: string;
  sw_connected: boolean;
  sw_message: string;
  busy: boolean;
  parallel: boolean;
  queued_jobs: number;
  running_jobs: number;
  hostname: string;
  capabilities: RemoteCapabilities | null;
}

export interface RemoteProbeResponse {
  ok: boolean;
  url: string;
  latency_ms: number | null;
  health: RemoteHealth | null;
  error: string;
}

export interface QAIssue {
  severity: string;
  category: string;
  description: string;
  suggested_fix: string;
}

export interface TaskItem {
  id: string;
  source_path: string;
  filename: string;
  drawing_number: string;
  part_name: string;
  material: string;
  source_kind: string;
  status: string;
  freshness: string;
  rotation_deg: number;
  is_non_part: boolean;
  output_layout: string;
  output_dir: string;
  sidecar_path: string;
  preview_blueprint_path: string;
  preview_3d_path: string;
  preview_3d_back_path: string;
  preview_drw_path: string;
  stl_preview_path: string;
  pdf_path: string;
  part_path: string;
  step_path: string;
  drawing_path: string;
  dwg_path: string;
  theoretical_mass_kg: number | null;
  calculated_mass_kg: number | null;
  mass_diff_pct: number | null;
  warnings: string[];
  spec_json: string;
  custom_script: string;
  qa_status: string;
  qa_score: number | null;
  qa_3d_score: number | null;
  qa_2d_score: number | null;
  qa_summary: string;
  qa_issues: QAIssue[];
  notes: string;
  updated_at: string;
}

export const TASK_ITEM_KEYS: readonly (keyof TaskItem)[] = [
  "id",
  "source_path",
  "filename",
  "drawing_number",
  "part_name",
  "material",
  "source_kind",
  "status",
  "freshness",
  "rotation_deg",
  "is_non_part",
  "output_layout",
  "output_dir",
  "sidecar_path",
  "preview_blueprint_path",
  "preview_3d_path",
  "preview_3d_back_path",
  "preview_drw_path",
  "stl_preview_path",
  "pdf_path",
  "part_path",
  "step_path",
  "drawing_path",
  "dwg_path",
  "theoretical_mass_kg",
  "calculated_mass_kg",
  "mass_diff_pct",
  "warnings",
  "spec_json",
  "custom_script",
  "qa_status",
  "qa_score",
  "qa_3d_score",
  "qa_2d_score",
  "qa_summary",
  "qa_issues",
  "notes",
  "updated_at",
];

export interface WorkspaceScanResponse {
  tasks: TaskItem[];
}

export interface TaskMutationResponse {
  ok: boolean;
  task: TaskItem | null;
  theoretical_mass_kg?: number | null;
  warnings?: string[];
}

export interface TaskPreviewResponse {
  ok: boolean;
  preview_path: string;
  task: TaskItem;
}

export interface BatchJobRef {
  job_id: string;
  kind: string;
  source_path: string;
}

export interface BatchSkippedItem {
  source_path: string;
  reason: string;
}

export interface BatchSubmitResponse {
  jobs: BatchJobRef[];
  skipped: BatchSkippedItem[];
}

export interface QueueCounts {
  running: number;
  pending: number;
}

export interface QueueEntryItem {
  job_id: string;
  kind: "analyze" | "build" | "qa" | string;
  task_id: string;
  source_path: string;
  filename: string;
  part_name: string;
  drawing_number: string;
  status: "running" | "queued" | string;
  priority: number;
  complexity_score: number;
  model_label: string;
  enqueued_at: number;
}

export interface QueueSnapshotResponse {
  paused: boolean;
  counts: QueueCounts;
  items: QueueEntryItem[];
}

export interface JobEnqueueResponse {
  job_id: string;
}

export interface JobCancelResponse {
  job_id: string;
  status: string;
}

export interface JobStatus {
  job_id: string;
  kind: string;
  source_path: string;
  status: string;
  logs: string[];
  next_log_offset: number;
  error: string;
  task: TaskItem | null;
}

export function isTerminalJobStatus(status: string): boolean {
  switch (status.toLowerCase()) {
    case "completed":
    case "done":
    case "succeeded":
    case "failed":
    case "error":
    case "cancelled":
    case "canceled":
      return true;
    default:
      return false;
  }
}

export function taskDisplayTitle(task: TaskItem): string {
  return task.part_name || task.filename || task.source_path;
}

export function taskEffectiveBlueprintPath(task: TaskItem): string {
  return task.preview_blueprint_path || task.source_path;
}

export interface TaskStatusMeta {
  label: string;
  className: string;
}

export function resolveTaskStatusMeta(task: Pick<TaskItem, "status" | "qa_status" | "is_non_part">): TaskStatusMeta {
  if (task.is_non_part) {
    return { label: "非零件图", className: "badge-nonpart" };
  }
  const qa = (task.qa_status || "").trim();
  const qaLower = qa.toLowerCase();
  if (qa === "质检通过" || qaLower === "pass" || qaLower === "passed") {
    return { label: "质检通过", className: "badge-qa-pass" };
  }
  if (qa === "质检未通过" || qaLower === "fail" || qaLower === "failed") {
    return { label: "质检未通过", className: "badge-qa-fail" };
  }

  const rawStatus = (task.status || "").trim();
  switch (rawStatus) {
    case "待识图":
      return { label: "待识图", className: "badge-pending" };
    case "识图中":
      return { label: "识图中", className: "badge-running" };
    case "已识图":
      return { label: "已识图", className: "badge-analyzed" };
    case "建模中":
      return { label: "建模中", className: "badge-running" };
    case "已完成":
      return { label: "已完成", className: "badge-done" };
    case "质检通过":
      return { label: "质检通过", className: "badge-qa-pass" };
    case "质检未通过":
      return { label: "质检未通过", className: "badge-qa-fail" };
    case "失败":
      return { label: "失败", className: "badge-error" };
    case "非零件图":
      return { label: "非零件图", className: "badge-nonpart" };
    default:
      break;
  }

  switch (rawStatus.toLowerCase()) {
    case "":
    case "pending":
      return { label: "待识图", className: "badge-pending" };
    case "analyzing":
    case "recognizing":
      return { label: "识图中", className: "badge-running" };
    case "analyzed":
    case "recognized":
    case "spec_ready":
    case "ready":
      return { label: "已识图", className: "badge-analyzed" };
    case "building":
    case "modeling":
      return { label: "建模中", className: "badge-running" };
    case "qa_running":
      return { label: "质检中", className: "badge-running" };
    case "built":
    case "completed":
    case "done":
      return { label: "已完成", className: "badge-done" };
    case "failed":
    case "error":
      return { label: "失败", className: "badge-error" };
    case "non_part":
      return { label: "非零件图", className: "badge-nonpart" };
    default:
      return { label: rawStatus, className: "badge-pending" };
  }
}

export function cloudNodeDisplayName(node: Pick<CloudNode, "display_name" | "hostname" | "node_id">): string {
  return node.display_name || node.hostname || node.node_id;
}

export interface CloudShareStatusDisplay {
  state: "online" | "connecting" | "error" | "off";
  label: string;
  detail: string;
}

export function formatCloudShareStatus(
  shareLocalSw: boolean,
  shareStatus: CloudShareStatus | null | undefined
): CloudShareStatusDisplay {
  const lastError = (shareStatus?.last_error || "").trim();
  if (!shareLocalSw && !shareStatus?.running) {
    return {
      state: lastError ? "error" : "off",
      label: "未开启共享",
      detail: lastError,
    };
  }
  if (shareStatus?.connected) {
    const nid = shareStatus.node_id || "未知节点";
    return {
      state: "online",
      label: `已在线共享: ${nid}`,
      detail: lastError,
    };
  }
  if (lastError) {
    return {
      state: "error",
      label: "连接异常，重试中...",
      detail: lastError,
    };
  }
  return {
    state: "connecting",
    label: "连接中...",
    detail: "",
  };
}

export interface TopNodePillState {
  connected: boolean;
  label: string;
  sharing: boolean;
}

export function resolveTopNodePill(params: {
  config: Pick<BridgeConfig, "sw_execution_mode" | "sw_remote_url" | "cloud_node_id">;
  localTest: LocalSWTestResponse | null;
  remoteProbe: RemoteProbeResponse | null;
  cloudStatus: CloudStatusResponse | null;
  cloudNodes: CloudNode[];
}): TopNodePillState {
  const { config, localTest, remoteProbe, cloudStatus, cloudNodes } = params;
  const sharing = Boolean(cloudStatus?.share_status?.connected);

  if (config.sw_execution_mode === "local") {
    return {
      connected: Boolean(localTest?.ok),
      label: localTest?.ok ? `本机 SW ${localTest.version}` : "本机 SolidWorks",
      sharing,
    };
  }

  if (config.sw_execution_mode === "cloud") {
    if (!cloudStatus?.logged_in) {
      return { connected: false, label: "云端: 未登录", sharing };
    }
    const targetId = cloudStatus.selected_node_id || config.cloud_node_id;
    if (!targetId) {
      return { connected: false, label: "云端: 未选择节点", sharing };
    }
    const match = cloudNodes.find((n) => n.node_id === targetId);
    const nodeName = match ? cloudNodeDisplayName(match) : targetId;
    const online = match ? Boolean(match.online) : Boolean(remoteProbe?.ok);
    return {
      connected: online,
      label: `云端: ${nodeName}`,
      sharing,
    };
  }

  return {
    connected: Boolean(remoteProbe?.ok),
    label: remoteProbe?.ok
      ? `远程 ${remoteProbe.health?.hostname || "SW"}${
          remoteProbe.latency_ms !== null ? ` (${Math.round(remoteProbe.latency_ms)}ms)` : ""
        }`
      : config.sw_remote_url
        ? "远程 SW 未连通"
        : "未配置 SW 节点",
    sharing,
  };
}
