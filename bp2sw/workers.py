"""Qt background workers: concurrent Gemini/Antigravity QThreadPool + single-thread STA SolidWorks queue."""

from __future__ import annotations

import dataclasses
import heapq
import inspect
import os
import threading
import traceback
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import shiboken6
from PySide6.QtCore import QObject, QRunnable, QThread, Signal

from .antigravity_agent import AntigravityCLIAgent
from .cad_ingest import extract_bom_fallback_from_title_attrs, ingest_source_file
from .config import AppConfig
from .excel_tracker import guess_drawing_no_from_filename, normalize_drawing_no
from .gemini_agent import GeminiBlueprintAgent
from .physics_validator import (
    is_better_or_equal_spec_candidate,
    needs_spec_self_check_retry,
    validate_blueprint_spec,
)
from .project_store import compute_file_md5
from .schemas import BlueprintSpec, QAReport, TaskRecord
from .sw_engine import BuildOutput, CustomScriptExecutionError, SolidWorksEngine


def _make_agent(cfg: AppConfig, *, ignore_global_cancel: bool = False):
    if cfg.ai_engine == "antigravity_cli":
        return AntigravityCLIAgent(cfg, ignore_global_cancel=ignore_global_cancel)
    return GeminiBlueprintAgent(cfg)


def _call_build_part_and_drawing(
    engine,
    spec: BlueprintSpec,
    custom_script: str,
    source_dxf_path: str,
    log_cb,
    output_subdir: str = "",
    preview_tag: str = "",
):
    """Call engine.build_part_and_drawing passing optional disambiguation kwargs when supported."""
    params = inspect.signature(engine.build_part_and_drawing).parameters
    kwargs = {
        "custom_script": custom_script,
        "source_dxf_path": source_dxf_path,
        "log_cb": log_cb,
    }
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_var_kw or "output_subdir" in params:
        kwargs["output_subdir"] = output_subdir
    if has_var_kw or "preview_tag" in params:
        kwargs["preview_tag"] = preview_tag
    return engine.build_part_and_drawing(spec, **kwargs)


def _filter_supported_kwargs(fn, optional_kwargs: Dict[str, object]) -> Dict[str, object]:
    """Return subset of optional_kwargs accepted by callable `fn`."""
    if not optional_kwargs:
        return {}
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    if has_var_kw:
        return dict(optional_kwargs)
    return {k: v for k, v in optional_kwargs.items() if k in params}


def _call_generate_custom_sw_script(agent, spec: BlueprintSpec, *, part_crop_path: str = "", **kwargs):
    """Call agent.generate_custom_sw_script forwarding optional part_crop_path only when supported."""
    if part_crop_path:
        kwargs.update(_filter_supported_kwargs(agent.generate_custom_sw_script, {"part_crop_path": part_crop_path}))
    return agent.generate_custom_sw_script(spec, **kwargs)


def _call_analyze_blueprint(
    agent,
    image_path: str,
    *,
    repair_feedback: str = "",
    previous_spec: Optional[BlueprintSpec] = None,
    **kwargs,
):
    """Call agent.analyze_blueprint forwarding optional repair kwargs only when non-empty and supported."""
    if repair_feedback.strip():
        kwargs.update(
            _filter_supported_kwargs(
                agent.analyze_blueprint,
                {
                    "repair_feedback": repair_feedback,
                    "previous_spec": previous_spec,
                },
            )
        )
    return agent.analyze_blueprint(image_path, **kwargs)


def _call_qa_compare_drawing(
    agent,
    *,
    generated_3d_png_path: str = "",
    part_crop_path: str = "",
    **kwargs,
):
    """Call agent.qa_compare_drawing forwarding optional 3D/crop preview kwargs only when supported."""
    kwargs.update(
        _filter_supported_kwargs(
            agent.qa_compare_drawing,
            {
                "generated_3d_png_path": generated_3d_png_path,
                "part_crop_path": part_crop_path,
            },
        )
    )
    return agent.qa_compare_drawing(**kwargs)


