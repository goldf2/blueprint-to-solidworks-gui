import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { open as openDialog } from "@tauri-apps/plugin-dialog";
import {
  Server,
  Laptop,
  Cloud,
  Settings,
  Terminal,
  Square,
  Image as ImageIcon,
  Box,
  FileText,
  Columns2,
  Rows2,
  LayoutGrid,
  ArrowUpCircle,
  ListOrdered,
  Pause,
  Play,
  FolderOpen,
  Trash2,
  LogIn,
  User,
  Maximize2,
  Layers,
  SlidersHorizontal,
} from "lucide-react";
import {
  bridgeApi,
  getBridgeStatus,
  parseBridgeError,
  quitApp,
  revealInExplorer,
} from "./api";
import {
  BLUEPRINT_FILE_EXTENSIONS,
  DEFAULT_BRIDGE_CONFIG,
  isTerminalJobStatus,
  resolveTopNodePill,
  sanitizeBridgeConfig,
  type BatchAction,
  type BridgeConfig,
  type BridgeStatus,
  type CloudNode,
  type CloudStatusResponse,
  type LocalHealth,
  type LocalSWTestResponse,
  type LogDockSide,
  type PanelDockMode,
  type PanelFloatRect,
  type PanelId,
  type QueueSnapshotResponse,
  type RemoteProbeResponse,
  type RepairMode,
  type TaskItem,
  type UpdateCheckResponse,
  type ViewportTab,
  type WorkspacePanelsState,
} from "./types";
import { DockablePanel, clampFloatRect } from "./components/DockablePanel";
import { MenuBar } from "./components/MenuBar";
import { TaskSidebar } from "./components/TaskSidebar";
import { BlueprintViewport } from "./components/BlueprintViewport";
import { STLViewport } from "./components/STLViewport";
import { DrawingPDFViewport } from "./components/DrawingPDFViewport";
import { InspectorPanel } from "./components/InspectorPanel";
import { NodeModal } from "./components/NodeModal";
import { SettingsModal } from "./components/SettingsModal";
import { UpdateModal } from "./components/UpdateModal";
import { QueueModal } from "./components/QueueModal";

const MAX_CONSECUTIVE_POLL_ERRORS = 6;
const POLL_INTERVAL_MS = 700;
const QUEUE_REFRESH_INTERVAL_MS = 3000;
const MAX_LOG_LINES = 500;
const PANEL_LAYOUT_STORAGE_KEY = "sw_studio_panel_layout_v1";
const VIEWPORT_LAYOUT_STORAGE_KEY = "sw_studio_viewport_layout";

const VALID_VIEWPORT_TABS = new Set<ViewportTab>([
  "blueprint",
  "3d",
  "2d",
  "split",
  "split-v",
  "split-2d",
  "triple",
]);

const DEFAULT_PANELS_STATE: WorkspacePanelsState = {
  tasks: {
    mode: "docked",
    dockSize: 272,
    floatRect: { x: 40, y: 92, w: 300, h: 520 },
  },
  inspector: {
    mode: "docked",
    dockSize: 336,
    floatRect: { x: 640, y: 92, w: 360, h: 540 },
  },
  logs: {
    mode: "docked",
    dockSize: 180,
    dockSide: "bottom",
    floatRect: { x: 240, y: 420, w: 620, h: 240 },
  },
};

function sanitizePanelMode(val: unknown, fallback: PanelDockMode): PanelDockMode {
  return val === "docked" || val === "floating" || val === "collapsed" ? val : fallback;
}

function sanitizeDockSide(val: unknown, fallback: LogDockSide): LogDockSide {
  return val === "bottom" || val === "right" ? val : fallback;
}

function sanitizeFloatRect(raw: unknown, fallback: PanelFloatRect): PanelFloatRect {
  if (!raw || typeof raw !== "object") return clampFloatRect(fallback);
  const obj = raw as Record<string, unknown>;
  const x = typeof obj.x === "number" && Number.isFinite(obj.x) ? obj.x : fallback.x;
  const y = typeof obj.y === "number" && Number.isFinite(obj.y) ? obj.y : fallback.y;
  const w = typeof obj.w === "number" && Number.isFinite(obj.w) ? obj.w : fallback.w;
  const h = typeof obj.h === "number" && Number.isFinite(obj.h) ? obj.h : fallback.h;
  return clampFloatRect({ x, y, w, h });
}

function sanitizeDockSize(raw: unknown, min: number, max: number, fallback: number): number {
  if (typeof raw !== "number" || !Number.isFinite(raw)) return fallback;
  return Math.max(min, Math.min(max, Math.round(raw)));
}

function cloneDefaultPanels(): WorkspacePanelsState {
  return {
    tasks: {
      mode: DEFAULT_PANELS_STATE.tasks.mode,
      dockSize: DEFAULT_PANELS_STATE.tasks.dockSize,
      floatRect: { ...DEFAULT_PANELS_STATE.tasks.floatRect },
    },
    inspector: {
      mode: DEFAULT_PANELS_STATE.inspector.mode,
      dockSize: DEFAULT_PANELS_STATE.inspector.dockSize,
      floatRect: { ...DEFAULT_PANELS_STATE.inspector.floatRect },
    },
    logs: {
      mode: DEFAULT_PANELS_STATE.logs.mode,
      dockSize: DEFAULT_PANELS_STATE.logs.dockSize,
      dockSide: DEFAULT_PANELS_STATE.logs.dockSide,
      floatRect: { ...DEFAULT_PANELS_STATE.logs.floatRect },
    },
  };
}

function loadSavedPanelsState(): WorkspacePanelsState {
  try {
    const raw = window.localStorage.getItem(PANEL_LAYOUT_STORAGE_KEY);
    if (!raw) return cloneDefaultPanels();
    const parsed = JSON.parse(raw) as Record<string, unknown>;
    const tasksRaw = (parsed.tasks ?? {}) as Record<string, unknown>;
    const inspectorRaw = (parsed.inspector ?? {}) as Record<string, unknown>;
    const logsRaw = (parsed.logs ?? {}) as Record<string, unknown>;
    return {
      tasks: {
        mode: sanitizePanelMode(tasksRaw.mode, DEFAULT_PANELS_STATE.tasks.mode),
        dockSize: sanitizeDockSize(tasksRaw.dockSize, 210, 460, DEFAULT_PANELS_STATE.tasks.dockSize),
        floatRect: sanitizeFloatRect(tasksRaw.floatRect, DEFAULT_PANELS_STATE.tasks.floatRect),
      },
      inspector: {
        mode: sanitizePanelMode(inspectorRaw.mode, DEFAULT_PANELS_STATE.inspector.mode),
        dockSize: sanitizeDockSize(
          inspectorRaw.dockSize,
          260,
          520,
          DEFAULT_PANELS_STATE.inspector.dockSize
        ),
        floatRect: sanitizeFloatRect(
          inspectorRaw.floatRect,
          DEFAULT_PANELS_STATE.inspector.floatRect
        ),
      },
      logs: {
        mode: sanitizePanelMode(logsRaw.mode, DEFAULT_PANELS_STATE.logs.mode),
        dockSize: sanitizeDockSize(logsRaw.dockSize, 100, 600, DEFAULT_PANELS_STATE.logs.dockSize),
        dockSide: sanitizeDockSide(logsRaw.dockSide, DEFAULT_PANELS_STATE.logs.dockSide),
        floatRect: sanitizeFloatRect(logsRaw.floatRect, DEFAULT_PANELS_STATE.logs.floatRect),
      },
    };
  } catch {
    return cloneDefaultPanels();
  }
}

