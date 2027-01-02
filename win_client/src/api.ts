import { invoke } from "@tauri-apps/api/core";
import type {
  BatchAction,
  BatchSubmitResponse,
  BridgeConfig,
  BridgeStatus,
  CloudLoginPollResponse,
  CloudLoginStartResponse,
  CloudLogoutResponse,
  CloudNodesResponse,
  CloudSelectNodeResponse,
  CloudShareToggleResponse,
  CloudStatusResponse,
  HostAppInfo,
  JobCancelResponse,
  JobEnqueueResponse,
  JobStatus,
  LocalHealth,
  LocalSWTestResponse,
  QueueSnapshotResponse,
  QueueSortMode,
  RemoteProbeResponse,
  RepairMode,
  TaskMutationResponse,
  TaskPreviewResponse,
  UpdateApplyResponse,
  UpdateCheckResponse,
  UpdateSource,
  UpdateStatusResponse,
  WorkspaceScanResponse,
} from "./types";

export class BridgeHttpError extends Error {
  public readonly statusCode: number | null;

  constructor(message: string, statusCode: number | null) {
    super(message);
    this.name = "BridgeHttpError";
    this.statusCode = statusCode;
  }

  get isNonRetriableClientError(): boolean {
    return (
      this.statusCode !== null &&
      this.statusCode >= 400 &&
      this.statusCode < 500 &&
      this.statusCode !== 408 &&
      this.statusCode !== 429
    );
  }
}

export function parseBridgeError(err: unknown): BridgeHttpError {
  if (err instanceof BridgeHttpError) return err;
  const raw = err instanceof Error ? err.message : String(err);
  const match = /^HTTP\s+(\d{3}):\s*(.*)$/s.exec(raw);
  if (match) {
    return new BridgeHttpError(match[2] || raw, Number(match[1]));
  }
  return new BridgeHttpError(raw, null);
}

export interface FramedBinaryFile {
  bytes: Uint8Array;
  contentType: string;
}

export function parseFramedBinary(buffer: ArrayBuffer): FramedBinaryFile {
  if (buffer.byteLength < 4) {
    throw new Error("本地文件二进制响应格式无效");
  }
  const view = new DataView(buffer);
  const ctLen = view.getUint32(0, true);
  if (4 + ctLen > buffer.byteLength) {
    throw new Error("本地文件 Content-Type 长度越界");
  }
  const ctBytes = new Uint8Array(buffer, 4, ctLen);
  const contentType = new TextDecoder("utf-8").decode(ctBytes).trim() || "application/octet-stream";
  const bytes = new Uint8Array(buffer, 4 + ctLen);
  return { bytes, contentType };
}

export function inferMimeFromPath(filePath: string, fallback: string): string {
  if (fallback && fallback !== "application/octet-stream") {
    return fallback;
  }
  const lower = filePath.toLowerCase();
  if (lower.endsWith(".png")) return "image/png";
  if (lower.endsWith(".jpg") || lower.endsWith(".jpeg")) return "image/jpeg";
  if (lower.endsWith(".webp")) return "image/webp";
  if (lower.endsWith(".bmp")) return "image/bmp";
  if (lower.endsWith(".pdf")) return "application/pdf";
  if (lower.endsWith(".stl")) return "model/stl";
  return fallback || "application/octet-stream";
}

export async function getBridgeStatus(): Promise<BridgeStatus> {
  return invoke<BridgeStatus>("get_bridge_status");
}

export async function bridgeRequest<T>(
  method: "GET" | "POST",
  path: string,
  body?: unknown
): Promise<T> {
  try {
    return await invoke<T>("bridge_request", {
      method,
      path,
      body: body ?? null,
    });
  } catch (err) {
    throw parseBridgeError(err);
  }
}

export async function readLocalFileBytes(filePath: string): Promise<FramedBinaryFile> {
  try {
    const raw = await invoke<ArrayBuffer | Uint8Array>("bridge_read_file", { path: filePath });
    const buffer =
      raw instanceof Uint8Array
        ? raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.byteLength)
        : raw;
    const parsed = parseFramedBinary(buffer as ArrayBuffer);
    return {
      bytes: parsed.bytes,
      contentType: inferMimeFromPath(filePath, parsed.contentType),
    };
  } catch (err) {
    throw parseBridgeError(err);
  }
}

export async function readLocalFileBlobUrl(filePath: string): Promise<string> {
  const { bytes, contentType } = await readLocalFileBytes(filePath);
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  const blob = new Blob([copy], { type: contentType });
  return URL.createObjectURL(blob);
}

export async function revealInExplorer(filePath: string): Promise<void> {
  await invoke("reveal_in_explorer", { path: filePath });
}

export async function openExternalUrl(url: string): Promise<void> {
  await invoke("open_external_url", { url });
}

export async function getHostAppInfo(): Promise<HostAppInfo> {
  return invoke<HostAppInfo>("get_host_app_info");
}

export async function quitApp(): Promise<void> {
  await invoke("quit_app");
}

