import { useEffect, useRef, useState } from "react";
import { Check } from "lucide-react";
import type {
  LogDockSide,
  PanelDockMode,
  PanelId,
  ViewportTab,
  WorkspacePanelsState,
} from "../types";

type MenuKey = "file" | "task" | "view" | "window" | "settings" | "help";

interface MenuItemSpec {
  id: string;
  label: string;
  checked?: boolean;
  disabled?: boolean;
  danger?: boolean;
  dividerBefore?: boolean;
  onSelect: () => void;
}

interface MenuBarProps {
  viewportTab: ViewportTab;
  panels: WorkspacePanelsState;
  queuePaused: boolean;
  hasActiveJobs: boolean;
  hasTasks: boolean;
  hasOutputDir: boolean;
  hasLogDir: boolean;
  cloudLoggedIn: boolean;
  onImportFiles: () => void;
  onImportFolder: () => void;
  onRefreshWorkspace: () => void;
  onOpenOutputDir: () => void;
  onOpenLogDir: () => void;
  onQuit: () => void;
  onBatchAnalyze: () => void;
  onBatchBuild: () => void;
  onBatchPipeline: () => void;
  onBatchQA: () => void;
  onOpenQueueModal: () => void;
  onToggleQueuePause: () => void;
  onStopAllJobs: () => void;
  onViewportTabChange: (tab: ViewportTab) => void;
  onSetPanelMode: (panelId: PanelId, mode: PanelDockMode) => void;
  onSetLogDockSide: (side: LogDockSide) => void;
  onApplyPreset: (preset: "default" | "focus" | "reset") => void;
  onOpenNodeModal: () => void;
  onOpenSettingsModal: () => void;
  onLogoutCloud: () => void;
  onOpenUpdateModal: () => void;
  onShowAbout: () => void;
}

const MENU_ORDER: readonly { key: MenuKey; label: string }[] = [
  { key: "file", label: "文件" },
  { key: "task", label: "任务" },
  { key: "view", label: "视图" },
  { key: "window", label: "窗口" },
  { key: "settings", label: "设置" },
  { key: "help", label: "帮助" },
];

