import { useEffect, useMemo, useState } from "react";
import { getCurrentWebview } from "@tauri-apps/api/webview";
import {
  FilePlus2,
  FolderPlus,
  ScanSearch,
  Box,
  FilePenLine,
  ShieldCheck,
  FolderOpen,
  Trash2,
  AlertTriangle,
  FileX2,
  RefreshCw,
  Search,
  Play,
} from "lucide-react";
import type { BatchAction, TaskItem } from "../types";
import { resolveTaskStatusMeta, taskDisplayTitle } from "../types";

type StatusFilter = "all" | "pending" | "analyzed" | "done" | "error";

interface TaskSidebarProps {
  tasks: TaskItem[];
  selectedSourcePath: string | null;
  busyPaths: Record<string, string>;
  recentInputDirs: string[];
  activeInputDir: string;
  onSelect: (sourcePath: string) => void;
  onOpenFiles: () => void;
  onOpenFolder: () => void;
  onRefreshWorkspace: () => void;
  onSelectRecentDir: (dir: string) => void;
  onAddPaths: (paths: string[]) => void;
  onAnalyze: (task: TaskItem) => void;
  onBuild: (task: TaskItem, repairMode: "rebuild_3d" | "reannotate_2d") => void;
  onQA: (task: TaskItem) => void;
  onReveal: (path: string) => void;
  onRemove: (sourcePath: string) => void;
  onBatchAction: (sourcePaths: string[], action: BatchAction) => void;
  onBatchRemove: (sourcePaths: string[]) => void;
}

function matchesStatusFilter(task: TaskItem, filter: StatusFilter): boolean {
  if (filter === "all") return true;
  const meta = resolveTaskStatusMeta(task);
  switch (filter) {
    case "pending":
      return meta.className === "badge-pending";
    case "analyzed":
      return meta.className === "badge-analyzed";
    case "done":
      return meta.className === "badge-done" || meta.className === "badge-qa-pass";
    case "error":
      return (
        meta.className === "badge-error" ||
        meta.className === "badge-qa-fail" ||
        task.freshness === "missing_source"
      );
  }
}

function shortenPathLabel(fullPath: string): string {
  const normalized = fullPath.replace(/\\/g, "/").replace(/\/+$/, "");
  if (!normalized) return "";
  const parts = normalized.split("/");
  if (parts.length <= 2) return normalized;
  return `${parts[parts.length - 2]}/${parts[parts.length - 1]}`;
}

