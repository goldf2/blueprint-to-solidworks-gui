import { useCallback, useEffect, useRef, useState } from "react";
import {
  X,
  Server,
  Laptop,
  Cloud,
  CheckCircle2,
  AlertCircle,
  Link2,
  RefreshCw,
  LogOut,
  LogIn,
  Copy,
  Share2,
} from "lucide-react";
import { bridgeApi, openExternalUrl, parseBridgeError } from "../api";
import { parsePairingPayload, validateRemoteUrl } from "../pairing";
import {
  cloudNodeDisplayName,
  DEFAULT_BRIDGE_CONFIG,
  formatCloudShareStatus,
  sanitizeBridgeConfig,
  type BridgeConfig,
  type CloudNode,
  type CloudStatusResponse,
  type LocalSWTestResponse,
  type RemoteProbeResponse,
  type SWExecutionMode,
} from "../types";

const CLOUD_LOGIN_POLL_INTERVAL_MS = 1500;
const CLOUD_LOGIN_MAX_MS = 5 * 60 * 1000;
const CLOUD_LOGIN_MAX_POLL_ERRORS = 5;
const SHARE_STATUS_POLL_MS = 2000;

interface NodeModalProps {
  open: boolean;
  config: BridgeConfig;
  cloudStatus: CloudStatusResponse | null;
  cloudNodes: CloudNode[];
  localSwSupported: boolean;
  platform: string;
  onClose: () => void;
  onSaved: (
    config: BridgeConfig,
    remoteProbe?: RemoteProbeResponse | null,
    localTest?: LocalSWTestResponse | null
  ) => void;
  onCloudChanged: (update: {
    status?: CloudStatusResponse | null;
    nodes?: CloudNode[];
    config?: BridgeConfig;
    probe?: RemoteProbeResponse | null;
  }) => void;
}

