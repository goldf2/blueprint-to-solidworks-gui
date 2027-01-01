import { useEffect, useState } from "react";
import {
  Save,
  FolderOpen,
  ScanSearch,
  Box,
  FilePenLine,
  ShieldCheck,
  AlertTriangle,
  Info,
} from "lucide-react";
import type { TaskItem } from "../types";

interface InspectorPanelProps {
  task: TaskItem | null;
  busyKind: string | null;
  onSaveSpec: (payload: {
    source_path: string;
    spec_json: string;
    custom_script: string;
    notes: string;
  }) => Promise<void>;
  onAnalyzeWithFeedback: (task: TaskItem, feedback: string) => void;
  onBuild: (task: TaskItem, mode: "rebuild_3d" | "reannotate_2d") => void;
  onQA: (task: TaskItem) => void;
  onReveal: (path: string) => void;
}

type EditorTab = "spec" | "script" | "notes";

function formatMass(val: number | null): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "--";
  return `${val.toFixed(3)} kg`;
}

function formatDiffPct(val: number | null): string {
  if (val === null || val === undefined || !Number.isFinite(val)) return "--";
  const sign = val > 0 ? "+" : "";
  return `${sign}${val.toFixed(2)}%`;
}

export function InspectorPanel({
  task,
  busyKind,
  onSaveSpec,
  onAnalyzeWithFeedback,
  onBuild,
  onQA,
  onReveal,
}: InspectorPanelProps) {
  const [tab, setTab] = useState<EditorTab>("spec");
  const [specJson, setSpecJson] = useState("");
  const [customScript, setCustomScript] = useState("");
  const [notes, setNotes] = useState("");
  const [feedback, setFeedback] = useState("");
  const [saving, setSaving] = useState(false);
  const [saveMessage, setSaveMessage] = useState("");

  useEffect(() => {
    setSpecJson(task?.spec_json ?? "");
    setCustomScript(task?.custom_script ?? "");
    setNotes(task?.notes ?? "");
    setSaveMessage("");
  }, [task?.source_path, task?.updated_at, task?.spec_json, task?.custom_script, task?.notes]);

  if (!task) {
    return (
      <aside className="inspector">
        <div className="inspector-empty">
          <Info size={24} />
          <div>选择左侧图纸查看参数、质量对比与质检报告</div>
        </div>
      </aside>
    );
  }

  const isBusy = Boolean(busyKind);
  const isMissing = task.freshness === "missing_source";
  const diffAbs = task.mass_diff_pct !== null && task.mass_diff_pct !== undefined
    ? Math.abs(task.mass_diff_pct)
    : null;
  const diffClass =
    diffAbs === null
      ? ""
      : diffAbs <= 3
        ? "mass-ok"
        : diffAbs <= 10
          ? "mass-warn"
          : "mass-bad";

  const handleSave = async () => {
    setSaving(true);
    setSaveMessage("");
    try {
      await onSaveSpec({
        source_path: task.source_path,
        spec_json: specJson,
        custom_script: customScript,
        notes,
      });
      setSaveMessage("已保存");
    } catch (err) {
      setSaveMessage(err instanceof Error ? err.message : String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <aside className="inspector">
      <div className="inspector-scroll">
        <section className="panel-card">
          <div className="panel-card-header">
            <span className="section-label">零件元数据</span>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() => onReveal(task.output_dir || task.source_path)}
              title="打开输出目录"
            >
              <FolderOpen size={13} />
              <span>打开目录</span>
            </button>
          </div>
          <div className="meta-grid">
            <div className="meta-item">
              <span className="meta-k">图号</span>
              <span className="meta-v">{task.drawing_number || "--"}</span>
            </div>
            <div className="meta-item">
              <span className="meta-k">名称</span>
              <span className="meta-v">{task.part_name || task.filename}</span>
            </div>
            <div className="meta-item">
              <span className="meta-k">材料</span>
              <span className="meta-v">{task.material || "--"}</span>
            </div>
            <div className="meta-item">
              <span className="meta-k">格式</span>
              <span className="meta-v">{task.source_kind ? task.source_kind.toUpperCase() : "--"}</span>
            </div>
          </div>
        </section>

        <section className="panel-card">
          <div className="panel-card-header">
            <span className="section-label">理论质量 vs SW 实测</span>
            <span className={`mass-diff-chip ${diffClass}`}>
              {formatDiffPct(task.mass_diff_pct)}
            </span>
          </div>
          <div className="mass-grid">
            <div className="mass-cell">
              <span className="meta-k">理论质量</span>
              <span className="mass-num">{formatMass(task.theoretical_mass_kg)}</span>
            </div>
            <div className="mass-cell">
              <span className="meta-k">SW 实测</span>
              <span className="mass-num">{formatMass(task.calculated_mass_kg)}</span>
            </div>
          </div>
        </section>

        {task.warnings.length > 0 ? (
          <section className="panel-card panel-warn">
            <div className="panel-card-header">
              <span className="section-label warn-label">
                <AlertTriangle size={13} />
                <span>建模提醒 ({task.warnings.length})</span>
              </span>
            </div>
            <ul className="warning-list">
              {task.warnings.map((w, idx) => (
                <li key={`${idx}-${w.slice(0, 16)}`}>{w}</li>
              ))}
            </ul>
          </section>
        ) : null}

        <section className="panel-card">
          <div className="panel-card-header">
            <div className="tab-strip">
              <button
                type="button"
                className={`tab-btn ${tab === "spec" ? "tab-btn-active" : ""}`}
                onClick={() => setTab("spec")}
              >
                spec_json
              </button>
              <button
                type="button"
                className={`tab-btn ${tab === "script" ? "tab-btn-active" : ""}`}
                onClick={() => setTab("script")}
              >
                自定义脚本
              </button>
              <button
                type="button"
                className={`tab-btn ${tab === "notes" ? "tab-btn-active" : ""}`}
                onClick={() => setTab("notes")}
              >
                备注
              </button>
            </div>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={saving}
              onClick={() => void handleSave()}
            >
              <Save size={13} />
              <span>{saving ? "保存中" : "保存"}</span>
            </button>
          </div>

          {tab === "spec" ? (
            <textarea
              className="code-editor"
              value={specJson}
              onChange={(e) => setSpecJson(e.target.value)}
              spellCheck={false}
              placeholder="{}"
            />
          ) : tab === "script" ? (
            <textarea
              className="code-editor"
              value={customScript}
              onChange={(e) => setCustomScript(e.target.value)}
              spellCheck={false}
              placeholder="# 可选 SolidWorks 自定义建模脚本"
            />
          ) : (
            <textarea
              className="code-editor notes-editor"
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              placeholder="记录工艺、公差或人工复核备注"
            />
          )}
          {saveMessage ? <div className="save-hint">{saveMessage}</div> : null}
        </section>

        <section className="panel-card">
          <div className="panel-card-header">
            <span className="section-label">视觉质检与返工</span>
            <span className="qa-score-pill">
              总分: {task.qa_score ?? "--"} | 3D: {task.qa_3d_score ?? "--"} | 2D: {task.qa_2d_score ?? "--"}
            </span>
          </div>
          {task.qa_summary ? <div className="qa-summary">{task.qa_summary}</div> : null}
          {task.qa_issues.length > 0 ? (
            <div className="qa-issues">
              {task.qa_issues.map((issue, idx) => (
                <div key={`${idx}-${issue.category}-${issue.description.slice(0, 12)}`} className="qa-issue-item">
                  <div className="qa-issue-head">
                    <span className={`severity-tag sev-${issue.severity.toLowerCase()}`}>
                      {issue.severity}
                    </span>
                    <span className="qa-issue-cat">{issue.category || "检查项"}</span>
                  </div>
                  <div className="qa-issue-desc">{issue.description}</div>
                  {issue.suggested_fix ? (
                    <div className="qa-issue-fix">建议: {issue.suggested_fix}</div>
                  ) : null}
                </div>
              ))}
            </div>
          ) : (
            <div className="muted-line">暂无质检问题记录</div>
          )}

          <textarea
            className="feedback-input"
            value={feedback}
            onChange={(e) => setFeedback(e.target.value)}
            placeholder="输入返工修正意见（例如：左侧沉头孔改 M8、补充总长尺寸标注）"
          />
          <div className="action-grid">
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={isBusy || isMissing}
              onClick={() => onAnalyzeWithFeedback(task, feedback)}
            >
              <ScanSearch size={13} />
              <span>{feedback.trim() ? "带反馈重识图" : "AI 识图"}</span>
            </button>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              disabled={isBusy || isMissing}
              onClick={() => onBuild(task, "rebuild_3d")}
            >
              <Box size={13} />
              <span>建模 3D+2D</span>
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={isBusy || !task.part_path}
              onClick={() => onBuild(task, "reannotate_2d")}
            >
              <FilePenLine size={13} />
              <span>仅重出 2D</span>
            </button>
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={isBusy || (!task.part_path && !task.preview_3d_path)}
              onClick={() => onQA(task)}
            >
              <ShieldCheck size={13} />
              <span>视觉质检</span>
            </button>
          </div>
        </section>
      </div>
    </aside>
  );
}