def _safe_emit(signals_obj: QObject, sig, *args) -> bool:
    """Emit a Qt signal only if its owning QObject C++ wrapper is still alive."""
    if not shiboken6.isValid(signals_obj):
        return False
    try:
        sig.emit(*args)
        return True
    except RuntimeError:
        return False


class GeminiAnalyzeSignals(QObject):
    started = Signal(str)
    progress = Signal(str, str)  # task_id, stage_text
    spec_ready = Signal(str, str, int, object)  # task_id, spec_json, applied_rot, val_result (before custom_script)
    finished = Signal(str, str, int, object, str)  # task_id, spec_json, applied_rot, val_result, custom_script
    failed = Signal(str, str)
    settled = Signal()


class GeminiAnalyzeRunnable(QRunnable):
    """Concurrent worker for Gemini API or Antigravity CLI blueprint reading + physics check."""

    def __init__(
        self,
        cfg: AppConfig,
        task: TaskRecord,
        bom_hint: Optional[Dict] = None,
        cancel_event: Optional[threading.Event] = None,
        repair_feedback: str = "",
        previous_spec: Optional[BlueprintSpec] = None,
        previous_script: str = "",
        force_auto_build: bool = False,
    ):
        super().__init__()
        self.cfg = dataclasses.replace(cfg)
        self.task = task
        self.bom_hint = bom_hint
        self._cancel_event = cancel_event
        self.repair_feedback = str(repair_feedback or "")
        self.previous_spec = previous_spec
        self.previous_script = str(previous_script or "")
        self.force_auto_build = bool(force_auto_build)
        self.signals = GeminiAnalyzeSignals()

    def _is_cancelled(self) -> bool:
        return (self._cancel_event is not None and self._cancel_event.is_set()) or (
            self.cfg.ai_engine == "antigravity_cli" and AntigravityCLIAgent.is_cancelled()
        )

    def run(self):
        tid = self.task.task_id

        def _emit_progress(msg: str) -> None:
            if not self._is_cancelled():
                _safe_emit(self.signals, self.signals.progress, tid, msg)

        try:
            if self._is_cancelled():
                return
            _safe_emit(self.signals, self.signals.started, tid)

            agent = _make_agent(self.cfg)
            cancel_kw = {"cancel_event": self._cancel_event} if isinstance(agent, AntigravityCLIAgent) else {}
            merged_hint = dict(self.bom_hint or {})
            fallback_dno = (
                (self.task.drawing_number or "").strip()
                or (merged_hint.get("drawing_number") or "").strip()
                or guess_drawing_no_from_filename(self.task.source_path or self.task.image_path)
            )
            if fallback_dno and not (merged_hint.get("drawing_number") or "").strip():
                merged_hint["drawing_number"] = fallback_dno
            if self.task.vector_summary:
                merged_hint["vector_summary"] = self.task.vector_summary
            if self.task.dxf_path:
                merged_hint["dxf_path"] = self.task.dxf_path
            if self.task.part_crop_path:
                merged_hint["part_crop_path"] = self.task.part_crop_path

            is_qa_repair_pass = bool(self.repair_feedback.strip())
            spec, applied_rot = _call_analyze_blueprint(
                agent,
                self.task.image_path,
                current_rotation_deg=self.task.rotation_deg,
                bom_hint=merged_hint or None,
                auto_retry_upright=not is_qa_repair_pass,
                progress_cb=_emit_progress,
                repair_feedback=self.repair_feedback,
                previous_spec=self.previous_spec,
                **cancel_kw,
            )
            if not (spec.drawing_number or "").strip() and fallback_dno:
                spec.drawing_number = fallback_dno
            val = validate_blueprint_spec(spec)

            # Stage-1 physics self-check retry loop (initial analyze pass only)
            if not is_qa_repair_pass:
                max_sc = max(0, int(self.cfg.auto_spec_self_check_retries))
                for sc_round in range(1, max_sc + 1):
                    if self._is_cancelled():
                        return
                    need_retry, reasons = needs_spec_self_check_retry(spec, val)
                    if not need_retry:
                        break
                    _emit_progress(
                        f"阶段1物理自检第 {sc_round}/{max_sc} 轮重读修正（{'；'.join(reasons[:2])}）..."
                    )
                    reason_text = "\n".join(f"- {r}" for r in reasons)
                    try:
                        cand_spec, _cand_rot = _call_analyze_blueprint(
                            agent,
                            self.task.image_path,
                            current_rotation_deg=applied_rot,
                            bom_hint=merged_hint or None,
                            auto_retry_upright=False,
                            progress_cb=_emit_progress,
                            repair_feedback=reason_text,
                            previous_spec=spec,
                            **cancel_kw,
                        )
                    except Exception as sc_exc:
                        if self._is_cancelled():
                            return
                        _emit_progress(f"阶段1自检第 {sc_round} 轮重读跳过（保留初识规格）: {sc_exc}")
                        break
                    if self._is_cancelled():
                        return
                    if not (cand_spec.drawing_number or "").strip() and fallback_dno:
                        cand_spec.drawing_number = fallback_dno
                    cand_val = validate_blueprint_spec(cand_spec)
                    if is_better_or_equal_spec_candidate(cand_spec, cand_val, spec, val):
                        spec = cand_spec
                        val = cand_val

            if self._is_cancelled():
                return
            spec_json = spec.model_dump_json(indent=2)

            custom_code = ""
            if spec.category == "custom_script":
                if self._is_cancelled():
                    return
                # Emit intermediate spec immediately so user sees recognized dimensions right away!
                _safe_emit(self.signals, self.signals.spec_ready, tid, spec_json, applied_rot, val)
                script_extra: Dict[str, object] = {}
                if is_qa_repair_pass:
                    script_extra["previous_error"] = self.repair_feedback
                    script_extra["previous_code"] = self.previous_script
                script_resp = _call_generate_custom_sw_script(
                    agent,
                    spec,
                    image_path=self.task.image_path,
                    rotation_deg=applied_rot,
                    source_dxf_path=self.task.dxf_path,
                    vector_summary=self.task.vector_summary,
                    part_crop_path=self.task.part_crop_path,
                    progress_cb=_emit_progress,
                    **script_extra,
                    **cancel_kw,
                )
                custom_code = script_resp.python_code

            if self._is_cancelled():
                return
            _safe_emit(self.signals, self.signals.finished, tid, spec_json, applied_rot, val, custom_code)
        except Exception as e:
            if self._is_cancelled():
                return
            _safe_emit(self.signals, self.signals.failed, tid, f"{e}\n{traceback.format_exc(limit=3)}")
        finally:
            _safe_emit(self.signals, self.signals.settled)


