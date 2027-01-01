export type OutputLayout = "per_file_folder" | "flat_alongside";
export type SWExecutionMode = "local" | "remote";
export type AIEngine = "antigravity_cli" | "codex_cli" | "gemini_api" | "openai_api";
export type RepairMode = "rebuild_3d" | "reannotate_2d";
export type ViewportTab = "blueprint" | "3d" | "2d" | "split";

export interface AIEngineOption {
  id: AIEngine;
  displayName: string;
  subtitle: string;
}

export const AI_ENGINE_OPTIONS: readonly AIEngineOption[] = [
  { id: "antigravity_cli", displayName: "Antigravity CLI", subtitle: "订阅套餐自动并发" },
  { id: "codex_cli", displayName: "Codex CLI", subtitle: "ChatGPT 订阅自动并发" },
  { id: "gemini_api", displayName: "Gemini API", subtitle: "Google AI Studio API Key" },
  { id: "openai_api", displayName: "OpenAI 兼容 API", subtitle: "官方 / 中转 / 本地服务" },
];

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
}

export interface BridgeConfig {
  sw_execution_mode: SWExecutionMode;
  sw_headless_mode: boolean;
  sw_close_on_exit: boolean;
  sw_remote_url: string;
  sw_remote_token: string;
  sw_remote_timeout_sec: number;
  output_layout: OutputLayout;
  export_sldprt: boolean;
  export_step: boolean;
  export_slddrw: boolean;
  export_pdf: boolean;
  export_dwg: boolean;
  ai_engine: AIEngine;
  model: string;
  gemini_api_key: string;
  openai_api_key: string;
  openai_base_url: string;
  agy_cli_path: string;
  codex_cli_path: string;
  auto_qa_after_sw: boolean;
}

export const DEFAULT_BRIDGE_CONFIG: BridgeConfig = {
  sw_execution_mode: "remote",
  sw_headless_mode: true,
  sw_close_on_exit: true,
  sw_remote_url: "",
  sw_remote_token: "",
  sw_remote_timeout_sec: 600,
  output_layout: "per_file_folder",
  export_sldprt: true,
  export_step: true,
  export_slddrw: true,
  export_pdf: true,
  export_dwg: false,
  ai_engine: "antigravity_cli",
  model: "auto",
  gemini_api_key: "",
  openai_api_key: "",
  openai_base_url: "",
  agy_cli_path: "",
  codex_cli_path: "",
  auto_qa_after_sw: true,
};

export interface LocalSWTestResponse {
  ok: boolean;
  supported: boolean;
  version: string;
  message: string;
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
