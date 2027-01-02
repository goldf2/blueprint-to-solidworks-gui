import { useCallback, useEffect, useRef, useState } from "react";
import { Download, ExternalLink, RefreshCw, RotateCcw, X } from "lucide-react";
import { bridgeApi, getHostAppInfo, openExternalUrl, quitApp } from "../api";
import {
  formatUpdateSourceLabel,
  sanitizeBridgeConfig,
  type BridgeConfig,
  type UpdateApplyResponse,
  type UpdateCheckResponse,
  type UpdateStatusResponse,
} from "../types";

const STATUS_POLL_INTERVAL_MS = 400;

const IDLE_UPDATE_STATUS: UpdateStatusResponse = {
  status: "idle",
  progress_pct: 0,
  downloaded_bytes: 0,
  total_bytes: 0,
  stage: "",
  error: "",
  target_version: "",
  can_auto_apply: false,
  staged_file: "",
};

function isSafeHttpsUrl(raw: string): boolean {
  try {
    const parsed = new URL(raw.trim());
    return parsed.protocol === "https:" && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  let value = bytes;
  let unitIndex = 0;
  while (value >= 1024 && unitIndex < units.length - 1) {
    value /= 1024;
    unitIndex += 1;
  }
  const decimals = unitIndex === 0 ? 0 : value >= 100 ? 0 : 1;
  return `${value.toFixed(decimals)} ${units[unitIndex]}`;
}

function resolveStatusLabel(status: UpdateStatusResponse): string {
  switch (status.status) {
    case "downloading":
      return `正在下载更新包 (${status.progress_pct.toFixed(1)}%)`;
    case "verifying":
      return "正在校验 SHA-256 签名";
    case "ready":
      return "更新包已下载并校验完成";
    case "cancelled":
      return "下载已取消";
    case "error":
      return status.error || "更新失败";
    default:
      return "";
  }
}

interface UpdateModalProps {
  open: boolean;
  currentVersion: string;
  config: BridgeConfig;
  initialCheck: UpdateCheckResponse | null;
  onClose: () => void;
  onCheckUpdated: (res: UpdateCheckResponse) => void;
  onConfigUpdated: (config: BridgeConfig) => void;
}

export function UpdateModal({
  open,
  currentVersion,
  config,
  initialCheck,
  onClose,
  onCheckUpdated,
  onConfigUpdated,
}: UpdateModalProps) {
  const [checkResult, setCheckResult] = useState<UpdateCheckResponse | null>(initialCheck);
  const [status, setStatus] = useState<UpdateStatusResponse>(IDLE_UPDATE_STATUS);
  const [applyResult, setApplyResult] = useState<UpdateApplyResponse | null>(null);
  const [checking, setChecking] = useState(false);
  const [starting, setStarting] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [applying, setApplying] = useState(false);
  const [ignoring, setIgnoring] = useState(false);
  const [error, setError] = useState("");

  const pollTimerRef = useRef<number | null>(null);
  const mountedRef = useRef(true);
  const openRef = useRef(open);
  openRef.current = open;
  const initialCheckRef = useRef(initialCheck);
  initialCheckRef.current = initialCheck;

  const stopPolling = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      stopPolling();
    };
  }, [stopPolling]);

  const pollStatusLoop = useCallback(() => {
    stopPolling();
    const tick = async () => {
      if (!mountedRef.current || !openRef.current) return;
      try {
        const next = await bridgeApi.updateStatus();
        if (!mountedRef.current || !openRef.current) return;
        setStatus(next);
        if (next.status === "error" && next.error) {
          setError(next.error);
        }
        if (next.status === "downloading" || next.status === "verifying") {
          pollTimerRef.current = window.setTimeout(() => void tick(), STATUS_POLL_INTERVAL_MS);
        }
      } catch (err) {
        if (!mountedRef.current || !openRef.current) return;
        setError(err instanceof Error ? err.message : String(err));
      }
    };
    pollTimerRef.current = window.setTimeout(() => void tick(), STATUS_POLL_INTERVAL_MS);
  }, [stopPolling]);

  const runCheck = useCallback(async () => {
    setChecking(true);
    setError("");
    setApplyResult(null);
    try {
      const res = await bridgeApi.checkUpdates({
        source: config.update_source,
        include_prereleases: config.include_prereleases,
        ignore_skipped: true,
      });
      if (!mountedRef.current) return;
      setCheckResult(res);
      onCheckUpdated(res);
      if (!res.ok && res.message) {
        setError(res.message);
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setChecking(false);
    }
  }, [config.include_prereleases, config.update_source, onCheckUpdated]);

  const pollStatusLoopRef = useRef(pollStatusLoop);
  pollStatusLoopRef.current = pollStatusLoop;
  const runCheckRef = useRef(runCheck);
  runCheckRef.current = runCheck;

  useEffect(() => {
    if (!open) {
      stopPolling();
      return;
    }

    setError("");
    setApplyResult(null);
    const seed = initialCheckRef.current;
    setCheckResult(seed);

    let cancelled = false;
    void bridgeApi
      .updateStatus()
      .then((cur) => {
        if (cancelled || !mountedRef.current) return;
        setStatus(cur);
        if (cur.status === "downloading" || cur.status === "verifying") {
          pollStatusLoopRef.current();
        }
      })
      .catch(() => {
        // Ignore transient status fetch failure on modal open.
      });

    if (!seed) {
      void runCheckRef.current();
    }

    return () => {
      cancelled = true;
      stopPolling();
    };
  }, [open, stopPolling]);

  if (!open) return null;

  const latest = checkResult?.latest ?? null;
  const hasUpdate = Boolean(checkResult?.ok && checkResult.has_update && latest);
  const isBusyDownloading = status.status === "downloading" || status.status === "verifying";
  const isReady = status.status === "ready" && Boolean(status.staged_file);
  const isMatchingTargetReady = isReady && (!latest || status.target_version === latest.version);
  const displayedCurrent = checkResult?.current_version || currentVersion || "-";
  const sourceUsed = checkResult?.source_used || latest?.source || "";
  const canOpenBrowser = Boolean(latest?.html_url && isSafeHttpsUrl(latest.html_url));
  const clampedPct = Math.max(0, Math.min(100, Number(status.progress_pct || 0)));

  const handleDownload = async () => {
    setStarting(true);
    setError("");
    setApplyResult(null);
    try {
      const next = await bridgeApi.startUpdateDownload();
      if (!mountedRef.current) return;
      setStatus(next);
      if (next.status === "downloading" || next.status === "verifying") {
        pollStatusLoop();
      } else if (next.status === "error" && next.error) {
        setError(next.error);
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setStarting(false);
    }
  };

  const handleCancelDownload = async () => {
    stopPolling();
    setCancelling(true);
    try {
      const next = await bridgeApi.cancelUpdateDownload();
      if (!mountedRef.current) return;
      setStatus(next);
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setCancelling(false);
    }
  };

  const handleApply = async () => {
    setApplying(true);
    setError("");
    try {
      const hostInfo = await getHostAppInfo();
      const res = await bridgeApi.applyUpdate({
        host_pid: hostInfo.pid,
        host_exe_path: hostInfo.exe_path,
      });
      if (!mountedRef.current) return;
      setApplyResult(res);
      if (res.should_quit) {
        await quitApp();
      }
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setApplying(false);
    }
  };

  const handleIgnoreVersion = async () => {
    if (!latest?.version) return;
    setIgnoring(true);
    setError("");
    try {
      const saved = await bridgeApi.saveConfig({ ignored_update_version: latest.version });
      if (!mountedRef.current) return;
      const safeCfg = sanitizeBridgeConfig(saved);
      onConfigUpdated(safeCfg);
      if (checkResult) {
        const updatedCheck: UpdateCheckResponse = { ...checkResult, ignored: true };
        setCheckResult(updatedCheck);
        onCheckUpdated(updatedCheck);
      }
      stopPolling();
      onClose();
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setIgnoring(false);
    }
  };

  const handleOpenBrowser = async () => {
    if (!latest?.html_url || !isSafeHttpsUrl(latest.html_url)) return;
    setError("");
    try {
      await openExternalUrl(latest.html_url);
    } catch (err) {
      if (!mountedRef.current) return;
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleClose = () => {
    stopPolling();
    onClose();
  };

  return (
    <div className="modal-backdrop" onClick={handleClose}>
      <div className="modal-card" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div className="modal-title">软件更新</div>
          <button type="button" className="icon-btn" onClick={handleClose} title="关闭">
            <X size={16} />
          </button>
        </div>

        <div className="modal-body">
          <div className="update-summary-card">
            <div className="update-version-row">
              <div className="update-version-box">
                <span className="meta-k">当前版本</span>
                <span className="update-version-val">v{displayedCurrent}</span>
              </div>
              <div className="update-version-sep">-&gt;</div>
              <div className="update-version-box">
                <span className="meta-k">最新版本</span>
                <span className={`update-version-val ${hasUpdate ? "update-version-new" : ""}`}>
                  {latest?.version ? `v${latest.version}` : checking ? "检查中..." : "暂无"}
                </span>
              </div>
            </div>

            {sourceUsed ? (
              <div className="update-badge-row">
                <span className="update-source-badge">{formatUpdateSourceLabel(sourceUsed)}</span>
                {checkResult?.fallback_used ? (
                  <span className="update-fallback-badge">已自动回退</span>
                ) : null}
                {latest?.is_prerelease ? (
                  <span className="update-pre-badge">预发布</span>
                ) : null}
              </div>
            ) : null}

            {checkResult?.message ? (
              <div className="muted-line">{checkResult.message}</div>
            ) : null}
          </div>

          {latest ? (
            <div className="form-section">
              <div className="section-label">
                发布说明{latest.asset_size > 0 ? ` (${formatBytes(latest.asset_size)})` : ""}
              </div>
              <pre className="update-notes">
                {latest.release_notes.trim() ? latest.release_notes : "暂无发布说明"}
              </pre>
            </div>
          ) : null}

          {isBusyDownloading || status.status === "ready" || status.status === "cancelled" ? (
            <div className="update-progress-card">
              <div className="update-progress-head">
                <span>{resolveStatusLabel(status)}</span>
                {status.total_bytes > 0 ? (
                  <span className="update-bytes">
                    {formatBytes(status.downloaded_bytes)} / {formatBytes(status.total_bytes)}
                  </span>
                ) : null}
              </div>
              {isBusyDownloading || status.status === "ready" ? (
                <div className="update-progress-track">
                  <div
                    className={`update-progress-fill ${status.status === "verifying" ? "update-progress-verifying" : ""}`}
                    style={{ width: `${status.status === "ready" ? 100 : clampedPct}%` }}
                  />
                </div>
              ) : null}
            </div>
          ) : null}

          {applyResult && applyResult.mode === "manual" ? (
            <div className="update-manual-box">
              <div className="update-manual-title">{applyResult.message}</div>
              {applyResult.staged_file ? (
                <code className="update-staged-path">{applyResult.staged_file}</code>
              ) : null}
            </div>
          ) : null}

          {isMatchingTargetReady && !applyResult && !status.can_auto_apply ? (
            <div className="update-manual-box">
              <div className="update-manual-title">已校验更新包路径</div>
              <code className="update-staged-path">{status.staged_file}</code>
            </div>
          ) : null}

          {error ? <div className="form-error">{error}</div> : null}
        </div>

        <div className="modal-footer update-modal-footer">
          <div className="update-footer-left">
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={checking || isBusyDownloading || applying}
              onClick={() => void runCheck()}
            >
              <RefreshCw size={12} />
              <span>{checking ? "检查中..." : "重新检查"}</span>
            </button>

            {canOpenBrowser ? (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={() => void handleOpenBrowser()}
              >
                <ExternalLink size={12} />
                <span>在浏览器中打开</span>
              </button>
            ) : null}

            {hasUpdate && !isBusyDownloading ? (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                disabled={ignoring || applying}
                onClick={() => void handleIgnoreVersion()}
              >
                <span>忽略此版本</span>
              </button>
            ) : null}
          </div>

          <div className="update-footer-right">
            {isBusyDownloading ? (
              <button
                type="button"
                className="btn btn-secondary"
                disabled={cancelling}
                onClick={() => void handleCancelDownload()}
              >
                <span>{cancelling ? "取消中..." : "取消下载"}</span>
              </button>
            ) : null}

            {isMatchingTargetReady ? (
              <button
                type="button"
                className="btn btn-primary"
                disabled={applying}
                onClick={() => void handleApply()}
              >
                <RotateCcw size={13} />
                <span>{applying ? "正在启动更新..." : "立即安装并重启"}</span>
              </button>
            ) : hasUpdate && !isBusyDownloading ? (
              <button
                type="button"
                className="btn btn-primary"
                disabled={starting || checking}
                onClick={() => void handleDownload()}
              >
                <Download size={13} />
                <span>{starting ? "准备下载..." : "立即下载并安装"}</span>
              </button>
            ) : null}

            <button type="button" className="btn btn-secondary" onClick={handleClose}>
              关闭
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
