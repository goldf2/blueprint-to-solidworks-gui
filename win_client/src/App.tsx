import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Server,
  Laptop,
  Cloud,
  Settings,
  Terminal,
  Square,
  ChevronDown,
  ChevronUp,
  Image as ImageIcon,
  Box,
  FileText,
  Columns2,
  ArrowUpCircle,
} from "lucide-react";
import {
  bridgeApi,
  getBridgeStatus,
  parseBridgeError,
  revealInExplorer,
} from "./api";
import {
  DEFAULT_BRIDGE_CONFIG,
  isTerminalJobStatus,
  resolveTopNodePill,
  sanitizeBridgeConfig,
  taskEffectiveBlueprintPath,
  type BridgeConfig,
  type BridgeStatus,
  type CloudNode,
  type CloudStatusResponse,
  type LocalHealth,
  type LocalSWTestResponse,
  type RemoteProbeResponse,
  type RepairMode,
  type TaskItem,
  type UpdateCheckResponse,
  type ViewportTab,
} from "./types";
import { TaskSidebar } from "./components/TaskSidebar";
import { BlueprintViewport } from "./components/BlueprintViewport";
import { STLViewport } from "./components/STLViewport";
import { DrawingPDFViewport } from "./components/DrawingPDFViewport";
import { InspectorPanel } from "./components/InspectorPanel";
import { NodeModal } from "./components/NodeModal";
import { SettingsModal } from "./components/SettingsModal";
import { UpdateModal } from "./components/UpdateModal";