class GeminiQASignals(QObject):
    started = Signal(str)
    progress = Signal(str, str)
    finished = Signal(str, object)  # task_id, QAReport
    failed = Signal(str, str)
    settled = Signal()


class GeminiQARunnable(QRunnable):
    """Concurrent visual QA worker comparing original scan vs generated SW drawing PNG."""

    def __init__(
        self,
        cfg: AppConfig,
        task: TaskRecord,
        cancel_event: Optional[threading.Event] = None,
    ):
        super().__init__()
        self.cfg = dataclasses.replace(cfg)
        self.task = task
        self._cancel_event = cancel_event
        self.signals = GeminiQASignals()

    def _is_cancelled(self) -> bool:
        return (self._cancel_event is not None and self._cancel_event.is_set()) or (
            self.cfg.ai_engine == "antigravity_cli" and AntigravityCLIAgent.is_cancelled()
        )

    def run(self):
        tid = self.task.task_id

        def _emit_progress(msg: str) -> None:
            if not self._is_cancelled():
                _safe_emit(self.signals, self.signals.progress, tid, msg)

        try:
            if self._is_cancelled():
                return
            _safe_emit(self.signals, self.signals.started, tid)

            agent = _make_agent(self.cfg)
            cancel_kw = {"cancel_event": self._cancel_event} if isinstance(agent, AntigravityCLIAgent) else {}
            report = _call_qa_compare_drawing(
                agent,
                orig_image_path=self.task.image_path,
                orig_rotation_deg=self.task.rotation_deg,
                generated_drw_png_path=self.task.preview_drw_path,
                spec=self.task.get_spec(),
                progress_cb=_emit_progress,
                generated_3d_png_path=self.task.preview_3d_path,
                part_crop_path=self.task.part_crop_path,
                **cancel_kw,
            )
            if self._is_cancelled():
                return
            _safe_emit(self.signals, self.signals.finished, tid, report)
        except Exception as e:
            if self._is_cancelled():
                return
            _safe_emit(self.signals, self.signals.failed, tid, f"{e}")
        finally:
            _safe_emit(self.signals, self.signals.settled)


