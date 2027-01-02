import { useEffect, useRef, useState } from "react";
import { open as openDialog } from "@tauri-apps/plugin-dialog";
import { FolderOpen, X } from "lucide-react";
import { bridgeApi, revealInExplorer } from "../api";
import {
  AI_ENGINE_OPTIONS,
  ENGINE_MODEL_PRESETS,
  type AIEngine,
  type BridgeConfig,
  type ModelPresetOption,
  type OutputLayout,
  type UpdateSource,
} from "../types";

const CUSTOM_MODEL_SENTINEL = "__custom__";

function isPresetModel(options: readonly ModelPresetOption[], value: string): boolean {
  return options.some((opt) => opt.value === value);
}

interface ModelStageSelectProps {
  label: string;
  options: readonly ModelPresetOption[];
  value: string;
  isCustom: boolean;
  emptyFallbackValue?: string;
  customPlaceholder: string;
  onSelectPreset: (nextValue: string) => void;
  onEnterCustom: () => void;
  onCustomChange: (nextValue: string) => void;
}

function ModelStageSelect({
  label,
  options,
  value,
  isCustom,
  emptyFallbackValue,
  customPlaceholder,
  onSelectPreset,
  onEnterCustom,
  onCustomChange,
}: ModelStageSelectProps) {
  const effectiveValue =
    !isCustom && value === "" && emptyFallbackValue !== undefined ? emptyFallbackValue : value;
  const showCustomInput =
    isCustom || (effectiveValue !== "" && !isPresetModel(options, effectiveValue));
  const selectValue = showCustomInput ? CUSTOM_MODEL_SENTINEL : effectiveValue;

  return (
    <div className="field-label">
      <span>{label}</span>
      <select
        className="text-input"
        value={selectValue}
        onChange={(e) => {
          const picked = e.target.value;
          if (picked === CUSTOM_MODEL_SENTINEL) {
            onEnterCustom();
          } else {
            onSelectPreset(picked);
          }
        }}
      >
        {options.map((opt) => (
          <option key={opt.value || "__empty__"} value={opt.value}>
            {opt.label}
          </option>
        ))}
        <option value={CUSTOM_MODEL_SENTINEL}>自定义模型 ID...</option>
      </select>
      {showCustomInput ? (
        <input
          className="text-input"
          value={value}
          onChange={(e) => onCustomChange(e.target.value)}
          placeholder={customPlaceholder}
        />
      ) : null}
    </div>
  );
}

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
  const [customModel, setCustomModel] = useState(false);
  const [customScriptModel, setCustomScriptModel] = useState(false);
  const [customQaModel, setCustomQaModel] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    if (open) {
      const modelPresets = ENGINE_MODEL_PRESETS[config.ai_engine];
      const qaPresets = modelPresets.filter((opt) => opt.value !== "auto");
      setDraft(config);
      setCustomModel(config.model !== "" && !isPresetModel(modelPresets, config.model));
      setCustomScriptModel(
        config.script_model !== "" && !isPresetModel(modelPresets, config.script_model)
      );
      setCustomQaModel(config.qa_model !== "" && !isPresetModel(qaPresets, config.qa_model));
      setError("");
    }
  }, [open, config]);

  useEffect(() => {
    if (!open) return undefined;
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onCloseRef.current();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [open]);

  if (!open) return null;

  const handleBrowseOutputDir = async () => {
    try {
      const selected = await openDialog({
        multiple: false,
        directory: true,
        title: "选择集中输出目录",
        defaultPath: draft.output_dir.trim() || undefined,
      });
      if (!selected || Array.isArray(selected)) return;
      setDraft((d) => ({ ...d, output_dir: selected }));
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleOpenOutputDir = async () => {
    const dir = draft.output_dir.trim();
    if (!dir) return;
    try {
      await revealInExplorer(dir);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleEngineChange = (nextEngine: AIEngine) => {
    const nextPresets = ENGINE_MODEL_PRESETS[nextEngine];
    const nextQaPresets = nextPresets.filter((opt) => opt.value !== "auto");
    const trimmedModel = draft.model.trim();
    const trimmedScript = draft.script_model.trim();
    const trimmedQa = draft.qa_model.trim();
    setCustomModel(trimmedModel !== "" && !isPresetModel(nextPresets, trimmedModel));
    setCustomScriptModel(trimmedScript !== "" && !isPresetModel(nextPresets, trimmedScript));
    setCustomQaModel(trimmedQa !== "" && !isPresetModel(nextQaPresets, trimmedQa));
    setDraft((d) => ({ ...d, ai_engine: nextEngine }));
  };

  const modelOptions = ENGINE_MODEL_PRESETS[draft.ai_engine];
  const scriptOptions: readonly ModelPresetOption[] = [
    { value: "", label: "跟随默认/自动挡" },
    ...modelOptions,
  ];
  const qaOptions: readonly ModelPresetOption[] = [
    { value: "", label: "默认推荐模型" },
    ...modelOptions.filter((opt) => opt.value !== "auto"),
  ];

  const handleSave = async () => {
    setSaving(true);
    setError("");
    try {
      const workers = Math.max(1, Math.min(6, Math.round(Number(draft.max_ai_workers) || 3)));
      const saved = await bridgeApi.saveConfig({
        output_layout: draft.output_layout,
        output_dir: draft.output_dir.trim(),
        max_ai_workers: workers,
        export_sldprt: draft.export_sldprt,
        export_step: draft.export_step,
        export_slddrw: draft.export_slddrw,
        export_pdf: draft.export_pdf,
        export_dwg: draft.export_dwg,
        ai_engine: draft.ai_engine,
        model: draft.model.trim() || "auto",
        script_model: draft.script_model.trim(),
        qa_model: draft.qa_model.trim(),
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

            <label className="field-label">
              <span>自定义集中输出目录（留空使用默认输出目录）</span>
              <div className="pairing-row">
                <input
                  className="text-input"
                  value={draft.output_dir}
                  onChange={(e) => setDraft((d) => ({ ...d, output_dir: e.target.value }))}
                  placeholder="例如 D:\SWOutputs"
                />
                <button
                  type="button"
                  className="btn btn-secondary btn-sm btn-shrink-0"
                  onClick={() => void handleBrowseOutputDir()}
                >
                  浏览...
                </button>
                <button
                  type="button"
                  className="btn btn-secondary btn-sm btn-shrink-0"
                  disabled={!draft.output_dir.trim()}
                  onClick={() => void handleOpenOutputDir()}
                  title="打开目录"
                >
                  <FolderOpen size={13} />
                  <span>打开目录</span>
                </button>
              </div>
            </label>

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
                  onClick={() => handleEngineChange(opt.id as AIEngine)}
                >
                  <div className="mode-card-title">{opt.displayName}</div>
                  <div className="mode-card-sub">{opt.subtitle}</div>
                </button>
              ))}
            </div>

            <div className="field-row-2">
              <ModelStageSelect
                label="识图 / 默认模型"
                options={modelOptions}
                value={draft.model}
                isCustom={customModel}
                emptyFallbackValue="auto"
                customPlaceholder="输入自定义模型 ID（留空保存为 auto）"
                onEnterCustom={() => setCustomModel(true)}
                onSelectPreset={(val) => {
                  setCustomModel(false);
                  setDraft((d) => ({ ...d, model: val }));
                }}
                onCustomChange={(val) => setDraft((d) => ({ ...d, model: val }))}
              />

              <label className="field-label">
                <span>AI 并发数（1-6）</span>
                <select
                  className="text-input"
                  value={String(draft.max_ai_workers)}
                  onChange={(e) =>
                    setDraft((d) => ({
                      ...d,
                      max_ai_workers: Math.max(1, Math.min(6, Number(e.target.value) || 3)),
                    }))
                  }
                >
                  {[1, 2, 3, 4, 5, 6].map((n) => (
                    <option key={n} value={String(n)}>
                      {n} 并发
                    </option>
                  ))}
                </select>
              </label>
            </div>

            <div className="field-row-2">
              <ModelStageSelect
                label="建模脚本模型"
                options={scriptOptions}
                value={draft.script_model}
                isCustom={customScriptModel}
                customPlaceholder="输入自定义建模脚本模型 ID"
                onEnterCustom={() => setCustomScriptModel(true)}
                onSelectPreset={(val) => {
                  setCustomScriptModel(false);
                  setDraft((d) => ({ ...d, script_model: val }));
                }}
                onCustomChange={(val) => setDraft((d) => ({ ...d, script_model: val }))}
              />

              <ModelStageSelect
                label="视觉质检模型"
                options={qaOptions}
                value={draft.qa_model}
                isCustom={customQaModel}
                customPlaceholder="输入自定义视觉质检模型 ID"
                onEnterCustom={() => setCustomQaModel(true)}
                onSelectPreset={(val) => {
                  setCustomQaModel(false);
                  setDraft((d) => ({ ...d, qa_model: val }));
                }}
                onCustomChange={(val) => setDraft((d) => ({ ...d, qa_model: val }))}
              />
            </div>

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