export function TaskSidebar({
  tasks,
  selectedSourcePath,
  busyPaths,
  recentInputDirs,
  activeInputDir,
  onSelect,
  onOpenFiles,
  onOpenFolder,
  onRefreshWorkspace,
  onSelectRecentDir,
  onAddPaths,
  onAnalyze,
  onBuild,
  onQA,
  onReveal,
  onRemove,
  onBatchAction,
  onBatchRemove,
}: TaskSidebarProps) {
  const [dragActive, setDragActive] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [checkedPaths, setCheckedPaths] = useState<Set<string>>(new Set());

  useEffect(() => {
    setCheckedPaths((prev) => {
      if (prev.size === 0) return prev;
      const valid = new Set(tasks.map((t) => t.source_path));
      let changed = false;
      const next = new Set<string>();
      for (const p of prev) {
        if (valid.has(p)) {
          next.add(p);
        } else {
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [tasks]);

  useEffect(() => {
    let unlisten: (() => void) | null = null;
    let cancelled = false;
    getCurrentWebview()
      .onDragDropEvent((event) => {
        if (event.payload.type === "over" || event.payload.type === "enter") {
          setDragActive(true);
        } else if (event.payload.type === "leave") {
          setDragActive(false);
        } else if (event.payload.type === "drop") {
          setDragActive(false);
          if (event.payload.paths.length > 0) {
            onAddPaths(event.payload.paths);
          }
        }
      })
      .then((fn) => {
        if (cancelled) {
          fn();
        } else {
          unlisten = fn;
        }
      })
      .catch(() => {
        // Running outside a native webview drag-drop context (e.g. dev browser).
      });
    return () => {
      cancelled = true;
      if (unlisten) unlisten();
    };
  }, [onAddPaths]);

  const filteredTasks = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return tasks.filter((task) => {
      if (!matchesStatusFilter(task, statusFilter)) return false;
      if (!q) return true;
      return (
        task.filename.toLowerCase().includes(q) ||
        task.part_name.toLowerCase().includes(q) ||
        task.drawing_number.toLowerCase().includes(q) ||
        task.source_path.toLowerCase().includes(q)
      );
    });
  }, [tasks, searchQuery, statusFilter]);

  const checkedList = useMemo(
    () => tasks.filter((t) => checkedPaths.has(t.source_path)).map((t) => t.source_path),
    [tasks, checkedPaths]
  );

  const batchTargets = useMemo(() => {
    if (checkedList.length > 0) return checkedList;
    return filteredTasks.map((t) => t.source_path);
  }, [checkedList, filteredTasks]);

  const toggleChecked = (sourcePath: string) => {
    setCheckedPaths((prev) => {
      const next = new Set(prev);
      if (next.has(sourcePath)) {
        next.delete(sourcePath);
      } else {
        next.add(sourcePath);
      }
      return next;
    });
  };

  const handleSelectAllFiltered = () => {
    setCheckedPaths((prev) => {
      const next = new Set(prev);
      for (const task of filteredTasks) {
        next.add(task.source_path);
      }
      return next;
    });
  };

  const handleClearChecked = () => {
    setCheckedPaths(new Set());
  };

  return (
    <div className={`sidebar ${dragActive ? "sidebar-drag-active" : ""}`}>
      <div className="sidebar-header">
        <div className="sidebar-actions">
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={onOpenFiles}
            title="导入蓝图文件"
          >
            <FilePlus2 size={13} />
            <span>文件</span>
          </button>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={onOpenFolder}
            title="导入图纸文件夹"
          >
            <FolderPlus size={13} />
            <span>文件夹</span>
          </button>
        </div>

        <div className="workspace-dir-bar">
          <span
            className="workspace-dir-summary"
            title={activeInputDir || "当前尚未绑定输入目录"}
          >
            {activeInputDir ? shortenPathLabel(activeInputDir) : "未选择目录"}
          </span>
          <button
            type="button"
            className="icon-btn"
            onClick={onRefreshWorkspace}
            disabled={tasks.length === 0 && !activeInputDir}
            title="刷新当前工作区"
          >
            <RefreshCw size={12} />
          </button>
        </div>

        {recentInputDirs.length > 0 ? (
          <select
            className="text-input sidebar-recent-select"
            value=""
            onChange={(e) => {
              const val = e.target.value;
              if (val) onSelectRecentDir(val);
            }}
            aria-label="最近目录"
          >
            <option value="">最近目录...</option>
            {recentInputDirs.map((dir) => (
              <option key={dir} value={dir} title={dir}>
                {shortenPathLabel(dir)}
              </option>
            ))}
          </select>
        ) : null}

        <div className="sidebar-search-wrap">
          <Search size={12} className="sidebar-search-icon" />
          <input
            type="text"
            className="text-input sidebar-search-input"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            placeholder="搜索图号 / 名称 / 文件名"
          />
        </div>

        <div className="filter-pill-row">
          {(
            [
              ["all", "全部"],
              ["pending", "待识图"],
              ["analyzed", "已识图"],
              ["done", "已完成"],
              ["error", "异常"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              className={`filter-pill ${statusFilter === key ? "filter-pill-active" : ""}`}
              onClick={() => setStatusFilter(key)}
            >
              {label}
            </button>
          ))}
        </div>

        <div className="sidebar-select-row">
          <span className="sidebar-select-hint">
            {checkedList.length > 0
              ? `已勾选 ${checkedList.length} 项`
              : `筛选 ${filteredTasks.length} / ${tasks.length} 项`}
          </span>
          <div className="sidebar-select-btns">
            <button
              type="button"
              className="link-btn"
              disabled={filteredTasks.length === 0}
              onClick={handleSelectAllFiltered}
            >
              全选
            </button>
            <button
              type="button"
              className="link-btn"
              disabled={checkedList.length === 0}
              onClick={handleClearChecked}
            >
              清空
            </button>
          </div>
        </div>

        <div className="sidebar-batch-bar">
          <button
            type="button"
            className="btn btn-secondary btn-xs"
            disabled={batchTargets.length === 0}
            onClick={() => onBatchAction(batchTargets, "analyze")}
            title={checkedList.length > 0 ? "对已勾选图纸批量识图" : "对当前筛选图纸批量识图"}
          >
            <ScanSearch size={11} />
            <span>识图</span>
          </button>
          <button
            type="button"
            className="btn btn-secondary btn-xs"
            disabled={batchTargets.length === 0}
            onClick={() => onBatchAction(batchTargets, "build")}
            title={checkedList.length > 0 ? "对已勾选图纸批量建模" : "对当前筛选图纸批量建模"}
          >
            <Box size={11} />
            <span>建模</span>
          </button>
          <button
            type="button"
            className="btn btn-primary btn-xs"
            disabled={batchTargets.length === 0}
            onClick={() => onBatchAction(batchTargets, "pipeline")}
            title={checkedList.length > 0 ? "对已勾选图纸一键全流程" : "对当前筛选图纸一键全流程"}
          >
            <Play size={11} />
            <span>全流程</span>
          </button>
          <button
            type="button"
            className="btn btn-secondary btn-xs"
            disabled={batchTargets.length === 0}
            onClick={() => onBatchAction(batchTargets, "qa")}
            title={checkedList.length > 0 ? "对已勾选图纸批量质检" : "对当前筛选图纸批量质检"}
          >
            <ShieldCheck size={11} />
            <span>质检</span>
          </button>
          <button
            type="button"
            className="btn btn-secondary btn-xs btn-danger-ghost"
            disabled={batchTargets.length === 0}
            onClick={() => {
              onBatchRemove(batchTargets);
              setCheckedPaths(new Set());
            }}
            title={checkedList.length > 0 ? "移除已勾选图纸" : "移除当前筛选图纸"}
          >
            <Trash2 size={11} />
            <span>移除</span>
          </button>
        </div>
      </div>

      <div className="task-list">
        {tasks.length === 0 ? (
          <div className="empty-dropzone">
            <FilePlus2 size={28} className="empty-icon" />
            <div className="empty-title">拖入图纸或文件夹</div>
            <div className="empty-subtitle">支持 WMF、EMF、PDF、PNG、JPG、DWG、DXF、DWF</div>
          </div>
        ) : filteredTasks.length === 0 ? (
          <div className="empty-dropzone">
            <Search size={22} className="empty-icon" />
            <div className="empty-subtitle">没有匹配的图纸任务</div>
          </div>
        ) : (
          filteredTasks.map((task) => {
            const selected = task.source_path === selectedSourcePath;
            const checked = checkedPaths.has(task.source_path);
            const statusMeta = resolveTaskStatusMeta(task);
            const activeKind = busyPaths[task.source_path];
            const isStale = task.freshness === "stale_source_modified";
            const isMissing = task.freshness === "missing_source";
            const isBusy = Boolean(activeKind);

            return (
              <div
                key={task.source_path}
                className={`task-card ${selected ? "task-card-selected" : ""}`}
                onClick={() => onSelect(task.source_path)}
                role="button"
                tabIndex={0}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onSelect(task.source_path);
                  }
                }}
              >
                <div className="task-card-top">
                  <div className="task-title-check">
                    <input
                      type="checkbox"
                      className="task-checkbox"
                      checked={checked}
                      onClick={(e) => e.stopPropagation()}
                      onChange={() => toggleChecked(task.source_path)}
                      aria-label={`选择 ${taskDisplayTitle(task)}`}
                    />
                    <div className="task-title" title={task.source_path}>
                      {taskDisplayTitle(task)}
                    </div>
                  </div>
                  <span className={`status-badge ${statusMeta.className}`}>
                    {activeKind ? `${activeKind}...` : statusMeta.label}
                  </span>
                </div>

                <div className="task-meta-row">
                  <span className="task-sub" title={task.filename}>
                    {task.drawing_number || task.filename}
                  </span>
                  {task.qa_score !== null && task.qa_score !== undefined ? (
                    <span className="qa-chip">{task.qa_score} 分</span>
                  ) : null}
                </div>

                {isStale ? (
                  <div className="freshness-badge freshness-stale">
                    <AlertTriangle size={12} />
                    <span>源文件已变更</span>
                  </div>
                ) : null}
                {isMissing ? (
                  <div className="freshness-badge freshness-missing">
                    <FileX2 size={12} />
                    <span>源文件缺失</span>
                  </div>
                ) : null}

                <div
                  className="task-inline-actions"
                  onClick={(e) => e.stopPropagation()}
                >
                  <button
                    type="button"
                    className="icon-btn"
                    title="AI 识图"
                    disabled={isBusy || isMissing}
                    onClick={() => onAnalyze(task)}
                  >
                    <ScanSearch size={13} />
                  </button>
                  <button
                    type="button"
                    className="icon-btn"
                    title="建模"
                    disabled={isBusy || isMissing}
                    onClick={() => onBuild(task, "rebuild_3d")}
                  >
                    <Box size={13} />
                  </button>
                  <button
                    type="button"
                    className="icon-btn"
                    title="重出 2D"
                    disabled={isBusy || !task.part_path}
                    onClick={() => onBuild(task, "reannotate_2d")}
                  >
                    <FilePenLine size={13} />
                  </button>
                  <button
                    type="button"
                    className="icon-btn"
                    title="视觉质检"
                    disabled={isBusy || (!task.part_path && !task.preview_3d_path)}
                    onClick={() => onQA(task)}
                  >
                    <ShieldCheck size={13} />
                  </button>
                  <button
                    type="button"
                    className="icon-btn"
                    title="在文件夹中显示"
                    onClick={() => onReveal(task.output_dir || task.source_path)}
                  >
                    <FolderOpen size={13} />
                  </button>
                  <button
                    type="button"
                    className="icon-btn icon-btn-danger"
                    title="移除"
                    onClick={() => onRemove(task.source_path)}
                  >
                    <Trash2 size={13} />
                  </button>
                </div>
              </div>
            );
          })
        )}
      </div>
    </div>
  );
}