class SolidWorksQueueWorker(QThread):
    """
    Dedicated single-threaded STA COM queue for SolidWorks 2025/2026.
    Ensures zero COM thread/ActiveDoc collisions while prioritizing interactive
    requests ("open", "check") and single-part rebuilds ahead of batch builds.
    """

    PRIORITY_QUIT: int = 0
    PRIORITY_INTERACTIVE: int = 10
    PRIORITY_SINGLE_BUILD: int = 20
    PRIORITY_BATCH_BUILD: int = 30

    sw_connection_changed = Signal(bool, str)
    task_started = Signal(str)
    task_log = Signal(str, str)
    task_finished = Signal(str, object, str)  # task_id, BuildOutput, final_custom_script
    task_failed = Signal(str, str)

    def __init__(self, cfg: AppConfig):
        super().__init__()
        self.cfg = dataclasses.replace(cfg)
        self._cond = threading.Condition()
        self._pending: List[Tuple[int, int, str, object]] = []
        self._seq: int = 0
        self._stop_flag: bool = False
        self._build_generation: int = 0
        self._active_cmd: Optional[str] = None
        self._active_build_task_id: Optional[str] = None
        self._active_build_gen: Optional[int] = None
        self._active_script_cancel: Optional[threading.Event] = None

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq += 1
        return seq

    @staticmethod
    def _normalize_path_key(filepath: str) -> str:
        return os.path.normcase(os.path.abspath(filepath))

    def update_config(self, cfg: AppConfig) -> None:
        with self._cond:
            self.cfg = dataclasses.replace(cfg)

    def enqueue_check_connection(self) -> bool:
        with self._cond:
            if self._stop_flag:
                return False
            if any(cmd == "check" for _prio, _seq, cmd, _payload in self._pending):
                return False
            heapq.heappush(
                self._pending,
                (self.PRIORITY_INTERACTIVE, self._next_seq(), "check", None),
            )
            self._cond.notify()
            return True

    def enqueue_open_file(self, filepath: str) -> bool:
        norm_key = self._normalize_path_key(filepath)
        with self._cond:
            if self._stop_flag:
                return False
            for _prio, _seq, cmd, payload in self._pending:
                if cmd == "open" and self._normalize_path_key(str(payload)) == norm_key:
                    return False
            heapq.heappush(
                self._pending,
                (self.PRIORITY_INTERACTIVE, self._next_seq(), "open", filepath),
            )
            self._cond.notify()
            return True

    def enqueue_build(self, task: TaskRecord, *, high_priority: bool = False) -> bool:
        task_copy = task.model_copy(deep=True)
        prio = self.PRIORITY_SINGLE_BUILD if high_priority else self.PRIORITY_BATCH_BUILD
        with self._cond:
            if self._stop_flag:
                return False
            for idx, (old_prio, old_seq, cmd, payload) in enumerate(self._pending):
                if cmd == "build" and isinstance(payload, tuple) and len(payload) == 2:
                    _gen, existing_task = payload
                    if existing_task.task_id == task_copy.task_id:
                        new_prio = min(old_prio, prio)
                        new_seq = self._next_seq() if new_prio < old_prio else old_seq
                        self._pending[idx] = (
                            new_prio,
                            new_seq,
                            "build",
                            (self._build_generation, task_copy),
                        )
                        heapq.heapify(self._pending)
                        self._cond.notify()
                        return False
            heapq.heappush(
                self._pending,
                (prio, self._next_seq(), "build", (self._build_generation, task_copy)),
            )
            self._cond.notify()
            return True

    def clear_pending_builds(self) -> int:
        with self._cond:
            self._build_generation += 1
            if self._active_script_cancel is not None:
                self._active_script_cancel.set()
            before = len(self._pending)
            self._pending = [item for item in self._pending if item[2] != "build"]
            removed = before - len(self._pending)
            if removed:
                heapq.heapify(self._pending)
            return removed

    def is_building(self) -> bool:
        with self._cond:
            return self._active_cmd == "build"

    def active_build_task_id(self) -> Optional[str]:
        with self._cond:
            return self._active_build_task_id

    def pending_build_count(self) -> int:
        with self._cond:
            return sum(1 for item in self._pending if item[2] == "build")

    def is_busy_with_builds(self) -> bool:
        with self._cond:
            return self._active_cmd == "build" or any(item[2] == "build" for item in self._pending)

    def is_stopping(self) -> bool:
        with self._cond:
            return self._stop_flag

    def shutdown(self, timeout_ms: int = 4000) -> bool:
        with self._cond:
            self._stop_flag = True
            self._build_generation += 1
            if self._active_script_cancel is not None:
                self._active_script_cancel.set()
            self._pending.clear()
            heapq.heappush(self._pending, (self.PRIORITY_QUIT, self._next_seq(), "quit", None))
            self._cond.notify_all()
        return bool(self.wait(timeout_ms))

    def _is_build_cancelled(self, cancel_ev: threading.Event, build_gen: int) -> bool:
        if cancel_ev.is_set():
            return True
        with self._cond:
            return build_gen != self._build_generation or self._stop_flag

    def _pop_next_command(self, timeout: float = 0.3) -> Optional[Tuple[str, object, AppConfig]]:
        with self._cond:
            if not self._pending and not self._stop_flag:
                self._cond.wait(timeout=timeout)
            if self._stop_flag:
                return ("quit", None, self.cfg)
            while self._pending:
                _prio, _seq, cmd, payload = heapq.heappop(self._pending)
                if cmd == "quit":
                    return ("quit", None, self.cfg)
                if cmd == "build":
                    if not isinstance(payload, tuple) or len(payload) != 2:
                        continue
                    gen, task = payload
                    if gen != self._build_generation:
                        continue
                    self._active_cmd = "build"
                    self._active_build_task_id = task.task_id
                    self._active_build_gen = gen
                    self._active_script_cancel = threading.Event()
                    return ("build", task, self.cfg)
                self._active_cmd = cmd
                self._active_build_task_id = None
                self._active_build_gen = None
                self._active_script_cancel = None
                return (cmd, payload, self.cfg)
            return None

    def run(self):
        try:
            import pythoncom as _pythoncom
        except ImportError:
            _pythoncom = None

        com_initialized = False
        if _pythoncom is not None:
            _pythoncom.CoInitialize()
            com_initialized = True

        engine = None
        try:
            with self._cond:
                init_cfg = dataclasses.replace(self.cfg)
            engine_params = inspect.signature(SolidWorksEngine.__init__).parameters
            if "manage_com" in engine_params:
                engine = SolidWorksEngine(init_cfg, manage_com=False)
            else:
                engine = SolidWorksEngine(init_cfg)
            ok, msg = engine.connect()
            _safe_emit(self, self.sw_connection_changed, ok, msg)

            while True:
                item = self._pop_next_command(timeout=0.3)
                if item is None:
                    continue
                cmd, payload, cmd_cfg = item
                engine.cfg = cmd_cfg
                if cmd == "quit":
                    break

                try:
                    if cmd == "check":
                        ok, msg = engine.connect()
                        _safe_emit(self, self.sw_connection_changed, ok, msg)
                        continue

                    if cmd == "open":
                        try:
                            engine.open_document_in_ui(str(payload))
                            _safe_emit(self, self.task_log, "", f"已在 SolidWorks 中打开: {payload}")
                        except Exception as e:
                            _safe_emit(self, self.task_log, "", f"打开文件失败: {e}")
                        continue

                    if cmd == "build":
                        task: TaskRecord = payload
                        tid = task.task_id
                        with self._cond:
                            cmd_cancel = self._active_script_cancel
                            cmd_gen = self._active_build_gen
                        if cmd_cancel is None:
                            cmd_cancel = threading.Event()
                        if cmd_gen is None:
                            with self._cond:
                                cmd_gen = self._build_generation
                        _safe_emit(self, self.task_started, tid)
                        try:
                            spec = task.get_spec()
                            if spec is None:
                                raise ValueError("缺少有效结构化参数 JSON，请先执行识图或加载预设。")

                            script = task.custom_script or ""
                            retries = max(0, int(cmd_cfg.auto_repair_script_retries)) if spec.category == "custom_script" else 0
                            out: Optional[BuildOutput] = None

                            can_repair = (
                                (cmd_cfg.ai_engine == "gemini_api" and bool(cmd_cfg.resolve_api_key()))
                                or (cmd_cfg.ai_engine == "antigravity_cli" and AntigravityCLIAgent(cmd_cfg, ignore_global_cancel=True).is_available()[0])
                            )

                            if spec.category == "custom_script" and not script.strip() and can_repair:
                                _safe_emit(
                                    self,
                                    self.task_log,
                                    tid,
                                    "当前任务为自定义异形件且尚未生成建模脚本，正在调用智能体生成 SolidWorks 脚本...",
                                )
                                agent = _make_agent(cmd_cfg, ignore_global_cancel=True)
                                cancel_kw = {"cancel_event": cmd_cancel} if isinstance(agent, AntigravityCLIAgent) else {}
                                gen = _call_generate_custom_sw_script(
                                    agent,
                                    spec,
                                    image_path=task.image_path,
                                    rotation_deg=task.rotation_deg,
                                    source_dxf_path=task.dxf_path,
                                    vector_summary=task.vector_summary,
                                    part_crop_path=task.part_crop_path,
                                    **cancel_kw,
                                )
                                if self._is_build_cancelled(cmd_cancel, cmd_gen):
                                    raise RuntimeError("建模任务已被用户取消。")
                                script = gen.python_code

                            for attempt in range(retries + 1):
                                if self._is_build_cancelled(cmd_cancel, cmd_gen):
                                    raise RuntimeError("建模任务已被用户取消。")
                                try:
                                    out = _call_build_part_and_drawing(
                                        engine,
                                        spec,
                                        custom_script=script,
                                        source_dxf_path=task.dxf_path,
                                        log_cb=lambda m, _t=tid: _safe_emit(self, self.task_log, _t, m),
                                        output_subdir=task.source_group,
                                        preview_tag=task.task_id,
                                    )
                                    break
                                except Exception as e:
                                    last_err = f"{e}\n{traceback.format_exc(limit=4)}"
                                    if (
                                        spec.category == "custom_script"
                                        and isinstance(e, CustomScriptExecutionError)
                                        and attempt < retries
                                        and can_repair
                                    ):
                                        if self._is_build_cancelled(cmd_cancel, cmd_gen):
                                            raise RuntimeError("建模任务已被用户取消。")
                                        _safe_emit(
                                            self,
                                            self.task_log,
                                            tid,
                                            f"自定义脚本第 {attempt+1} 次执行报错，正在调用智能体自动修复...",
                                        )
                                        agent = _make_agent(cmd_cfg, ignore_global_cancel=True)
                                        cancel_kw = {"cancel_event": cmd_cancel} if isinstance(agent, AntigravityCLIAgent) else {}
                                        fixed = _call_generate_custom_sw_script(
                                            agent,
                                            spec,
                                            image_path=task.image_path,
                                            rotation_deg=task.rotation_deg,
                                            previous_error=last_err,
                                            previous_code=script,
                                            source_dxf_path=task.dxf_path,
                                            vector_summary=task.vector_summary,
                                            part_crop_path=task.part_crop_path,
                                            **cancel_kw,
                                        )
                                        if self._is_build_cancelled(cmd_cancel, cmd_gen):
                                            raise RuntimeError("建模任务已被用户取消。")
                                        script = fixed.python_code
                                    else:
                                        raise

                            assert out is not None
                            _safe_emit(self, self.task_finished, tid, out, script)
                        except Exception as e:
                            _safe_emit(self, self.task_failed, tid, f"{e}")
                finally:
                    with self._cond:
                        self._active_cmd = None
                        self._active_build_task_id = None
                        self._active_build_gen = None
                        self._active_script_cancel = None
        finally:
            try:
                if engine is not None:
                    shutdown_fn = getattr(engine, "shutdown", None)
                    if callable(shutdown_fn):
                        shutdown_fn()
                    engine.sw = None
                    engine._empty = None
            finally:
                if com_initialized and _pythoncom is not None:
                    try:
                        _pythoncom.CoUninitialize()
                    except Exception:
                        pass