export function NodeModal({
  open,
  config,
  cloudStatus,
  cloudNodes,
  localSwSupported,
  platform,
  onClose,
  onSaved,
  onCloudChanged,
}: NodeModalProps) {
  const [mode, setMode] = useState<SWExecutionMode>(config.sw_execution_mode);
  const [headless, setHeadless] = useState(config.sw_headless_mode);
  const [closeOnExit, setCloseOnExit] = useState(config.sw_close_on_exit);
  const [remoteUrl, setRemoteUrl] = useState(config.sw_remote_url);
  const [remoteToken, setRemoteToken] = useState(config.sw_remote_token);
  const [timeoutSec, setTimeoutSec] = useState(config.sw_remote_timeout_sec);
  const [pairingText, setPairingText] = useState("");

  const [relayUrl, setRelayUrl] = useState(
    cloudStatus?.relay_url || config.cloud_relay_url || DEFAULT_BRIDGE_CONFIG.cloud_relay_url
  );
  const [shareDisplayName, setShareDisplayName] = useState(
    cloudStatus?.share_status?.display_name || ""
  );
  const [selectedNodeId, setSelectedNodeId] = useState(
    cloudStatus?.selected_node_id || config.cloud_node_id || ""
  );
  const [loggingIn, setLoggingIn] = useState(false);
  const [authUrl, setAuthUrl] = useState("");
  const [browserOpenFailed, setBrowserOpenFailed] = useState(false);
  const [copiedAuthUrl, setCopiedAuthUrl] = useState(false);
  const [loggingOut, setLoggingOut] = useState(false);
  const [togglingShare, setTogglingShare] = useState(false);
  const [loadingNodes, setLoadingNodes] = useState(false);
  const [selectingNodeId, setSelectingNodeId] = useState("");

  const [error, setError] = useState("");
  const [testing, setTesting] = useState(false);
  const [saving, setSaving] = useState(false);
  const [localResult, setLocalResult] = useState<LocalSWTestResponse | null>(null);
  const [remoteResult, setRemoteResult] = useState<RemoteProbeResponse | null>(null);

  const pollTimerRef = useRef<number | null>(null);
  const shareTimerRef = useRef<number | null>(null);
  const loginGenRef = useRef(0);
  const mountedRef = useRef(true);
  const wasOpenRef = useRef(false);

  const stopLoginPolling = useCallback(() => {
    loginGenRef.current += 1;
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    setLoggingIn(false);
  }, []);

  const stopSharePolling = useCallback(() => {
    if (shareTimerRef.current !== null) {
      window.clearTimeout(shareTimerRef.current);
      shareTimerRef.current = null;
    }
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      loginGenRef.current += 1;
      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
        pollTimerRef.current = null;
      }
      if (shareTimerRef.current !== null) {
        window.clearTimeout(shareTimerRef.current);
        shareTimerRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    if (!open) {
      wasOpenRef.current = false;
      stopLoginPolling();
      stopSharePolling();
      setAuthUrl("");
      setBrowserOpenFailed(false);
      setCopiedAuthUrl(false);
      return;
    }
    if (wasOpenRef.current) {
      return;
    }
    wasOpenRef.current = true;
    setMode(config.sw_execution_mode);
    setHeadless(config.sw_headless_mode);
    setCloseOnExit(config.sw_close_on_exit);
    setRemoteUrl(config.sw_remote_url);
    setRemoteToken(config.sw_remote_token);
    setTimeoutSec(config.sw_remote_timeout_sec || 600);
    setRelayUrl(
      cloudStatus?.relay_url || config.cloud_relay_url || DEFAULT_BRIDGE_CONFIG.cloud_relay_url
    );
    setSelectedNodeId(cloudStatus?.selected_node_id || config.cloud_node_id || "");
    if (cloudStatus?.share_status?.display_name) {
      setShareDisplayName(cloudStatus.share_status.display_name);
    }
    setPairingText("");
    setError("");
    setLocalResult(null);
    setRemoteResult(null);
  }, [open, config, cloudStatus, stopLoginPolling, stopSharePolling]);

  useEffect(() => {
    if (!open || !cloudStatus) return;
    setSelectedNodeId(cloudStatus.selected_node_id || config.cloud_node_id || "");
  }, [open, cloudStatus, config.cloud_node_id]);

  // Refresh cloud status once when modal opens so sharing / login state is fresh.
  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    bridgeApi
      .cloudStatus()
      .then((status) => {
        if (cancelled || !mountedRef.current) return;
        onCloudChanged({ status });
        if (status.share_status?.display_name) {
          setShareDisplayName((prev) => prev || status.share_status.display_name);
        }
        if (status.logged_in) {
          bridgeApi
            .listCloudNodes()
            .then((res) => {
              if (!cancelled && mountedRef.current && res.ok) {
                onCloudChanged({ nodes: res.nodes });
                if (res.selected_node_id) {
                  setSelectedNodeId(res.selected_node_id);
                }
              }
            })
            .catch(() => {
              // Non-blocking initial node list refresh.
            });
        }
      })
      .catch(() => {
        // Non-blocking initial cloud status refresh.
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  // While Windows sharing is enabled and still connecting, refresh status lightly.
  useEffect(() => {
    stopSharePolling();
    if (!open || !cloudStatus?.logged_in || !cloudStatus.share_local_sw) {
      return;
    }
    if (cloudStatus.share_status?.connected) {
      return;
    }
    let cancelled = false;
    const tick = async () => {
      try {
        const nextStatus = await bridgeApi.cloudStatus();
        if (cancelled || !mountedRef.current) return;
        onCloudChanged({ status: nextStatus });
        if (nextStatus.share_local_sw && !nextStatus.share_status?.connected) {
          shareTimerRef.current = window.setTimeout(() => void tick(), SHARE_STATUS_POLL_MS);
        }
      } catch {
        // Stop silent retry on bridge error.
      }
    };
    shareTimerRef.current = window.setTimeout(() => void tick(), SHARE_STATUS_POLL_MS);
    return () => {
      cancelled = true;
      stopSharePolling();
    };
  }, [
    open,
    cloudStatus?.logged_in,
    cloudStatus?.share_local_sw,
    cloudStatus?.share_status?.connected,
    stopSharePolling,
    onCloudChanged,
  ]);

  if (!open) return null;

  const isLoggedIn = Boolean(cloudStatus?.logged_in);
  const shareDisplay = formatCloudShareStatus(
    Boolean(cloudStatus?.share_local_sw),
    cloudStatus?.share_status
  );

  const handleCancelLogin = () => {
    stopLoginPolling();
    setAuthUrl("");
    setBrowserOpenFailed(false);
    setCopiedAuthUrl(false);
  };

  const handleCopyAuthUrl = async () => {
    if (!authUrl) return;
    try {
      await navigator.clipboard.writeText(authUrl);
      setCopiedAuthUrl(true);
      window.setTimeout(() => {
        if (mountedRef.current) setCopiedAuthUrl(false);
      }, 2000);
    } catch {
      setError("无法自动复制，请手动选择登录链接并复制");
    }
  };

  const handleStartCloudLogin = async () => {
    stopLoginPolling();
    setError("");
    setAuthUrl("");
    setBrowserOpenFailed(false);
    setCopiedAuthUrl(false);

    let cleanRelay = relayUrl.trim();
    if (cleanRelay) {
      try {
        cleanRelay = validateRemoteUrl(cleanRelay);
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
        return;
      }
    } else {
      cleanRelay = DEFAULT_BRIDGE_CONFIG.cloud_relay_url;
    }
    setRelayUrl(cleanRelay);
    setLoggingIn(true);
    const currentGen = loginGenRef.current;

    try {
      const started = await bridgeApi.startCloudLogin(cleanRelay);
      if (!mountedRef.current || currentGen !== loginGenRef.current) return;

      const targetAuthUrl = started.auth_url;
      setAuthUrl(targetAuthUrl);
      try {
        await openExternalUrl(targetAuthUrl);
      } catch {
        if (mountedRef.current && currentGen === loginGenRef.current) {
          setBrowserOpenFailed(true);
        }
      }

      if (!mountedRef.current || currentGen !== loginGenRef.current) return;

      const ttlMs = Math.min(
        CLOUD_LOGIN_MAX_MS,
        Math.max(30, Number(started.expires_in) || 300) * 1000
      );
      const deadline = Date.now() + ttlMs;
      let consecutiveErrors = 0;

      const pollOnce = async () => {
        if (!mountedRef.current || currentGen !== loginGenRef.current) return;
        if (Date.now() >= deadline) {
          stopLoginPolling();
          setError("Casdoor 登录超时，请重试");
          return;
        }
        try {
          const poll = await bridgeApi.pollCloudLogin(
            started.login_id,
            started.poll_secret,
            started.relay_url || cleanRelay
          );
          if (!mountedRef.current || currentGen !== loginGenRef.current) return;
          consecutiveErrors = 0;

          if (poll.status === "completed") {
            const safeCfg = sanitizeBridgeConfig(poll.config);
            let nextStatus: CloudStatusResponse | null = null;
            try {
              nextStatus = await bridgeApi.cloudStatus();
            } catch {
              nextStatus = {
                logged_in: true,
                relay_url: started.relay_url || cleanRelay,
                user: poll.user,
                selected_node_id: poll.selected_node_id,
                share_local_sw: safeCfg.cloud_share_local_sw,
                share_supported: localSwSupported,
                share_status: cloudStatus?.share_status ?? {
                  running: false,
                  connected: false,
                  node_id: safeCfg.cloud_local_node_id,
                  display_name: "",
                  last_error: "",
                  running_jobs: 0,
                  completed_jobs: 0,
                  failed_jobs: 0,
                },
              };
            }
            if (!mountedRef.current || currentGen !== loginGenRef.current) return;
            stopLoginPolling();
            setAuthUrl("");
            setBrowserOpenFailed(false);
            setSelectedNodeId(poll.selected_node_id || "");
            if (safeCfg.sw_execution_mode === "cloud") {
              setMode("cloud");
            }
            onCloudChanged({
              status: nextStatus,
              nodes: poll.nodes,
              config: safeCfg,
            });
            return;
          }

          if (poll.status !== "pending") {
            stopLoginPolling();
            setError(`Casdoor 登录未完成 (${poll.status})，请重试`);
            return;
          }

          pollTimerRef.current = window.setTimeout(
            () => void pollOnce(),
            CLOUD_LOGIN_POLL_INTERVAL_MS
          );
        } catch (err) {
          if (!mountedRef.current || currentGen !== loginGenRef.current) return;
          const parsed = parseBridgeError(err);
          consecutiveErrors += 1;
          if (parsed.isNonRetriableClientError || consecutiveErrors >= CLOUD_LOGIN_MAX_POLL_ERRORS) {
            stopLoginPolling();
            setError(`轮询登录状态失败: ${parsed.message}`);
            return;
          }
          pollTimerRef.current = window.setTimeout(
            () => void pollOnce(),
            CLOUD_LOGIN_POLL_INTERVAL_MS
          );
        }
      };

      pollTimerRef.current = window.setTimeout(
        () => void pollOnce(),
        CLOUD_LOGIN_POLL_INTERVAL_MS
      );
    } catch (err) {
      if (!mountedRef.current || currentGen !== loginGenRef.current) return;
      stopLoginPolling();
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleLogoutCloud = async () => {
    setError("");
    setLoggingOut(true);
    try {
      const res = await bridgeApi.logoutCloud();
      const safeCfg = sanitizeBridgeConfig(res.config);
      setSelectedNodeId("");
      setRemoteResult(null);
      onCloudChanged({
        status: res.status,
        nodes: [],
        config: safeCfg,
        probe: null,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setLoggingOut(false);
    }
  };

  const handleToggleShare = async (nextEnabled: boolean) => {
    setError("");
    setTogglingShare(true);
    try {
      const res = await bridgeApi.setCloudShare(
        nextEnabled,
        shareDisplayName.trim() || undefined
      );
      const safeCfg = sanitizeBridgeConfig(res.config);
      onCloudChanged({
        status: res.status,
        config: safeCfg,
      });
      if (nextEnabled) {
        const listRes = await bridgeApi.listCloudNodes().catch(() => null);
        if (mountedRef.current && listRes && listRes.ok) {
          onCloudChanged({ nodes: listRes.nodes });
        }
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setTogglingShare(false);
    }
  };

  const handleRefreshNodes = async () => {
    setError("");
    setLoadingNodes(true);
    try {
      const res = await bridgeApi.listCloudNodes();
      if (!res.ok) {
        setError(res.error || "获取云端节点列表失败");
        return;
      }
      setSelectedNodeId(res.selected_node_id || selectedNodeId);
      onCloudChanged({ nodes: res.nodes });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setLoadingNodes(false);
    }
  };

  const handleSelectCloudNode = async (node: CloudNode) => {
    setError("");
    setSelectingNodeId(node.node_id);
    try {
      const res = await bridgeApi.selectCloudNode(node.node_id);
      const safeCfg = sanitizeBridgeConfig(res.config);
      setSelectedNodeId(node.node_id);
      setMode("cloud");
      setRemoteResult(res.probe);
      if (!res.ok && res.probe.error) {
        setError(res.probe.error);
      }
      const nextStatus: CloudStatusResponse | null = cloudStatus
        ? { ...cloudStatus, selected_node_id: node.node_id }
        : null;
      onCloudChanged({
        status: nextStatus,
        config: safeCfg,
        probe: res.probe,
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      if (mountedRef.current) setSelectingNodeId("");
    }
  };

  const handleParsePairing = () => {
    setError("");
    try {
      const creds = parsePairingPayload(pairingText);
      setRemoteUrl(creds.url);
      setRemoteToken(creds.token);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleTestLocal = async () => {
    setTesting(true);
    setError("");
    setLocalResult(null);
    try {
      const res = await bridgeApi.testLocalSW();
      setLocalResult(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setTesting(false);
    }
  };

  const handleTestRemote = async () => {
    setTesting(true);
    setError("");
    setRemoteResult(null);
    try {
      const cleanUrl = validateRemoteUrl(remoteUrl);
      setRemoteUrl(cleanUrl);
      const res = await bridgeApi.testRemote(cleanUrl, remoteToken.trim());
      setRemoteResult(res);
      if (!res.ok && res.error) {
        setError(res.error);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setTesting(false);
    }
  };

  const handleSave = async () => {
    setError("");
    setSaving(true);
    try {
      let nextUrl = remoteUrl.trim();
      if (mode === "remote" && nextUrl) {
        nextUrl = validateRemoteUrl(nextUrl);
      }
      let cleanRelay = relayUrl.trim();
      if (cleanRelay) {
        cleanRelay = validateRemoteUrl(cleanRelay);
      }
      const next = await bridgeApi.saveConfig({
        sw_execution_mode: mode,
        sw_headless_mode: headless,
        sw_close_on_exit: closeOnExit,
        sw_remote_url: nextUrl,
        sw_remote_token: remoteToken.trim(),
        sw_remote_timeout_sec: Math.max(30, Number(timeoutSec) || 600),
        cloud_relay_url: cleanRelay || DEFAULT_BRIDGE_CONFIG.cloud_relay_url,
        ...(selectedNodeId ? { cloud_node_id: selectedNodeId } : {}),
      });
      onSaved(sanitizeBridgeConfig(next), remoteResult, localResult);
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-card modal-wide" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <div className="modal-title">SolidWorks 建模执行节点</div>
          <button type="button" className="icon-btn" onClick={onClose} title="关闭">
            <X size={16} />
          </button>
        </div>

        <div className="modal-body">
          <div className="cloud-account-card">
            <div className="cloud-account-head">
              <div className="section-label">
                <Cloud size={14} />
                <span>Casdoor 云端账号与节点共享</span>
              </div>
              {isLoggedIn ? (
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  disabled={loggingOut}
                  onClick={() => void handleLogoutCloud()}
                >
                  <LogOut size={12} />
                  <span>{loggingOut ? "退出中..." : "退出登录"}</span>
                </button>
              ) : null}
            </div>

            <label className="field-label">
              <span>云端中继地址 (Relay URL)</span>
              <input
                className="text-input"
                value={relayUrl}
                disabled={loggingIn}
                onChange={(e) => setRelayUrl(e.target.value)}
                placeholder={DEFAULT_BRIDGE_CONFIG.cloud_relay_url}
              />
            </label>

            {!isLoggedIn ? (
              <div className="cloud-login-area">
                <div className="inline-action-row">
                  <button
                    type="button"
                    className="btn btn-primary"
                    disabled={loggingIn}
                    onClick={() => void handleStartCloudLogin()}
                  >
                    <LogIn size={14} />
                    <span>{loggingIn ? "等待浏览器完成登录..." : "使用 Casdoor 账号登录"}</span>
                  </button>
                  {loggingIn ? (
                    <button
                      type="button"
                      className="btn btn-secondary"
                      onClick={handleCancelLogin}
                    >
                      取消登录
                    </button>
                  ) : null}
                </div>

                {loggingIn && browserOpenFailed && authUrl ? (
                  <div className="cloud-fallback-link">
                    <div className="muted-line">无法自动打开浏览器，请复制下方链接在浏览器中打开登录：</div>
                    <div className="pairing-row">
                      <input
                        className="text-input"
                        readOnly
                        value={authUrl}
                        onFocus={(e) => e.currentTarget.select()}
                      />
                      <button
                        type="button"
                        className="btn btn-secondary"
                        onClick={() => void handleCopyAuthUrl()}
                      >
                        <Copy size={13} />
                        <span>{copiedAuthUrl ? "已复制" : "复制链接"}</span>
                      </button>
                    </div>
                  </div>
                ) : null}
              </div>
            ) : (
              <div className="cloud-logged-in-area">
                <div className="cloud-user-row">
                  <span className="status-dot dot-ok" />
                  <span className="cloud-user-name">
                    {cloudStatus?.user?.display_name || cloudStatus?.user?.user_id || "已登录用户"}
                  </span>
                  {cloudStatus?.user?.email ? (
                    <span className="cloud-user-email">{cloudStatus.user.email}</span>
                  ) : null}
                </div>

                {localSwSupported ? (
                  <div className="cloud-share-panel">
                    <label className="checkbox-row cloud-share-toggle">
                      <input
                        type="checkbox"
                        checked={Boolean(cloudStatus?.share_local_sw)}
                        disabled={togglingShare}
                        onChange={(e) => void handleToggleShare(e.target.checked)}
                      />
                      <Share2 size={14} />
                      <span>允许我的 Mac / 其他设备远程调用本机 SolidWorks</span>
                    </label>

                    <div className="cloud-share-controls">
                      <input
                        className="text-input"
                        value={shareDisplayName}
                        disabled={togglingShare}
                        onChange={(e) => setShareDisplayName(e.target.value)}
                        placeholder="可选：节点显示名称（如 办公室 Windows 工作站）"
                      />
                      <div className={`share-status-pill share-${shareDisplay.state}`}>
                        <span
                          className={`status-dot ${
                            shareDisplay.state === "online"
                              ? "dot-ok"
                              : shareDisplay.state === "connecting"
                                ? "dot-warn"
                                : shareDisplay.state === "error"
                                  ? "dot-err"
                                  : "dot-offline"
                          }`}
                        />
                        <span>{shareDisplay.label}</span>
                      </div>
                    </div>

                    {shareDisplay.detail ? (
                      <div className="share-error-text">{shareDisplay.detail}</div>
                    ) : null}
                  </div>
                ) : null}
              </div>
            )}
          </div>

          <div className="mode-switch-grid mode-switch-grid-3">
            <button
              type="button"
              className={`mode-card ${mode === "local" ? "mode-card-active" : ""}`}
              disabled={!localSwSupported}
              onClick={() => setMode("local")}
              title={
                localSwSupported
                  ? "使用本机 SolidWorks COM 建模"
                  : `当前平台 (${platform || "unknown"}) 不支持本机 SolidWorks`
              }
            >
              <Laptop size={18} />
              <div className="mode-card-title">本机 SolidWorks (Windows)</div>
              <div className="mode-card-sub">
                {localSwSupported ? "直接驱动本机 COM 接口" : `当前平台 (${platform || "非 Windows"}) 不支持`}
              </div>
            </button>

            <button
              type="button"
              className={`mode-card ${mode === "cloud" ? "mode-card-active" : ""}`}
              onClick={() => setMode("cloud")}
            >
              <Cloud size={18} />
              <div className="mode-card-title">云端账号节点</div>
              <div className="mode-card-sub">通过 Casdoor 中继调用在线节点</div>
            </button>

            <button
              type="button"
              className={`mode-card ${mode === "remote" ? "mode-card-active" : ""}`}
              onClick={() => setMode("remote")}
            >
              <Server size={18} />
              <div className="mode-card-title">局域网直连</div>
              <div className="mode-card-sub">连接局域网或指定配对地址</div>
            </button>
          </div>

          {mode === "local" ? (
            <div className="form-section">
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={headless}
                  onChange={(e) => setHeadless(e.target.checked)}
                />
                <span>后台无界面运行 (Headless)</span>
              </label>
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={closeOnExit}
                  onChange={(e) => setCloseOnExit(e.target.checked)}
                />
                <span>退出客户端时自动关闭由工作台启动的 SolidWorks 实例</span>
              </label>

              <div className="inline-action-row">
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={testing || !localSwSupported}
                  onClick={() => void handleTestLocal()}
                >
                  {testing ? "检测中..." : "测试本机连接"}
                </button>
              </div>

              {localResult ? (
                <div className={`probe-box ${localResult.ok ? "probe-ok" : "probe-err"}`}>
                  <div className="probe-head">
                    {localResult.ok ? <CheckCircle2 size={15} /> : <AlertCircle size={15} />}
                    <span>
                      {localResult.ok
                        ? `已检测到本机 SolidWorks ${localResult.version}`
                        : "本机连接不可用"}
                    </span>
                  </div>
                  <div className="probe-detail">{localResult.message}</div>
                </div>
              ) : null}
            </div>
          ) : mode === "cloud" ? (
            <div className="form-section">
              {!isLoggedIn ? (
                <div className="muted-line">
                  请先在上方完成 Casdoor 云端账号登录，再选择在线建模节点。
                </div>
              ) : (
                <>
                  <div className="cloud-nodes-header">
                    <div className="section-label">账号下的可用节点</div>
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      disabled={loadingNodes}
                      onClick={() => void handleRefreshNodes()}
                    >
                      <RefreshCw size={12} />
                      <span>{loadingNodes ? "刷新中..." : "刷新节点"}</span>
                    </button>
                  </div>

                  {cloudNodes.length === 0 ? (
                    <div className="cloud-empty-nodes">
                      暂无已注册节点。请在 Windows 工作站登录同一账号并开启“共享本机 SolidWorks”。
                    </div>
                  ) : (
                    <div className="cloud-node-list">
                      {cloudNodes.map((node) => {
                        const isSelected = node.node_id === selectedNodeId;
                        const isBusy = selectingNodeId === node.node_id;
                        const title = cloudNodeDisplayName(node);
                        return (
                          <button
                            key={node.node_id}
                            type="button"
                            className={`cloud-node-item ${isSelected ? "cloud-node-selected" : ""}`}
                            disabled={isBusy}
                            onClick={() => void handleSelectCloudNode(node)}
                          >
                            <div className="cloud-node-main">
                              <span
                                className={`status-dot ${node.online ? "dot-ok" : "dot-offline"}`}
                              />
                              <span className="cloud-node-title">{title}</span>
                              {isSelected ? <span className="cap-badge cap-on">当前已选</span> : null}
                              {isBusy ? <span className="muted-line">探测中...</span> : null}
                            </div>
                            <div className="cloud-node-meta">
                              <span>{node.online ? "在线" : "离线"}</span>
                              <span>{node.sw_connected ? "SW 已连接" : "SW 待按需连接"}</span>
                              {node.platform ? <span>{node.platform}</span> : null}
                              {node.hostname && node.hostname !== title ? (
                                <span>{node.hostname}</span>
                              ) : null}
                              <span className="cloud-node-id">{node.node_id}</span>
                            </div>
                          </button>
                        );
                      })}
                    </div>
                  )}

                  {remoteResult ? (
                    <div className={`probe-box ${remoteResult.ok ? "probe-ok" : "probe-err"}`}>
                      <div className="probe-head">
                        {remoteResult.ok ? <CheckCircle2 size={15} /> : <AlertCircle size={15} />}
                        <span>
                          {remoteResult.ok
                            ? `已连通云端节点 ${remoteResult.health?.hostname || selectedNodeId}`
                            : "云端节点不可达"}
                        </span>
                        {remoteResult.latency_ms !== null ? (
                          <span className="latency-chip">{remoteResult.latency_ms.toFixed(1)} ms</span>
                        ) : null}
                      </div>
                      {remoteResult.health?.sw_message ? (
                        <div className="probe-detail">{remoteResult.health.sw_message}</div>
                      ) : null}
                    </div>
                  ) : null}
                </>
              )}
            </div>
          ) : (
            <div className="form-section">
              <label className="field-label">
                <span>快捷配对串（JSON 或 bp2sw://remote?url=...&token=...）</span>
                <div className="pairing-row">
                  <input
                    className="text-input"
                    value={pairingText}
                    onChange={(e) => setPairingText(e.target.value)}
                    placeholder='{"url":"http://192.168.1.20:8765","token":"..."}'
                  />
                  <button
                    type="button"
                    className="btn btn-secondary"
                    onClick={handleParsePairing}
                  >
                    <Link2 size={14} />
                    <span>解析</span>
                  </button>
                </div>
              </label>

              <label className="field-label">
                <span>远程地址 (URL)</span>
                <input
                  className="text-input"
                  value={remoteUrl}
                  onChange={(e) => setRemoteUrl(e.target.value)}
                  placeholder="http://192.168.1.20:8765"
                />
              </label>

              <div className="field-row-2">
                <label className="field-label">
                  <span>访问密钥 (Token)</span>
                  <input
                    className="text-input"
                    type="password"
                    value={remoteToken}
                    onChange={(e) => setRemoteToken(e.target.value)}
                    placeholder="Bearer Token"
                  />
                </label>

                <label className="field-label">
                  <span>超时时间 (秒)</span>
                  <input
                    className="text-input"
                    type="number"
                    min={30}
                    max={3600}
                    value={timeoutSec}
                    onChange={(e) => setTimeoutSec(Number(e.target.value))}
                  />
                </label>
              </div>

              <div className="inline-action-row">
                <button
                  type="button"
                  className="btn btn-secondary"
                  disabled={testing}
                  onClick={() => void handleTestRemote()}
                >
                  {testing ? "探测中..." : "测试远程连接"}
                </button>
              </div>

              {remoteResult ? (
                <div className={`probe-box ${remoteResult.ok ? "probe-ok" : "probe-err"}`}>
                  <div className="probe-head">
                    {remoteResult.ok ? <CheckCircle2 size={15} /> : <AlertCircle size={15} />}
                    <span>
                      {remoteResult.ok
                        ? `已连通 ${remoteResult.health?.hostname || remoteResult.url}`
                        : "远程节点不可达"}
                    </span>
                    {remoteResult.latency_ms !== null ? (
                      <span className="latency-chip">{remoteResult.latency_ms.toFixed(1)} ms</span>
                    ) : null}
                  </div>
                  {remoteResult.health ? (
                    <div className="probe-detail">
                      <div>
                        SW 状态: {remoteResult.health.sw_connected ? "已连接" : "未连接"}
                        {remoteResult.health.sw_message ? ` (${remoteResult.health.sw_message})` : ""}
                      </div>
                      <div className="cap-row">
                        <span
                          className={`cap-badge ${
                            remoteResult.health.capabilities?.stl_preview ? "cap-on" : ""
                          }`}
                        >
                          STL 3D 预览
                        </span>
                        <span
                          className={`cap-badge ${
                            remoteResult.health.capabilities?.dwg_ingest ? "cap-on" : ""
                          }`}
                        >
                          远程 DWG 转码
                        </span>
                        {remoteResult.health.capabilities?.parallel_max ? (
                          <span className="cap-badge cap-on">
                            并发上限 {remoteResult.health.capabilities.parallel_max}
                          </span>
                        ) : null}
                      </div>
                    </div>
                  ) : null}
                </div>
              ) : null}
            </div>
          )}

          {error ? <div className="form-error">{error}</div> : null}
        </div>

        <div className="modal-footer">
          <button type="button" className="btn btn-secondary" onClick={onClose}>
            取消
          </button>
          <button
            type="button"
            className="btn btn-primary"
            disabled={saving}
            onClick={() => void handleSave()}
          >
            {saving ? "保存中..." : "保存配置"}
          </button>
        </div>
      </div>
    </div>
  );
}