const MAX_CONSECUTIVE_POLL_ERRORS = 6;
const POLL_INTERVAL_MS = 700;
const MAX_LOG_LINES = 500;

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
  const [viewportTab, setViewportTab] = useState<ViewportTab>("blueprint");

  const [nodeModalOpen, setNodeModalOpen] = useState(false);
  const [settingsModalOpen, setSettingsModalOpen] = useState(false);
  const [updateModalOpen, setUpdateModalOpen] = useState(false);
  const [updateCheck, setUpdateCheck] = useState<UpdateCheckResponse | null>(null);
  const [logOpen, setLogOpen] = useState(false);
  const [logs, setLogs] = useState<string[]>([]);
  const [toast, setToast] = useState<string>("");
  const [rotating, setRotating] = useState(false);

  const [activeJobs, setActiveJobs] = useState<Record<string, ActiveJob>>({});
  const pollTimersRef = useRef<Map<string, number>>(new Map());
  const autoCheckTimerRef = useRef<number | null>(null);
  const mountedRef = useRef(true);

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
  }, [appendLog, showToast]);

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
            appendLog(`[job:${current.kind}] 停止轮询 (HTTP ${parsed.statusCode}): ${parsed.message}`);
            showToast(`任务轮询终止 (HTTP ${parsed.statusCode}): ${parsed.message}`);
            stopJobPolling(current.jobId);
            return;
          }
          const nextErrors = current.consecutiveErrors + 1;
          if (nextErrors >= MAX_CONSECUTIVE_POLL_ERRORS) {
            appendLog(`[job:${current.kind}] 连续 ${nextErrors} 次轮询失败，已停止: ${parsed.message}`);
            showToast(`任务轮询异常停止: ${parsed.message}`);
            stopJobPolling(current.jobId);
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
    [appendLog, showToast, stopJobPolling, upsertTask]
  );

  const registerJob = useCallback(
    (jobId: string, kind: string, sourcePath: string) => {
      const job: ActiveJob = {
        jobId,
        kind,
        sourcePath,
        offset: 0,
        consecutiveErrors: 0,
      };
      setActiveJobs((prev) => ({ ...prev, [jobId]: job }));
      setLogOpen(true);
      appendLog(`[job:${kind}] 已提交 ${jobId}`);
      schedulePoll(job);
    },
    [appendLog, schedulePoll]
  );

  const handleAddPaths = useCallback(
    async (paths: string[]) => {
      try {
        const res = await bridgeApi.scanWorkspace(paths, true);
        if (res.tasks.length === 0) {
          showToast("未发现可导入的蓝图文件");
          return;
        }
        setTasks((prev) => {
          const map = new Map(prev.map((t) => [t.source_path, t]));
          for (const task of res.tasks) {
            map.set(task.source_path, task);
          }
          return Array.from(map.values());
        });
        setSelectedSourcePath((curr) => curr ?? res.tasks[0].source_path);
        appendLog(`[scan] 已导入/刷新 ${res.tasks.length} 个图纸任务`);
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        appendLog(`[scan] 失败: ${msg}`);
        showToast(`导入失败: ${msg}`);
      }
    },
    [appendLog, showToast]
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
      revealInExplorer(filePath).catch((err) => {
        const msg = err instanceof Error ? err.message : String(err);
        showToast(`无法打开路径: ${msg}`);
      });
    },
    [showToast]
  );

  const handleRemove = useCallback((sourcePath: string) => {
    setTasks((prev) => prev.filter((t) => t.source_path !== sourcePath));
    setSelectedSourcePath((curr) => (curr === sourcePath ? null : curr));
  }, []);

  const handleCancelAllJobs = useCallback(async () => {
    const jobs = Object.values(activeJobs);
    await Promise.all(
      jobs.map(async (job) => {
        try {
          await bridgeApi.cancelJob(job.jobId);
          appendLog(`[job:${job.kind}] 已发送取消请求 ${job.jobId}`);
        } catch (err) {
          appendLog(`[cancel] ${job.jobId} 失败: ${err instanceof Error ? err.message : String(err)}`);
        }
      })
    );
  }, [activeJobs, appendLog]);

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

  const activeJobCount = Object.keys(activeJobs).length;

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

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="topbar-left">
          <div className="brand-title">SW Studio</div>
          <div className="brand-sub">
            {health?.app_version ? `v${health.app_version}` : bridgeStatus?.running ? "桥接已就绪" : "桥接未连接"}
          </div>
        </div>

        <div className="segmented-control" role="tablist" aria-label="视口切换">
          <button
            type="button"
            className={`seg-btn ${viewportTab === "blueprint" ? "seg-btn-active" : ""}`}
            onClick={() => setViewportTab("blueprint")}
          >
            <ImageIcon size={14} />
            <span>原蓝图</span>
          </button>
          <button
            type="button"
            className={`seg-btn ${viewportTab === "3d" ? "seg-btn-active" : ""}`}
            onClick={() => setViewportTab("3d")}
          >
            <Box size={14} />
            <span>3D 预览</span>
          </button>
          <button
            type="button"
            className={`seg-btn ${viewportTab === "2d" ? "seg-btn-active" : ""}`}
            onClick={() => setViewportTab("2d")}
          >
            <FileText size={14} />
            <span>2D 工程图</span>
          </button>
          <button
            type="button"
            className={`seg-btn ${viewportTab === "split" ? "seg-btn-active" : ""}`}
            onClick={() => setViewportTab("split")}
          >
            <Columns2 size={14} />
            <span>分屏对照</span>
          </button>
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

      <main className="workspace">
        <TaskSidebar
          tasks={tasks}
          selectedSourcePath={selectedSourcePath}
          busyPaths={busyPaths}
          onSelect={setSelectedSourcePath}
          onAddPaths={(paths) => void handleAddPaths(paths)}
          onAnalyze={(t) => void handleAnalyze(t, "")}
          onBuild={(t, mode) => void handleBuild(t, mode)}
          onQA={(t) => void handleQA(t)}
          onReveal={handleReveal}
          onRemove={handleRemove}
        />

        <section className="center-pane">
          {viewportTab === "blueprint" ? (
            <BlueprintViewport
              imagePath={selectedTask ? taskEffectiveBlueprintPath(selectedTask) : ""}
              rotationDeg={selectedTask?.rotation_deg ?? 0}
              updatedToken={selectedTask?.updated_at ?? ""}
              onRotate={() => void handleRotate()}
              rotating={rotating}
            />
          ) : null}

          {viewportTab === "3d" ? (
            <STLViewport
              stlPath={selectedTask?.stl_preview_path ?? ""}
              fallbackImagePath={selectedTask?.preview_3d_path ?? ""}
            />
          ) : null}

          {viewportTab === "2d" ? (
            <DrawingPDFViewport
              pdfPath={selectedTask?.pdf_path ?? ""}
              fallbackImagePath={selectedTask?.preview_drw_path ?? ""}
            />
          ) : null}

          {viewportTab === "split" ? (
            <div className="split-grid">
              <BlueprintViewport
                imagePath={selectedTask ? taskEffectiveBlueprintPath(selectedTask) : ""}
                rotationDeg={selectedTask?.rotation_deg ?? 0}
                updatedToken={selectedTask?.updated_at ?? ""}
                onRotate={() => void handleRotate()}
                rotating={rotating}
              />
              <STLViewport
                stlPath={selectedTask?.stl_preview_path ?? ""}
                fallbackImagePath={selectedTask?.preview_3d_path ?? ""}
              />
            </div>
          ) : null}
        </section>

        <InspectorPanel
          task={selectedTask}
          busyKind={selectedTask ? busyPaths[selectedTask.source_path] ?? null : null}
          onSaveSpec={handleSaveSpec}
          onAnalyzeWithFeedback={(t, fb) => void handleAnalyze(t, fb)}
          onBuild={(t, mode) => void handleBuild(t, mode)}
          onQA={(t) => void handleQA(t)}
          onReveal={handleReveal}
        />
      </main>

      <footer className={`log-drawer ${logOpen ? "log-drawer-open" : ""}`}>
        <div className="log-header" onClick={() => setLogOpen((v) => !v)}>
          <div className="log-header-left">
            <Terminal size={13} />
            <span>运行日志</span>
            {activeJobCount > 0 ? (
              <span className="count-pill pill-active">运行中 {activeJobCount}</span>
            ) : null}
          </div>
          <div className="log-header-right" onClick={(e) => e.stopPropagation()}>
            {activeJobCount > 0 ? (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => void handleCancelAllJobs()}
              >
                <Square size={11} />
                <span>停止任务</span>
              </button>
            ) : null}
            <button
              type="button"
              className="icon-btn"
              onClick={() => setLogOpen((v) => !v)}
              title={logOpen ? "收起日志" : "展开日志"}
            >
              {logOpen ? <ChevronDown size={14} /> : <ChevronUp size={14} />}
            </button>
          </div>
        </div>
        {logOpen ? (
          <pre className="log-content">
            {logs.length > 0 ? logs.join("\n") : "暂无日志输出"}
          </pre>
        ) : null}
      </footer>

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
