import { useCallback, useEffect, useRef, type PointerEvent as ReactPointerEvent, type ReactNode } from "react";
import {
  Maximize2,
  Minimize2,
  PanelBottom,
  PanelRight,
  Pin,
} from "lucide-react";
import type { LogDockSide, PanelDockMode, PanelFloatRect, PanelId } from "../types";

const MIN_FLOAT_WIDTH = 260;
const MIN_FLOAT_HEIGHT = 160;
const HEADER_VISIBLE_MARGIN_X = 120;
const HEADER_VISIBLE_MARGIN_Y = 36;

export function clampFloatRect(rect: PanelFloatRect): PanelFloatRect {
  const vw = typeof window !== "undefined" ? window.innerWidth : 1280;
  const vh = typeof window !== "undefined" ? window.innerHeight : 800;
  const maxW = Math.max(MIN_FLOAT_WIDTH, vw - 16);
  const maxH = Math.max(MIN_FLOAT_HEIGHT, vh - 36);
  const w = Math.max(MIN_FLOAT_WIDTH, Math.min(maxW, Math.round(rect.w)));
  const h = Math.max(MIN_FLOAT_HEIGHT, Math.min(maxH, Math.round(rect.h)));
  const maxX = Math.max(0, vw - Math.min(HEADER_VISIBLE_MARGIN_X, w));
  const maxY = Math.max(0, vh - HEADER_VISIBLE_MARGIN_Y);
  const x = Math.max(0, Math.min(maxX, Math.round(rect.x)));
  const y = Math.max(0, Math.min(maxY, Math.round(rect.y)));
  return { x, y, w, h };
}

interface DockablePanelProps {
  id: PanelId;
  title: string;
  icon: ReactNode;
  badge?: ReactNode;
  mode: PanelDockMode;
  dockSide: "left" | "right" | "bottom";
  dockSize: number;
  defaultDockSize: number;
  minDockSize: number;
  maxDockSize: number;
  dockResizeEdge?: "left" | "right" | "top";
  fillParentHeight?: boolean;
  fillParentWidth?: boolean;
  floatRect: PanelFloatRect;
  zIndex: number;
  headerActions?: ReactNode;
  collapsedLabel?: string;
  collapsedPreview?: ReactNode;
  onModeChange: (mode: PanelDockMode) => void;
  onDockSideChange?: (side: LogDockSide) => void;
  onDockSizeChange: (size: number) => void;
  onFloatRectChange: (rect: PanelFloatRect) => void;
  onFocus: () => void;
  children: ReactNode;
}

