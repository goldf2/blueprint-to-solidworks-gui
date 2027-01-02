import { useEffect, useState } from "react";
import { X } from "lucide-react";
import { bridgeApi } from "../api";
import {
  AI_ENGINE_OPTIONS,
  type AIEngine,
  type BridgeConfig,
  type OutputLayout,
  type UpdateSource,
} from "../types";

interface SettingsModalProps {
  open: boolean;
  config: BridgeConfig;
  onClose: () => void;
  onSaved: (config: BridgeConfig) => void;
  onCheckUpdates: () => void;
}

export function SettingsModal({
  open,
  config,
  onClose,
  onSaved,
  onCheckUpdates,
}: SettingsModalProps) {
  const [draft, setDraft] = useState<BridgeConfig>(config);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (open) {
      setDraft(config);
      setError("");
    }
  }, [open, config]);

  if (!open) return null;

  const handleSave = async () => {
    setSaving(true);
    setError("");
    try {
      const saved = await bridgeApi.saveConfig({
        output_layout: draft.output_layout,
        export_sldprt: draft.export_sldprt,
        export_step: draft.export_step,
        export_slddrw: draft.export_slddrw,
        export_pdf: draft.export_pdf,
        export_dwg: draft.export_dwg,
        ai_engine: draft.ai_engine,
        model: draft.model.trim() || "auto",
        gemini_api_key: draft.gemini_api_key,
        openai_api_key: draft.openai_api_key,
        openai_base_url: draft.openai_base_url.trim(),
        agy_cli_path: draft.agy_cli_path.trim(),
        codex_cli_path: draft.codex_cli_path.trim(),
        auto_qa_after_sw: draft.auto_qa_after_sw,
        update_source: draft.update_source,
        auto_check_updates: draft.auto_check_updates,
        include_prereleases: draft.include_prereleases,
      });
      onSaved(saved);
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
          <div className="modal-title">工作台与 AI 设置</div>
          <button type="button" className="icon-btn" onClick={onClose} title="关闭">
            <X size={16} />
          </button>
        </div>

        <div className="modal-body">
          <div className="form-section">
            <div className="section-label">输出目录与导出格式</div>
            <div className="field-row-2">
              <label className="radio-card">
                <input
                  type="radio"
                  name="output_layout"
                  checked={draft.output_layout === "sidecar"}
                  onChange={() =>
                    setDraft((d) => ({ ...d, output_layout: "sidecar" as OutputLayout }))
                  }
                />
                <div>
                  <div className="radio-title">原图同名子文件夹 (sidecar)</div>
                  <div className="radio-sub">集中存放输出与预览文件</div>
                </div>
              </label>

              <label className="radio-card">
                <input
                  type="radio"
                  name="output_layout"
                  checked={draft.output_layout === "centralized"}
                  onChange={() =>
                    setDraft((d) => ({ ...d, output_layout: "centralized" as OutputLayout }))
                  }
                />
                <div>
                  <div className="radio-title">集中输出目录</div>
                  <div className="radio-sub">模型与工程图统一存放</div>
                </div>
              </label>
            </div>

            <div className="checkbox-grid">
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={draft.export_sldprt}
                  onChange={(e) => setDraft((d) => ({ ...d, export_sldprt: e.target.checked }))}
                />
                <span>SLDPRT</span>
              </label>
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={draft.export_step}
                  onChange={(e) => setDraft((d) => ({ ...d, export_step: e.target.checked }))}
                />
                <span>STEP</span>
              </label>
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={draft.export_slddrw}
                  onChange={(e) => setDraft((d) => ({ ...d, export_slddrw: e.target.checked }))}
                />
                <span>SLDDRW</span>
              </label>
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={draft.export_pdf}
                  onChange={(e) => setDraft((d) => ({ ...d, export_pdf: e.target.checked }))}
                />
                <span>PDF</span>
              </label>
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={draft.export_dwg}
                  onChange={(e) => setDraft((d) => ({ ...d, export_dwg: e.target.checked }))}
                />
                <span>DWG</span>
              </label>
            </div>

            <label className="checkbox-row">
              <input
                type="checkbox"
                checked={draft.auto_qa_after_sw}
                onChange={(e) => setDraft((d) => ({ ...d, auto_qa_after_sw: e.target.checked }))}
              />
              <span>建模完成后自动执行 AI 视觉质检</span>
            </label>
          </div>

          <div className="form-section">
            <div className="section-label">AI 识图与质检引擎</div>
            <div className="engine-grid">
              {AI_ENGINE_OPTIONS.map((opt) => (
                <button
                  key={opt.id}
                  type="button"
                  className={`mode-card ${draft.ai_engine === opt.id ? "mode-card-active" : ""}`}
                  onClick={() => setDraft((d) => ({ ...d, ai_engine: opt.id as AIEngine }))}
                >
                  <div className="mode-card-title">{opt.displayName}</div>
                  <div className="mode-card-sub">{opt.subtitle}</div>
                </button>
              ))}
            </div>

            <label className="field-label">
              <span>模型路由（填写 auto 自动选择推荐模型）</span>
              <input
                className="text-input"
                value={draft.model}
                onChange={(e) => setDraft((d) => ({ ...d, model: e.target.value }))}
                placeholder="auto"
              />
            </label>

            {draft.ai_engine === "antigravity_cli" ? (
              <label className="field-label">
                <span>Antigravity CLI 路径（留空自动发现）</span>
                <input
                  className="text-input"
                  value={draft.agy_cli_path}
                  onChange={(e) => setDraft((d) => ({ ...d, agy_cli_path: e.target.value }))}
                  placeholder="自动探测"
                />
              </label>
            ) : null}

            {draft.ai_engine === "codex_cli" ? (
              <label className="field-label">
                <span>Codex CLI 路径（留空自动发现）</span>
                <input
                  className="text-input"
                  value={draft.codex_cli_path}
                  onChange={(e) => setDraft((d) => ({ ...d, codex_cli_path: e.target.value }))}
                  placeholder="自动探测"
                />
              </label>
            ) : null}

            {draft.ai_engine === "gemini_api" ? (
              <label className="field-label">
                <span>Gemini API Key</span>
                <input
                  className="text-input"
                  type="password"
                  value={draft.gemini_api_key}
                  onChange={(e) => setDraft((d) => ({ ...d, gemini_api_key: e.target.value }))}
                  placeholder="AIza..."
                />
              </label>
            ) : null}

            {draft.ai_engine === "openai_api" ? (
              <div className="field-row-2">
                <label className="field-label">
                  <span>OpenAI 兼容 API Key</span>
                  <input
                    className="text-input"
                    type="password"
                    value={draft.openai_api_key}
                    onChange={(e) => setDraft((d) => ({ ...d, openai_api_key: e.target.value }))}
                    placeholder="sk-..."
                  />
                </label>
                <label className="field-label">
                  <span>Base URL</span>
                  <input
                    className="text-input"
                    value={draft.openai_base_url}
                    onChange={(e) => setDraft((d) => ({ ...d, openai_base_url: e.target.value }))}
                    placeholder="https://api.openai.com/v1"
                  />
                </label>
              </div>
            ) : null}
          </div>

          <div className="form-section">
            <div className="section-label">软件更新</div>
            <label className="field-label">
              <span>更新源</span>
              <select
                className="text-input"
                value={draft.update_source}
                onChange={(e) =>
                  setDraft((d) => ({ ...d, update_source: e.target.value as UpdateSource }))
                }
              >
                <option value="auto">自动（优先 Con01 加速源，失败回退 GitHub）</option>
                <option value="relay">仅 Con01 加速源</option>
                <option value="github">仅 GitHub Releases</option>
              </select>
            </label>

            <div className="checkbox-grid">
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={draft.auto_check_updates}
                  onChange={(e) =>
                    setDraft((d) => ({ ...d, auto_check_updates: e.target.checked }))
                  }
                />
                <span>启动时自动检查更新</span>
              </label>
              <label className="checkbox-row">
                <input
                  type="checkbox"
                  checked={draft.include_prereleases}
                  onChange={(e) =>
                    setDraft((d) => ({ ...d, include_prereleases: e.target.checked }))
                  }
                />
                <span>接收预发布版本 (Pre-release)</span>
              </label>
            </div>

            <div className="inline-action-row">
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                onClick={onCheckUpdates}
              >
                立即检查更新
              </button>
            </div>
          </div>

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
            {saving ? "保存中..." : "保存设置"}
          </button>
        </div>
      </div>
    </div>
  );
}