function loadSavedViewportTab(): ViewportTab {
  try {
    const raw = window.localStorage.getItem(VIEWPORT_LAYOUT_STORAGE_KEY) as ViewportTab | null;
    if (raw && VALID_VIEWPORT_TABS.has(raw)) {
      return raw;
    }
  } catch {
    // Ignore storage access errors.
  }
  return "blueprint";
}

function extractParentDir(filePath: string): string {
  const norm = filePath.replace(/\\/g, "/");
  const idx = norm.lastIndexOf("/");
  if (idx <= 0) return "";
  const dir = filePath.slice(0, idx);
  return dir.replace(/[/\\]+$/, "") || filePath.slice(0, idx + 1);
}

interface ActiveJob {
  jobId: string;
  kind: string;
  sourcePath: string;
  offset: number;
  consecutiveErrors: number;
}

function kindLabel(kind: string): string {
  switch (kind) {
    case "analyze":
      return "识图中";
    case "build":
      return "建模中";
    case "qa":
      return "质检中";
    default:
      return "处理中";
  }
}

function batchActionLabel(action: BatchAction): string {
  switch (action) {
    case "analyze":
      return "批量识图";
    case "build":
      return "批量建模";
    case "qa":
      return "批量质检";
    case "pipeline":
      return "批量全流程";
  }
}

interface PaneWindowProps {
  title: string;
  onMaximize: () => void;
  children: ReactNode;
}

function PaneWindow({ title, onMaximize, children }: PaneWindowProps) {
  return (
    <div className="pane-window">
      <div className="pane-window-header">
        <span className="pane-window-title">{title}</span>
        <button
          type="button"
          className="dock-header-btn"
          onClick={onMaximize}
          title={`最大化${title}`}
        >
          <Maximize2 size={11} />
        </button>
      </div>
      <div className="pane-window-body">{children}</div>
    </div>
  );
}

