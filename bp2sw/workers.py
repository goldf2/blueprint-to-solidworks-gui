"""Qt background workers: concurrent Gemini/Antigravity QThreadPool + single-thread STA SolidWorks queue."""

from __future__ import annotations

import queue
import traceback
from typing import Dict, Optional

from PySide6.QtCore import QObject, QRunnable, QThread, Signal

from .antigravity_agent import AntigravityCLIAgent
from .config import AppConfig
from .gemini_agent import GeminiBlueprintAgent
from .physics_validator import validate_blueprint_spec
from .schemas import BlueprintSpec, QAReport, TaskRecord
from .sw_engine import BuildOutput, SolidWorksEngine


def _make_agent(cfg: AppConfig):
    if cfg.ai_engine == "antigravity_cli":
        return AntigravityCLIAgent(cfg)
    return GeminiBlueprintAgent(cfg)


class GeminiAnalyzeSignals(QObject):
    started = Signal(str)
    progress = Signal(str, str)  # task_id, stage_text
    spec_ready = Signal(str, str, int, object)  # task_id, spec_json, applied_rot, val_result (before custom_script)
    finished = Signal(str, str, int, object, str)  # task_id, spec_json, applied_rot, val_result, custom_script
    failed = Signal(str, str)


class GeminiAnalyzeRunnable(QRunnable):
    """Concurrent worker for Gemini API or Antigravity CLI blueprint reading + physics check."""

    def __init__(self, cfg: AppConfig, task: TaskRecord, bom_hint: Optional[Dict] = None):
        super().__init__()
        self.cfg = cfg
        self.task = task
        self.bom_hint = bom_hint
        self.signals = GeminiAnalyzeSignals()

    def run(self):
        tid = self.task.task_id
        self.signals.started.emit(tid)
        try:
            agent = _make_agent(self.cfg)
            merged_hint = dict(self.bom_hint or {})
            if self.task.vector_summary:
                merged_hint["vector_summary"] = self.task.vector_summary
            if self.task.dxf_path:
                merged_hint["dxf_path"] = self.task.dxf_path
            spec, applied_rot = agent.analyze_blueprint(
                self.task.image_path,
                current_rotation_deg=self.task.rotation_deg,
                bom_hint=merged_hint or None,
                auto_retry_upright=True,
                progress_cb=lambda msg: self.signals.progress.emit(tid, msg),
            )
            val = validate_blueprint_spec(spec)
            spec_json = spec.model_dump_json(indent=2)

            custom_code = ""
            if spec.category == "custom_script":
                # Emit intermediate spec immediately so user sees recognized dimensions right away!
                self.signals.spec_ready.emit(tid, spec_json, applied_rot, val)
                script_resp = agent.generate_custom_sw_script(
                    spec,
                    image_path=self.task.image_path,
                    rotation_deg=applied_rot,
                    source_dxf_path=self.task.dxf_path,
                    progress_cb=lambda msg: self.signals.progress.emit(tid, msg),
                )
                custom_code = script_resp.python_code

            self.signals.finished.emit(tid, spec_json, applied_rot, val, custom_code)
        except Exception as e:
            self.signals.failed.emit(tid, f"{e}\n{traceback.format_exc(limit=3)}")


class GeminiQASignals(QObject):
    started = Signal(str)
    progress = Signal(str, str)
    finished = Signal(str, object)  # task_id, QAReport
    failed = Signal(str, str)


class GeminiQARunnable(QRunnable):
    """Concurrent visual QA worker comparing original scan vs generated SW drawing PNG."""

    def __init__(self, cfg: AppConfig, task: TaskRecord):
        super().__init__()
        self.cfg = cfg
        self.task = task
        self.signals = GeminiQASignals()

    def run(self):
        tid = self.task.task_id
        self.signals.started.emit(tid)
        try:
            agent = _make_agent(self.cfg)
            report = agent.qa_compare_drawing(
                orig_image_path=self.task.image_path,
                orig_rotation_deg=self.task.rotation_deg,
                generated_drw_png_path=self.task.preview_drw_path,
                spec=self.task.get_spec(),
                progress_cb=lambda msg: self.signals.progress.emit(tid, msg),
            )
            self.signals.finished.emit(tid, report)
        except Exception as e:
            self.signals.failed.emit(tid, f"{e}")


