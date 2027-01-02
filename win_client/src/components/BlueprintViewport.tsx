import { useCallback, useEffect, useRef, useState } from "react";
import { ZoomIn, ZoomOut, Maximize2, RotateCw, ImageOff, RefreshCw } from "lucide-react";
import { readLocalFileBlobUrl } from "../api";
import { isNonRasterBlueprintPath } from "../types";

interface BlueprintViewportProps {
  sourcePath: string;
  previewPath: string;
  rotationDeg: number;
  updatedToken: string;
  onRotate: () => void;
  rotating: boolean;
  onEnsurePreview?: (sourcePath: string) => Promise<void>;
}

export function BlueprintViewport({
  sourcePath,
  previewPath,
  rotationDeg,
  updatedToken,
  onRotate,
  rotating,
  onEnsurePreview,
}: BlueprintViewportProps) {
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [generatingPreview, setGeneratingPreview] = useState(false);
  const [error, setError] = useState("");
  const [scale, setScale] = useState(1);
  const [pan, setPan] = useState<{ x: number; y: number }>({ x: 0, y: 0 });
  const [dragging, setDragging] = useState<{
    startX: number;
    startY: number;
    origX: number;
    origY: number;
  } | null>(null);

  const requestedPreviewKeysRef = useRef<Set<string>>(new Set());
  const inFlightPreviewKeysRef = useRef<Set<string>>(new Set());
  const activePreviewKeyRef = useRef<string>("");
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const needsVectorPreview =
    Boolean(sourcePath) && !previewPath && isNonRasterBlueprintPath(sourcePath);
  const effectiveImagePath = previewPath || (needsVectorPreview ? "" : sourcePath);

  useEffect(() => {
    setScale(1);
    setPan({ x: 0, y: 0 });
  }, [sourcePath, effectiveImagePath]);

  const triggerPreviewGeneration = useCallback(
    async (targetPath: string, key: string, force: boolean) => {
      if (!onEnsurePreview) return;
      if (!force && requestedPreviewKeysRef.current.has(key)) {
        if (mountedRef.current && activePreviewKeyRef.current === key) {
          setGeneratingPreview(inFlightPreviewKeysRef.current.has(key));
        }
        return;
      }
      requestedPreviewKeysRef.current.add(key);
      inFlightPreviewKeysRef.current.add(key);
      if (mountedRef.current && activePreviewKeyRef.current === key) {
        setGeneratingPreview(true);
        setError("");
      }
      try {
        await onEnsurePreview(targetPath);
      } catch (err) {
        if (mountedRef.current && activePreviewKeyRef.current === key) {
          setError(err instanceof Error ? err.message : String(err));
        }
      } finally {
        inFlightPreviewKeysRef.current.delete(key);
        if (mountedRef.current && activePreviewKeyRef.current === key) {
          setGeneratingPreview(false);
        }
      }
    },
    [onEnsurePreview]
  );

  useEffect(() => {
    setError("");
    if (!needsVectorPreview || !onEnsurePreview) {
      activePreviewKeyRef.current = "";
      setGeneratingPreview(false);
      return;
    }
    const key = `${sourcePath}::${updatedToken}`;
    activePreviewKeyRef.current = key;
    void triggerPreviewGeneration(sourcePath, key, false);
  }, [needsVectorPreview, sourcePath, updatedToken, onEnsurePreview, triggerPreviewGeneration]);

  useEffect(() => {
    let active = true;
    let currentUrl: string | null = null;
    setError("");
    setBlobUrl(null);

    if (!effectiveImagePath) {
      setLoading(false);
      return undefined;
    }

    setLoading(true);
    readLocalFileBlobUrl(effectiveImagePath)
      .then((url) => {
        if (!active) {
          URL.revokeObjectURL(url);
          return;
        }
        currentUrl = url;
        setBlobUrl(url);
      })
      .catch((err) => {
        if (active) {
          setError(err instanceof Error ? err.message : String(err));
        }
      })
      .finally(() => {
        if (active) setLoading(false);
      });

    return () => {
      active = false;
      if (currentUrl) {
        URL.revokeObjectURL(currentUrl);
      }
    };
  }, [effectiveImagePath, rotationDeg, updatedToken]);

  if (!sourcePath && !previewPath) {
    return (
      <div className="viewport-empty">
        <ImageOff size={28} />
        <div>未选择蓝图文件</div>
      </div>
    );
  }

  const handleRetryPreview = () => {
    const key = `${sourcePath}::${updatedToken}`;
    requestedPreviewKeysRef.current.delete(key);
    void triggerPreviewGeneration(sourcePath, key, true);
  };

  return (
    <div className="viewport-surface">
      <div className="viewport-toolbar">
        <div className="viewport-toolbar-left">
          <span className="viewport-chip">角度 {rotationDeg} deg</span>
          <span className="viewport-chip">缩放 {Math.round(scale * 100)}%</span>
        </div>
        <div className="viewport-toolbar-right">
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => setScale((s) => Math.max(0.25, Number((s - 0.25).toFixed(2))))}
            title="缩小"
          >
            <ZoomOut size={13} />
          </button>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => setScale((s) => Math.min(5, Number((s + 0.25).toFixed(2))))}
            title="放大"
          >
            <ZoomIn size={13} />
          </button>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            onClick={() => {
              setScale(1);
              setPan({ x: 0, y: 0 });
            }}
            title="适配窗口"
          >
            <Maximize2 size={13} />
            <span>适配</span>
          </button>
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            disabled={rotating || !sourcePath}
            onClick={onRotate}
            title="顺时针旋转 90 度"
          >
            <RotateCw size={13} />
            <span>旋转 90</span>
          </button>
        </div>
      </div>

      <div
        className="viewport-body blueprint-stage"
        onWheel={(e) => {
          e.preventDefault();
          const delta = e.deltaY < 0 ? 0.15 : -0.15;
          setScale((s) => Math.max(0.25, Math.min(5, Number((s + delta).toFixed(2)))));
        }}
        onMouseDown={(e) => {
          if (e.button !== 0) return;
          setDragging({ startX: e.clientX, startY: e.clientY, origX: pan.x, origY: pan.y });
        }}
        onMouseMove={(e) => {
          if (!dragging) return;
          setPan({
            x: dragging.origX + (e.clientX - dragging.startX),
            y: dragging.origY + (e.clientY - dragging.startY),
          });
        }}
        onMouseUp={() => setDragging(null)}
        onMouseLeave={() => setDragging(null)}
      >
        {blobUrl ? (
          <img
            src={blobUrl}
            alt="原始蓝图"
            draggable={false}
            className="blueprint-img"
            style={{
              transform: `translate(${pan.x}px, ${pan.y}px) scale(${scale})`,
              cursor: dragging ? "grabbing" : "grab",
            }}
          />
        ) : null}
        {generatingPreview ? (
          <div className="viewport-overlay">正在渲染矢量/图纸高清预览...</div>
        ) : loading ? (
          <div className="viewport-overlay">正在加载蓝图...</div>
        ) : null}
        {error ? (
          <div className="viewport-banner-warn viewport-banner-with-action">
            <span>{error}</span>
            {needsVectorPreview && onEnsurePreview ? (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                disabled={generatingPreview}
                onClick={handleRetryPreview}
              >
                <RefreshCw size={12} />
                <span>重试渲染</span>
              </button>
            ) : null}
          </div>
        ) : null}
      </div>
    </div>
  );
}