export function MenuBar({
  viewportTab,
  panels,
  queuePaused,
  hasActiveJobs,
  hasTasks,
  hasOutputDir,
  hasLogDir,
  cloudLoggedIn,
  onImportFiles,
  onImportFolder,
  onRefreshWorkspace,
  onOpenOutputDir,
  onOpenLogDir,
  onQuit,
  onBatchAnalyze,
  onBatchBuild,
  onBatchPipeline,
  onBatchQA,
  onOpenQueueModal,
  onToggleQueuePause,
  onStopAllJobs,
  onViewportTabChange,
  onSetPanelMode,
  onSetLogDockSide,
  onApplyPreset,
  onOpenNodeModal,
  onOpenSettingsModal,
  onLogoutCloud,
  onOpenUpdateModal,
  onShowAbout,
}: MenuBarProps) {
  const [openMenu, setOpenMenu] = useState<MenuKey | null>(null);
  const rootRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!openMenu) return undefined;
    const handleMouseDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) {
        setOpenMenu(null);
      }
    };
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpenMenu(null);
      }
    };
    window.addEventListener("mousedown", handleMouseDown);
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("mousedown", handleMouseDown);
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [openMenu]);

  const getItems = (key: MenuKey): MenuItemSpec[] => {
    switch (key) {
      case "file":
        return [
          { id: "import-files", label: "导入图纸文件...", onSelect: onImportFiles },
          { id: "import-folder", label: "导入图纸文件夹...", onSelect: onImportFolder },
          {
            id: "refresh-workspace",
            label: "刷新当前工作区",
            disabled: !hasTasks,
            dividerBefore: true,
            onSelect: onRefreshWorkspace,
          },
          {
            id: "open-output",
            label: "打开输出目录",
            disabled: !hasOutputDir,
            onSelect: onOpenOutputDir,
          },
          {
            id: "open-log",
            label: "打开日志目录",
            disabled: !hasLogDir,
            onSelect: onOpenLogDir,
          },
          {
            id: "quit",
            label: "退出",
            danger: true,
            dividerBefore: true,
            onSelect: onQuit,
          },
        ];
      case "task":
        return [
          {
            id: "batch-analyze",
            label: "批量识图",
            disabled: !hasTasks,
            onSelect: onBatchAnalyze,
          },
          {
            id: "batch-build",
            label: "批量建模",
            disabled: !hasTasks,
            onSelect: onBatchBuild,
          },
          {
            id: "batch-pipeline",
            label: "批量一键全流程",
            disabled: !hasTasks,
            onSelect: onBatchPipeline,
          },
          {
            id: "batch-qa",
            label: "批量质检",
            disabled: !hasTasks,
            onSelect: onBatchQA,
          },
          {
            id: "queue-modal",
            label: "队列管理...",
            dividerBefore: true,
            onSelect: onOpenQueueModal,
          },
          {
            id: "queue-pause-toggle",
            label: queuePaused ? "恢复队列" : "暂停队列",
            onSelect: onToggleQueuePause,
          },
          {
            id: "stop-all",
            label: "停止所有运行任务",
            danger: true,
            disabled: !hasActiveJobs,
            onSelect: onStopAllJobs,
          },
        ];
      case "view":
        return [
          {
            id: "vp-blueprint",
            label: "原蓝图",
            checked: viewportTab === "blueprint",
            onSelect: () => onViewportTabChange("blueprint"),
          },
          {
            id: "vp-3d",
            label: "3D 预览",
            checked: viewportTab === "3d",
            onSelect: () => onViewportTabChange("3d"),
          },
          {
            id: "vp-2d",
            label: "2D 工程图",
            checked: viewportTab === "2d",
            onSelect: () => onViewportTabChange("2d"),
          },
          {
            id: "vp-split",
            label: "左右分屏 (蓝图+3D)",
            checked: viewportTab === "split",
            dividerBefore: true,
            onSelect: () => onViewportTabChange("split"),
          },
          {
            id: "vp-split-v",
            label: "上下分屏 (蓝图+3D)",
            checked: viewportTab === "split-v",
            onSelect: () => onViewportTabChange("split-v"),
          },
          {
            id: "vp-split-2d",
            label: "双图对照 (蓝图+2D)",
            checked: viewportTab === "split-2d",
            onSelect: () => onViewportTabChange("split-2d"),
          },
          {
            id: "vp-triple",
            label: "三窗联动 (蓝图+3D+2D)",
            checked: viewportTab === "triple",
            onSelect: () => onViewportTabChange("triple"),
          },
        ];
      case "window":
        return [
          {
            id: "win-tasks-dock",
            label: "图纸队列: 停靠显示",
            checked: panels.tasks.mode === "docked",
            onSelect: () => onSetPanelMode("tasks", "docked"),
          },
          {
            id: "win-tasks-collapse",
            label: "图纸队列: 收起",
            checked: panels.tasks.mode === "collapsed",
            onSelect: () => onSetPanelMode("tasks", "collapsed"),
          },
          {
            id: "win-tasks-float",
            label: "图纸队列: 独立浮动",
            checked: panels.tasks.mode === "floating",
            onSelect: () => onSetPanelMode("tasks", "floating"),
          },
          {
            id: "win-inspector-dock",
            label: "属性与质检: 停靠显示",
            checked: panels.inspector.mode === "docked",
            dividerBefore: true,
            onSelect: () => onSetPanelMode("inspector", "docked"),
          },
          {
            id: "win-inspector-collapse",
            label: "属性与质检: 收起",
            checked: panels.inspector.mode === "collapsed",
            onSelect: () => onSetPanelMode("inspector", "collapsed"),
          },
          {
            id: "win-inspector-float",
            label: "属性与质检: 独立浮动",
            checked: panels.inspector.mode === "floating",
            onSelect: () => onSetPanelMode("inspector", "floating"),
          },
          {
            id: "win-logs-dock",
            label: "运行日志: 停靠显示",
            checked: panels.logs.mode === "docked",
            dividerBefore: true,
            onSelect: () => onSetPanelMode("logs", "docked"),
          },
          {
            id: "win-logs-collapse",
            label: "运行日志: 收起",
            checked: panels.logs.mode === "collapsed",
            onSelect: () => onSetPanelMode("logs", "collapsed"),
          },
          {
            id: "win-logs-float",
            label: "运行日志: 独立浮动",
            checked: panels.logs.mode === "floating",
            onSelect: () => onSetPanelMode("logs", "floating"),
          },
          {
            id: "log-pos-bottom",
            label: "日志位置: 主视口底部",
            checked: panels.logs.mode !== "floating" && panels.logs.dockSide === "bottom",
            dividerBefore: true,
            onSelect: () => {
              onSetLogDockSide("bottom");
              if (panels.logs.mode === "floating") onSetPanelMode("logs", "docked");
            },
          },
          {
            id: "log-pos-right",
            label: "日志位置: 右侧栏",
            checked: panels.logs.mode !== "floating" && panels.logs.dockSide === "right",
            onSelect: () => {
              onSetLogDockSide("right");
              if (panels.logs.mode === "floating") onSetPanelMode("logs", "docked");
            },
          },
          {
            id: "preset-default",
            label: "工作区预设: 默认工作区",
            dividerBefore: true,
            onSelect: () => onApplyPreset("default"),
          },
          {
            id: "preset-focus",
            label: "工作区预设: 专注看图模式",
            onSelect: () => onApplyPreset("focus"),
          },
          {
            id: "preset-reset",
            label: "工作区预设: 重置面板布局",
            onSelect: () => onApplyPreset("reset"),
          },
        ];
      case "settings":
        return [
          {
            id: "settings-node",
            label: "SolidWorks 建模节点...",
            onSelect: onOpenNodeModal,
          },
          {
            id: "settings-app",
            label: "工作台与 AI 设置...",
            onSelect: onOpenSettingsModal,
          },
          ...(cloudLoggedIn
            ? [
                {
                  id: "cloud-manage",
                  label: "云端账号管理...",
                  dividerBefore: true,
                  onSelect: onOpenNodeModal,
                },
                {
                  id: "cloud-logout",
                  label: "退出云端登录",
                  danger: true,
                  onSelect: onLogoutCloud,
                },
              ]
            : [
                {
                  id: "cloud-login",
                  label: "登录云端账号...",
                  dividerBefore: true,
                  onSelect: onOpenNodeModal,
                },
              ]),
        ];
      case "help":
        return [
          {
            id: "check-update",
            label: "检查软件更新...",
            onSelect: onOpenUpdateModal,
          },
          {
            id: "about",
            label: "关于 SW Studio",
            dividerBefore: true,
            onSelect: onShowAbout,
          },
        ];
    }
  };

  return (
    <div className="menubar" ref={rootRef} role="menubar" aria-label="主菜单">
      {MENU_ORDER.map((menu) => {
        const isOpen = openMenu === menu.key;
        const items = isOpen ? getItems(menu.key) : [];
        return (
          <div className="menubar-group" key={menu.key}>
            <button
              type="button"
              className={`menubar-trigger ${isOpen ? "menubar-trigger-open" : ""}`}
              onClick={() => setOpenMenu((curr) => (curr === menu.key ? null : menu.key))}
              onMouseEnter={() => {
                if (openMenu !== null && openMenu !== menu.key) {
                  setOpenMenu(menu.key);
                }
              }}
              aria-expanded={isOpen}
              aria-haspopup="menu"
            >
              {menu.label}
            </button>
            {isOpen ? (
              <div className="menubar-dropdown" role="menu">
                {items.map((item) => (
                  <div key={item.id}>
                    {item.dividerBefore ? <div className="menubar-divider" /> : null}
                    <button
                      type="button"
                      role="menuitem"
                      className={`menubar-item ${item.danger ? "menubar-item-danger" : ""}`}
                      disabled={item.disabled}
                      onClick={() => {
                        setOpenMenu(null);
                        item.onSelect();
                      }}
                    >
                      <span className="menubar-check">
                        {item.checked ? <Check size={12} /> : null}
                      </span>
                      <span className="menubar-item-label">{item.label}</span>
                    </button>
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}