class SolidWorksQueueWorker(QThread):
    """
    Dedicated single-threaded STA COM queue for SolidWorks 2025.
    Ensures zero COM thread/ActiveDoc collisions while processing batches cleanly.
    """

    sw_connection_changed = Signal(bool, str)
    task_started = Signal(str)
    task_log = Signal(str, str)
    task_finished = Signal(str, object, str)  # task_id, BuildOutput, final_custom_script
    task_failed = Signal(str, str)

    def __init__(self, cfg: AppConfig):
        super().__init__()
        self.cfg = cfg
        self._queue: "queue.Queue[tuple]" = queue.Queue()
        self._stop_flag = False
        self._cancel_pending = False

    def update_config(self, cfg: AppConfig):
        self.cfg = cfg

    def enqueue_check_connection(self):
        self._queue.put(("check", None))

    def enqueue_build(self, task: TaskRecord):
        self._cancel_pending = False
        self._queue.put(("build", task.model_copy(deep=True)))

    def enqueue_open_file(self, filepath: str):
        self._queue.put(("open", filepath))

    def clear_pending_builds(self):
        self._cancel_pending = True
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def shutdown(self):
        self._stop_flag = True
        self.clear_pending_builds()
        self._queue.put(("quit", None))
        self.wait(4000)

    def run(self):
        engine = SolidWorksEngine(self.cfg)
        ok, msg = engine.connect()
        self.sw_connection_changed.emit(ok, msg)

        while not self._stop_flag:
            try:
                cmd, payload = self._queue.get(timeout=0.3)
            except queue.Empty:
                continue

            if cmd == "quit":
                break

            engine.cfg = self.cfg

            if cmd == "check":
                ok, msg = engine.connect()
                self.sw_connection_changed.emit(ok, msg)
                continue

            if cmd == "open":
                try:
                    engine.open_document_in_ui(str(payload))
                except Exception as e:
                    self.task_log.emit("", f"打开文件失败: {e}")
                continue

            if cmd == "build":
                if self._cancel_pending:
                    continue
                task: TaskRecord = payload
                tid = task.task_id
                self.task_started.emit(tid)
                try:
                    spec = task.get_spec()
                    if spec is None:
                        raise ValueError("缺少有效结构化参数 JSON，请先执行识图或加载预设。")

                    script = task.custom_script or ""
                    retries = max(0, int(self.cfg.auto_repair_script_retries)) if spec.category == "custom_script" else 0
                    out: Optional[BuildOutput] = None

                    can_repair = (
                        (self.cfg.ai_engine == "gemini_api" and bool(self.cfg.resolve_api_key()))
                        or (self.cfg.ai_engine == "antigravity_cli" and AntigravityCLIAgent(self.cfg).is_available()[0])
                    )

                    if spec.category == "custom_script" and not script.strip() and can_repair:
                        self.task_log.emit(tid, "当前任务为自定义异形件且尚未生成建模脚本，正在调用智能体生成 SolidWorks 脚本...")
                        agent = _make_agent(self.cfg)
                        gen = agent.generate_custom_sw_script(
                            spec,
                            image_path=task.image_path,
                            rotation_deg=task.rotation_deg,
                            source_dxf_path=task.dxf_path,
                        )
                        script = gen.python_code

                    for attempt in range(retries + 1):
                        try:
                            out = engine.build_part_and_drawing(
                                spec,
                                custom_script=script,
                                source_dxf_path=task.dxf_path,
                                log_cb=lambda m, _t=tid: self.task_log.emit(_t, m),
                            )
                            break
                        except Exception as e:
                            last_err = f"{e}\n{traceback.format_exc(limit=4)}"
                            if spec.category == "custom_script" and attempt < retries and can_repair:
                                self.task_log.emit(tid, f"自定义脚本第 {attempt+1} 次执行报错，正在调用智能体自动修复...")
                                agent = _make_agent(self.cfg)
                                fixed = agent.generate_custom_sw_script(
                                    spec,
                                    image_path=task.image_path,
                                    rotation_deg=task.rotation_deg,
                                    previous_error=last_err,
                                    previous_code=script,
                                    source_dxf_path=task.dxf_path,
                                )
                                script = fixed.python_code
                            else:
                                raise

                    assert out is not None
                    self.task_finished.emit(tid, out, script)
                except Exception as e:
                    self.task_failed.emit(tid, f"{e}")