export const bridgeApi = {
  health: () => bridgeRequest<LocalHealth>("GET", "/local/health"),
  getConfig: () => bridgeRequest<BridgeConfig>("GET", "/local/config"),
  saveConfig: (config: Partial<BridgeConfig>) =>
    bridgeRequest<BridgeConfig>("POST", "/local/config", config),
  testLocalSW: () => bridgeRequest<LocalSWTestResponse>("POST", "/local/sw/local-test", {}),
  pairRemote: (pairing: string) =>
    bridgeRequest<RemoteProbeResponse>("POST", "/local/remote/pair", { pairing }),
  testRemote: (url?: string, token?: string) =>
    bridgeRequest<RemoteProbeResponse>("POST", "/local/remote/test", {
      url: url ?? undefined,
      token: token ?? undefined,
    }),
  cloudStatus: () => bridgeRequest<CloudStatusResponse>("GET", "/local/cloud/status"),
  startCloudLogin: (relay_url?: string) =>
    bridgeRequest<CloudLoginStartResponse>(
      "POST",
      "/local/cloud/login/start",
      relay_url ? { relay_url } : {}
    ),
  pollCloudLogin: (login_id: string, poll_secret: string, relay_url?: string) =>
    bridgeRequest<CloudLoginPollResponse>("POST", "/local/cloud/login/poll", {
      login_id,
      poll_secret,
      ...(relay_url ? { relay_url } : {}),
    }),
  logoutCloud: () => bridgeRequest<CloudLogoutResponse>("POST", "/local/cloud/logout", {}),
  listCloudNodes: () => bridgeRequest<CloudNodesResponse>("GET", "/local/cloud/nodes"),
  selectCloudNode: (node_id: string) =>
    bridgeRequest<CloudSelectNodeResponse>("POST", "/local/cloud/nodes/select", { node_id }),
  setCloudShare: (enabled: boolean, display_name?: string) =>
    bridgeRequest<CloudShareToggleResponse>(
      "POST",
      "/local/cloud/share",
      display_name !== undefined ? { enabled, display_name } : { enabled }
    ),
  scanWorkspace: (paths: string[], recursive = true) =>
    bridgeRequest<WorkspaceScanResponse>("POST", "/local/workspace/scan", { paths, recursive }),
  ensurePreview: (source_path: string) =>
    bridgeRequest<TaskPreviewResponse>("POST", "/local/tasks/preview", { source_path }),
  submitBatch: (source_paths: string[], action: BatchAction, repair_mode?: RepairMode) =>
    bridgeRequest<BatchSubmitResponse>("POST", "/local/tasks/batch", {
      source_paths,
      action,
      ...(repair_mode !== undefined ? { repair_mode } : {}),
    }),
  rotateTask: (source_path: string, delta_deg = 90) =>
    bridgeRequest<TaskMutationResponse>("POST", "/local/tasks/rotate", { source_path, delta_deg }),
  saveTaskSpec: (payload: {
    source_path: string;
    spec_json?: string;
    custom_script?: string;
    notes?: string;
  }) => bridgeRequest<TaskMutationResponse>("POST", "/local/tasks/spec", payload),
  enqueueAnalyze: (source_path: string, repair_feedback = "") =>
    bridgeRequest<JobEnqueueResponse>("POST", "/local/tasks/analyze", {
      source_path,
      repair_feedback,
    }),
  enqueueBuild: (
    source_path: string,
    repair_mode: RepairMode = "rebuild_3d",
    regenerate_script?: boolean
  ) =>
    bridgeRequest<JobEnqueueResponse>("POST", "/local/tasks/build", {
      source_path,
      repair_mode,
      ...(regenerate_script !== undefined ? { regenerate_script } : {}),
    }),
  enqueueQA: (source_path: string) =>
    bridgeRequest<JobEnqueueResponse>("POST", "/local/tasks/qa", { source_path }),
  getQueue: () => bridgeRequest<QueueSnapshotResponse>("GET", "/local/queue"),
  pauseQueue: () => bridgeRequest<QueueSnapshotResponse>("POST", "/local/queue/pause", {}),
  resumeQueue: () => bridgeRequest<QueueSnapshotResponse>("POST", "/local/queue/resume", {}),
  promoteQueueItem: (kind: string, task_id: string) =>
    bridgeRequest<QueueSnapshotResponse>("POST", "/local/queue/promote", { kind, task_id }),
  moveQueueItem: (kind: string, task_id: string, delta: number) =>
    bridgeRequest<QueueSnapshotResponse>("POST", "/local/queue/move", { kind, task_id, delta }),
  sortQueue: (mode: QueueSortMode) =>
    bridgeRequest<QueueSnapshotResponse>("POST", "/local/queue/sort", { mode }),
  removeQueueItem: (kind: string, task_id: string, job_id?: string) =>
    bridgeRequest<QueueSnapshotResponse>("POST", "/local/queue/remove", {
      kind,
      task_id,
      ...(job_id !== undefined ? { job_id } : {}),
    }),
  clearQueue: (kind?: string) =>
    bridgeRequest<QueueSnapshotResponse>(
      "POST",
      "/local/queue/clear",
      kind !== undefined ? { kind } : {}
    ),
  pollJob: (jobId: string, logOffset = 0) =>
    bridgeRequest<JobStatus>(
      "GET",
      `/local/jobs/${encodeURIComponent(jobId)}?log_offset=${Math.max(0, logOffset)}`
    ),
  cancelJob: (jobId: string) =>
    bridgeRequest<JobCancelResponse>("POST", `/local/jobs/${encodeURIComponent(jobId)}/cancel`, {}),
  checkUpdates: (payload?: {
    source?: UpdateSource;
    include_prereleases?: boolean;
    ignore_skipped?: boolean;
  }) => bridgeRequest<UpdateCheckResponse>("POST", "/local/updates/check", payload ?? {}),
  startUpdateDownload: () =>
    bridgeRequest<UpdateStatusResponse>("POST", "/local/updates/download", {}),
  updateStatus: () => bridgeRequest<UpdateStatusResponse>("GET", "/local/updates/status"),
  cancelUpdateDownload: () =>
    bridgeRequest<UpdateStatusResponse>("POST", "/local/updates/cancel", {}),
  applyUpdate: (payload?: {
    host_pid?: number;
    app_bundle_path?: string;
    host_exe_path?: string;
  }) => bridgeRequest<UpdateApplyResponse>("POST", "/local/updates/apply", payload ?? {}),
};
