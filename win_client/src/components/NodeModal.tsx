import { useEffect, useState } from "react";
import { X, Server, Laptop, CheckCircle2, AlertCircle, Link2 } from "lucide-react";
import { bridgeApi } from "../api";
import { parsePairingPayload, validateRemoteUrl } from "../pairing";
import type {
  BridgeConfig,
  LocalSWTestResponse,
  RemoteProbeResponse,
  SWExecutionMode,
} from "../types";

interface NodeModalProps {
  open: boolean;
  config: BridgeConfig;
  localSwSupported: boolean;
  platform: string;
  onClose: () => void;
  onSaved: (config: BridgeConfig, remoteProbe?: RemoteProbeResponse | null, localTest?: LocalSWTestResponse | null) => void;
}

export function NodeModal({
  open,
  config,
  localSwSupported,
  platform,
  onClose,
  onSaved,
}: NodeModalProps) {
  const [mode, setMode] = useState<SWExecutionMode>(config.sw_execution_mode);
  const [headless, setHeadless] = useState(config.sw_headless_mode);
  const [closeOnExit, setCloseOnExit] = useState(config.sw_close_on_exit);
  const [remoteUrl, setRemoteUrl] = useState(config.sw_remote_url);
  const [remoteToken, setRemoteToken] = useState(config.sw_remote_token);
  const [timeoutSec, setTimeoutSec] = useState(config.sw_remote_timeout_sec);
  const [pairingText, setPairingText] = useState("");
  const [error, setError] = useState("");
  const [testing, setTesting] = useState(false);
  const [saving, setSaving] = useState(false);
  const [localResult, setLocalResult] = useState<LocalSWTestResponse | null>(null);
  const [remoteResult, setRemoteResult] = useState<RemoteProbeResponse | null>(null);

  useEffect(() => {
    if (!open) return;
    setMode(config.sw_execution_mode);
    setHeadless(config.sw_headless_mode);
    setCloseOnExit(config.sw_close_on_exit);
    setRemoteUrl(config.sw_remote_url);
    setRemoteToken(config.sw_remote_token);
    setTimeoutSec(config.sw_remote_timeout_sec || 600);
    setPairingText("");
    setError("");
    setLocalResult(null);
    setRemoteResult(null);
  }, [open, config]);

  if (!open) return null;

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
      const next = await bridgeApi.saveConfig({
        sw_execution_mode: mode,
        sw_headless_mode: headless,
        sw_close_on_exit: closeOnExit,
        sw_remote_url: nextUrl,
        sw_remote_token: remoteToken.trim(),
        sw_remote_timeout_sec: Math.max(30, Number(timeoutSec) || 600),
      });
      onSaved(next, remoteResult, localResult);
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
          <div className="mode-switch-grid">
            <button
              type="button"
              className={`mode-card ${mode === "local" ? "mode-card-active" : ""}`}
              disabled={!localSwSupported}
              onClick={() => setMode("local")}
              title={localSwSupported ? "使用本机 SolidWorks COM 建模" : `当前平台 (${platform || "unknown"}) 不支持本机 SolidWorks`}
            >
              <Laptop size={18} />
              <div className="mode-card-title">本机 SolidWorks (Windows)</div>
              <div className="mode-card-sub">
                {localSwSupported ? "直接驱动本机 COM 接口" : `当前平台 (${platform || "非 Windows"}) 不支持`}
              </div>
            </button>

            <button
              type="button"
              className={`mode-card ${mode === "remote" ? "mode-card-active" : ""}`}
              onClick={() => setMode("remote")}
            >
              <Server size={18} />
              <div className="mode-card-title">远程 SW 建模机</div>
              <div className="mode-card-sub">连接局域网或中继建模节点</div>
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
                    <span>{localResult.ok ? `已检测到本机 SolidWorks ${localResult.version}` : "本机连接不可用"}</span>
                  </div>
                  <div className="probe-detail">{localResult.message}</div>
                </div>
              ) : null}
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
                        <span className={`cap-badge ${remoteResult.health.capabilities?.stl_preview ? "cap-on" : ""}`}>
                          STL 3D 预览
                        </span>
                        <span className={`cap-badge ${remoteResult.health.capabilities?.dwg_ingest ? "cap-on" : ""}`}>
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