class ImportIngestWorker(QThread):
    """Sequential background worker for non-raster CAD/WMF/PDF/DWF ingestion.

    Runs sequentially rather than in parallel because matplotlib (used by ezdxf
    rendering) is not thread-safe.
    """

    progress = Signal(int, int, str)  # done_index, total, filename
    item_ready = Signal(object)  # TaskRecord
    item_failed = Signal(str, str)  # filename, error_message
    batch_finished = Signal(int, int, bool)  # added, failed, cancelled

    def __init__(
        self,
        items: List[Tuple[str, str]],
        output_dir: str,
        bom_data: Dict[str, Dict],
        parent: Optional[QObject] = None,
    ):
        super().__init__(parent)
        self.items: List[Tuple[str, str]] = list(items)
        self.output_dir: str = output_dir
        self.bom_data: Dict[str, Dict] = {k: dict(v) for k, v in (bom_data or {}).items()}
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def shutdown(self, timeout_ms: int = 3000) -> bool:
        self.cancel()
        return bool(self.wait(timeout_ms))

    def run(self) -> None:
        total = len(self.items)
        added = 0
        failed = 0
        cancelled = False
        try:
            for idx, (raw_path, group) in enumerate(self.items, start=1):
                if self._cancel_event.is_set():
                    cancelled = True
                    break
                ap = os.path.abspath(raw_path)
                name = Path(ap).name
                _safe_emit(self, self.progress, idx, total, name)
                try:
                    ing = ingest_source_file(ap, self.output_dir)
                except Exception as e:
                    failed += 1
                    _safe_emit(self, self.item_failed, name, str(e))
                    continue

                if self._cancel_event.is_set():
                    cancelled = True
                    break

                dno = guess_drawing_no_from_filename(ap)
                tb_fb = extract_bom_fallback_from_title_attrs(getattr(ing, "title_block_attrs", {}) or {})
                norm = normalize_drawing_no(dno)
                bom_hit = self.bom_data.get(norm, {})
                if not bom_hit and tb_fb.get("drawing_number"):
                    bom_hit = self.bom_data.get(normalize_drawing_no(tb_fb["drawing_number"]), {})
                note_init = ing.vector_summary[:180] if ing.vector_summary else ""
                file_md5 = ""
                file_size = 0
                file_mtime_ns = 0
                try:
                    file_md5, file_size, file_mtime_ns = compute_file_md5(ap)
                except OSError:
                    pass
                task = TaskRecord(
                    task_id=str(uuid.uuid4())[:8],
                    drawing_number=bom_hit.get("drawing_number") or tb_fb.get("drawing_number") or dno,
                    part_name=bom_hit.get("part_name") or tb_fb.get("part_name", ""),
                    material=bom_hit.get("material") or tb_fb.get("material", ""),
                    bom_qty=bom_hit.get("qty") or tb_fb.get("qty", ""),
                    bom_weight_kg=bom_hit.get("weight_kg"),
                    image_path=ing.render_png_path,
                    source_path=ing.source_path,
                    source_kind=ing.source_kind,
                    source_group=group,
                    dxf_path=ing.dxf_path,
                    part_crop_path=getattr(ing, "part_crop_png_path", "") or "",
                    vector_summary=ing.vector_summary,
                    notes=note_init,
                    file_md5=file_md5,
                    file_size=file_size,
                    file_mtime_ns=file_mtime_ns,
                )
                added += 1
                _safe_emit(self, self.item_ready, task)
        finally:
            if self._cancel_event.is_set():
                cancelled = True
            _safe_emit(self, self.batch_finished, added, failed, cancelled)
