import { useEffect, useState } from "react";
import { open } from "@tauri-apps/plugin-dialog";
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
} from "lucide-react";
import type { TaskItem } from "../types";
import { resolveTaskStatusMeta, taskDisplayTitle } from "../types";

interface TaskSidebarProps {
  tasks: TaskItem[];
  selectedSourcePath: string | null;
  busyPaths: Record<string, string>;
  onSelect: (sourcePath: string) => void;
  onAddPaths: (paths: string[]) => void;
  onAnalyze: (task: TaskItem) => void;
  onBuild: (task: TaskItem, repairMode: "rebuild_3d" | "reannotate_2d") => void;
  onQA: (task: TaskItem) => void;
  onReveal: (path: string) => void;
  onRemove: (sourcePath: string) => void;
}

export function TaskSidebar({
  tasks,
  selectedSourcePath,
  busyPaths,
  onSelect,
  onAddPaths,
  onAnalyze,
  onBuild,
  onQA,
  onReveal,
  onRemove,
}: TaskSidebarProps) {
  const [dragActive, setDragActive] = useState(false);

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

  const handleOpenFiles = async () => {
    const selected = await open({
      multiple: true,
      directory: false,
      title: "导入蓝图文件",
      filters: [
        {
          name: "图纸文件",
          extensions: ["pdf", "png", "jpg", "jpeg", "bmp", "tif", "tiff", "webp", "dwg", "dxf"],
        },
      ],
    });
    if (!selected) return;
    const paths = Array.isArray(selected) ? selected : [selected];
    if (paths.length > 0) onAddPaths(paths);
  };

  const handleOpenFolder = async () => {
    const selected = await open({
      multiple: false,
      directory: true,
      title: "导入图纸文件夹",
    });
    if (!selected) return;
    const paths = Array.isArray(selected) ? selected : [selected];
    if (paths.length > 0) onAddPaths(paths);
  };

  return (
    <aside className={`sidebar ${dragActive ? "sidebar-drag-active" : ""}`}>
      <div className="sidebar-header">
        <div className="sidebar-title-row">
          <span className="section-label">图纸队列</span>
          <span className="count-pill">{tasks.length}</span>
        </div>
        <div className="sidebar-actions">
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => void handleOpenFiles()}
            title="添加蓝图文件"
          >
            <FilePlus2 size={14} />
            <span>文件</span>
          </button>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => void handleOpenFolder()}
            title="添加图纸目录"
          >
            <FolderPlus size={14} />
            <span>文件夹</span>
          </button>
        </div>
      </div>

      <div className="task-list">
        {tasks.length === 0 ? (
          <div className="empty-dropzone">
            <FilePlus2 size={28} className="empty-icon" />
            <div className="empty-title">拖入图纸或文件夹</div>
            <div className="empty-subtitle">支持 PDF、PNG、JPG、DWG、DXF</div>
          </div>
        ) : (
          tasks.map((task) => {
            const selected = task.source_path === selectedSourcePath;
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
                  <div className="task-title" title={task.source_path}>
                    {taskDisplayTitle(task)}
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
    </aside>
  );
}