export function App() {
  const [bridgeStatus, setBridgeStatus] = useState<BridgeStatus | null>(null);
  const [health, setHealth] = useState<LocalHealth | null>(null);
  const [config, setConfig] = useState<BridgeConfig>(DEFAULT_BRIDGE_CONFIG);
  const [cloudStatus, setCloudStatus] = useState<CloudStatusResponse | null>(null);
  const [cloudNodes, setCloudNodes] = useState<CloudNode[]>([]);
  const [remoteProbe, setRemoteProbe] = useState<RemoteProbeResponse | null>(null);
  const [localTest, setLocalTest] = useState<LocalSWTestResponse | null>(null);

  const [tasks, setTasks] = useState<TaskItem[]>([]);
  const [selectedSourcePath, setSelectedSourcePath] = useState<string | null>(null);
  const [viewportTab, setViewportTab] = useState<ViewportTab>(loadSavedViewportTab);
  const [panels, setPanels] = useState<WorkspacePanelsState>(loadSavedPanelsState);
  const [panelOrder, setPanelOrder] = useState<PanelId[]>(["tasks", "inspector", "logs"]);
  const [viewportHeight, setViewportHeight] = useState<number>(() =>
    typeof window !== "undefined" ? window.innerHeight : 800
  );
  const [activeInputDir, setActiveInputDir] = useState<string>("");

  const [nodeModalOpen, setNodeModalOpen] = useState(false);
  const [settingsModalOpen, setSettingsModalOpen] = useState(false);
  const [updateModalOpen, setUpdateModalOpen] = useState(false);
  const [queueModalOpen, setQueueModalOpen] = useState(false);
  const [updateCheck, setUpdateCheck] = useState<UpdateCheckResponse | null>(null);
  const [queueSnapshot, setQueueSnapshot] = useState<QueueSnapshotResponse | null>(null);
  const [logs, setLogs] = useState<string[]>([]);
  const [toast, setToast] = useState<string>("");
  const [rotating, setRotating] = useState(false);

  const [activeJobs, setActiveJobs] = useState<Record<string, ActiveJob>>({});
  const pollTimersRef = useRef<Map<string, number>>(new Map());
  const autoCheckTimerRef = useRef<number | null>(null);
  const mountedRef = useRef(true);
  const logPreRef = useRef<HTMLPreElement | null>(null);
  const logStickBottomRef = useRef(true);
  const configRef = useRef<BridgeConfig>(config);
  configRef.current = config;
  const tasksRef = useRef<TaskItem[]>(tasks);
  tasksRef.current = tasks;

  const appendLog = useCallback((line: string) => {
    setLogs((prev) => {
      const next = [...prev, line];
      return next.length > MAX_LOG_LINES ? next.slice(next.length - MAX_LOG_LINES) : next;
    });
  }, []);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
  }, []);

  useEffect(() => {
    if (!toast) return undefined;
    const t = window.setTimeout(() => setToast(""), 5000);
    return () => window.clearTimeout(t);
  }, [toast]);

  useEffect(() => {
    const handleResize = () => {
      setViewportHeight(window.innerHeight);
    };
    window.addEventListener("resize", handleResize);
    return () => window.removeEventListener("resize", handleResize);
  }, []);

  useEffect(() => {
    try {
      window.localStorage.setItem(PANEL_LAYOUT_STORAGE_KEY, JSON.stringify(panels));
    } catch {
      // Ignore storage write errors.
    }
  }, [panels]);

  useEffect(() => {
    try {
      window.localStorage.setItem(VIEWPORT_LAYOUT_STORAGE_KEY, viewportTab);
    } catch {
      // Ignore storage write errors.
    }
  }, [viewportTab]);

  useEffect(() => {
    const el = logPreRef.current;
    if (!el || !logStickBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [logs, panels.logs.mode, panels.logs.dockSide]);

  const refreshQueueSnapshot = useCallback(async () => {
    try {
      const res = await bridgeApi.getQueue();
      if (mountedRef.current) {
        setQueueSnapshot(res);
      }
    } catch {
      // Non-fatal background queue refresh.
    }
  }, []);

  const stopJobPolling = useCallback((jobId: string) => {
    const timer = pollTimersRef.current.get(jobId);
    if (timer !== undefined) {
      window.clearTimeout(timer);
      pollTimersRef.current.delete(jobId);
    }
    setActiveJobs((prev) => {
      if (!(jobId in prev)) return prev;
      const copy = { ...prev };
      delete copy[jobId];
      return copy;
    });
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    const timers = pollTimersRef.current;
    return () => {
      mountedRef.current = false;
      timers.forEach((timerId) => window.clearTimeout(timerId));
      timers.clear();
      if (autoCheckTimerRef.current !== null) {
        window.clearTimeout(autoCheckTimerRef.current);
        autoCheckTimerRef.current = null;
      }
    };
  }, []);

  const activeJobCount = Object.keys(activeJobs).length;

  useEffect(() => {
    if (activeJobCount === 0 && !queueModalOpen) return undefined;
    const timer = window.setInterval(() => {
      void refreshQueueSnapshot();
    }, QUEUE_REFRESH_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [activeJobCount, queueModalOpen, refreshQueueSnapshot]);

  const upsertTask = useCallback((incoming: TaskItem) => {
    setTasks((prev) => {
      const idx = prev.findIndex((t) => t.source_path === incoming.source_path);
      if (idx >= 0) {
        const next = [...prev];
        next[idx] = incoming;
        return next;
      }
      return [...prev, incoming];
    });
  }, []);

  const persistWorkspaceMemory = useCallback(
    async (nextWorkspacePaths: string[], nextRecentDirs?: string[]) => {
      const current = configRef.current;
      const dedupPaths = Array.from(new Set(nextWorkspacePaths.filter(Boolean))).slice(0, 200);
      const dedupDirs = nextRecentDirs
        ? Array.from(new Set(nextRecentDirs.filter(Boolean))).slice(0, 10)
        : current.recent_input_dirs;
      try {
        const saved = await bridgeApi.saveConfig({
          last_workspace_paths: dedupPaths,
          recent_input_dirs: dedupDirs,
        });
        if (mountedRef.current) {
          setConfig(sanitizeBridgeConfig(saved));
        }
      } catch {
        // Non-blocking workspace memory persistence.
      }
    },
    []
  );

  useEffect(() => {
    let cancelled = false;
    const bootstrap = async () => {
      try {
        const status = await getBridgeStatus();
        if (cancelled) return;
        setBridgeStatus(status);
        if (!status.running) {
          if (status.error) {
            appendLog(`[bridge] ${status.error}`);
            showToast(`本地桥接未启动: ${status.error}`);
          }
          return;
        }
        const [h, cfg] = await Promise.all([bridgeApi.health(), bridgeApi.getConfig()]);
        if (cancelled) return;
        const safeCfg = sanitizeBridgeConfig(cfg);
        setHealth(h);
        setConfig(safeCfg);
        appendLog(
          `[ready] v${h.app_version} | platform=${h.platform} | local_sw=${String(h.local_sw_supported)}`
        );
        if (safeCfg.recent_input_dirs.length > 0) {
          setActiveInputDir(safeCfg.recent_input_dirs[0]);
        }
        if (safeCfg.last_workspace_paths.length > 0) {
          bridgeApi
            .scanWorkspace(safeCfg.last_workspace_paths, true)
            .then((res) => {
              if (cancelled || res.tasks.length === 0) return;
              setTasks(res.tasks);
              setSelectedSourcePath((curr) => curr ?? res.tasks[0].source_path);
              appendLog(`[restore] 已自动恢复上次工作区 ${res.tasks.length} 个图纸任务`);
            })
            .catch((err) => {
              if (!cancelled) {
                appendLog(
                  `[restore] 恢复上次工作区失败: ${err instanceof Error ? err.message : String(err)}`
                );
              }
            });
        }
        void refreshQueueSnapshot();
        bridgeApi
          .cloudStatus()
          .then((cs) => {
            if (cancelled) return;
            setCloudStatus(cs);
            if (cs.logged_in) {
              bridgeApi
                .listCloudNodes()
                .then((res) => {
                  if (!cancelled && res.ok) setCloudNodes(res.nodes);
                })
                .catch(() => {
                  // Non-blocking initial cloud node list fetch.
                });
            }
          })
          .catch(() => {
            // Non-blocking initial cloud status fetch.
          });
        if (safeCfg.sw_execution_mode === "remote" && safeCfg.sw_remote_url) {
          bridgeApi
            .testRemote(safeCfg.sw_remote_url, safeCfg.sw_remote_token)
            .then((probe) => {
              if (!cancelled) setRemoteProbe(probe);
            })
            .catch(() => {
              // Silent initial remote check; node pill displays disconnected state.
            });
        } else if (safeCfg.sw_execution_mode === "local" && h.local_sw_supported) {
          bridgeApi
            .testLocalSW()
            .then((res) => {
              if (!cancelled) setLocalTest(res);
            })
            .catch(() => {
              // Silent initial local SW probe.
            });
        }
        if (safeCfg.auto_check_updates) {
          autoCheckTimerRef.current = window.setTimeout(() => {
            autoCheckTimerRef.current = null;
            if (cancelled || !mountedRef.current) return;
            bridgeApi
              .checkUpdates({
                source: safeCfg.update_source,
                include_prereleases: safeCfg.include_prereleases,
              })
              .then((res) => {
                if (!cancelled && mountedRef.current) {
                  setUpdateCheck(res);
                }
              })
              .catch(() => {
                // Silent non-blocking startup update check.
              });
          }, 3000);
        }
      } catch (err) {
        if (!cancelled) {
          const msg = err instanceof Error ? err.message : String(err);
          appendLog(`[error] ${msg}`);
          showToast(msg);
        }
      }
    };
    void bootstrap();
    return () => {
      cancelled = true;
      if (autoCheckTimerRef.current !== null) {
        window.clearTimeout(autoCheckTimerRef.current);
        autoCheckTimerRef.current = null;
      }
    };
  }, [appendLog, refreshQueueSnapshot, showToast]);

  const schedulePoll = useCallback(
    (job: ActiveJob) => {
      const tick = async (current: ActiveJob) => {
        if (!mountedRef.current) return;
        try {
          const res = await bridgeApi.pollJob(current.jobId, current.offset);
          if (!mountedRef.current) return;

          if (res.logs.length > 0) {
            setLogs((prev) => {
              const merged = [...prev, ...res.logs];
              return merged.length > MAX_LOG_LINES
                ? merged.slice(merged.length - MAX_LOG_LINES)
                : merged;
            });
          }
          if (res.task) {
            upsertTask(res.task);
          }

          if (isTerminalJobStatus(res.status)) {
            appendLog(`[job:${res.kind}] ${res.status}${res.error ? ` - ${res.error}` : ""}`);
            if (res.error) {
              showToast(`任务失败: ${res.error}`);
            }
            stopJobPolling(current.jobId);
            void refreshQueueSnapshot();
            return;
          }

          const updated: ActiveJob = {
            ...current,
            offset: res.next_log_offset,
            consecutiveErrors: 0,
          };
          setActiveJobs((prev) => ({ ...prev, [current.jobId]: updated }));
          const timer = window.setTimeout(() => void tick(updated), POLL_INTERVAL_MS);
          pollTimersRef.current.set(current.jobId, timer);
        } catch (err) {
          if (!mountedRef.current) return;
          const parsed = parseBridgeError(err);
          if (parsed.isNonRetriableClientError) {
            appendLog(
              `[job:${current.kind}] 停止轮询 (HTTP ${parsed.statusCode}): ${parsed.message}`
            );
            showToast(`任务轮询终止 (HTTP ${parsed.statusCode}): ${parsed.message}`);
            stopJobPolling(current.jobId);
            void refreshQueueSnapshot();
            return;
          }
          const nextErrors = current.consecutiveErrors + 1;
          if (nextErrors >= MAX_CONSECUTIVE_POLL_ERRORS) {
            appendLog(
              `[job:${current.kind}] 连续 ${nextErrors} 次轮询失败，已停止: ${parsed.message}`
            );
            showToast(`任务轮询异常停止: ${parsed.message}`);
            stopJobPolling(current.jobId);
            void refreshQueueSnapshot();
            return;
          }
          const updated: ActiveJob = {
            ...current,
            consecutiveErrors: nextErrors,
          };
          setActiveJobs((prev) => ({ ...prev, [current.jobId]: updated }));
          const timer = window.setTimeout(() => void tick(updated), POLL_INTERVAL_MS);
          pollTimersRef.current.set(current.jobId, timer);
        }
      };

      const initialTimer = window.setTimeout(() => void tick(job), 200);
      pollTimersRef.current.set(job.jobId, initialTimer);
    },
    [appendLog, refreshQueueSnapshot, showToast, stopJobPolling, upsertTask]
  );

  const registerJob = useCallback(
    (jobId: string, kind: string, sourcePath: string) => {
      if (pollTimersRef.current.has(jobId)) return;
      const job: ActiveJob = {
        jobId,
        kind,
        sourcePath,
        offset: 0,
        consecutiveErrors: 0,
      };
      setActiveJobs((prev) => ({ ...prev, [jobId]: job }));
      appendLog(`[job:${kind}] 已提交 ${jobId}`);
      schedulePoll(job);
      void refreshQueueSnapshot();
    },
    [appendLog, refreshQueueSnapshot, schedulePoll]
  );

  const handleAddPaths = useCallback(
    async (paths: string[], sourceDir?: string, replaceWorkspace = false) => {
      try {
        const res = await bridgeApi.scanWorkspace(paths, true);
        if (res.tasks.length === 0) {
          showToast("未发现可导入的蓝图文件");
          return;
        }
        const map = new Map<string, TaskItem>(
          replaceWorkspace ? [] : tasksRef.current.map((t) => [t.source_path, t])
        );
        for (const task of res.tasks) {
          map.set(task.source_path, task);
        }
        const nextTasks = Array.from(map.values());
        const mergedPaths = nextTasks.map((item) => item.source_path);
        tasksRef.current = nextTasks;
        setTasks(nextTasks);
        setSelectedSourcePath((curr) =>
          replaceWorkspace ? res.tasks[0].source_path : curr ?? res.tasks[0].source_path
        );
        const derivedDir = sourceDir || extractParentDir(res.tasks[0].source_path);
        const nextRecent = derivedDir
          ? [derivedDir, ...configRef.current.recent_input_dirs.filter((d) => d !== derivedDir)].slice(
              0,
              10
            )
          : configRef.current.recent_input_dirs;
        if (derivedDir) {
          setActiveInputDir(derivedDir);
        }
        void persistWorkspaceMemory(mergedPaths, nextRecent);
        appendLog(`[scan] 已导入/刷新 ${res.tasks.length} 个图纸任务`);
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        appendLog(`[scan] 失败: ${msg}`);
        showToast(`导入失败: ${msg}`);
      }
    },
    [appendLog, persistWorkspaceMemory, showToast]
  );

  const handleOpenFilesDialog = useCallback(async () => {
    try {
      const selected = await openDialog({
        multiple: true,
        directory: false,
        title: "导入蓝图文件",
        filters: [
          {
            name: "图纸文件",
            extensions: [...BLUEPRINT_FILE_EXTENSIONS],
          },
        ],
      });
      if (!selected) return;
      const paths = Array.isArray(selected) ? selected : [selected];
      if (paths.length > 0) {
        await handleAddPaths(paths, extractParentDir(paths[0]));
      }
    } catch (err) {
      showToast(`打开文件对话框失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }, [handleAddPaths, showToast]);

  const handleOpenFolderDialog = useCallback(async () => {
    try {
      const selected = await openDialog({
        multiple: false,
        directory: true,
        title: "导入图纸文件夹",
        defaultPath: activeInputDir || undefined,
      });
      if (!selected || Array.isArray(selected)) return;
      await handleAddPaths([selected], selected);
    } catch (err) {
      showToast(`打开文件夹对话框失败: ${err instanceof Error ? err.message : String(err)}`);
    }
  }, [activeInputDir, handleAddPaths, showToast]);

  const handleRefreshWorkspace = useCallback(async () => {
    const paths = tasks.length > 0 ? tasks.map((t) => t.source_path) : activeInputDir ? [activeInputDir] : [];
    if (paths.length === 0) return;
    await handleAddPaths(paths, activeInputDir || undefined, tasks.length > 0);
  }, [activeInputDir, handleAddPaths, tasks]);

  const handleSelectRecentDir = useCallback(
    async (dir: string) => {
      if (!dir) return;
      await handleAddPaths([dir], dir, false);
    },
    [handleAddPaths]
  );

  const handleEnsurePreview = useCallback(
    async (sourcePath: string) => {
      const res = await bridgeApi.ensurePreview(sourcePath);
      if (res.task) {
        upsertTask(res.task);
      }
      if (!res.ok || !res.preview_path) {
        throw new Error("矢量/图纸预览渲染失败");
      }
    },
    [upsertTask]
  );

  const handleBatchAction = useCallback(
    async (sourcePaths: string[], action: BatchAction) => {
      if (sourcePaths.length === 0) {
        showToast("当前没有可处理的图纸任务");
        return;
      }
      try {
        const res = await bridgeApi.submitBatch(
          sourcePaths,
          action,
          action === "build" || action === "pipeline" ? "rebuild_3d" : undefined
        );
        for (const job of res.jobs) {
          registerJob(job.job_id, job.kind, job.source_path);
        }
        const label = batchActionLabel(action);
        appendLog(
          `[batch:${action}] 已提交 ${res.jobs.length} 个任务，跳过 ${res.skipped.length} 个`
        );
        if (res.skipped.length > 0) {
          showToast(`${label}: 已提交 ${res.jobs.length} 个，跳过 ${res.skipped.length} 个`);
        } else {
          showToast(`${label}: 已提交 ${res.jobs.length} 个任务`);
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        appendLog(`[batch:${action}] 失败: ${msg}`);
        showToast(`${batchActionLabel(action)}失败: ${msg}`);
      }
    },
    [appendLog, registerJob, showToast]
  );

  const handleAnalyze = useCallback(
    async (task: TaskItem, feedback = "") => {
      try {
        const res = await bridgeApi.enqueueAnalyze(task.source_path, feedback);
        registerJob(res.job_id, "analyze", task.source_path);
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        appendLog(`[analyze] 提交失败: ${msg}`);
        showToast(`提交识图失败: ${msg}`);
      }
    },
    [appendLog, registerJob, showToast]
  );

  const handleBuild = useCallback(
    async (task: TaskItem, mode: RepairMode) => {
      try {
        const res = await bridgeApi.enqueueBuild(task.source_path, mode);
        registerJob(res.job_id, "build", task.source_path);
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        appendLog(`[build] 提交失败: ${msg}`);
        showToast(`提交建模失败: ${msg}`);
      }
    },
    [appendLog, registerJob, showToast]
  );

  const handleQA = useCallback(
    async (task: TaskItem) => {
      try {
        const res = await bridgeApi.enqueueQA(task.source_path);
        registerJob(res.job_id, "qa", task.source_path);
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        appendLog(`[qa] 提交失败: ${msg}`);
        showToast(`提交质检失败: ${msg}`);
      }
    },
    [appendLog, registerJob, showToast]
  );

  const handleRotate = useCallback(async () => {
    const current = tasks.find((t) => t.source_path === selectedSourcePath);
    if (!current) return;
    setRotating(true);
    try {
      const res = await bridgeApi.rotateTask(current.source_path, 90);
      if (res.task) upsertTask(res.task);
      appendLog(`[rotate] ${current.filename} 顺时针旋转 90 deg`);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      showToast(`旋转失败: ${msg}`);
    } finally {
      setRotating(false);
    }
  }, [appendLog, selectedSourcePath, showToast, tasks, upsertTask]);

  const handleSaveSpec = useCallback(
    async (payload: {
      source_path: string;
      spec_json: string;
      custom_script: string;
      notes: string;
    }) => {
      const res = await bridgeApi.saveTaskSpec(payload);
      if (res.task) {
        upsertTask(res.task);
      }
      if (res.warnings && res.warnings.length > 0) {
        appendLog(`[spec] 保存成功，提醒: ${res.warnings.join("; ")}`);
      } else {
        appendLog(`[spec] 参数已保存`);
      }
    },
    [appendLog, upsertTask]
  );

  const handleReveal = useCallback(
    (filePath: string) => {
      if (!filePath) return;
      revealInExplorer(filePath).catch((err) => {
        const msg = err instanceof Error ? err.message : String(err);
        showToast(`无法打开路径: ${msg}`);
      });
    },
    [showToast]
  );

  const handleRemove = useCallback(
    (sourcePath: string) => {
      const next = tasksRef.current.filter((t) => t.source_path !== sourcePath);
      tasksRef.current = next;
      setTasks(next);
      void persistWorkspaceMemory(next.map((t) => t.source_path));
      setSelectedSourcePath((curr) => (curr === sourcePath ? null : curr));
    },
    [persistWorkspaceMemory]
  );

  const handleBatchRemove = useCallback(
    (sourcePaths: string[]) => {
      if (sourcePaths.length === 0) return;
      const removeSet = new Set(sourcePaths);
      const next = tasksRef.current.filter((t) => !removeSet.has(t.source_path));
      tasksRef.current = next;
      setTasks(next);
      void persistWorkspaceMemory(next.map((t) => t.source_path));
      setSelectedSourcePath((curr) => (curr && removeSet.has(curr) ? null : curr));
      appendLog(`[workspace] 已移除 ${sourcePaths.length} 个图纸任务`);
    },
    [appendLog, persistWorkspaceMemory]
  );

  const handleCancelAllJobs = useCallback(async () => {
    const jobs = Object.values(activeJobs);
    await Promise.all(
      jobs.map(async (job) => {
        try {
          await bridgeApi.cancelJob(job.jobId);
          appendLog(`[job:${job.kind}] 已发送取消请求 ${job.jobId}`);
        } catch (err) {
          appendLog(
            `[cancel] ${job.jobId} 失败: ${err instanceof Error ? err.message : String(err)}`
          );
        }
      })
    );
    void refreshQueueSnapshot();
  }, [activeJobs, appendLog, refreshQueueSnapshot]);

  const handleToggleQueuePause = useCallback(async () => {
    try {
      const paused = Boolean(queueSnapshot?.paused);
      const res = paused ? await bridgeApi.resumeQueue() : await bridgeApi.pauseQueue();
      setQueueSnapshot(res);
      appendLog(`[queue] ${res.paused ? "已暂停任务队列" : "已恢复任务队列"}`);
      showToast(res.paused ? "任务队列已暂停" : "任务队列已恢复");
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      showToast(`队列操作失败: ${msg}`);
    }
  }, [appendLog, queueSnapshot?.paused, showToast]);

  const handleCloudChanged = useCallback(
    (update: {
      status?: CloudStatusResponse | null;
      nodes?: CloudNode[];
      config?: BridgeConfig;
      probe?: RemoteProbeResponse | null;
    }) => {
      if (update.status !== undefined) setCloudStatus(update.status);
      if (update.nodes !== undefined) setCloudNodes(update.nodes);
      if (update.config !== undefined) setConfig(sanitizeBridgeConfig(update.config));
      if (update.probe !== undefined) setRemoteProbe(update.probe);
    },
    []
  );

  const handleLogoutCloud = useCallback(async () => {
    try {
      const res = await bridgeApi.logoutCloud();
      handleCloudChanged({
        status: res.status,
        nodes: [],
        config: sanitizeBridgeConfig(res.config),
        probe: null,
      });
      appendLog("[cloud] 已退出云端账号登录");
      showToast("已退出云端登录");
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      showToast(`退出登录失败: ${msg}`);
    }
  }, [appendLog, handleCloudChanged, showToast]);

  const bringPanelToFront = useCallback((panelId: PanelId) => {
    setPanelOrder((prev) => {
      if (prev[prev.length - 1] === panelId) return prev;
      return [...prev.filter((id) => id !== panelId), panelId];
    });
  }, []);

  const getPanelZIndex = useCallback(
    (panelId: PanelId) => {
      const idx = panelOrder.indexOf(panelId);
      return 40 + (idx >= 0 ? idx : 0);
    },
    [panelOrder]
  );

  const setPanelMode = useCallback(
    (panelId: PanelId, mode: PanelDockMode) => {
      setPanels((prev) => {
        if (panelId === "logs") {
          return { ...prev, logs: { ...prev.logs, mode } };
        }
        return { ...prev, [panelId]: { ...prev[panelId], mode } };
      });
      if (mode === "floating") bringPanelToFront(panelId);
    },
    [bringPanelToFront]
  );

  const setPanelDockSize = useCallback((panelId: PanelId, dockSize: number) => {
    setPanels((prev) => {
      if (panelId === "logs") {
        return { ...prev, logs: { ...prev.logs, dockSize } };
      }
      return { ...prev, [panelId]: { ...prev[panelId], dockSize } };
    });
  }, []);

  const setPanelFloatRect = useCallback((panelId: PanelId, floatRect: PanelFloatRect) => {
    setPanels((prev) => {
      if (panelId === "logs") {
        return { ...prev, logs: { ...prev.logs, floatRect } };
      }
      return { ...prev, [panelId]: { ...prev[panelId], floatRect } };
    });
  }, []);

  const setLogDockSide = useCallback((dockSide: LogDockSide) => {
    setPanels((prev) => ({ ...prev, logs: { ...prev.logs, dockSide } }));
  }, []);

  const applyWorkspacePreset = useCallback((preset: "default" | "focus" | "reset") => {
    if (preset === "focus") {
      setPanels((prev) => ({
        tasks: { ...prev.tasks, mode: "collapsed" },
        inspector: { ...prev.inspector, mode: "collapsed" },
        logs: { ...prev.logs, mode: "collapsed" },
      }));
      return;
    }
    if (preset === "default") {
      setPanels((prev) => ({
        tasks: { ...prev.tasks, mode: "docked" },
        inspector: { ...prev.inspector, mode: "docked" },
        logs: { ...prev.logs, mode: "docked", dockSide: "bottom" },
      }));
      return;
    }
    setPanels(cloneDefaultPanels());
  }, []);

  const selectedTask = useMemo(
    () => tasks.find((t) => t.source_path === selectedSourcePath) ?? null,
    [tasks, selectedSourcePath]
  );

  const busyPaths = useMemo(() => {
    const map: Record<string, string> = {};
    for (const job of Object.values(activeJobs)) {
      map[job.sourcePath] = kindLabel(job.kind);
    }
    return map;
  }, [activeJobs]);

  const isLocalMode = config.sw_execution_mode === "local";
  const isCloudMode = config.sw_execution_mode === "cloud";
  const nodePill = useMemo(
    () =>
      resolveTopNodePill({
        config,
        localTest,
        remoteProbe,
        cloudStatus,
        cloudNodes,
      }),
    [config, localTest, remoteProbe, cloudStatus, cloudNodes]
  );

  const queueRunningCount = queueSnapshot?.counts.running ?? activeJobCount;
  const queuePendingCount = queueSnapshot?.counts.pending ?? 0;
  const queuePaused = Boolean(queueSnapshot?.paused);
  const maxLogHeight = Math.max(220, Math.floor(viewportHeight * 0.65));
  const latestLogPreview = logs.length > 0 ? logs[logs.length - 1] : "暂无日志输出";
  const outputDirToOpen = config.output_dir || selectedTask?.output_dir || "";
  const logDirPath = health?.log_dir || "";
  const cloudLoggedIn = Boolean(cloudStatus?.logged_in);
  const cloudUserLabel =
    cloudStatus?.user?.display_name || cloudStatus?.user?.user_id || "已登录";

  const blueprintView = (
    <BlueprintViewport
      sourcePath={selectedTask?.source_path ?? ""}
      previewPath={selectedTask?.preview_blueprint_path ?? ""}
      rotationDeg={selectedTask?.rotation_deg ?? 0}
      updatedToken={selectedTask?.updated_at ?? ""}
      onRotate={() => void handleRotate()}
      rotating={rotating}
      onEnsurePreview={handleEnsurePreview}
    />
  );

  const stlView = (
    <STLViewport
      stlPath={selectedTask?.stl_preview_path ?? ""}
      fallbackImagePath={selectedTask?.preview_3d_path ?? ""}
    />
  );

  const drawingView = (
    <DrawingPDFViewport
      pdfPath={selectedTask?.pdf_path ?? ""}
      fallbackImagePath={selectedTask?.preview_drw_path ?? ""}
    />
  );

  const renderViewportContent = () => {
    switch (viewportTab) {
      case "blueprint":
        return blueprintView;
      case "3d":
        return stlView;
      case "2d":
        return drawingView;
      case "split":
        return (
          <div className="split-grid">
            <PaneWindow title="原始蓝图" onMaximize={() => setViewportTab("blueprint")}>
              {blueprintView}
            </PaneWindow>
            <PaneWindow title="3D 模型" onMaximize={() => setViewportTab("3d")}>
              {stlView}
            </PaneWindow>
          </div>
        );
      case "split-v":
        return (
          <div className="split-grid-vertical">
            <PaneWindow title="原始蓝图" onMaximize={() => setViewportTab("blueprint")}>
              {blueprintView}
            </PaneWindow>
            <PaneWindow title="3D 模型" onMaximize={() => setViewportTab("3d")}>
              {stlView}
            </PaneWindow>
          </div>
        );
      case "split-2d":
        return (
          <div className="split-grid">
            <PaneWindow title="原始蓝图" onMaximize={() => setViewportTab("blueprint")}>
              {blueprintView}
            </PaneWindow>
            <PaneWindow title="2D 工程图" onMaximize={() => setViewportTab("2d")}>
              {drawingView}
            </PaneWindow>
          </div>
        );
      case "triple":
        return (
          <div className="triple-grid">
            <div className="triple-top">
              <PaneWindow title="原始蓝图" onMaximize={() => setViewportTab("blueprint")}>
                {blueprintView}
              </PaneWindow>
              <PaneWindow title="3D 模型" onMaximize={() => setViewportTab("3d")}>
                {stlView}
              </PaneWindow>
            </div>
            <div className="triple-bottom">
              <PaneWindow title="2D 工程图" onMaximize={() => setViewportTab("2d")}>
                {drawingView}
              </PaneWindow>
            </div>
          </div>
        );
    }
  };

  const logBadge = (
    <span className={`count-pill ${queueRunningCount > 0 ? "pill-active" : ""}`}>
      {queueRunningCount}/{queuePendingCount}
      {queuePaused ? " 暂停" : ""}
    </span>
  );

  const logHeaderActions = (
    <>
      <button
        type="button"
        className="btn btn-secondary btn-xs"
        onClick={() => setQueueModalOpen(true)}
        title="打开任务队列管理"
      >
        <ListOrdered size={11} />
        <span>队列管理</span>
        {queueRunningCount + queuePendingCount > 0 ? (
          <span className="inline-num-badge">{queueRunningCount + queuePendingCount}</span>
        ) : null}
      </button>
      <button
        type="button"
        className="dock-header-btn"
        onClick={() => void handleToggleQueuePause()}
        title={queuePaused ? "恢复队列" : "暂停队列"}
      >
        {queuePaused ? <Play size={12} /> : <Pause size={12} />}
      </button>
      {activeJobCount > 0 ? (
        <button
          type="button"
          className="dock-header-btn"
          onClick={() => void handleCancelAllJobs()}
          title="停止所有运行任务"
        >
          <Square size={11} />
        </button>
      ) : null}
      <button
        type="button"
        className="dock-header-btn"
        disabled={!logDirPath}
        onClick={() => handleReveal(logDirPath)}
        title={logDirPath ? `打开日志目录: ${logDirPath}` : "日志目录未就绪"}
      >
        <FolderOpen size={12} />
      </button>
      <button
        type="button"
        className="dock-header-btn"
        disabled={logs.length === 0}
        onClick={() => setLogs([])}
        title="清空视图日志"
      >
        <Trash2 size={12} />
      </button>
    </>
  );

  const logBody = (
    <pre
      ref={logPreRef}
      className="log-content"
      onScroll={(e) => {
        const el = e.currentTarget;
        logStickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 36;
      }}
    >
      {logs.length > 0 ? logs.join("\n") : "暂无日志输出"}
    </pre>
  );

  const logsFloating = panels.logs.mode === "floating";
  const logsBottom = !logsFloating && panels.logs.dockSide === "bottom";
  const logsRight = !logsFloating && panels.logs.dockSide === "right";
  const inspectorDocked = panels.inspector.mode === "docked";
  const inspectorCollapsed = panels.inspector.mode === "collapsed";
  const logsDockedRight = logsRight && panels.logs.mode === "docked";
  const logsCollapsedRight = logsRight && panels.logs.mode === "collapsed";
  const showRightColumn = inspectorDocked || logsDockedRight;
  const showRightRails = inspectorCollapsed || logsCollapsedRight;
  const rightColumnWidth = Math.max(260, Math.min(520, panels.inspector.dockSize));

  const tasksPanelEl = (
    <DockablePanel
      id="tasks"
      title="图纸队列"
      icon={<Layers size={13} />}
      badge={<span className="count-pill">{tasks.length}</span>}
      mode={panels.tasks.mode}
      dockSide="left"
      dockSize={panels.tasks.dockSize}
      defaultDockSize={DEFAULT_PANELS_STATE.tasks.dockSize}
      minDockSize={210}
      maxDockSize={460}
      floatRect={panels.tasks.floatRect}
      zIndex={getPanelZIndex("tasks")}
      collapsedLabel="图纸队列"
      onModeChange={(m) => setPanelMode("tasks", m)}
      onDockSizeChange={(s) => setPanelDockSize("tasks", s)}
      onFloatRectChange={(r) => setPanelFloatRect("tasks", r)}
      onFocus={() => bringPanelToFront("tasks")}
    >
      <TaskSidebar
        tasks={tasks}
        selectedSourcePath={selectedSourcePath}
        busyPaths={busyPaths}
        recentInputDirs={config.recent_input_dirs}
        activeInputDir={activeInputDir}
        onSelect={setSelectedSourcePath}
        onOpenFiles={() => void handleOpenFilesDialog()}
        onOpenFolder={() => void handleOpenFolderDialog()}
        onRefreshWorkspace={() => void handleRefreshWorkspace()}
        onSelectRecentDir={(dir) => void handleSelectRecentDir(dir)}
        onAddPaths={(paths) => void handleAddPaths(paths)}
        onAnalyze={(t) => void handleAnalyze(t, "")}
        onBuild={(t, mode) => void handleBuild(t, mode)}
        onQA={(t) => void handleQA(t)}
        onReveal={handleReveal}
        onRemove={handleRemove}
        onBatchAction={(paths, action) => void handleBatchAction(paths, action)}
        onBatchRemove={handleBatchRemove}
      />
    </DockablePanel>
  );

  const inspectorPanelEl = (
    <DockablePanel
      id="inspector"
      title="属性与质检"
      icon={<SlidersHorizontal size={13} />}
      mode={panels.inspector.mode}
      dockSide="right"
      dockSize={panels.inspector.dockSize}
      defaultDockSize={DEFAULT_PANELS_STATE.inspector.dockSize}
      minDockSize={260}
      maxDockSize={520}
      fillParentWidth={inspectorDocked}
      fillParentHeight={inspectorDocked}
      floatRect={panels.inspector.floatRect}
      zIndex={getPanelZIndex("inspector")}
      collapsedLabel="属性质检"
      onModeChange={(m) => setPanelMode("inspector", m)}
      onDockSizeChange={(s) => setPanelDockSize("inspector", s)}
      onFloatRectChange={(r) => setPanelFloatRect("inspector", r)}
      onFocus={() => bringPanelToFront("inspector")}
    >
      <InspectorPanel
        task={selectedTask}
        busyKind={selectedTask ? busyPaths[selectedTask.source_path] ?? null : null}
        onSaveSpec={handleSaveSpec}
        onAnalyzeWithFeedback={(t, fb) => void handleAnalyze(t, fb)}
        onBuild={(t, mode) => void handleBuild(t, mode)}
        onQA={(t) => void handleQA(t)}
        onReveal={handleReveal}
      />
    </DockablePanel>
  );

  const logsPanelEl = (
    <DockablePanel
      id="logs"
      title="运行日志"
      icon={<Terminal size={13} />}
      badge={logBadge}
      mode={panels.logs.mode}
      dockSide={logsRight ? "right" : "bottom"}
      dockResizeEdge={logsDockedRight && !inspectorDocked ? "left" : "top"}
      dockSize={logsDockedRight && !inspectorDocked ? rightColumnWidth : panels.logs.dockSize}
      defaultDockSize={
        logsDockedRight && !inspectorDocked
          ? DEFAULT_PANELS_STATE.inspector.dockSize
          : DEFAULT_PANELS_STATE.logs.dockSize
      }
      minDockSize={logsDockedRight && !inspectorDocked ? 260 : 100}
      maxDockSize={logsDockedRight && !inspectorDocked ? 520 : maxLogHeight}
      fillParentWidth={logsDockedRight || logsBottom}
      fillParentHeight={logsDockedRight && !inspectorDocked}
      floatRect={panels.logs.floatRect}
      zIndex={getPanelZIndex("logs")}
      headerActions={logHeaderActions}
      collapsedLabel="运行日志"
      collapsedPreview={
        <span className="log-preview-line" title={latestLogPreview}>
          {latestLogPreview}
        </span>
      }
      onModeChange={(m) => setPanelMode("logs", m)}
      onDockSideChange={setLogDockSide}
      onDockSizeChange={(s) =>
        setPanelDockSize(logsDockedRight && !inspectorDocked ? "inspector" : "logs", s)
      }
      onFloatRectChange={(r) => setPanelFloatRect("logs", r)}
      onFocus={() => bringPanelToFront("logs")}
    >
      {logBody}
    </DockablePanel>
  );

  return (
    <div className="app-shell">
      <MenuBar
        viewportTab={viewportTab}
        panels={panels}
        queuePaused={queuePaused}
        hasActiveJobs={activeJobCount > 0}
        hasTasks={tasks.length > 0}
        hasOutputDir={Boolean(outputDirToOpen)}
        hasLogDir={Boolean(logDirPath)}
        cloudLoggedIn={cloudLoggedIn}
        onImportFiles={() => void handleOpenFilesDialog()}
        onImportFolder={() => void handleOpenFolderDialog()}
        onRefreshWorkspace={() => void handleRefreshWorkspace()}
        onOpenOutputDir={() => handleReveal(outputDirToOpen)}
        onOpenLogDir={() => handleReveal(logDirPath)}
        onQuit={() => void quitApp()}
        onBatchAnalyze={() =>
          void handleBatchAction(
            tasks.map((t) => t.source_path),
            "analyze"
          )
        }
        onBatchBuild={() =>
          void handleBatchAction(
            tasks.map((t) => t.source_path),
            "build"
          )
        }
        onBatchPipeline={() =>
          void handleBatchAction(
            tasks.map((t) => t.source_path),
            "pipeline"
          )
        }
        onBatchQA={() =>
          void handleBatchAction(
            tasks.map((t) => t.source_path),
            "qa"
          )
        }
        onOpenQueueModal={() => setQueueModalOpen(true)}
        onToggleQueuePause={() => void handleToggleQueuePause()}
        onStopAllJobs={() => void handleCancelAllJobs()}
        onViewportTabChange={setViewportTab}
        onSetPanelMode={setPanelMode}
        onSetLogDockSide={setLogDockSide}
        onApplyPreset={applyWorkspacePreset}
        onOpenNodeModal={() => setNodeModalOpen(true)}
        onOpenSettingsModal={() => setSettingsModalOpen(true)}
        onLogoutCloud={() => void handleLogoutCloud()}
        onOpenUpdateModal={() => setUpdateModalOpen(true)}
        onShowAbout={() =>
          showToast(
            `SW Studio ${health?.app_version ? `v${health.app_version}` : ""} | ${
              health?.platform || "desktop"
            }`
          )
        }
      />

      <header className="topbar">
        <div className="topbar-left">
          <div className="brand-title">SW Studio</div>
          <div className="brand-sub">
            {health?.app_version
              ? `v${health.app_version}`
              : bridgeStatus?.running
                ? "桥接已就绪"
                : "桥接未连接"}
          </div>
        </div>

        <div className="topbar-center">
          <div className="segmented-control" role="tablist" aria-label="视口切换">
            <button
              type="button"
              className={`seg-btn ${viewportTab === "blueprint" ? "seg-btn-active" : ""}`}
              onClick={() => setViewportTab("blueprint")}
            >
              <ImageIcon size={13} />
              <span>原蓝图</span>
            </button>
            <button
              type="button"
              className={`seg-btn ${viewportTab === "3d" ? "seg-btn-active" : ""}`}
              onClick={() => setViewportTab("3d")}
            >
              <Box size={13} />
              <span>3D 预览</span>
            </button>
            <button
              type="button"
              className={`seg-btn ${viewportTab === "2d" ? "seg-btn-active" : ""}`}
              onClick={() => setViewportTab("2d")}
            >
              <FileText size={13} />
              <span>2D 工程图</span>
            </button>
          </div>

          <div className="segmented-control" role="group" aria-label="分屏布局">
            <button
              type="button"
              className={`seg-btn ${viewportTab === "split" ? "seg-btn-active" : ""}`}
              onClick={() => setViewportTab("split")}
              title="左右分屏 (蓝图+3D)"
            >
              <Columns2 size={13} />
              <span>左右</span>
            </button>
            <button
              type="button"
              className={`seg-btn ${viewportTab === "split-v" ? "seg-btn-active" : ""}`}
              onClick={() => setViewportTab("split-v")}
              title="上下分屏 (蓝图+3D)"
            >
              <Rows2 size={13} />
              <span>上下</span>
            </button>
            <button
              type="button"
              className={`seg-btn ${viewportTab === "split-2d" ? "seg-btn-active" : ""}`}
              onClick={() => setViewportTab("split-2d")}
              title="双图对照 (蓝图+2D)"
            >
              <FileText size={13} />
              <span>双图</span>
            </button>
            <button
              type="button"
              className={`seg-btn ${viewportTab === "triple" ? "seg-btn-active" : ""}`}
              onClick={() => setViewportTab("triple")}
              title="三窗联动 (蓝图+3D+2D)"
            >
              <LayoutGrid size={13} />
              <span>三窗</span>
            </button>
          </div>
        </div>

        <div className="topbar-right">
          {updateCheck?.ok &&
          updateCheck.has_update &&
          !updateCheck.ignored &&
          updateCheck.latest?.version &&
          updateCheck.latest.version !== config.ignored_update_version ? (
            <button
              type="button"
              className="update-badge-btn"
              onClick={() => setUpdateModalOpen(true)}
              title="查看更新详情"
            >
              <ArrowUpCircle size={13} />
              <span>发现新版 v{updateCheck.latest.version}</span>
            </button>
          ) : null}

          <button
            type="button"
            className={`account-pill ${cloudLoggedIn ? "account-pill-online" : "account-pill-login"}`}
            onClick={() => setNodeModalOpen(true)}
            title={cloudLoggedIn ? "管理云端账号与退出登录" : "登录 Casdoor 云端账号"}
          >
            {cloudLoggedIn ? (
              <>
                <span className="status-dot dot-ok" />
                <User size={13} />
                <span>{cloudUserLabel}</span>
              </>
            ) : (
              <>
                <LogIn size={13} />
                <span>登录</span>
              </>
            )}
          </button>

          <button
            type="button"
            className="node-pill"
            onClick={() => setNodeModalOpen(true)}
            title="配置本机、云端或局域网 SolidWorks 节点"
          >
            <span className={`status-dot ${nodePill.connected ? "dot-ok" : "dot-warn"}`} />
            {isLocalMode ? (
              <Laptop size={14} />
            ) : isCloudMode ? (
              <Cloud size={14} />
            ) : (
              <Server size={14} />
            )}
            <span>{nodePill.label}</span>
            {nodePill.sharing ? <span className="pill-share-tag">本机共享中</span> : null}
          </button>

          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => setSettingsModalOpen(true)}
            title="工作台与 AI 设置"
          >
            <Settings size={14} />
            <span>设置</span>
          </button>
        </div>
      </header>

      <main className="workspace-body">
        {panels.tasks.mode !== "floating" ? tasksPanelEl : null}

        <div className="center-column">
          <section className="center-pane">{renderViewportContent()}</section>
          {logsBottom ? logsPanelEl : null}
        </div>

        {showRightColumn ? (
          <div className="right-dock-column" style={{ width: `${rightColumnWidth}px` }}>
            {inspectorDocked ? inspectorPanelEl : null}
            {logsDockedRight ? logsPanelEl : null}
          </div>
        ) : null}

        {showRightRails ? (
          <div className="right-dock-rails">
            {inspectorCollapsed ? inspectorPanelEl : null}
            {logsCollapsedRight ? logsPanelEl : null}
          </div>
        ) : null}
      </main>

      {panels.tasks.mode === "floating" ? tasksPanelEl : null}
      {panels.inspector.mode === "floating" ? inspectorPanelEl : null}
      {logsFloating ? logsPanelEl : null}

      {toast ? <div className="toast">{toast}</div> : null}

      <NodeModal
        open={nodeModalOpen}
        config={config}
        cloudStatus={cloudStatus}
        cloudNodes={cloudNodes}
        localSwSupported={Boolean(health?.local_sw_supported)}
        platform={health?.platform ?? ""}
        onClose={() => setNodeModalOpen(false)}
        onSaved={(next, probe, local) => {
          setConfig(sanitizeBridgeConfig(next));
          if (probe !== undefined) setRemoteProbe(probe);
          if (local !== undefined) setLocalTest(local);
        }}
        onCloudChanged={handleCloudChanged}
      />

      <SettingsModal
        open={settingsModalOpen}
        config={config}
        onClose={() => setSettingsModalOpen(false)}
        onSaved={(next) => setConfig(sanitizeBridgeConfig(next))}
        onCheckUpdates={() => {
          setSettingsModalOpen(false);
          setUpdateModalOpen(true);
        }}
      />

      <QueueModal
        open={queueModalOpen}
        onClose={() => setQueueModalOpen(false)}
        onQueueUpdated={setQueueSnapshot}
      />

      <UpdateModal
        open={updateModalOpen}
        currentVersion={health?.app_version ?? ""}
        config={config}
        initialCheck={updateCheck}
        onClose={() => setUpdateModalOpen(false)}
        onCheckUpdated={(res) => setUpdateCheck(res)}
        onConfigUpdated={(next) => setConfig(sanitizeBridgeConfig(next))}
      />
    </div>
  );
}