export function DockablePanel({
  id,
  title,
  icon,
  badge,
  mode,
  dockSide,
  dockSize,
  defaultDockSize,
  minDockSize,
  maxDockSize,
  dockResizeEdge,
  fillParentHeight = false,
  fillParentWidth = false,
  floatRect,
  zIndex,
  headerActions,
  collapsedLabel,
  collapsedPreview,
  onModeChange,
  onDockSideChange,
  onDockSizeChange,
  onFloatRectChange,
  onFocus,
  children,
}: DockablePanelProps) {
  const dragCleanupRef = useRef<(() => void) | null>(null);
  const floatRectRef = useRef<PanelFloatRect>(floatRect);
  floatRectRef.current = floatRect;
  const onFloatRectChangeRef = useRef(onFloatRectChange);
  onFloatRectChangeRef.current = onFloatRectChange;

  const stopActiveGesture = useCallback(() => {
    if (dragCleanupRef.current) {
      dragCleanupRef.current();
      dragCleanupRef.current = null;
    }
  }, []);

  useEffect(() => {
    return () => {
      stopActiveGesture();
    };
  }, [stopActiveGesture]);

  useEffect(() => {
    if (mode !== "floating") return undefined;
    const handleWindowResize = () => {
      const current = floatRectRef.current;
      const clamped = clampFloatRect(current);
      if (
        clamped.x !== current.x ||
        clamped.y !== current.y ||
        clamped.w !== current.w ||
        clamped.h !== current.h
      ) {
        onFloatRectChangeRef.current(clamped);
      }
    };
    window.addEventListener("resize", handleWindowResize);
    return () => {
      window.removeEventListener("resize", handleWindowResize);
    };
  }, [mode]);

  const effectiveResizeEdge: "left" | "right" | "top" =
    dockResizeEdge ?? (dockSide === "left" ? "right" : dockSide === "right" ? "left" : "top");

  const clampDockSize = useCallback(
    (value: number) => Math.max(minDockSize, Math.min(maxDockSize, Math.round(value))),
    [minDockSize, maxDockSize]
  );

  const handleDockResizeStart = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    stopActiveGesture();
    onFocus();

    const startX = e.clientX;
    const startY = e.clientY;
    const startSize = dockSize;

    const handleMove = (ev: PointerEvent) => {
      const dx = ev.clientX - startX;
      const dy = ev.clientY - startY;
      let next = startSize;
      if (effectiveResizeEdge === "right") {
        next = startSize + dx;
      } else if (effectiveResizeEdge === "left") {
        next = startSize - dx;
      } else {
        next = startSize - dy;
      }
      onDockSizeChange(clampDockSize(next));
    };

    const handleUp = () => {
      stopActiveGesture();
    };

    window.addEventListener("pointermove", handleMove);
    window.addEventListener("pointerup", handleUp);
    window.addEventListener("pointercancel", handleUp);
    dragCleanupRef.current = () => {
      window.removeEventListener("pointermove", handleMove);
      window.removeEventListener("pointerup", handleUp);
      window.removeEventListener("pointercancel", handleUp);
    };
  };

  const handleFloatDragStart = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (mode !== "floating" || e.button !== 0) return;
    const target = e.target as HTMLElement | null;
    if (target?.closest("button, input, select, textarea, a, [data-no-drag='true']")) {
      return;
    }
    e.preventDefault();
    stopActiveGesture();
    onFocus();

    const startX = e.clientX;
    const startY = e.clientY;
    const orig = floatRectRef.current;

    const handleMove = (ev: PointerEvent) => {
      const next = clampFloatRect({
        ...orig,
        x: orig.x + (ev.clientX - startX),
        y: orig.y + (ev.clientY - startY),
      });
      onFloatRectChangeRef.current(next);
    };

    const handleUp = () => {
      stopActiveGesture();
    };

    window.addEventListener("pointermove", handleMove);
    window.addEventListener("pointerup", handleUp);
    window.addEventListener("pointercancel", handleUp);
    dragCleanupRef.current = () => {
      window.removeEventListener("pointermove", handleMove);
      window.removeEventListener("pointerup", handleUp);
      window.removeEventListener("pointercancel", handleUp);
    };
  };

  const handleFloatResizeStart = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (mode !== "floating" || e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    stopActiveGesture();
    onFocus();

    const startX = e.clientX;
    const startY = e.clientY;
    const orig = floatRectRef.current;

    const handleMove = (ev: PointerEvent) => {
      const next = clampFloatRect({
        ...orig,
        w: orig.w + (ev.clientX - startX),
        h: orig.h + (ev.clientY - startY),
      });
      onFloatRectChangeRef.current(next);
    };

    const handleUp = () => {
      stopActiveGesture();
    };

    window.addEventListener("pointermove", handleMove);
    window.addEventListener("pointerup", handleUp);
    window.addEventListener("pointercancel", handleUp);
    dragCleanupRef.current = () => {
      window.removeEventListener("pointermove", handleMove);
      window.removeEventListener("pointerup", handleUp);
      window.removeEventListener("pointercancel", handleUp);
    };
  };

  if (mode === "collapsed") {
    const label = collapsedLabel || title;
    if (dockSide === "bottom") {
      return (
        <div
          className="dock-collapsed-bottom"
          data-panel-id={id}
          onPointerDown={onFocus}
        >
          <button
            type="button"
            className="dock-collapsed-bottom-toggle"
            onClick={() => onModeChange("docked")}
            title={`展开${title}`}
          >
            {icon}
            <span className="dock-collapsed-bottom-title">{label}</span>
            {badge}
          </button>
          {collapsedPreview ? (
            <div className="dock-collapsed-bottom-preview">{collapsedPreview}</div>
          ) : null}
          <div className="dock-collapsed-bottom-actions">
            {headerActions}
            <button
              type="button"
              className="dock-header-btn"
              onClick={() => onModeChange("floating")}
              title={`独立浮动${title}`}
            >
              <Maximize2 size={12} />
            </button>
            <button
              type="button"
              className="dock-header-btn"
              onClick={() => onModeChange("docked")}
              title={`展开${title}`}
            >
              <PanelBottom size={12} />
            </button>
          </div>
        </div>
      );
    }

    return (
      <div
        className={`dock-collapsed-rail dock-collapsed-${dockSide}`}
        data-panel-id={id}
        onPointerDown={onFocus}
      >
        <button
          type="button"
          className="dock-rail-btn"
          onClick={() => onModeChange("docked")}
          title={`展开${title}`}
        >
          <span className="dock-rail-icon">{icon}</span>
          {badge ? <span className="dock-rail-badge">{badge}</span> : null}
          <span className="dock-rail-label">{label}</span>
        </button>
        <button
          type="button"
          className="dock-header-btn dock-rail-float-btn"
          onClick={() => onModeChange("floating")}
          title={`独立浮动${title}`}
        >
          <Maximize2 size={11} />
        </button>
      </div>
    );
  }

  const clampedSize = clampDockSize(dockSize);
  const clampedFloat = clampFloatRect(floatRect);

  const panelStyle =
    mode === "floating"
      ? {
          left: `${clampedFloat.x}px`,
          top: `${clampedFloat.y}px`,
          width: `${clampedFloat.w}px`,
          height: `${clampedFloat.h}px`,
          zIndex,
        }
      : fillParentHeight
        ? {
            width: fillParentWidth ? "100%" : `${clampedSize}px`,
            flex: "1 1 auto",
          }
        : effectiveResizeEdge === "top"
          ? {
              height: `${clampedSize}px`,
              flex: `0 0 ${clampedSize}px`,
              width: fillParentWidth ? "100%" : undefined,
            }
          : {
              width: fillParentWidth ? "100%" : `${clampedSize}px`,
              flex: `0 0 ${clampedSize}px`,
            };

  const dockSideToggle = onDockSideChange ? (
    <button
      type="button"
      className="dock-header-btn"
      onClick={() => onDockSideChange(dockSide === "bottom" ? "right" : "bottom")}
      title={dockSide === "bottom" ? "停靠到右侧栏" : "停靠到主视口底部"}
    >
      {dockSide === "bottom" ? <PanelRight size={12} /> : <PanelBottom size={12} />}
    </button>
  ) : null;

  return (
    <div
      className={`dock-panel ${mode === "floating" ? "dock-panel-floating" : `dock-panel-docked dock-side-${dockSide}`}`}
      data-panel-id={id}
      style={panelStyle}
      onPointerDown={onFocus}
    >
      {mode === "docked" ? (
        <div
          className={`dock-resize-handle dock-resize-${effectiveResizeEdge}`}
          onPointerDown={handleDockResizeStart}
          onDoubleClick={() => onDockSizeChange(defaultDockSize)}
          title="拖动调整大小，双击恢复默认"
        />
      ) : null}

      <div
        className={`dock-panel-header ${mode === "floating" ? "dock-panel-header-draggable" : ""}`}
        onPointerDown={handleFloatDragStart}
      >
        <div className="dock-panel-header-left">
          <span className="dock-panel-icon">{icon}</span>
          <span className="dock-panel-title">{title}</span>
          {badge}
        </div>
        <div className="dock-panel-header-right" data-no-drag="true">
          {headerActions}
          {dockSideToggle}
          {mode === "floating" ? (
            <button
              type="button"
              className="dock-header-btn"
              onClick={() => onModeChange("docked")}
              title="吸附停靠"
            >
              <Pin size={12} />
            </button>
          ) : (
            <button
              type="button"
              className="dock-header-btn"
              onClick={() => onModeChange("floating")}
              title="弹出为浮动窗口"
            >
              <Maximize2 size={12} />
            </button>
          )}
          <button
            type="button"
            className="dock-header-btn"
            onClick={() => onModeChange("collapsed")}
            title="收起面板"
          >
            <Minimize2 size={12} />
          </button>
        </div>
      </div>

      <div className="dock-panel-body">{children}</div>

      {mode === "floating" ? (
        <div
          className="dock-float-resize-grip"
          onPointerDown={handleFloatResizeStart}
          title="拖动调整浮动窗口大小"
        />
      ) : null}
    </div>
  );
}
