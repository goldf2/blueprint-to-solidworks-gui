import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowDown,
  ArrowUp,
  ChevronsUp,
  Pause,
  Play,
  RefreshCw,
  Trash2,
  X,
} from "lucide-react";
import { bridgeApi } from "../api";
import type { QueueEntryItem, QueueSnapshotResponse, QueueSortMode } from "../types";

const QUEUE_POLL_INTERVAL_MS = 1200;

type StageFilter = "all" | "analyze" | "build" | "qa";

interface QueueModalProps {
  open: boolean;
  onClose: () => void;
  onQueueUpdated?: (snapshot: QueueSnapshotResponse) => void;
}

function stageLabel(kind: string): string {
  switch (kind) {
    case "analyze":
      return "识图";
    case "build":
      return "建模";
    case "qa":
      return "质检";
    default:
      return kind || "任务";
  }
}

export function QueueModal({ open, onClose, onQueueUpdated }: QueueModalProps) {
  const [snapshot, setSnapshot] = useState<QueueSnapshotResponse | null>(null);
  const [stageFilter, setStageFilter] = useState<StageFilter>("all");
  const [loading, setLoading] = useState(false);
  const [busyKey, setBusyKey] = useState<string>("");
  const [error, setError] = useState("");
  const mountedRef = useRef(true);
  const onQueueUpdatedRef = useRef(onQueueUpdated);
  onQueueUpdatedRef.current = onQueueUpdated;
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  const applySnapshot = useCallback((next: QueueSnapshotResponse) => {
    if (!mountedRef.current) return;
    setSnapshot(next);
    onQueueUpdatedRef.current?.(next);
  }, []);

  const fetchQueue = useCallback(
    async (showSpinner = false) => {
      if (showSpinner) setLoading(true);
      try {
        const res = await bridgeApi.getQueue();
        if (!mountedRef.current) return;
        setError("");
        applySnapshot(res);
      } catch (err) {
        if (!mountedRef.current) return;
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (mountedRef.current && showSpinner) {
          setLoading(false);
        }
      }
    },
    [applySnapshot]
  );

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    if (!open) return undefined;
    void fetchQueue(true);
    const timer = window.setInterval(() => {
      void fetchQueue(false);
    }, QUEUE_POLL_INTERVAL_MS);
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onCloseRef.current();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.clearInterval(timer);
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [open, fetchQueue]);

  const runAction = useCallback(
    async (key: string, action: () => Promise<QueueSnapshotResponse>) => {
      setBusyKey(key);
      setError("");
      try {
        const res = await action();
        applySnapshot(res);
      } catch (err) {
        if (!mountedRef.current) return;
        setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (mountedRef.current) setBusyKey("");
      }
    },
    [applySnapshot]
  );

  const filteredItems = useMemo<QueueEntryItem[]>(() => {
    const items = snapshot?.items ?? [];
    if (stageFilter === "all") return items;
    return items.filter((item) => item.kind === stageFilter);
  }, [snapshot, stageFilter]);

  if (!open) return null;

  const paused = Boolean(snapshot?.paused);
  const runningCount = snapshot?.counts.running ?? 0;
  const pendingCount = snapshot?.counts.pending ?? 0;
  const isBusy = busyKey !== "";

  const handleSort = (mode: QueueSortMode) => {
    void runAction(`sort:${mode}`, () => bridgeApi.sortQueue(mode));
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-card modal-queue" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div className="queue-header-title">
            <span className="modal-title">任务队列管理</span>
            <span className="count-pill pill-active">运行中 {runningCount}</span>
            <span className="count-pill">排队 {pendingCount}</span>
            {paused ? <span className="status-badge badge-qa-fail">已暂停</span> : null}
          </div>
          <button type="button" className="icon-btn" onClick={onClose} title="关闭">
            <X size={16} />
          </button>
        </div>

        <div className="queue-toolbar">
          <div className="queue-toolbar-left">
            <button
              type="button"
              className={`btn btn-sm ${paused ? "btn-primary" : "btn-secondary"}`}
              disabled={isBusy}
              onClick={() =>
                void runAction("pause-toggle", () =>
                  paused ? bridgeApi.resumeQueue() : bridgeApi.pauseQueue()
                )
              }
            >
              {paused ? <Play size={12} /> : <Pause size={12} />}
              <span>{paused ? "恢复队列" : "暂停队列"}</span>
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={isBusy || pendingCount < 2}
              onClick={() => handleSort("complexity_asc")}
            >
              简单优先排序
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={isBusy || pendingCount < 2}
              onClick={() => handleSort("filename")}
            >
              按文件名排序
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={isBusy || pendingCount === 0}
              onClick={() =>
                void runAction("clear", () =>
                  bridgeApi.clearQueue(stageFilter === "all" ? undefined : stageFilter)
                )
              }
            >
              <Trash2 size={12} />
              <span>清空等待</span>
            </button>
          </div>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            disabled={loading}
            onClick={() => void fetchQueue(true)}
          >
            <RefreshCw size={12} />
            <span>刷新</span>
          </button>
        </div>

        <div className="queue-filter-bar">
          {(
            [
              ["all", "全部"],
              ["analyze", "识图"],
              ["build", "建模"],
              ["qa", "质检"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              className={`filter-pill ${stageFilter === key ? "filter-pill-active" : ""}`}
              onClick={() => setStageFilter(key)}
            >
              {label}
            </button>
          ))}
        </div>

        <div className="modal-body queue-body">
          {error ? <div className="form-error">{error}</div> : null}
          {filteredItems.length === 0 ? (
            <div className="queue-empty">
              {loading ? "正在加载队列..." : "当前没有运行中或排队中的任务"}
            </div>
          ) : (
            <div className="queue-table-wrap">
              <table className="queue-table">
                <thead>
                  <tr>
                    <th>状态</th>
                    <th>阶段</th>
                    <th>图纸 / 零件</th>
                    <th>复杂度 / 模型</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredItems.map((item) => {
                    const isRunning = item.status === "running";
                    const rowKey = `${item.kind}:${item.task_id}:${item.job_id}`;
                    return (
                      <tr key={rowKey}>
                        <td>
                          <span
                            className={`status-badge ${isRunning ? "badge-running" : "badge-pending"}`}
                          >
                            {isRunning ? "运行中" : "排队中"}
                          </span>
                        </td>
                        <td>
                          <span className="queue-stage-tag">{stageLabel(item.kind)}</span>
                        </td>
                        <td>
                          <div className="queue-item-name" title={item.source_path}>
                            {item.part_name || item.filename || item.source_path}
                          </div>
                          <div className="queue-item-sub">
                            {item.drawing_number || item.filename}
                          </div>
                        </td>
                        <td>
                          <div className="queue-item-meta">
                            <span>评分 {Number.isFinite(item.complexity_score) ? item.complexity_score : "--"}</span>
                            {item.model_label ? (
                              <span className="queue-model-chip">{item.model_label}</span>
                            ) : null}
                          </div>
                        </td>
                        <td>
                          <div className="queue-row-actions">
                            {isRunning ? (
                              <button
                                type="button"
                                className="btn btn-secondary btn-sm"
                                disabled={isBusy}
                                onClick={() =>
                                  void runAction(`cancel:${rowKey}`, () =>
                                    bridgeApi.removeQueueItem(item.kind, item.task_id, item.job_id)
                                  )
                                }
                              >
                                <X size={12} />
                                <span>取消</span>
                              </button>
                            ) : (
                              <>
                                <button
                                  type="button"
                                  className="icon-btn"
                                  title="置顶"
                                  disabled={isBusy}
                                  onClick={() =>
                                    void runAction(`promote:${rowKey}`, () =>
                                      bridgeApi.promoteQueueItem(item.kind, item.task_id)
                                    )
                                  }
                                >
                                  <ChevronsUp size={13} />
                                </button>
                                <button
                                  type="button"
                                  className="icon-btn"
                                  title="上移"
                                  disabled={isBusy}
                                  onClick={() =>
                                    void runAction(`up:${rowKey}`, () =>
                                      bridgeApi.moveQueueItem(item.kind, item.task_id, -1)
                                    )
                                  }
                                >
                                  <ArrowUp size={13} />
                                </button>
                                <button
                                  type="button"
                                  className="icon-btn"
                                  title="下移"
                                  disabled={isBusy}
                                  onClick={() =>
                                    void runAction(`down:${rowKey}`, () =>
                                      bridgeApi.moveQueueItem(item.kind, item.task_id, 1)
                                    )
                                  }
                                >
                                  <ArrowDown size={13} />
                                </button>
                                <button
                                  type="button"
                                  className="icon-btn icon-btn-danger"
                                  title="移除"
                                  disabled={isBusy}
                                  onClick={() =>
                                    void runAction(`remove:${rowKey}`, () =>
                                      bridgeApi.removeQueueItem(item.kind, item.task_id, item.job_id)
                                    )
                                  }
                                >
                                  <Trash2 size={13} />
                                </button>
                              </>
                            )}
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>

        <div className="modal-footer">
          <button type="button" className="btn btn-secondary" onClick={onClose}>
            关闭
          </button>
        </div>
      </div>
    </div>
  );
}
