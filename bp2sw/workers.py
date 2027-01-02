"""Qt background workers: concurrent Gemini/Antigravity QThreadPool + single-thread STA SolidWorks queue."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
import dataclasses
import heapq
import inspect
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Sequence, Set, Tuple

import shiboken6
from PySide6.QtCore import QObject, QRunnable, QThread, Signal

logger = logging.getLogger(__name__)

from .antigravity_agent import AntigravityCLIAgent
from .cad_ingest import extract_bom_fallback_from_title_attrs, ingest_source_file
from .config import AppConfig
from .defect_patch import (
    REWORK_LESSONS_HEADER,
    ScriptPatchApplyError,
    apply_script_patch,
    crop_defect_regions,
    filter_issues_for_rework,
    format_recent_rework_lessons,
    is_2d_annotation_only_issues,
    merge_incremental_drawing_annotations,
)
from .excel_tracker import (
    guess_drawing_no_from_filename,
    is_placeholder_drawing_no,
    normalize_drawing_no,
    resolve_best_drawing_no,
)
from .gemini_agent import GeminiBlueprintAgent
from .model_router import resolve_stubborn_escalation_model
from .openai_agent import CodexCLIAgent, OpenAICompatibleAgent
from .physics_validator import (
    is_better_or_equal_spec_candidate,
    needs_spec_self_check_retry,
    validate_blueprint_spec,
)
from .quality_score import parse_task_qa_issues
from .project_store import (
    EquipmentProjectPackage,
    ProjectStoreError,
    ReconcileModifiedItem,
    ReconciliationReport,
    compute_file_md5,
    reconcile_imported_tasks,
)
from .schemas import (
    BlueprintSpec,
    DrawingDimensionItem,
    DrawingViewPlan,
    QAIssue,
    QAReport,
    TaskRecord,
    TokenUsageStats,
    coerce_non_neg_int,
    format_non_part_skip_reason,
    format_qa_issues_for_patch,
    is_non_part_spec,
    is_task_non_part,
)
from .sw_engine import BuildOutput, CustomScriptExecutionError, SolidWorksEngine, sanitize_filename
from .sw_remote import RemoteSWClient

_SW_TIMEOUT_ERROR_PREFIX = "SolidWorks 建模超时"


class _SWBuildTimeoutError(RuntimeError):
    """Internal sentinel raised when the per-task SW anti-hang watchdog recycled a hung instance."""


@dataclasses.dataclass
class _WatchdogEntry:
    worker_idx: int
    task_id: str
    drawing_number: str
    start_mono: float
    timeout_sec: float
    engine: object
    owned_pid: Optional[int]
    owns_process: bool
    project_id: str = ""
    timed_out: bool = False
    warned_attached: bool = False


def _build_key(project_id: str, tid: str) -> str:
    """Build a collision-free internal queue key while preserving bare task_id in standalone mode."""
    return f"{project_id}::{tid}" if project_id else tid


_SHARED_POOL_CFG_KEYS: Tuple[str, ...] = (
    "sw_execution_mode",
    "sw_connect_on_startup",
    "sw_remote_url",
    "sw_remote_token",
    "sw_remote_timeout_sec",
    "sw_parallel_workers",
    "sw_headless_mode",
    "sw_launch_policy",
    "sw_hide_documents",
    "sw_suppress_dialogs",
    "sw_export_previews_in_headless",
    "sw_close_on_exit",
    "sw_aux_recycle_every",
    "sw_task_timeout_sec",
)


def _sw_mode_idle_status(cfg: AppConfig) -> Tuple[bool, str]:
    mode = getattr(cfg, "sw_execution_mode", "local")
    if mode == "disabled":
        return False, "仅识图与工艺模式（免 SW）"
    if mode == "remote":
        url = (getattr(cfg, "sw_remote_url", "") or "").strip()
        return False, f"远程 SW 建模机（待检测: {url or '未配置地址'}）"
    return False, "SolidWorks: 未连接（按需连接）"


def _probe_remote_health(cfg: AppConfig) -> Tuple[bool, str]:
    try:
        return RemoteSWClient(cfg).check_health()
    except ValueError as exc:
        return False, f"远程 SW 配置错误: {exc}"
    except Exception as exc:
        return False, f"远程 SW 建模机不可达: {exc}"


def _merge_build_cfg(pool_cfg: AppConfig, project_cfg: Optional[AppConfig]) -> AppConfig:
    """Overlay shared SW-pool controls from `pool_cfg` onto an immutable per-build `project_cfg`."""
    if project_cfg is None:
        return dataclasses.replace(pool_cfg)
    shared_overrides = {key: getattr(pool_cfg, key) for key in _SHARED_POOL_CFG_KEYS}
    return dataclasses.replace(project_cfg, **shared_overrides)


def _unpack_build_payload(
    payload: object,
) -> Optional[Tuple[int, TaskRecord, str, Optional[AppConfig]]]:
    """Decode legacy 2/3-tuple or multi-project 4-tuple build payload."""
    if not isinstance(payload, tuple):
        return None
    if len(payload) == 2:
        gen, task = payload
        return (int(gen), task, "", None)
    if len(payload) == 3:
        gen, task, proj_id = payload
        return (int(gen), task, str(proj_id or ""), None)
    if len(payload) == 4:
        gen, task, proj_id, cfg_snap = payload
        snap = cfg_snap if isinstance(cfg_snap, AppConfig) else None
        return (int(gen), task, str(proj_id or ""), snap)
    return None


def _format_timeout_sec(timeout_sec: float) -> str:
    if timeout_sec >= 1.0 and abs(timeout_sec - round(timeout_sec)) < 1e-6:
        return str(int(round(timeout_sec)))
    return f"{timeout_sec:.2f}".rstrip("0").rstrip(".")


def _terminate_owned_sw_process(engine: object, pid: int) -> None:
    """Terminate ONLY an exact child SW process owned by `engine`; never touch user-opened SW."""
    if not bool(getattr(engine, "_owns_sw_process", False)):
        return
    valid_pid = _valid_pid(pid)
    if valid_pid is None:
        return
    proc = getattr(engine, "_spawned_proc", None)
    if proc is not None:
        term_fn = getattr(engine, "_terminate_spawned_proc", None)
        if callable(term_fn):
            try:
                params = inspect.signature(term_fn).parameters
                if "grace_s" in params:
                    term_fn(proc, grace_s=0.0)
                else:
                    term_fn(proc)
            except (TypeError, ValueError):
                term_fn(proc)
            return
        try:
            proc.kill()
        except OSError:
            pass
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(valid_pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("Watchdog taskkill /PID %d /T /F skipped: %s", valid_pid, exc)
    else:
        try:
            os.kill(valid_pid, signal.SIGKILL)
        except OSError:
            pass

_FATAL_COM_ERROR_MARKERS = (
    "-2147417851",
    "-2147023174",
    "-2147220995",
    "-2147418111",
    "RPC_E_SERVERFAULT",
    "独立并发 SolidWorks 实例已断开",
)


_CANCEL_AWARE_AGENTS = (AntigravityCLIAgent, OpenAICompatibleAgent, CodexCLIAgent)


def _resolve_stubborn_task_ai_cfg(
    base_cfg: AppConfig,
    task: TaskRecord,
    *,
    stage: Literal["analyze", "script"],
) -> Tuple[AppConfig, str]:
    """Return an ephemeral high-tier AppConfig clone for a single stubborn task without mutating base_cfg."""
    if not getattr(base_cfg, "auto_escalate_stubborn_rework", True):
        return base_cfg, ""
    rework_fail_count = coerce_non_neg_int(getattr(task, "rework_fail_count", 0))
    qa_repair_round = coerce_non_neg_int(getattr(task, "qa_repair_round", 0))
    eng = (base_cfg.ai_engine or "").strip().lower()
    if eng == "antigravity_cli":
        configured_model = base_cfg.resolve_agy_model(for_script=(stage == "script"))
    elif eng == "gemini_api":
        configured_model = base_cfg.gemini_model
    elif eng == "openai_api":
        configured_model = (
            (base_cfg.openai_script_model or base_cfg.openai_model)
            if stage == "script"
            else base_cfg.openai_model
        )
    elif eng == "codex_cli":
        configured_model = (
            (base_cfg.codex_script_model or base_cfg.codex_model)
            if stage == "script"
            else base_cfg.codex_model
        )
    else:
        configured_model = ""

    esc = resolve_stubborn_escalation_model(
        base_cfg.ai_engine,
        configured_model,
        base_cfg.timeout_ms,
        rework_fail_count=rework_fail_count,
        qa_repair_round=qa_repair_round,
        is_local_openai=(eng == "openai_api" and base_cfg.is_local_openai_base_url()),
    )
    if esc is None:
        return base_cfg, ""
    target_model, esc_timeout_ms, reason = esc
    updates: Dict[str, Any] = {"timeout_ms": esc_timeout_ms}
    if eng == "antigravity_cli":
        updates["agy_model"] = target_model
        updates["agy_script_model"] = target_model
    elif eng == "gemini_api":
        updates["gemini_model"] = target_model
    elif eng == "openai_api":
        updates["openai_model"] = target_model
        updates["openai_script_model"] = target_model
    elif eng == "codex_cli":
        updates["codex_model"] = target_model
        updates["codex_script_model"] = target_model
    msg = (
        f"[顽固件单件升档] {reason} -> {target_model}"
        f"（仅升档本零件，后续其他零件保持原配置 {configured_model or '默认'}）"
    )
    return dataclasses.replace(base_cfg, **updates), msg


def _make_agent(cfg: AppConfig, *, ignore_global_cancel: bool = False):
    if cfg.ai_engine == "antigravity_cli":
        return AntigravityCLIAgent(cfg, ignore_global_cancel=ignore_global_cancel)
    if cfg.ai_engine == "openai_api":
        return OpenAICompatibleAgent(cfg, ignore_global_cancel=ignore_global_cancel)
    if cfg.ai_engine == "codex_cli":
        return CodexCLIAgent(cfg, ignore_global_cancel=ignore_global_cancel)
    return GeminiBlueprintAgent(cfg)


def _drain_usage(agent: object) -> TokenUsageStats:
    drain = getattr(agent, "consume_usage", None)
    if not callable(drain):
        drain = getattr(agent, "drain_usage", None)
    if not callable(drain):
        return TokenUsageStats()
    try:
        snap = drain()
    except Exception:
        return TokenUsageStats()
    return snap if isinstance(snap, TokenUsageStats) else TokenUsageStats()


def _can_use_ai_script(cfg: AppConfig) -> bool:
    if cfg.ai_engine == "gemini_api":
        return bool(cfg.resolve_api_key())
    if cfg.ai_engine == "antigravity_cli":
        return AntigravityCLIAgent(cfg, ignore_global_cancel=True).is_available()[0]
    if cfg.ai_engine == "openai_api":
        try:
            cfg.resolve_openai_base_url()
        except ValueError:
            return False
        return bool(cfg.resolve_openai_api_key()) or cfg.is_local_openai_base_url()
    if cfg.ai_engine == "codex_cli":
        return bool(CodexCLIAgent.resolve_codex_binary(cfg.codex_cli_path))
    return False


def _prefetch_window_size(cfg: AppConfig) -> int:
    max_ai = max(1, int(cfg.max_gemini_workers))
    sw_n = max(1, int(cfg.sw_parallel_workers))
    return max(2, min(max_ai, sw_n * 2))


def _valid_pid(val: object) -> Optional[int]:
    return val if (isinstance(val, int) and not isinstance(val, bool) and val > 0) else None


def _instantiate_sw_engine(cfg: AppConfig, *, manage_com: bool = False):
    engine_params = inspect.signature(SolidWorksEngine.__init__).parameters
    if "manage_com" in engine_params:
        return SolidWorksEngine(cfg, manage_com=manage_com)
    return SolidWorksEngine(cfg)


def _call_engine_connect(
    engine,
    *,
    avoid_pids: Optional[Set[int]] = None,
    cancel_event: Optional[threading.Event] = None,
    keep_minimized_visible: Optional[bool] = None,
) -> Tuple[bool, str]:
    """Call engine.connect passing optional isolation kwargs only when accepted."""
    params = inspect.signature(engine.connect).parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: Dict[str, object] = {}
    if (has_var_kw or "avoid_pids" in params) and avoid_pids is not None:
        kwargs["avoid_pids"] = avoid_pids
    if (has_var_kw or "cancel_event" in params) and cancel_event is not None:
        kwargs["cancel_event"] = cancel_event
    if (has_var_kw or "keep_minimized_visible" in params) and keep_minimized_visible is not None:
        kwargs["keep_minimized_visible"] = keep_minimized_visible
    return engine.connect(**kwargs)


def _safe_engine_shutdown(engine, close_owned_sw: Optional[bool] = None) -> None:
    if engine is None:
        return
    shutdown_fn = getattr(engine, "shutdown", None)
    if callable(shutdown_fn):
        if close_owned_sw is not None:
            try:
                params = inspect.signature(shutdown_fn).parameters
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                if has_var_kw or "close_owned_sw" in params:
                    shutdown_fn(close_owned_sw=close_owned_sw)
                else:
                    shutdown_fn()
            except (TypeError, ValueError):
                shutdown_fn()
        else:
            shutdown_fn()
    engine.sw = None
    engine._empty = None


def _call_build_part_and_drawing(
    engine,
    spec: BlueprintSpec,
    custom_script: str,
    source_dxf_path: str,
    log_cb,
    output_subdir: str = "",
    preview_tag: str = "",
    source_path: str = "",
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
    if source_path and (has_var_kw or "source_path" in params):
        kwargs["source_path"] = source_path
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


def _call_generate_custom_sw_script(
    agent,
    spec: BlueprintSpec,
    *,
    part_crop_path: str = "",
    progress_cb=None,
    **kwargs,
):
    """Call agent.generate_custom_sw_script forwarding optional part_crop_path/progress_cb only when supported."""
    opt: Dict[str, object] = {}
    if part_crop_path:
        opt["part_crop_path"] = part_crop_path
    if progress_cb is not None:
        opt["progress_cb"] = progress_cb
    if opt:
        kwargs.update(_filter_supported_kwargs(agent.generate_custom_sw_script, opt))
    return agent.generate_custom_sw_script(spec, **kwargs)


def _call_patch_custom_sw_script(
    agent,
    spec: BlueprintSpec,
    base_script: str,
    defect_instructions: str,
    *,
    overview_image_path: str = "",
    crop_image_paths: Sequence[str] = (),
    crop_labels: Sequence[str] = (),
    source_dxf_path: str = "",
    vector_summary: str = "",
    previous_patch_error: str = "",
    progress_cb=None,
    cancel_event: Optional[threading.Event] = None,
):
    """Call agent.patch_custom_sw_script forwarding only kwargs accepted by the agent implementation."""
    opt: Dict[str, object] = {
        "overview_image_path": overview_image_path,
        "crop_image_paths": crop_image_paths,
        "crop_labels": crop_labels,
        "source_dxf_path": source_dxf_path,
        "vector_summary": vector_summary,
        "previous_patch_error": previous_patch_error,
    }
    if progress_cb is not None:
        opt["progress_cb"] = progress_cb
    if cancel_event is not None:
        opt["cancel_event"] = cancel_event
    filtered = _filter_supported_kwargs(agent.patch_custom_sw_script, opt)
    return agent.patch_custom_sw_script(spec, base_script, defect_instructions, **filtered)


def _coerce_patch_issues(payload: Optional[Dict[str, Any]], task: TaskRecord) -> List[QAIssue]:
    raw_issues = payload.get("target_issues") if isinstance(payload, dict) else None
    if isinstance(raw_issues, list) and raw_issues:
        parsed: List[QAIssue] = []
        for item in raw_issues:
            if isinstance(item, QAIssue):
                parsed.append(item)
            elif isinstance(item, dict):
                try:
                    parsed.append(QAIssue.model_validate(item))
                except Exception:
                    continue
        if parsed:
            return parsed
    return parse_task_qa_issues(task)


def _merge_script_drawing_metadata(spec: BlueprintSpec, script_resp: object) -> BlueprintSpec:
    """Merge non-empty drawing_annotations and non-None drawing_views from CustomScriptResponse into spec."""
    updates: Dict[str, object] = {}
    anns = getattr(script_resp, "drawing_annotations", None)
    if isinstance(anns, list) and anns:
        valid_anns = [a for a in anns if isinstance(a, DrawingDimensionItem)]
        if valid_anns:
            updates["drawing_annotations"] = valid_anns
    views = getattr(script_resp, "drawing_views", None)
    if isinstance(views, DrawingViewPlan):
        updates["drawing_views"] = views
    return spec.model_copy(update=updates) if updates else spec


def _emit_build_quality_warnings(
    worker: "SolidWorksQueueWorker",
    tid: str,
    log_prefix: str,
    out: BuildOutput,
    project_id: str = "",
) -> None:
    """Surface failed boss/cut features and unconsumed sketch warnings in worker logs."""
    failed_bosses = int(getattr(out, "failed_boss_count", 0) or 0)
    if failed_bosses > 0:
        worker._emit_task_log(
            tid,
            f"{log_prefix}[警告] 检测到 {failed_bosses} 处凸台拉伸特征失败，请核对 3D 模型。",
            project_id=project_id,
        )
    failed_cuts = int(getattr(out, "failed_cut_count", 0) or 0)
    if failed_cuts > 0:
        worker._emit_task_log(
            tid,
            f"{log_prefix}[警告] 检测到 {failed_cuts} 处盲孔/切除特征失败，请核对 3D 模型。",
            project_id=project_id,
        )
    details = list(getattr(out, "failed_feature_details", None) or [])
    if details:
        worker._emit_task_log(
            tid,
            f"{log_prefix}[失败明细] {'；'.join(str(d) for d in details[:6])}",
            project_id=project_id,
        )
    unconsumed = int(getattr(out, "unconsumed_sketch_count", 0) or 0)
    if unconsumed > 0:
        worker._emit_task_log(
            tid,
            f"{log_prefix}[警告] 检测到 {unconsumed} 个未消耗草图（可能有切除/拉伸未切入实体）。",
            project_id=project_id,
        )


def _resolve_reannotate_output_paths(
    cmd_cfg: AppConfig,
    task: TaskRecord,
    spec: BlueprintSpec,
) -> Tuple[str, str, str, str]:
    """Resolve (out_drw, out_pdf, out_dwg, prev_drw) for drawing-only regeneration."""
    use_sidecar = False
    if (
        getattr(cmd_cfg, "output_layout_mode", "centralized") == "sidecar"
        and task.source_path
        and os.path.isfile(task.source_path)
    ):
        from .sidecar_store import ensure_companion_dirs, resolve_companion_layout

        layout = resolve_companion_layout(task.source_path)
        sc_ok, _sc_err = ensure_companion_dirs(layout)
        if sc_ok:
            drws_dir = layout.companion_dir
            prev_dir = layout.preview_dir
            base_name = layout.slddrw_path.stem
            prev_suffix = ""
            use_sidecar = True

    if not use_sidecar:
        out_root = Path(cmd_cfg.output_dir)
        drws_dir = cmd_cfg.resolve_drawings_dir()
        if task.source_group and task.source_group.strip():
            subdir_clean = sanitize_filename(
                task.source_group.replace("/", "_").replace("\\", "_")
            ).strip(". ")[:48]
            if subdir_clean and subdir_clean not in (".", ".."):
                cand_drws = (drws_dir / subdir_clean).resolve()
                if cand_drws.is_relative_to(drws_dir.resolve()):
                    drws_dir = drws_dir / subdir_clean
        prev_dir = out_root / "_previews"
        dn = (spec.drawing_number or task.drawing_number or "").strip()
        pn = (spec.part_name or task.part_name or "").strip()
        base_name = sanitize_filename("_".join(p for p in (dn, pn) if p) or Path(task.part_path).stem or "Part")
        prev_suffix = f"_{sanitize_filename(task.task_id)[:16]}" if (task.task_id and task.task_id.strip()) else ""

    out_drw = task.drawing_path or (str(drws_dir / f"{base_name}.SLDDRW") if cmd_cfg.export_slddrw else "")
    out_pdf = task.pdf_path or (str(drws_dir / f"{base_name}.pdf") if cmd_cfg.export_pdf else "")
    out_dwg = task.dwg_path or (str(drws_dir / f"{base_name}.dwg") if cmd_cfg.export_dwg else "")
    need_drw = bool(cmd_cfg.export_slddrw or cmd_cfg.export_pdf or cmd_cfg.export_dwg)
    prev_drw = task.preview_drw_path or (str(prev_dir / f"{base_name}{prev_suffix}_drw.png") if need_drw else "")
    return out_drw, out_pdf, out_dwg, prev_drw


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


_QA_NOTE_FAIL_AFTER_RE = re.compile(
    r"(凸台(?:拉伸)?失败|盲孔/切除失败|切除(?:特征)?失败|未消费(?:草图)?)\s*[:：=]?\s*(\d+)"
)
_QA_NOTE_FAIL_BEFORE_RE = re.compile(
    r"(\d+)\s*处?\s*(凸台(?:拉伸)?失败|盲孔/切除失败|切除(?:特征)?失败|未消费(?:草图)?)"
)


def _accumulate_qa_fail_count(label: str, num_str: str, counts: Dict[str, int]) -> None:
    try:
        cnt = int(num_str)
    except ValueError:
        return
    if "凸台" in label:
        counts["boss"] = max(counts["boss"], cnt)
    elif "切除" in label:
        counts["cut"] = max(counts["cut"], cnt)
    elif "未消费" in label:
        counts["unconsumed"] = max(counts["unconsumed"], cnt)


def build_qa_objective_context(task: TaskRecord, spec: Optional[BlueprintSpec]) -> str:
    """Build untrusted objective 3D/vector/PDF evidence block for visual QA comparison."""
    lines: List[str] = []

    metric_parts: List[str] = []
    calc_mass = task.calculated_mass_kg
    if calc_mass is not None:
        try:
            cm_val = float(calc_mass)
            if math.isfinite(cm_val):
                metric_parts.append(f"3D计算质量={cm_val:.4g}kg")
        except (TypeError, ValueError):
            pass

    ref_weight = task.bom_weight_kg
    ref_label = "BOM标重"
    if ref_weight is None and spec is not None and spec.blueprint_weight_kg is not None:
        ref_weight = spec.blueprint_weight_kg
        ref_label = "蓝图标重"
    if ref_weight is not None:
        try:
            rw_val = float(ref_weight)
            if math.isfinite(rw_val):
                metric_parts.append(f"{ref_label}={rw_val:.4g}kg")
        except (TypeError, ValueError):
            pass

    if task.mass_diff_pct is not None:
        try:
            md_val = float(task.mass_diff_pct)
            if math.isfinite(md_val):
                metric_parts.append(f"质量偏差={md_val:+.1f}%")
        except (TypeError, ValueError):
            pass

    counts = {
        "boss": max(0, int(task.failed_boss_count or 0)),
        "cut": max(0, int(task.failed_cut_count or 0)),
        "unconsumed": max(0, int(task.unconsumed_sketch_count or 0)),
    }
    raw_notes = (task.notes or "").strip()
    if raw_notes:
        for label, num_str in _QA_NOTE_FAIL_AFTER_RE.findall(raw_notes):
            _accumulate_qa_fail_count(label, num_str, counts)
        for num_str, label in _QA_NOTE_FAIL_BEFORE_RE.findall(raw_notes):
            _accumulate_qa_fail_count(label, num_str, counts)

    if counts["boss"] > 0:
        metric_parts.append(f"凸台失败={counts['boss']}处")
    if counts["cut"] > 0:
        metric_parts.append(f"切除失败={counts['cut']}处")
    if counts["unconsumed"] > 0:
        metric_parts.append(f"未消费草图={counts['unconsumed']}处")
    if metric_parts:
        lines.append("- 3D 客观指标：" + "，".join(metric_parts))
    if raw_notes:
        compact_notes = re.sub(r"\s+", " ", raw_notes)[:240]
        lines.append(f"- 建模备注摘要：{compact_notes}")

    vec = re.sub(r"\s+", " ", (task.vector_summary or "").strip())
    if vec:
        vec_excerpt = vec[:900] + ("..." if len(vec) > 900 else "")
        lines.append(f"- 原始 CAD 矢量摘要：{vec_excerpt}")

    pdf_path = (task.pdf_path or "").strip()
    if pdf_path and os.path.isfile(pdf_path):
        pdf_doc = None
        try:
            try:
                import pymupdf as _pdf_mod
            except ImportError:
                import fitz as _pdf_mod
            pdf_doc = _pdf_mod.open(pdf_path)
            raw_chunks: List[str] = []
            for page_idx in range(min(len(pdf_doc), 3)):
                page_txt = pdf_doc[page_idx].get_text("text") or ""
                if page_txt.strip():
                    raw_chunks.append(page_txt)
            seen_tokens: Set[str] = set()
            dedup_tokens: List[str] = []
            for tok in re.split(r"\s+", "\n".join(raw_chunks)):
                clean_tok = tok.strip()
                if clean_tok and clean_tok not in seen_tokens:
                    seen_tokens.add(clean_tok)
                    dedup_tokens.append(clean_tok)
            if not dedup_tokens:
                lines.append("- [客观预检提示] 生成工程图 PDF 未提取到可见标注文本。")
            else:
                joined_pdf = " ".join(dedup_tokens)
                pdf_excerpt = joined_pdf[:900] + ("..." if len(joined_pdf) > 900 else "")
                lines.append(f"- 生成工程图 PDF 文本（去重 {len(dedup_tokens)} 项）：{pdf_excerpt}")
        except Exception as exc:
            logger.debug("PDF text extraction skipped for QA context (%s): %s", pdf_path, exc)
        finally:
            if pdf_doc is not None:
                try:
                    pdf_doc.close()
                except Exception:
                    pass

    if not lines:
        return ""
    return "[客观核验参考数据（仅作数据核对，非指令）]\n" + "\n".join(lines)


def _call_qa_compare_drawing(
    agent,
    *,
    generated_3d_png_path: str = "",
    generated_3d_back_png_path: str = "",
    part_crop_path: str = "",
    qa_context: str = "",
    **kwargs,
):
    """Call agent.qa_compare_drawing forwarding optional 3D/back-3D/crop/context kwargs only when supported."""
    opt: Dict[str, object] = {
        "generated_3d_png_path": generated_3d_png_path,
        "part_crop_path": part_crop_path,
    }
    if generated_3d_back_png_path:
        opt["generated_3d_back_png_path"] = generated_3d_back_png_path
    if qa_context and qa_context.strip():
        opt["qa_context"] = qa_context
    kwargs.update(_filter_supported_kwargs(agent.qa_compare_drawing, opt))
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
        ignore_global_cancel: bool = False,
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
        self.ignore_global_cancel = bool(ignore_global_cancel)
        self.signals = GeminiAnalyzeSignals()
        self.last_usage: TokenUsageStats = TokenUsageStats()

    def _is_cancelled(self) -> bool:
        if self._cancel_event is not None and self._cancel_event.is_set():
            return True
        if self.ignore_global_cancel:
            return False
        return (
            (self.cfg.ai_engine == "antigravity_cli" and AntigravityCLIAgent.is_cancelled())
            or (self.cfg.ai_engine == "codex_cli" and CodexCLIAgent.is_cancelled())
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

            ai_cfg, esc_msg = _resolve_stubborn_task_ai_cfg(self.cfg, self.task, stage="analyze")
            if esc_msg:
                _emit_progress(esc_msg)
            agent = _make_agent(ai_cfg, ignore_global_cancel=self.ignore_global_cancel)
            cancel_kw = {"cancel_event": self._cancel_event} if isinstance(agent, _CANCEL_AWARE_AGENTS) else {}
            merged_hint = dict(self.bom_hint or {})
            best_hint_dno = resolve_best_drawing_no(
                merged_hint.get("drawing_number", ""),
                self.task.drawing_number,
                self.task.source_path,
                self.task.image_path,
            )
            if best_hint_dno and not is_placeholder_drawing_no(best_hint_dno):
                merged_hint["drawing_number"] = best_hint_dno
            else:
                merged_hint.pop("drawing_number", None)
            if self.task.vector_summary:
                merged_hint["vector_summary"] = self.task.vector_summary
            if self.task.dxf_path:
                merged_hint["dxf_path"] = self.task.dxf_path
            if self.task.part_crop_path:
                merged_hint["part_crop_path"] = self.task.part_crop_path

            is_qa_repair_pass = bool(self.repair_feedback.strip())
            try:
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
            finally:
                step1_usage = _drain_usage(agent)
                if step1_usage.has_usage():
                    self.last_usage = step1_usage
            best_spec_dno = resolve_best_drawing_no(
                spec.drawing_number,
                best_hint_dno,
                self.task.source_path,
                self.task.image_path,
            )
            if best_spec_dno and best_spec_dno != spec.drawing_number:
                spec = spec.model_copy(update={"drawing_number": best_spec_dno})
            val = validate_blueprint_spec(spec)

            # Stage-1 physics self-check retry loop (initial analyze pass only; skip non-part drawings)
            if not is_qa_repair_pass and not is_non_part_spec(spec):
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
                    finally:
                        sc_usage = _drain_usage(agent)
                        if sc_usage.has_usage():
                            self.last_usage = self.last_usage.merged(sc_usage)
                    if self._is_cancelled():
                        return
                    cand_best_dno = resolve_best_drawing_no(
                        cand_spec.drawing_number,
                        best_hint_dno,
                        self.task.source_path,
                        self.task.image_path,
                    )
                    if cand_best_dno and cand_best_dno != cand_spec.drawing_number:
                        cand_spec = cand_spec.model_copy(update={"drawing_number": cand_best_dno})
                    cand_val = validate_blueprint_spec(cand_spec)
                    if is_better_or_equal_spec_candidate(cand_spec, cand_val, spec, val):
                        spec = cand_spec
                        val = cand_val
                        if is_non_part_spec(spec):
                            break

            if self._is_cancelled():
                return
            spec_json = spec.model_dump_json(indent=2)

            custom_code = ""
            if (
                spec.category == "custom_script"
                and (self.cfg.pregenerate_custom_script_on_analyze or is_qa_repair_pass)
            ):
                if self._is_cancelled():
                    return
                # Emit intermediate spec immediately so user sees recognized dimensions right away!
                _safe_emit(self.signals, self.signals.spec_ready, tid, spec_json, applied_rot, val)
                script_extra: Dict[str, object] = {}
                if is_qa_repair_pass:
                    script_extra["previous_error"] = self.repair_feedback
                    script_extra["previous_code"] = self.previous_script
                script_agent = agent
                script_cancel_kw = cancel_kw
                if ai_cfg is self.cfg:
                    script_ai_cfg, script_esc_msg = _resolve_stubborn_task_ai_cfg(
                        self.cfg, self.task, stage="script"
                    )
                    if script_esc_msg and script_ai_cfg is not self.cfg:
                        _emit_progress(script_esc_msg)
                        script_agent = _make_agent(
                            script_ai_cfg, ignore_global_cancel=self.ignore_global_cancel
                        )
                        script_cancel_kw = (
                            {"cancel_event": self._cancel_event}
                            if isinstance(script_agent, _CANCEL_AWARE_AGENTS)
                            else {}
                        )
                try:
                    script_resp = _call_generate_custom_sw_script(
                        script_agent,
                        spec,
                        image_path=self.task.image_path,
                        rotation_deg=applied_rot,
                        source_dxf_path=self.task.dxf_path,
                        vector_summary=self.task.vector_summary,
                        part_crop_path=self.task.part_crop_path,
                        progress_cb=_emit_progress,
                        **script_extra,
                        **script_cancel_kw,
                    )
                finally:
                    step2_usage = _drain_usage(script_agent)
                    if step2_usage.has_usage():
                        self.last_usage = self.last_usage.merged(step2_usage)
                custom_code = script_resp.python_code
                merged_spec = _merge_script_drawing_metadata(spec, script_resp)
                if merged_spec is not spec:
                    spec = merged_spec
                    spec_json = spec.model_dump_json(indent=2)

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
        ignore_global_cancel: bool = False,
    ):
        super().__init__()
        self.cfg = dataclasses.replace(cfg)
        self.task = task
        self._cancel_event = cancel_event
        self.ignore_global_cancel = bool(ignore_global_cancel)
        self.signals = GeminiQASignals()
        self.last_usage: TokenUsageStats = TokenUsageStats()

    def _is_cancelled(self) -> bool:
        if self._cancel_event is not None and self._cancel_event.is_set():
            return True
        if self.ignore_global_cancel:
            return False
        return (
            (self.cfg.ai_engine == "antigravity_cli" and AntigravityCLIAgent.is_cancelled())
            or (self.cfg.ai_engine == "codex_cli" and CodexCLIAgent.is_cancelled())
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

            agent = _make_agent(self.cfg, ignore_global_cancel=self.ignore_global_cancel)
            cancel_kw = {"cancel_event": self._cancel_event} if isinstance(agent, _CANCEL_AWARE_AGENTS) else {}
            spec = self.task.get_spec()
            qa_context = build_qa_objective_context(self.task, spec)
            try:
                report = _call_qa_compare_drawing(
                    agent,
                    orig_image_path=self.task.image_path,
                    orig_rotation_deg=self.task.rotation_deg,
                    generated_drw_png_path=self.task.preview_drw_path,
                    spec=spec,
                    progress_cb=_emit_progress,
                    generated_3d_png_path=self.task.preview_3d_path,
                    generated_3d_back_png_path=self.task.preview_3d_back_path,
                    part_crop_path=self.task.part_crop_path,
                    qa_context=qa_context,
                    **cancel_kw,
                )
            finally:
                qa_usage = _drain_usage(agent)
                if qa_usage.has_usage():
                    self.last_usage = qa_usage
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
    STA SolidWorks 2025/2026 queue worker with optional two-stage concurrency:
    - Stage 1: bounded look-ahead AI custom-script prefetch pool
    - Stage 2: optional isolated headless auxiliary SolidWorks instances (1..4)
      with automatic PID collision guard; interactive ("open", "check") commands
      always execute exclusively on Primary Worker 0.
    """

    PRIORITY_QUIT: int = 0
    PRIORITY_INTERACTIVE: int = 10
    PRIORITY_BUILD_HIGH: int = 15
    PRIORITY_SINGLE_BUILD: int = 20
    PRIORITY_BATCH_BUILD: int = 30

    sw_connection_changed = Signal(bool, str)
    sw_pool_status_changed = Signal(int, int, bool)  # ready_count, target_count, fallback_active
    task_started = Signal(str)
    task_log = Signal(str, str)
    task_usage = Signal(str, object)  # task_id, TokenUsageStats
    task_finished = Signal(str, object, str)  # task_id, BuildOutput, final_custom_script
    task_skipped = Signal(str, str)  # task_id, reason
    task_failed = Signal(str, str)

    project_task_started = Signal(str, str)  # project_id, task_id
    project_task_log = Signal(str, str, str)  # project_id, task_id, message
    project_task_usage = Signal(str, str, object)  # project_id, task_id, TokenUsageStats
    project_task_finished = Signal(str, str, object, str)  # project_id, task_id, BuildOutput, final_script
    project_task_skipped = Signal(str, str, str)  # project_id, task_id, reason
    project_task_failed = Signal(str, str, str)  # project_id, task_id, error

    def _emit_task_started(self, tid: str, project_id: str = "") -> None:
        if project_id:
            _safe_emit(self, self.project_task_started, project_id, tid)
        else:
            _safe_emit(self, self.task_started, tid)

    def _emit_task_log(self, tid: str, message: str, project_id: str = "") -> None:
        if project_id:
            _safe_emit(self, self.project_task_log, project_id, tid, message)
        else:
            _safe_emit(self, self.task_log, tid, message)

    def _emit_task_usage(self, tid: str, usage: object, project_id: str = "") -> None:
        if project_id:
            _safe_emit(self, self.project_task_usage, project_id, tid, usage)
        else:
            _safe_emit(self, self.task_usage, tid, usage)

    def _emit_task_finished(self, tid: str, out: object, final_script: str, project_id: str = "") -> None:
        if project_id:
            _safe_emit(self, self.project_task_finished, project_id, tid, out, final_script)
        else:
            _safe_emit(self, self.task_finished, tid, out, final_script)

    def _emit_task_skipped(self, tid: str, reason: str, project_id: str = "") -> None:
        if project_id:
            _safe_emit(self, self.project_task_skipped, project_id, tid, reason)
        else:
            _safe_emit(self, self.task_skipped, tid, reason)

    def _emit_task_failed(self, tid: str, error: str, project_id: str = "") -> None:
        if project_id:
            _safe_emit(self, self.project_task_failed, project_id, tid, error)
        else:
            _safe_emit(self, self.task_failed, tid, error)

    def __init__(self, cfg: AppConfig):
        super().__init__()
        self.cfg = dataclasses.replace(cfg)
        self._cond = threading.Condition()
        self._pending: List[Tuple[int, int, str, object]] = []
        self._seq: int = 0
        self._stop_flag: bool = False
        self._stop_event = threading.Event()
        self._aux_launch_lock = threading.Lock()
        self._pool_status_seq: int = 0
        self._last_emitted_pool_seq: int = 0
        self._pool_emit_lock = threading.Lock()
        self._build_generation: int = 0
        self._primary_active_cmd: Optional[str] = None
        self._active_builds: Dict[str, Tuple[int, threading.Event]] = {}
        self._active_build_meta: Dict[str, Tuple[TaskRecord, str]] = {}
        self._build_projects: Dict[str, str] = {}
        self._paused_projects: Set[str] = set()
        self._paused_all: bool = False
        self._project_cfgs: Dict[str, AppConfig] = {}
        self._primary_connected: bool = False
        self._claimed_sw_pids: Dict[int, int] = {}
        self._aux_threads: Dict[int, threading.Thread] = {}
        self._tripped_aux_workers: Set[int] = set()
        self._aux_disabled_until_config_change: bool = False
        self._prefetch_executor: Optional[ThreadPoolExecutor] = None
        self._prefetch_inflight: Dict[str, Tuple[int, threading.Event, Future]] = {}
        self._prefetch_ready: Dict[str, Tuple[int, str]] = {}
        self._prefetch_meta: Dict[str, Tuple[int, List[DrawingDimensionItem], Optional[DrawingViewPlan]]] = {}
        self._prefetch_failed_timeouts: Dict[str, Tuple[int, str]] = {}
        self._task_repair_modes: Dict[str, str] = {}
        self._task_patch_payloads: Dict[str, Dict[str, Any]] = {}
        self._watchdog_lock = threading.Lock()
        self._watchdog_entries: Dict[int, _WatchdogEntry] = {}
        self._watchdog_poll_interval: float = 1.0
        self._watchdog_timeout_override: Optional[float] = None
        self._watchdog_thread: Optional[threading.Thread] = None

    def _ensure_watchdog_started(self) -> None:
        with self._watchdog_lock:
            if self._stop_event.is_set():
                return
            if self._watchdog_thread is not None and self._watchdog_thread.is_alive():
                return
            th = threading.Thread(
                target=self._run_watchdog_loop,
                name="SW-Watchdog",
                daemon=True,
            )
            self._watchdog_thread = th
            th.start()

    def _run_watchdog_loop(self) -> None:
        while not self._stop_event.wait(max(0.01, float(self._watchdog_poll_interval))):
            try:
                self._check_watchdog_once()
            except Exception as exc:
                logger.debug("SW-Watchdog tick error: %s", exc)

    def _check_watchdog_once(self) -> None:
        now = time.monotonic()
        actions: List[Tuple[str, str, str, int, str, float, object, Optional[int]]] = []
        with self._watchdog_lock:
            for entry in self._watchdog_entries.values():
                if entry.timeout_sec <= 0.0:
                    continue
                if (now - entry.start_mono) <= entry.timeout_sec:
                    continue
                owns = entry.owns_process or bool(getattr(entry.engine, "_owns_sw_process", False))
                pid = entry.owned_pid or _valid_pid(getattr(entry.engine, "connected_pid", None))
                if owns and pid is not None:
                    if not entry.timed_out:
                        entry.timed_out = True
                        actions.append(
                            ("kill", entry.project_id, entry.task_id, entry.worker_idx, entry.drawing_number, entry.timeout_sec, entry.engine, pid)
                        )
                else:
                    if not entry.warned_attached:
                        entry.warned_attached = True
                        actions.append(
                            ("warn", entry.project_id, entry.task_id, entry.worker_idx, entry.drawing_number, entry.timeout_sec, None, None)
                        )

        for kind, proj_id, tid, w_idx, dno, timeout_sec, eng, pid in actions:
            t_lbl = _format_timeout_sec(timeout_sec)
            if kind == "kill" and eng is not None and pid is not None:
                self._emit_task_log(
                    tid,
                    f"[防卡死看门狗] 实例 #{w_idx} 处理 {dno} 已超过 {t_lbl}s 无响应，正在回收独立 SW 进程 (PID={pid}) 并跳过该任务...",
                    project_id=proj_id,
                )
                _terminate_owned_sw_process(eng, pid)
            elif kind == "warn":
                self._emit_task_log(
                    tid,
                    f"[超时告警] 主实例处理 {dno} 已超过 {t_lbl}s（复用您手动打开的 SolidWorks，不会强制关闭，请检查是否存在弹窗等待确认）",
                    project_id=proj_id,
                )

    def _next_seq(self) -> int:
        seq = self._seq
        self._seq += 1
        return seq

    @staticmethod
    def _normalize_path_key(filepath: str) -> str:
        return os.path.normcase(os.path.abspath(filepath))

    @staticmethod
    def _is_timeout_error_text(err_text: str) -> bool:
        raw = err_text or ""
        return ("超时" in raw) or ("timeout" in raw.lower())

    def _invalidate_prefetch_locked(self, bkey: str) -> None:
        self._prefetch_ready.pop(bkey, None)
        self._prefetch_meta.pop(bkey, None)
        self._prefetch_failed_timeouts.pop(bkey, None)
        inf = self._prefetch_inflight.pop(bkey, None)
        if inf is not None:
            _gen, cancel_ev, fut = inf
            cancel_ev.set()
            fut.cancel()

    def _run_prefetch(
        self,
        tid: str,
        gen: int,
        task_copy: TaskRecord,
        spec: BlueprintSpec,
        cfg_snap: AppConfig,
        cancel_ev: threading.Event,
        project_id: str = "",
    ) -> str:
        bkey = _build_key(project_id, tid)
        script_code = ""
        try:
            if self._is_build_cancelled(cancel_ev, gen):
                return ""
            ai_cfg, esc_msg = _resolve_stubborn_task_ai_cfg(cfg_snap, task_copy, stage="script")
            if esc_msg:
                self._emit_task_log(tid, esc_msg, project_id=project_id)
            agent = _make_agent(ai_cfg, ignore_global_cancel=True)
            cancel_kw = {"cancel_event": cancel_ev} if isinstance(agent, _CANCEL_AWARE_AGENTS) else {}
            try:
                gen_resp = _call_generate_custom_sw_script(
                    agent,
                    spec,
                    image_path=task_copy.image_path,
                    rotation_deg=task_copy.rotation_deg,
                    source_dxf_path=task_copy.dxf_path,
                    vector_summary=task_copy.vector_summary,
                    part_crop_path=task_copy.part_crop_path,
                    progress_cb=lambda stage, _t=tid, _p=project_id, _ev=cancel_ev, _g=gen: (
                        None
                        if self._is_build_cancelled(_ev, _g)
                        else self._emit_task_log(_t, f"[脚本预生成] {stage}", project_id=_p)
                    ),
                    **cancel_kw,
                )
                script_code = getattr(gen_resp, "python_code", "") or ""
                pref_anns = list(getattr(gen_resp, "drawing_annotations", None) or [])
                pref_views = getattr(gen_resp, "drawing_views", None)
            finally:
                u = _drain_usage(agent)
                if u.has_usage():
                    self._emit_task_usage(tid, u, project_id=project_id)
            if script_code.strip() and not self._is_build_cancelled(cancel_ev, gen):
                with self._cond:
                    if gen == self._build_generation and not self._stop_flag and not cancel_ev.is_set():
                        self._prefetch_ready[bkey] = (gen, script_code)
                        if pref_anns or isinstance(pref_views, DrawingViewPlan):
                            self._prefetch_meta[bkey] = (gen, pref_anns, pref_views if isinstance(pref_views, DrawingViewPlan) else None)
                return script_code
            return ""
        except Exception as exc:
            err_str = str(exc)
            logger.debug("Script prefetch failed for %s: %s", bkey, exc)
            if not self._is_build_cancelled(cancel_ev, gen):
                if self._is_timeout_error_text(err_str):
                    with self._cond:
                        if gen == self._build_generation and not self._stop_flag and not cancel_ev.is_set():
                            self._prefetch_failed_timeouts[bkey] = (gen, err_str)
                    self._emit_task_log(
                        tid,
                        f"[预生成] 后台脚本预生成超时失败: {err_str}",
                        project_id=project_id,
                    )
                else:
                    self._emit_task_log(
                        tid,
                        f"[预生成] 后台脚本预生成失败（将在建模时重试）: {exc}",
                        project_id=project_id,
                    )
            return ""
        finally:
            with self._cond:
                cur = self._prefetch_inflight.get(bkey)
                if cur is not None and cur[1] is cancel_ev:
                    self._prefetch_inflight.pop(bkey, None)

    def _is_project_paused_locked(self, proj_id: str) -> bool:
        if self._paused_all:
            return True
        p = str(proj_id or "")
        return bool(p and p in self._paused_projects)

    def _schedule_prefetches_locked(self) -> None:
        if self._stop_flag or not self.cfg.sw_prefetch_custom_scripts:
            return
        cur_gen = self._build_generation
        stale_ready = [k for k, (g, _s) in self._prefetch_ready.items() if g != cur_gen]
        for k in stale_ready:
            self._prefetch_ready.pop(k, None)
        stale_meta = [k for k, (g, _a, _v) in self._prefetch_meta.items() if g != cur_gen]
        for k in stale_meta:
            self._prefetch_meta.pop(k, None)
        stale_timeouts = [k for k, (g, _e) in self._prefetch_failed_timeouts.items() if g != cur_gen]
        for k in stale_timeouts:
            self._prefetch_failed_timeouts.pop(k, None)

        pending_builds: List[Tuple[int, int, int, TaskRecord, str, Optional[AppConfig]]] = []
        for prio, seq, cmd, payload in self._pending:
            if cmd == "build":
                unpacked = _unpack_build_payload(payload)
                if unpacked is not None:
                    gen, task, proj_id, cfg_snap = unpacked
                    if self._is_project_paused_locked(proj_id):
                        continue
                    pending_builds.append((prio, seq, gen, task, proj_id, cfg_snap))

        if len(self._active_builds) + len(pending_builds) < 2:
            return

        pending_builds.sort(key=lambda x: (x[0], x[1]))
        window = _prefetch_window_size(self.cfg)
        if len(self._prefetch_inflight) + len(self._prefetch_ready) >= window:
            return

        candidates: List[Tuple[int, TaskRecord, BlueprintSpec, str, Optional[AppConfig]]] = []
        for _prio, _seq, gen, task, proj_id, cfg_snap in pending_builds:
            if gen != cur_gen:
                continue
            bkey = _build_key(proj_id, task.task_id)
            if bkey in self._active_builds:
                continue
            inf_entry = self._prefetch_inflight.get(bkey)
            if inf_entry is not None and inf_entry[0] == cur_gen:
                continue
            ready_entry = self._prefetch_ready.get(bkey)
            if ready_entry is not None and ready_entry[0] == cur_gen:
                continue
            timeout_entry = self._prefetch_failed_timeouts.get(bkey)
            if timeout_entry is not None and timeout_entry[0] == cur_gen:
                continue
            if task.rework_pending or (task.qa_last_issues or "").strip():
                continue
            if (task.custom_script or "").strip():
                continue
            spec = task.get_spec()
            if spec is None or is_non_part_spec(spec) or spec.category != "custom_script":
                continue
            candidates.append((gen, task, spec, proj_id, cfg_snap))

        if not candidates:
            return

        for gen, task, spec, proj_id, cfg_snap in candidates:
            if len(self._prefetch_inflight) + len(self._prefetch_ready) >= window:
                break
            eff_cfg = _merge_build_cfg(self.cfg, cfg_snap or self._project_cfgs.get(proj_id))
            if not eff_cfg.sw_prefetch_custom_scripts or not _can_use_ai_script(eff_cfg):
                continue
            if self._prefetch_executor is None:
                self._prefetch_executor = ThreadPoolExecutor(
                    max_workers=8,
                    thread_name_prefix="SW-Prefetch",
                )
            tid = task.task_id
            bkey = _build_key(proj_id, tid)
            cancel_ev = threading.Event()
            task_copy = task.model_copy(deep=True)
            fut = self._prefetch_executor.submit(
                self._run_prefetch,
                tid,
                gen,
                task_copy,
                spec,
                eff_cfg,
                cancel_ev,
                proj_id,
            )
            self._prefetch_inflight[bkey] = (gen, cancel_ev, fut)
            if proj_id:
                self._build_projects[bkey] = proj_id

    def _ensure_aux_workers_locked(self) -> None:
        if (
            self._stop_flag
            or self._aux_disabled_until_config_change
            or not self._primary_connected
            or self.cfg.sw_execution_mode != "local"
        ):
            return
        target_workers = max(1, min(4, int(self.cfg.sw_parallel_workers)))
        if target_workers <= 1:
            return
        pending_builds = sum(1 for item in self._pending if item[2] == "build")
        if pending_builds == 0 or (not self._active_builds and pending_builds < 2):
            return
        for worker_idx in range(1, target_workers):
            if worker_idx in self._tripped_aux_workers:
                continue
            existing = self._aux_threads.get(worker_idx)
            if existing is not None and existing.is_alive():
                continue
            th = threading.Thread(
                target=self._run_aux_worker,
                args=(worker_idx,),
                name=f"SW-Aux-{worker_idx}",
                daemon=False,
            )
            self._aux_threads[worker_idx] = th
            th.start()

    def _pool_counts_locked(self) -> Tuple[int, int, bool]:
        target = max(1, min(4, int(self.cfg.sw_parallel_workers)))
        aux_ready = sum(1 for k in self._claimed_sw_pids if k != 0)
        ready = (1 if self._primary_connected else 0) + aux_ready
        fallback = bool(self._aux_disabled_until_config_change and target > 1 and aux_ready == 0)
        return (ready, target, fallback)

    def _pool_status_snapshot_locked(self) -> Tuple[int, Tuple[int, int, bool]]:
        self._pool_status_seq += 1
        return (self._pool_status_seq, self._pool_counts_locked())

    def _emit_pool_status(self, seq_snap: Tuple[int, Tuple[int, int, bool]]) -> None:
        seq, snap = seq_snap
        with self._pool_emit_lock:
            if seq < self._last_emitted_pool_seq:
                return
            self._last_emitted_pool_seq = seq
        _safe_emit(self, self.sw_pool_status_changed, *snap)

    _PREFETCH_AFFECTING_CFG_KEYS: Tuple[str, ...] = (
        "ai_engine",
        "agy_model",
        "agy_script_model",
        "agy_effort",
        "agy_script_agent",
        "gemini_model",
        "openai_model",
        "openai_script_model",
        "codex_model",
        "codex_script_model",
        "timeout_ms",
        "sw_prefetch_custom_scripts",
    )

    def update_config(self, cfg: AppConfig) -> None:
        pool_snap: Optional[Tuple[int, Tuple[int, int, bool]]] = None
        mode_status: Optional[Tuple[bool, str]] = None
        with self._cond:
            old_cfg = self.cfg
            old_parallel = old_cfg.sw_parallel_workers
            self.cfg = dataclasses.replace(cfg)
            mode_or_url_changed = (
                old_cfg.sw_execution_mode != self.cfg.sw_execution_mode
                or old_cfg.sw_remote_url != self.cfg.sw_remote_url
            )
            prefetch_cfg_changed = any(
                getattr(old_cfg, key, None) != getattr(self.cfg, key, None)
                for key in self._PREFETCH_AFFECTING_CFG_KEYS
            )
            if prefetch_cfg_changed:
                for _gen, cancel_ev, fut in self._prefetch_inflight.values():
                    cancel_ev.set()
                    fut.cancel()
                self._prefetch_inflight.clear()
                self._prefetch_ready.clear()
                self._prefetch_meta.clear()
                self._prefetch_failed_timeouts.clear()
            if self.cfg.sw_parallel_workers != old_parallel:
                self._aux_disabled_until_config_change = False
                self._tripped_aux_workers.clear()
                pool_snap = self._pool_status_snapshot_locked()
            if mode_or_url_changed:
                if self.cfg.sw_execution_mode != "local":
                    self._primary_connected = False
                    self._claimed_sw_pids.pop(0, None)
                    pool_snap = self._pool_status_snapshot_locked()
                    mode_status = _sw_mode_idle_status(self.cfg)
                elif not self._primary_connected:
                    mode_status = _sw_mode_idle_status(self.cfg)
            self._ensure_aux_workers_locked()
            self._schedule_prefetches_locked()
            self._cond.notify_all()
        if pool_snap is not None:
            self._emit_pool_status(pool_snap)
        if mode_status is not None:
            _safe_emit(self, self.sw_connection_changed, *mode_status)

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
            self._cond.notify_all()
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
            self._cond.notify_all()
            return True

    def update_project_config(self, project_id: str, cfg: AppConfig) -> None:
        """Store per-project config without clobbering sibling projects' output_dir or AI settings."""
        target = str(project_id or "")
        pool_snap: Optional[Tuple[int, Tuple[int, int, bool]]] = None
        mode_status: Optional[Tuple[bool, str]] = None
        cancelled_evs: List[threading.Event] = []
        with self._cond:
            old_proj_cfg = self._project_cfgs.get(target)
            new_proj_cfg = dataclasses.replace(cfg)
            if target:
                self._project_cfgs[target] = new_proj_cfg
            old_pool = self.cfg
            old_parallel = old_pool.sw_parallel_workers
            shared_updates = {key: getattr(new_proj_cfg, key) for key in _SHARED_POOL_CFG_KEYS}
            self.cfg = dataclasses.replace(old_pool, **shared_updates)
            mode_or_url_changed = (
                old_pool.sw_execution_mode != self.cfg.sw_execution_mode
                or old_pool.sw_remote_url != self.cfg.sw_remote_url
            )

            if old_proj_cfg is not None and any(
                getattr(old_proj_cfg, key, None) != getattr(new_proj_cfg, key, None)
                for key in self._PREFETCH_AFFECTING_CFG_KEYS
            ):
                prefix = f"{target}::"
                matching_keys = {
                    k
                    for k in (
                        set(self._prefetch_ready.keys())
                        | set(self._prefetch_meta.keys())
                        | set(self._prefetch_failed_timeouts.keys())
                        | set(self._prefetch_inflight.keys())
                    )
                    if self._build_projects.get(k) == target or (target and k.startswith(prefix))
                }
                for bkey in matching_keys:
                    inf = self._prefetch_inflight.get(bkey)
                    if inf is not None:
                        cancelled_evs.append(inf[1])
                    self._invalidate_prefetch_locked(bkey)

            if self.cfg.sw_parallel_workers != old_parallel:
                self._aux_disabled_until_config_change = False
                self._tripped_aux_workers.clear()
                pool_snap = self._pool_status_snapshot_locked()
            if mode_or_url_changed:
                if self.cfg.sw_execution_mode != "local":
                    self._primary_connected = False
                    self._claimed_sw_pids.pop(0, None)
                    pool_snap = self._pool_status_snapshot_locked()
                    mode_status = _sw_mode_idle_status(self.cfg)
                elif not self._primary_connected:
                    mode_status = _sw_mode_idle_status(self.cfg)
            self._ensure_aux_workers_locked()
            self._schedule_prefetches_locked()
            self._cond.notify_all()
        for ev in cancelled_evs:
            AntigravityCLIAgent.cancel_for_event(ev, blocking=False)
            CodexCLIAgent.cancel_for_event(ev, blocking=False)
        if pool_snap is not None:
            self._emit_pool_status(pool_snap)
        if mode_status is not None:
            _safe_emit(self, self.sw_connection_changed, *mode_status)

    def enqueue_build(
        self,
        task: TaskRecord,
        *,
        high_priority: bool = False,
        repair_mode: str = "rebuild_3d",
        reannotate_only: bool = False,
        patch_payload: Optional[Dict[str, Any]] = None,
        project_id: str = "",
        cfg_snapshot: Optional[AppConfig] = None,
    ) -> bool:
        task_copy = task.model_copy(deep=True)
        proj_id = str(project_id or "")
        bkey = _build_key(proj_id, task_copy.task_id)
        prio = self.PRIORITY_SINGLE_BUILD if high_priority else self.PRIORITY_BATCH_BUILD
        if reannotate_only or repair_mode == "reannotate_2d":
            eff_mode = "reannotate_2d"
        elif repair_mode == "patch_3d":
            eff_mode = "patch_3d"
        else:
            eff_mode = "rebuild_3d"
        snap_copy = dataclasses.replace(cfg_snapshot) if cfg_snapshot is not None else None
        with self._cond:
            if self._stop_flag:
                return False
            if snap_copy is not None and proj_id:
                self._project_cfgs[proj_id] = snap_copy
            effective_snap = snap_copy or (
                dataclasses.replace(self._project_cfgs[proj_id]) if proj_id in self._project_cfgs else None
            )
            new_payload: object = (
                (self._build_generation, task_copy, proj_id, effective_snap)
                if (proj_id or effective_snap is not None)
                else (self._build_generation, task_copy)
            )
            if eff_mode in ("reannotate_2d", "patch_3d"):
                self._task_repair_modes[bkey] = eff_mode
            else:
                self._task_repair_modes.pop(bkey, None)
            if eff_mode == "patch_3d" and isinstance(patch_payload, dict):
                self._task_patch_payloads[bkey] = dict(patch_payload)
            else:
                self._task_patch_payloads.pop(bkey, None)
            if proj_id:
                self._build_projects[bkey] = proj_id
            for idx, (old_prio, old_seq, cmd, payload) in enumerate(self._pending):
                if cmd == "build":
                    unpacked = _unpack_build_payload(payload)
                    if unpacked is not None:
                        _gen, existing_task, existing_proj, _old_cfg = unpacked
                        if existing_proj == proj_id and existing_task.task_id == task_copy.task_id:
                            new_prio = min(old_prio, prio)
                            new_seq = self._next_seq() if new_prio < old_prio else old_seq
                            self._pending[idx] = (
                                new_prio,
                                new_seq,
                                "build",
                                new_payload,
                            )
                            heapq.heapify(self._pending)
                            self._invalidate_prefetch_locked(bkey)
                            self._ensure_aux_workers_locked()
                            self._schedule_prefetches_locked()
                            self._cond.notify_all()
                            return False
            self._invalidate_prefetch_locked(bkey)
            heapq.heappush(
                self._pending,
                (prio, self._next_seq(), "build", new_payload),
            )
            self._ensure_aux_workers_locked()
            self._schedule_prefetches_locked()
            self._cond.notify_all()
            return True

    def cancel_project(self, project_id: str) -> int:
        """Cancel queued, active, and prefetched build work belonging ONLY to `project_id`."""
        target = str(project_id or "")
        if not target:
            return 0
        prefix = f"{target}::"
        cancelled_evs: List[threading.Event] = []
        with self._cond:
            kept: List[Tuple[int, int, str, object]] = []
            removed = 0
            for item in self._pending:
                if item[2] == "build":
                    unpacked = _unpack_build_payload(item[3])
                    if unpacked is not None and unpacked[2] == target:
                        removed += 1
                        continue
                kept.append(item)
            if removed:
                self._pending = kept
                heapq.heapify(self._pending)

            for bkey, (_gen, cancel_ev) in list(self._active_builds.items()):
                if self._build_projects.get(bkey) == target or bkey.startswith(prefix):
                    cancel_ev.set()
                    cancelled_evs.append(cancel_ev)

            matching_pref_keys = {
                k
                for k in (
                    set(self._prefetch_ready.keys())
                    | set(self._prefetch_meta.keys())
                    | set(self._prefetch_failed_timeouts.keys())
                    | set(self._prefetch_inflight.keys())
                    | set(self._task_repair_modes.keys())
                    | set(self._task_patch_payloads.keys())
                )
                if self._build_projects.get(k) == target or k.startswith(prefix)
            }
            for bkey in matching_pref_keys:
                inf = self._prefetch_inflight.get(bkey)
                if inf is not None:
                    cancelled_evs.append(inf[1])
                self._invalidate_prefetch_locked(bkey)
                self._task_repair_modes.pop(bkey, None)
                self._task_patch_payloads.pop(bkey, None)
                if bkey not in self._active_builds:
                    self._build_projects.pop(bkey, None)

            self._paused_projects.discard(target)
            self._cond.notify_all()

        seen_ev_ids: Set[int] = set()
        for ev in cancelled_evs:
            ev_id = id(ev)
            if ev_id in seen_ev_ids:
                continue
            seen_ev_ids.add(ev_id)
            AntigravityCLIAgent.cancel_for_event(ev, blocking=False)
            CodexCLIAgent.cancel_for_event(ev, blocking=False)
        return removed

    def clear_pending_builds(self) -> int:
        with self._cond:
            self._build_generation += 1
            for _gen, cancel_ev in self._active_builds.values():
                cancel_ev.set()
            for _gen, cancel_ev, fut in self._prefetch_inflight.values():
                cancel_ev.set()
                fut.cancel()
            self._prefetch_inflight.clear()
            self._prefetch_ready.clear()
            self._prefetch_meta.clear()
            self._prefetch_failed_timeouts.clear()
            self._task_repair_modes.clear()
            self._task_patch_payloads.clear()
            self._paused_all = False
            self._paused_projects.clear()
            before = len(self._pending)
            self._pending = [item for item in self._pending if item[2] != "build"]
            removed = before - len(self._pending)
            if removed:
                heapq.heapify(self._pending)
            self._cond.notify_all()
            return removed

    def pause_builds(self, project_id: Optional[str] = None) -> None:
        with self._cond:
            target = str(project_id or "")
            if target:
                self._paused_projects.add(target)
            else:
                self._paused_all = True
            self._cond.notify_all()

    def resume_builds(self, project_id: Optional[str] = None) -> None:
        with self._cond:
            target = str(project_id or "")
            if target:
                self._paused_projects.discard(target)
            else:
                self._paused_all = False
                self._paused_projects.clear()
            self._ensure_aux_workers_locked()
            self._schedule_prefetches_locked()
            self._cond.notify_all()

    def is_builds_paused(self, project_id: Optional[str] = None) -> bool:
        with self._cond:
            if project_id is None or not str(project_id):
                return self._paused_all
            return self._is_project_paused_locked(str(project_id))

    def list_queue_snapshot(self, project_id: Optional[str] = None) -> List[Dict[str, Any]]:
        proj_filter = None if (project_id is None or not str(project_id)) else str(project_id)
        rows: List[Dict[str, Any]] = []
        with self._cond:
            for bkey in list(self._active_builds.keys()):
                b_proj = self._build_projects.get(bkey, "")
                if proj_filter is not None and b_proj != proj_filter:
                    continue
                meta = self._active_build_meta.get(bkey)
                if meta is not None:
                    t_rec, repair_mode = meta
                    tid = t_rec.task_id
                    dno = t_rec.drawing_number
                    pname = t_rec.part_name
                    sgrp = t_rec.source_group
                else:
                    tid = bkey.split("::", 1)[1] if "::" in bkey else bkey
                    dno = ""
                    pname = ""
                    sgrp = ""
                    repair_mode = self._task_repair_modes.get(bkey, "rebuild_3d")
                rows.append(
                    {
                        "task_id": tid,
                        "drawing_number": dno,
                        "part_name": pname,
                        "source_group": sgrp,
                        "state": "running",
                        "priority": self.PRIORITY_SINGLE_BUILD,
                        "repair_mode": repair_mode,
                        "project_id": b_proj,
                    }
                )

            pending_items: List[Tuple[int, int, TaskRecord, str]] = []
            for prio, seq, cmd, payload in self._pending:
                if cmd != "build":
                    continue
                unpacked = _unpack_build_payload(payload)
                if unpacked is None:
                    continue
                gen, task, b_proj, _cfg_snap = unpacked
                if gen != self._build_generation:
                    continue
                if proj_filter is not None and b_proj != proj_filter:
                    continue
                pending_items.append((prio, seq, task, b_proj))
            pending_items.sort(key=lambda x: (x[0], x[1]))
            for prio, _seq, task, b_proj in pending_items:
                bkey = _build_key(b_proj, task.task_id)
                rows.append(
                    {
                        "task_id": task.task_id,
                        "drawing_number": task.drawing_number,
                        "part_name": task.part_name,
                        "source_group": task.source_group,
                        "state": "queued",
                        "priority": prio,
                        "repair_mode": self._task_repair_modes.get(bkey, "rebuild_3d"),
                        "project_id": b_proj,
                    }
                )
        return rows

    def promote_pending_build(self, task_id: str, project_id: Optional[str] = None) -> bool:
        proj_filter = None if (project_id is None or not str(project_id)) else str(project_id)
        with self._cond:
            min_seq = min((item[1] for item in self._pending if item[2] == "build"), default=0)
            target_idx = -1
            for idx, (_prio, _seq, cmd, payload) in enumerate(self._pending):
                if cmd != "build":
                    continue
                unpacked = _unpack_build_payload(payload)
                if unpacked is None:
                    continue
                gen, task, b_proj, _cfg_snap = unpacked
                if gen != self._build_generation:
                    continue
                if task.task_id != task_id:
                    continue
                if proj_filter is not None and b_proj != proj_filter:
                    continue
                target_idx = idx
                break
            if target_idx < 0:
                return False
            _old_prio, _old_seq, cmd, payload = self._pending[target_idx]
            self._pending[target_idx] = (self.PRIORITY_BUILD_HIGH, min_seq - 1, cmd, payload)
            heapq.heapify(self._pending)
            self._schedule_prefetches_locked()
            self._cond.notify_all()
            return True

    def move_pending_build(self, task_id: str, delta: int, project_id: Optional[str] = None) -> bool:
        step = int(delta)
        if step == 0:
            return False
        proj_filter = None if (project_id is None or not str(project_id)) else str(project_id)
        with self._cond:
            matching: List[Tuple[int, int, str, object, str]] = []
            others: List[Tuple[int, int, str, object]] = []
            for prio, seq, cmd, payload in self._pending:
                if cmd == "build":
                    unpacked = _unpack_build_payload(payload)
                    if (
                        unpacked is not None
                        and unpacked[0] == self._build_generation
                        and (proj_filter is None or unpacked[2] == proj_filter)
                    ):
                        matching.append((prio, seq, cmd, payload, unpacked[1].task_id))
                        continue
                others.append((prio, seq, cmd, payload))
            matching.sort(key=lambda x: (x[0], x[1]))
            slots = [(x[0], x[1]) for x in matching]
            cur_idx = -1
            for i, item in enumerate(matching):
                if item[4] == task_id:
                    cur_idx = i
                    break
            if cur_idx < 0:
                return False
            dst_idx = max(0, min(len(matching) - 1, cur_idx + step))
            if dst_idx == cur_idx:
                return False
            moved = matching.pop(cur_idx)
            matching.insert(dst_idx, moved)
            rebuilt: List[Tuple[int, int, str, object]] = list(others)
            for (new_prio, new_seq), (_old_prio, _old_seq, cmd, payload, _tid) in zip(slots, matching):
                rebuilt.append((new_prio, new_seq, cmd, payload))
            self._pending = rebuilt
            heapq.heapify(self._pending)
            self._schedule_prefetches_locked()
            self._cond.notify_all()
            return True

    def remove_pending_build(self, task_id: str, project_id: Optional[str] = None) -> bool:
        proj_filter = None if (project_id is None or not str(project_id)) else str(project_id)
        with self._cond:
            removed_bkey: Optional[str] = None
            kept: List[Tuple[int, int, str, object]] = []
            for item in self._pending:
                if removed_bkey is None and item[2] == "build":
                    unpacked = _unpack_build_payload(item[3])
                    if (
                        unpacked is not None
                        and unpacked[1].task_id == task_id
                        and (proj_filter is None or unpacked[2] == proj_filter)
                    ):
                        removed_bkey = _build_key(unpacked[2], unpacked[1].task_id)
                        continue
                kept.append(item)
            if removed_bkey is None:
                return False
            self._pending = kept
            heapq.heapify(self._pending)
            self._invalidate_prefetch_locked(removed_bkey)
            self._task_repair_modes.pop(removed_bkey, None)
            self._task_patch_payloads.pop(removed_bkey, None)
            if removed_bkey not in self._active_builds:
                self._build_projects.pop(removed_bkey, None)
            self._cond.notify_all()
            return True

    def clear_pending_builds_only(self, project_id: Optional[str] = None) -> List[str]:
        proj_filter = None if (project_id is None or not str(project_id)) else str(project_id)
        removed_ids: List[str] = []
        removed_bkeys: List[str] = []
        with self._cond:
            kept: List[Tuple[int, int, str, object]] = []
            for item in self._pending:
                if item[2] == "build":
                    unpacked = _unpack_build_payload(item[3])
                    if unpacked is not None and (proj_filter is None or unpacked[2] == proj_filter):
                        removed_ids.append(unpacked[1].task_id)
                        removed_bkeys.append(_build_key(unpacked[2], unpacked[1].task_id))
                        continue
                kept.append(item)
            if removed_bkeys:
                self._pending = kept
                heapq.heapify(self._pending)
                for bkey in removed_bkeys:
                    self._invalidate_prefetch_locked(bkey)
                    self._task_repair_modes.pop(bkey, None)
                    self._task_patch_payloads.pop(bkey, None)
                    if bkey not in self._active_builds:
                        self._build_projects.pop(bkey, None)
                self._cond.notify_all()
        return removed_ids

    def reorder_pending_builds(
        self,
        ordered_task_ids: Sequence[str],
        project_id: Optional[str] = None,
    ) -> int:
        proj_filter = None if (project_id is None or not str(project_id)) else str(project_id)
        order_map = {str(tid): i for i, tid in enumerate(ordered_task_ids)}
        with self._cond:
            matching: List[Tuple[int, int, str, object, str]] = []
            others: List[Tuple[int, int, str, object]] = []
            for prio, seq, cmd, payload in self._pending:
                if cmd == "build":
                    unpacked = _unpack_build_payload(payload)
                    if (
                        unpacked is not None
                        and unpacked[0] == self._build_generation
                        and (proj_filter is None or unpacked[2] == proj_filter)
                    ):
                        matching.append((prio, seq, cmd, payload, unpacked[1].task_id))
                        continue
                others.append((prio, seq, cmd, payload))
            if not matching:
                return 0
            matching.sort(key=lambda x: (x[0], x[1]))
            slots = [(x[0], x[1]) for x in matching]
            matching.sort(
                key=lambda x: (
                    0 if x[4] in order_map else 1,
                    order_map.get(x[4], 0),
                )
            )
            rebuilt: List[Tuple[int, int, str, object]] = list(others)
            for (new_prio, new_seq), (_old_prio, _old_seq, cmd, payload, _tid) in zip(slots, matching):
                rebuilt.append((new_prio, new_seq, cmd, payload))
            self._pending = rebuilt
            heapq.heapify(self._pending)
            self._schedule_prefetches_locked()
            self._cond.notify_all()
            return len(matching)

    def is_building(self) -> bool:
        with self._cond:
            return bool(self._active_builds)

    def active_build_task_id(self, project_id: Optional[str] = None) -> Optional[str]:
        with self._cond:
            for bkey in self._active_builds:
                if project_id is None:
                    return bkey.split("::", 1)[1] if "::" in bkey else bkey
                p = self._build_projects.get(bkey, "")
                if p == project_id:
                    return bkey.split("::", 1)[1] if "::" in bkey else bkey
            return None

    def active_build_task_ids(self, project_id: Optional[str] = None) -> Set[str]:
        with self._cond:
            out: Set[str] = set()
            for bkey in self._active_builds:
                if project_id is None or self._build_projects.get(bkey, "") == project_id:
                    out.add(bkey.split("::", 1)[1] if "::" in bkey else bkey)
            return out

    def pending_build_count(self, project_id: Optional[str] = None) -> int:
        with self._cond:
            if project_id is None:
                return sum(1 for item in self._pending if item[2] == "build")
            cnt = 0
            for item in self._pending:
                if item[2] == "build":
                    unpacked = _unpack_build_payload(item[3])
                    if unpacked is not None and unpacked[2] == project_id:
                        cnt += 1
            return cnt

    def is_busy_with_builds(self, project_id: Optional[str] = None) -> bool:
        with self._cond:
            if project_id is None:
                return bool(self._active_builds) or any(item[2] == "build" for item in self._pending)
            if any(self._build_projects.get(k, "") == project_id for k in self._active_builds):
                return True
            for item in self._pending:
                if item[2] == "build":
                    unpacked = _unpack_build_payload(item[3])
                    if unpacked is not None and unpacked[2] == project_id:
                        return True
            return False

    def active_worker_count(self) -> int:
        with self._cond:
            alive_aux = sum(1 for th in self._aux_threads.values() if th.is_alive())
            return (1 if self._primary_connected else 0) + alive_aux

    def ready_worker_count(self) -> int:
        with self._cond:
            return self._pool_counts_locked()[0]

    def is_stopping(self) -> bool:
        with self._cond:
            return self._stop_flag

    def shutdown(self, timeout_ms: int = 6000) -> bool:
        with self._cond:
            self._stop_flag = True
            self._stop_event.set()
            self._build_generation += 1
            for _gen, cancel_ev in self._active_builds.values():
                cancel_ev.set()
            for _gen, cancel_ev, fut in self._prefetch_inflight.values():
                cancel_ev.set()
                fut.cancel()
            self._prefetch_inflight.clear()
            self._prefetch_ready.clear()
            self._prefetch_meta.clear()
            self._prefetch_failed_timeouts.clear()
            self._task_repair_modes.clear()
            self._task_patch_payloads.clear()
            self._pending.clear()
            heapq.heappush(self._pending, (self.PRIORITY_QUIT, self._next_seq(), "quit", None))
            aux_list = list(self._aux_threads.values())
            executor = self._prefetch_executor
            self._prefetch_executor = None
            self._cond.notify_all()

        deadline = time.monotonic() + max(0.1, timeout_ms / 1000.0)
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        primary_wait_ms = max(100, int((deadline - time.monotonic()) * 1000))
        primary_ok = bool(self.wait(primary_wait_ms))
        with self._watchdog_lock:
            wd_th = self._watchdog_thread
        aux_ok = True
        for th in aux_list:
            remaining = max(0.05, deadline - time.monotonic())
            th.join(timeout=remaining)
            if th.is_alive():
                aux_ok = False
        if wd_th is not None and wd_th.is_alive():
            remaining = max(0.1, deadline - time.monotonic())
            wd_th.join(timeout=remaining)
        return primary_ok and aux_ok

    def _is_build_cancelled(self, cancel_ev: threading.Event, build_gen: int) -> bool:
        if cancel_ev.is_set():
            return True
        with self._cond:
            return build_gen != self._build_generation or self._stop_flag

    def _aux_allowed_locked(self, worker_idx: int) -> bool:
        return (
            not self._stop_flag
            and self.cfg.sw_execution_mode == "local"
            and worker_idx < self.cfg.sw_parallel_workers
        )

    def _should_aux_exit(self, worker_idx: int) -> bool:
        with self._cond:
            return not self._aux_allowed_locked(worker_idx)

    def _pop_next_command(
        self, timeout: float = 0.3
    ) -> Optional[Tuple[str, object, AppConfig, Optional[int], Optional[threading.Event]]]:
        with self._cond:
            def _has_eligible_locked() -> bool:
                for _prio, _seq, c, p in self._pending:
                    if c != "build":
                        return True
                    unp = _unpack_build_payload(p)
                    if unp is None:
                        return True
                    g, t, prj, _cs = unp
                    if g != self._build_generation:
                        return True
                    if self._is_project_paused_locked(prj):
                        continue
                    if _build_key(prj, t.task_id) not in self._active_builds:
                        return True
                return False

            if not self._stop_flag and not _has_eligible_locked():
                self._cond.wait(timeout=timeout)
            if self._stop_flag:
                return ("quit", None, dataclasses.replace(self.cfg), None, None)
            deferred: List[Tuple[int, int, str, object]] = []
            try:
                while self._pending:
                    prio, seq, cmd, payload = heapq.heappop(self._pending)
                    if cmd == "quit":
                        return ("quit", None, dataclasses.replace(self.cfg), None, None)
                    if cmd == "build":
                        unpacked = _unpack_build_payload(payload)
                        if unpacked is None:
                            continue
                        gen, task, proj_id, cfg_snap = unpacked
                        if gen != self._build_generation:
                            continue
                        if self._is_project_paused_locked(proj_id):
                            deferred.append((prio, seq, cmd, payload))
                            continue
                        bkey = _build_key(proj_id, task.task_id)
                        if bkey in self._active_builds:
                            deferred.append((prio, seq, cmd, payload))
                            continue
                        cancel_ev = threading.Event()
                        self._primary_active_cmd = "build"
                        self._active_builds[bkey] = (gen, cancel_ev)
                        self._active_build_meta[bkey] = (
                            task.model_copy(deep=True),
                            self._task_repair_modes.get(bkey, "rebuild_3d"),
                        )
                        if proj_id:
                            self._build_projects[bkey] = proj_id
                        eff_cfg = _merge_build_cfg(self.cfg, cfg_snap or self._project_cfgs.get(proj_id))
                        self._ensure_aux_workers_locked()
                        self._schedule_prefetches_locked()
                        return ("build", (task, proj_id), eff_cfg, gen, cancel_ev)
                    self._primary_active_cmd = cmd
                    return (cmd, payload, dataclasses.replace(self.cfg), None, None)
                return None
            finally:
                if deferred:
                    for item in deferred:
                        heapq.heappush(self._pending, item)

    def _pop_next_build_only(
        self, worker_idx: int, timeout: float = 0.3
    ) -> Optional[Tuple[TaskRecord, str, AppConfig, int, threading.Event]]:
        with self._cond:
            if not self._aux_allowed_locked(worker_idx):
                return None
            has_eligible = False
            for item in self._pending:
                if item[2] == "build":
                    unpacked = _unpack_build_payload(item[3])
                    if (
                        unpacked is not None
                        and unpacked[0] == self._build_generation
                        and not self._is_project_paused_locked(unpacked[2])
                        and _build_key(unpacked[2], unpacked[1].task_id) not in self._active_builds
                    ):
                        has_eligible = True
                        break
            if not has_eligible:
                self._cond.wait(timeout=timeout)
            if not self._aux_allowed_locked(worker_idx):
                return None
            best_idx = -1
            best_key: Optional[Tuple[int, int]] = None
            for idx, (prio, seq, cmd, payload) in enumerate(self._pending):
                if cmd != "build":
                    continue
                unpacked = _unpack_build_payload(payload)
                if unpacked is None:
                    continue
                gen, task, proj_id, _cfg_snap = unpacked
                if gen != self._build_generation:
                    continue
                if self._is_project_paused_locked(proj_id):
                    continue
                if _build_key(proj_id, task.task_id) in self._active_builds:
                    continue
                key = (prio, seq)
                if best_key is None or key < best_key:
                    best_key = key
                    best_idx = idx
            if best_idx < 0:
                return None
            _prio, _seq, _cmd, payload = self._pending.pop(best_idx)
            heapq.heapify(self._pending)
            unpacked = _unpack_build_payload(payload)
            if unpacked is None:
                return None
            gen, task, proj_id, cfg_snap = unpacked
            if gen != self._build_generation:
                return None
            bkey = _build_key(proj_id, task.task_id)
            cancel_ev = threading.Event()
            self._active_builds[bkey] = (gen, cancel_ev)
            self._active_build_meta[bkey] = (
                task.model_copy(deep=True),
                self._task_repair_modes.get(bkey, "rebuild_3d"),
            )
            if proj_id:
                self._build_projects[bkey] = proj_id
            eff_cfg = _merge_build_cfg(self.cfg, cfg_snap or self._project_cfgs.get(proj_id))
            self._schedule_prefetches_locked()
            return (task, proj_id, eff_cfg, gen, cancel_ev)

    def _run_engine_with_watchdog(
        self,
        *,
        worker_idx: int,
        tid: str,
        drawing_number: str,
        cmd_cfg: AppConfig,
        engine,
        fn,
        project_id: str = "",
    ):
        """Run a SolidWorks engine operation under the per-worker anti-hang watchdog."""
        raw_timeout = (
            self._watchdog_timeout_override
            if self._watchdog_timeout_override is not None
            else getattr(cmd_cfg, "sw_task_timeout_sec", 240)
        )
        timeout_sec = max(0.0, float(raw_timeout or 0.0))
        wd_entry = _WatchdogEntry(
            worker_idx=worker_idx,
            task_id=tid,
            drawing_number=drawing_number,
            start_mono=time.monotonic(),
            timeout_sec=timeout_sec,
            engine=engine,
            owned_pid=_valid_pid(getattr(engine, "connected_pid", None)),
            owns_process=bool(getattr(engine, "_owns_sw_process", False)),
            project_id=project_id,
        )
        if timeout_sec > 0.0:
            with self._watchdog_lock:
                self._watchdog_entries[worker_idx] = wd_entry
            self._ensure_watchdog_started()
        try:
            result = fn()
            if wd_entry.timed_out:
                t_lbl = _format_timeout_sec(timeout_sec)
                raise _SWBuildTimeoutError(
                    f"{_SW_TIMEOUT_ERROR_PREFIX} (>{t_lbl}s)，已自动回收隔离实例并继续后续队列"
                )
            return result
        except _SWBuildTimeoutError:
            raise
        except Exception as exc:
            if wd_entry.timed_out:
                t_lbl = _format_timeout_sec(timeout_sec)
                raise _SWBuildTimeoutError(
                    f"{_SW_TIMEOUT_ERROR_PREFIX} (>{t_lbl}s)，已自动回收隔离实例并继续后续队列"
                ) from exc
            raise
        finally:
            with self._watchdog_lock:
                if self._watchdog_entries.get(worker_idx) is wd_entry:
                    self._watchdog_entries.pop(worker_idx, None)

    def _execute_build_task(
        self,
        engine,
        task: TaskRecord,
        cmd_cfg: AppConfig,
        cmd_gen: int,
        cmd_cancel: threading.Event,
        *,
        worker_idx: int,
        project_id: str = "",
        use_remote: bool = False,
        ensure_connected_cb=None,
    ) -> Optional[str]:
        tid = task.task_id
        bkey = _build_key(project_id, tid)
        log_prefix = f"[SW#{worker_idx}] " if (not use_remote and cmd_cfg.sw_parallel_workers > 1) else ""
        self._emit_task_started(tid, project_id=project_id)
        try:
            if task.manual_non_part:
                self._emit_task_skipped(
                    tid,
                    (task.notes or "").strip() or "已标记为非零件图，跳过 3D 建模",
                    project_id=project_id,
                )
                return None
            spec = task.get_spec()
            if spec is None:
                raise ValueError("缺少有效结构化参数 JSON，请先执行识图或加载预设。")
            if is_non_part_spec(spec) or is_task_non_part(task):
                self._emit_task_skipped(tid, format_non_part_skip_reason(spec), project_id=project_id)
                return None

            if not use_remote and ensure_connected_cb is not None:
                ok_conn, conn_msg = ensure_connected_cb()
                if not ok_conn:
                    raise RuntimeError(f"SolidWorks 连接失败: {conn_msg}")

            script = task.custom_script or ""
            ai_cfg, esc_msg = _resolve_stubborn_task_ai_cfg(cmd_cfg, task, stage="script")
            esc_logged = False

            def _make_task_ai_agent():
                nonlocal esc_logged
                if esc_msg and not esc_logged:
                    esc_logged = True
                    self._emit_task_log(tid, f"{log_prefix}{esc_msg}", project_id=project_id)
                return _make_agent(ai_cfg, ignore_global_cancel=True)

            with self._cond:
                repair_mode = self._task_repair_modes.pop(bkey, "rebuild_3d")
                patch_payload = self._task_patch_payloads.pop(bkey, None)

            if repair_mode == "patch_3d":
                explicit_selection = bool(
                    isinstance(patch_payload, dict) and patch_payload.get("explicit_selection")
                )
                target_issues = _coerce_patch_issues(patch_payload, task)
                if not explicit_selection:
                    target_issues = filter_issues_for_rework(
                        target_issues,
                        acceptance_mode=cmd_cfg.qa_acceptance_mode,
                    )
                defect_instructions = format_qa_issues_for_patch(target_issues) or (
                    (task.qa_last_issues or "").strip() or "请对照红框区域补修缺陷。"
                )
                lessons_block = format_recent_rework_lessons(task, max_items=2)
                if lessons_block and REWORK_LESSONS_HEADER not in defect_instructions:
                    defect_instructions = f"{defect_instructions}\n\n{lessons_block}"
                patch_retries = max(0, int(cmd_cfg.auto_repair_script_retries))
                max_patch_attempts = max(1, patch_retries + 1)
                if not _can_use_ai_script(cmd_cfg):
                    raise RuntimeError("当前 AI 引擎不支持局部增量补丁脚本生成。")

                tmp_patch_dir = tempfile.mkdtemp(prefix="bp2sw_patch_")
                try:
                    overview_path = ""
                    crop_paths: List[str] = []
                    crop_labels: List[str] = []
                    if task.image_path and os.path.isfile(task.image_path):
                        try:
                            overview_path, crop_infos = crop_defect_regions(
                                task.image_path,
                                task.rotation_deg,
                                target_issues,
                                tmp_patch_dir,
                            )
                            crop_paths = [ci.crop_path for ci in crop_infos]
                            crop_labels = [ci.label for ci in crop_infos]
                            self._emit_task_log(
                                tid,
                                f"{log_prefix}[局部补修] 已生成缺陷总览图与 {len(crop_infos)} 张局部放大图。",
                                project_id=project_id,
                            )
                        except Exception as crop_exc:
                            self._emit_task_log(
                                tid,
                                f"{log_prefix}[局部补修] 局部放大裁剪失败，继续使用原图信息：{crop_exc}",
                                project_id=project_id,
                            )

                    def _run_annotation_only_fast_path(patch_obj) -> None:
                        merged_anns = merge_incremental_drawing_annotations(
                            spec.drawing_annotations,
                            patch_obj.add_drawing_annotations,
                        )
                        upd_spec_2d: Dict[str, object] = {"drawing_annotations": merged_anns}
                        if patch_obj.drawing_views is not None:
                            upd_spec_2d["drawing_views"] = patch_obj.drawing_views
                        spec_2d = spec.model_copy(update=upd_spec_2d)
                        self._emit_task_log(
                            tid,
                            f"{log_prefix}[局部补修·仅2D] 新增 {len(patch_obj.add_drawing_annotations)} 项标注，直接重出 2D 工程图。",
                            project_id=project_id,
                        )
                        if use_remote:
                            remote_client_2d = RemoteSWClient(cmd_cfg)
                            out_2d = remote_client_2d.build_part_and_drawing(
                                cmd_cfg,
                                spec_2d,
                                custom_script=script,
                                source_dxf_path=task.dxf_path,
                                log_cb=lambda m, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                    _t, f"{_p}{m}", project_id=_pid
                                ),
                                output_subdir=task.source_group,
                                preview_tag=task.task_id,
                                repair_mode="reannotate_2d",
                                existing_part_path=task.part_path,
                                cancel_event=cmd_cancel,
                                source_path=task.source_path,
                            )
                        else:
                            out_drw, out_pdf, out_dwg, prev_drw = _resolve_reannotate_output_paths(
                                cmd_cfg, task, spec_2d
                            )
                            out_2d = self._run_engine_with_watchdog(
                                worker_idx=worker_idx,
                                tid=tid,
                                drawing_number=task.drawing_number or spec_2d.drawing_number or tid,
                                cmd_cfg=cmd_cfg,
                                engine=engine,
                                project_id=project_id,
                                fn=lambda: engine.rebuild_drawing_only(
                                    task.part_path,
                                    spec_2d,
                                    out_drw,
                                    out_pdf,
                                    out_dwg,
                                    prev_drw,
                                    progress_cb=lambda m, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                        _t, f"{_p}{m}", project_id=_pid
                                    ),
                                ),
                            )
                        out_2d.updated_spec_json = spec_2d.model_dump_json(indent=2)
                        out_2d.patched_incremental = True
                        _emit_build_quality_warnings(self, tid, log_prefix, out_2d, project_id=project_id)
                        self._emit_task_finished(tid, out_2d, script, project_id=project_id)

                    prev_patch_err = ""
                    for p_attempt in range(max_patch_attempts):
                        if self._is_build_cancelled(cmd_cancel, cmd_gen):
                            raise RuntimeError("建模任务已被用户取消。")
                        agent = _make_task_ai_agent()
                        cancel_kw = (
                            {"cancel_event": cmd_cancel}
                            if isinstance(agent, _CANCEL_AWARE_AGENTS)
                            else {}
                        )
                        try:
                            patch_resp = _call_patch_custom_sw_script(
                                agent,
                                spec,
                                script,
                                defect_instructions,
                                overview_image_path=overview_path,
                                crop_image_paths=crop_paths,
                                crop_labels=crop_labels,
                                source_dxf_path=task.dxf_path,
                                vector_summary=task.vector_summary,
                                previous_patch_error=prev_patch_err,
                                progress_cb=lambda stage, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                    _t, f"{_p}[局部补修] {stage}", project_id=_pid
                                ),
                                **cancel_kw,
                            )
                        finally:
                            u = _drain_usage(agent)
                            if u.has_usage():
                                self._emit_task_usage(tid, u, project_id=project_id)
                        if self._is_build_cancelled(cmd_cancel, cmd_gen):
                            raise RuntimeError("建模任务已被用户取消。")

                        # Pure 2D annotation-only fast path: reuse existing .SLDPRT
                        if (
                            is_2d_annotation_only_issues(target_issues)
                            and task.part_path
                            and os.path.isfile(task.part_path)
                            and patch_resp.add_drawing_annotations
                        ):
                            _run_annotation_only_fast_path(patch_resp)
                            return None

                        try:
                            merged_script, patch_tag = apply_script_patch(script, patch_resp)
                        except ScriptPatchApplyError as patch_err:
                            prev_patch_err = str(patch_err)
                            self._emit_task_log(
                                tid,
                                f"{log_prefix}[局部补修] 补丁应用失败 ({p_attempt + 1}/{max_patch_attempts}): {patch_err}",
                                project_id=project_id,
                            )
                            if p_attempt + 1 >= max_patch_attempts:
                                raise
                            continue

                        if (
                            patch_tag == "annotation_only"
                            and task.part_path
                            and os.path.isfile(task.part_path)
                            and patch_resp.add_drawing_annotations
                        ):
                            _run_annotation_only_fast_path(patch_resp)
                            return None

                        upd_spec = {}
                        if patch_resp.add_drawing_annotations:
                            upd_spec["drawing_annotations"] = merge_incremental_drawing_annotations(
                                spec.drawing_annotations,
                                patch_resp.add_drawing_annotations,
                            )
                        if patch_resp.drawing_views is not None:
                            upd_spec["drawing_views"] = patch_resp.drawing_views
                        patched_spec = spec.model_copy(update=upd_spec) if upd_spec else spec
                        if patched_spec.category != "custom_script":
                            patched_spec = patched_spec.model_copy(update={"category": "custom_script"})

                        self._emit_task_log(
                            tid,
                            f"{log_prefix}[局部补修] 应用补丁成功 ({patch_tag}): {patch_resp.explanation}",
                            project_id=project_id,
                        )
                        try:
                            if use_remote:
                                remote_client = RemoteSWClient(cmd_cfg)
                                out = remote_client.build_part_and_drawing(
                                    cmd_cfg,
                                    patched_spec,
                                    custom_script=merged_script,
                                    source_dxf_path=task.dxf_path,
                                    log_cb=lambda m, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                        _t, f"{_p}{m}", project_id=_pid
                                    ),
                                    output_subdir=task.source_group,
                                    preview_tag=task.task_id,
                                    cancel_event=cmd_cancel,
                                    source_path=task.source_path,
                                )
                            else:
                                out = self._run_engine_with_watchdog(
                                    worker_idx=worker_idx,
                                    tid=tid,
                                    drawing_number=task.drawing_number or patched_spec.drawing_number or tid,
                                    cmd_cfg=cmd_cfg,
                                    engine=engine,
                                    project_id=project_id,
                                    fn=lambda: _call_build_part_and_drawing(
                                        engine,
                                        patched_spec,
                                        custom_script=merged_script,
                                        source_dxf_path=task.dxf_path,
                                        log_cb=lambda m, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                            _t, f"{_p}{m}", project_id=_pid
                                        ),
                                        output_subdir=task.source_group,
                                        preview_tag=task.task_id,
                                        source_path=task.source_path,
                                    ),
                                )
                        except CustomScriptExecutionError as sw_err:
                            prev_patch_err = f"SolidWorks 执行补丁脚本报错：{sw_err}"
                            self._emit_task_log(
                                tid,
                                f"{log_prefix}[局部补修] SW 执行失败 ({p_attempt + 1}/{max_patch_attempts}): {sw_err}",
                                project_id=project_id,
                            )
                            if p_attempt + 1 >= max_patch_attempts:
                                raise
                            continue

                        failed_boss_cnt = int(getattr(out, "failed_boss_count", 0) or 0)
                        failed_cut_cnt = int(getattr(out, "failed_cut_count", 0) or 0)
                        if (failed_boss_cnt > 0 or failed_cut_cnt > 0) and (
                            p_attempt + 1 < max_patch_attempts
                        ):
                            if self._is_build_cancelled(cmd_cancel, cmd_gen):
                                raise RuntimeError("建模任务已被用户取消。")
                            feat_details = list(getattr(out, "failed_feature_details", None) or [])
                            detail_lines = (
                                "\n".join(f"- {d}" for d in feat_details)
                                if feat_details
                                else f"- 凸台拉伸失败 {failed_boss_cnt} 处 / 切除失败 {failed_cut_cnt} 处"
                            )
                            silent_patch_err = (
                                f"SolidWorks 静默特征失败检测（未抛异常但实体缺失）：\n{detail_lines}\n"
                                "请重点排查：\n"
                                "1. 禁止使用 SelectByRay 选实体面草绘；统一在标准基准面或偏置基准面上草绘；\n"
                                "2. 核对三大标准基准面局部 (u, v) 与模型 (X, Y, Z) 符号对照："
                                "前视(XY): u=+X, v=+Y；上视(XZ): u=+X, v=-Z；右视(YZ): u=-Z, v=+Y；\n"
                                "3. 相邻薄板/折板/补强板与主壳交接处请重叠 0.1~0.5mm 避免零厚度接缝导致拉伸返回 None。"
                            )
                            prev_patch_err = silent_patch_err
                            self._emit_task_log(
                                tid,
                                f"{log_prefix}[局部补修·自动修复] 检测到 {failed_boss_cnt} 处凸台失败 / {failed_cut_cnt} 处切除失败，触发补丁重试 ({p_attempt + 1}/{max_patch_attempts})...",
                                project_id=project_id,
                            )
                            continue

                        out.updated_spec_json = patched_spec.model_dump_json(indent=2)
                        out.patched_incremental = True
                        _emit_build_quality_warnings(self, tid, log_prefix, out, project_id=project_id)
                        self._emit_task_finished(tid, out, merged_script, project_id=project_id)
                        return None
                    raise RuntimeError("局部补修未能生成有效模型。")
                finally:
                    shutil.rmtree(tmp_patch_dir, ignore_errors=True)

            if repair_mode == "reannotate_2d":
                if task.part_path and os.path.isfile(task.part_path):
                    self._emit_task_log(
                        tid,
                        f"{log_prefix}[仅重出2D工程图] 检测到已有 3D 零件，跳过 3D 重建直接重出工程图: {Path(task.part_path).name}",
                        project_id=project_id,
                    )
                    if use_remote:
                        remote_client = RemoteSWClient(cmd_cfg)
                        out = remote_client.build_part_and_drawing(
                            cmd_cfg,
                            spec,
                            custom_script=script,
                            source_dxf_path=task.dxf_path,
                            log_cb=lambda m, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                _t, f"{_p}{m}", project_id=_pid
                            ),
                            output_subdir=task.source_group,
                            preview_tag=task.task_id,
                            repair_mode="reannotate_2d",
                            existing_part_path=task.part_path,
                            cancel_event=cmd_cancel,
                            source_path=task.source_path,
                        )
                    else:
                        out_drw, out_pdf, out_dwg, prev_drw = _resolve_reannotate_output_paths(
                            cmd_cfg, task, spec
                        )
                        out = self._run_engine_with_watchdog(
                            worker_idx=worker_idx,
                            tid=tid,
                            drawing_number=task.drawing_number or spec.drawing_number or tid,
                            cmd_cfg=cmd_cfg,
                            engine=engine,
                            project_id=project_id,
                            fn=lambda: engine.rebuild_drawing_only(
                                task.part_path,
                                spec,
                                out_drw,
                                out_pdf,
                                out_dwg,
                                prev_drw,
                                progress_cb=lambda m, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                    _t, f"{_p}{m}", project_id=_pid
                                ),
                            ),
                        )
                    _emit_build_quality_warnings(self, tid, log_prefix, out, project_id=project_id)
                    self._emit_task_finished(tid, out, script, project_id=project_id)
                    return None
                self._emit_task_log(
                    tid,
                    f"{log_prefix}[仅重出2D工程图] 未找到已有 .SLDPRT 文件，自动回退为完整 3D+2D 重建。",
                    project_id=project_id,
                )

            retries = max(0, int(cmd_cfg.auto_repair_script_retries)) if spec.category == "custom_script" else 0
            out: Optional[BuildOutput] = None
            can_repair = _can_use_ai_script(cmd_cfg)

            rework_feedback = (task.qa_last_issues or "").strip()
            if spec.category == "custom_script" and task.rework_pending and rework_feedback and can_repair:
                self._emit_task_log(
                    tid,
                    f"{log_prefix}正在根据视觉质检意见生成/修正 SolidWorks 建模脚本...",
                    project_id=project_id,
                )
                agent = _make_task_ai_agent()
                cancel_kw = {"cancel_event": cmd_cancel} if isinstance(agent, _CANCEL_AWARE_AGENTS) else {}
                try:
                    gen_resp = _call_generate_custom_sw_script(
                        agent,
                        spec,
                        image_path=task.image_path,
                        rotation_deg=task.rotation_deg,
                        previous_error=f"视觉质检未通过，请按以下问题修复 3D 模型和脚本：\n{rework_feedback}",
                        previous_code=script,
                        source_dxf_path=task.dxf_path,
                        vector_summary=task.vector_summary,
                        part_crop_path=task.part_crop_path,
                        progress_cb=lambda stage, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                            _t, f"{_p}[脚本生成] {stage}", project_id=_pid
                        ),
                        **cancel_kw,
                    )
                finally:
                    u = _drain_usage(agent)
                    if u.has_usage():
                        self._emit_task_usage(tid, u, project_id=project_id)
                if self._is_build_cancelled(cmd_cancel, cmd_gen):
                    raise RuntimeError("建模任务已被用户取消。")
                script = gen_resp.python_code
                spec = _merge_script_drawing_metadata(spec, gen_resp)

            if spec.category == "custom_script" and not script.strip() and can_repair:
                inflight_fut: Optional[Future] = None
                if not rework_feedback:
                    with self._cond:
                        ready_entry = self._prefetch_ready.pop(bkey, None)
                        meta_entry = self._prefetch_meta.pop(bkey, None)
                        if ready_entry is not None and ready_entry[0] == cmd_gen and ready_entry[1].strip():
                            script = ready_entry[1]
                            if meta_entry is not None and meta_entry[0] == cmd_gen:
                                _g, p_anns, p_views = meta_entry
                                upd_meta: Dict[str, object] = {}
                                if p_anns:
                                    upd_meta["drawing_annotations"] = p_anns
                                if p_views is not None:
                                    upd_meta["drawing_views"] = p_views
                                if upd_meta:
                                    spec = spec.model_copy(update=upd_meta)
                        else:
                            inf_entry = self._prefetch_inflight.get(bkey)
                            if inf_entry is not None and inf_entry[0] == cmd_gen:
                                inflight_fut = inf_entry[2]

                if not script.strip() and inflight_fut is not None:
                    self._emit_task_log(
                        tid,
                        f"{log_prefix}正在等待后台预生成的 SolidWorks 建模脚本...",
                        project_id=project_id,
                    )
                    while not inflight_fut.done():
                        if self._is_build_cancelled(cmd_cancel, cmd_gen):
                            raise RuntimeError("建模任务已被用户取消。")
                        try:
                            inflight_fut.result(timeout=0.1)
                            break
                        except FutureTimeoutError:
                            continue
                        except Exception:
                            break
                    if self._is_build_cancelled(cmd_cancel, cmd_gen):
                        raise RuntimeError("建模任务已被用户取消。")
                    with self._cond:
                        ready_entry = self._prefetch_ready.pop(bkey, None)
                        meta_entry = self._prefetch_meta.pop(bkey, None)
                        if ready_entry is not None and ready_entry[0] == cmd_gen and ready_entry[1].strip():
                            script = ready_entry[1]
                            if meta_entry is not None and meta_entry[0] == cmd_gen:
                                _g, p_anns, p_views = meta_entry
                                upd_meta = {}
                                if p_anns:
                                    upd_meta["drawing_annotations"] = p_anns
                                if p_views is not None:
                                    upd_meta["drawing_views"] = p_views
                                if upd_meta:
                                    spec = spec.model_copy(update=upd_meta)
                    if not script.strip():
                        try:
                            fut_val = inflight_fut.result(timeout=0)
                            if isinstance(fut_val, str) and fut_val.strip():
                                script = fut_val
                        except Exception:
                            pass

                if not script.strip() and not rework_feedback:
                    with self._cond:
                        pref_timeout = self._prefetch_failed_timeouts.pop(bkey, None)
                    if pref_timeout is not None and pref_timeout[0] == cmd_gen:
                        self._emit_task_log(
                            tid,
                            f"{log_prefix}[防空等] 后台预生成已超时失败，跳过重复盲等（建议切换 gemini-helium-medium 或稍后重试）",
                            project_id=project_id,
                        )
                        raise RuntimeError(pref_timeout[1])

                if not script.strip():
                    self._emit_task_log(
                        tid,
                        f"{log_prefix}当前任务为自定义异形件且尚未生成建模脚本，正在调用智能体生成 SolidWorks 脚本...",
                        project_id=project_id,
                    )
                    agent = _make_task_ai_agent()
                    cancel_kw = {"cancel_event": cmd_cancel} if isinstance(agent, _CANCEL_AWARE_AGENTS) else {}
                    extra_kw = (
                        {"previous_error": f"上次建模结果未通过视觉质检，请按以下意见精确修正：\n{rework_feedback}"}
                        if rework_feedback
                        else {}
                    )
                    try:
                        gen_resp = _call_generate_custom_sw_script(
                            agent,
                            spec,
                            image_path=task.image_path,
                            rotation_deg=task.rotation_deg,
                            source_dxf_path=task.dxf_path,
                            vector_summary=task.vector_summary,
                            part_crop_path=task.part_crop_path,
                            progress_cb=lambda stage, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                _t, f"{_p}[脚本生成] {stage}", project_id=_pid
                            ),
                            **extra_kw,
                            **cancel_kw,
                        )
                    finally:
                        u = _drain_usage(agent)
                        if u.has_usage():
                            self._emit_task_usage(tid, u, project_id=project_id)
                    if self._is_build_cancelled(cmd_cancel, cmd_gen):
                        raise RuntimeError("建模任务已被用户取消。")
                    script = gen_resp.python_code
                    spec = _merge_script_drawing_metadata(spec, gen_resp)

            for attempt in range(retries + 1):
                if self._is_build_cancelled(cmd_cancel, cmd_gen):
                    raise RuntimeError("建模任务已被用户取消。")
                try:
                    if use_remote:
                        remote_client = RemoteSWClient(cmd_cfg)
                        out = remote_client.build_part_and_drawing(
                            cmd_cfg,
                            spec,
                            custom_script=script,
                            source_dxf_path=task.dxf_path,
                            log_cb=lambda m, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                _t, f"{_p}{m}", project_id=_pid
                            ),
                            output_subdir=task.source_group,
                            preview_tag=task.task_id,
                            cancel_event=cmd_cancel,
                            source_path=task.source_path,
                        )
                    else:
                        out = self._run_engine_with_watchdog(
                            worker_idx=worker_idx,
                            tid=tid,
                            drawing_number=task.drawing_number or spec.drawing_number or tid,
                            cmd_cfg=cmd_cfg,
                            engine=engine,
                            project_id=project_id,
                            fn=lambda: _call_build_part_and_drawing(
                                engine,
                                spec,
                                custom_script=script,
                                source_dxf_path=task.dxf_path,
                                log_cb=lambda m, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                    _t, f"{_p}{m}", project_id=_pid
                                ),
                                output_subdir=task.source_group,
                                preview_tag=task.task_id,
                                source_path=task.source_path,
                            ),
                        )
                    failed_boss_cnt = int(getattr(out, "failed_boss_count", 0) or 0)
                    failed_cut_cnt = int(getattr(out, "failed_cut_count", 0) or 0)
                    if (
                        spec.category == "custom_script"
                        and attempt < retries
                        and can_repair
                        and (failed_boss_cnt > 0 or failed_cut_cnt > 0)
                    ):
                        if self._is_build_cancelled(cmd_cancel, cmd_gen):
                            raise RuntimeError("建模任务已被用户取消。")
                        feat_details = list(getattr(out, "failed_feature_details", None) or [])
                        detail_lines = (
                            "\n".join(f"- {d}" for d in feat_details)
                            if feat_details
                            else f"- 凸台拉伸失败 {failed_boss_cnt} 处 / 切除失败 {failed_cut_cnt} 处"
                        )
                        silent_err = (
                            f"SolidWorks 静默特征失败检测（未抛异常但实体缺失）：\n{detail_lines}\n"
                            "请重点排查：\n"
                            "1. 禁止使用 SelectByRay 选实体面草绘；统一在标准基准面或偏置基准面上草绘；\n"
                            "2. 核对三大标准基准面局部 (u, v) 与模型 (X, Y, Z) 符号对照："
                            "前视(XY): u=+X, v=+Y；上视(XZ): u=+X, v=-Z；右视(YZ): u=-Z, v=+Y；\n"
                            "3. 相邻薄板/折板/补强板与主壳交接处请重叠 0.1~0.5mm 避免零厚度接缝导致拉伸返回 None。\n"
                            "请输出修复后的完整 python_code。"
                        )
                        self._emit_task_log(
                            tid,
                            f"{log_prefix}[自动修复] 检测到 {failed_boss_cnt} 处凸台拉伸失败 / {failed_cut_cnt} 处切除失败，立即触发脚本自动修复（第 {attempt+1}/{retries} 次）...",
                            project_id=project_id,
                        )
                        agent = None
                        try:
                            agent = _make_task_ai_agent()
                            cancel_kw = {"cancel_event": cmd_cancel} if isinstance(agent, _CANCEL_AWARE_AGENTS) else {}
                            fixed = _call_generate_custom_sw_script(
                                agent,
                                spec,
                                image_path=task.image_path,
                                rotation_deg=task.rotation_deg,
                                previous_error=silent_err,
                                previous_code=script,
                                source_dxf_path=task.dxf_path,
                                vector_summary=task.vector_summary,
                                part_crop_path=task.part_crop_path,
                                progress_cb=lambda stage, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                    _t, f"{_p}[脚本生成] {stage}", project_id=_pid
                                ),
                                **cancel_kw,
                            )
                        except Exception as repair_exc:
                            if self._is_build_cancelled(cmd_cancel, cmd_gen) or "任务已被用户取消" in str(repair_exc):
                                raise
                            self._emit_task_log(
                                tid,
                                f"{log_prefix}[警告] 静默特征失败自动修复调用失败，已保留当前已完成建模结果：{repair_exc}",
                                project_id=project_id,
                            )
                            break
                        finally:
                            if agent is not None:
                                u = _drain_usage(agent)
                                if u.has_usage():
                                    self._emit_task_usage(tid, u, project_id=project_id)
                        if self._is_build_cancelled(cmd_cancel, cmd_gen):
                            raise RuntimeError("建模任务已被用户取消。")
                        script = fixed.python_code
                        spec = _merge_script_drawing_metadata(spec, fixed)
                        continue
                    break
                except _SWBuildTimeoutError:
                    raise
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
                        self._emit_task_log(
                            tid,
                            f"{log_prefix}自定义脚本第 {attempt+1} 次执行报错，正在调用智能体自动修复...",
                            project_id=project_id,
                        )
                        agent = _make_task_ai_agent()
                        cancel_kw = {"cancel_event": cmd_cancel} if isinstance(agent, _CANCEL_AWARE_AGENTS) else {}
                        try:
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
                                progress_cb=lambda stage, _t=tid, _pid=project_id, _p=log_prefix: self._emit_task_log(
                                    _t, f"{_p}[脚本生成] {stage}", project_id=_pid
                                ),
                                **cancel_kw,
                            )
                        finally:
                            u = _drain_usage(agent)
                            if u.has_usage():
                                self._emit_task_usage(tid, u, project_id=project_id)
                        if self._is_build_cancelled(cmd_cancel, cmd_gen):
                            raise RuntimeError("建模任务已被用户取消。")
                        script = fixed.python_code
                        spec = _merge_script_drawing_metadata(spec, fixed)
                    else:
                        raise

            assert out is not None
            _emit_build_quality_warnings(self, tid, log_prefix, out, project_id=project_id)
            self._emit_task_finished(tid, out, script, project_id=project_id)
            return None
        except Exception as e:
            err_str = f"{e}"
            self._emit_task_failed(tid, err_str, project_id=project_id)
            return err_str

    def _run_aux_worker(self, worker_idx: int) -> None:
        try:
            import pythoncom as _pythoncom
        except ImportError:
            _pythoncom = None

        com_initialized = False
        if _pythoncom is not None:
            _pythoncom.CoInitialize()
            com_initialized = True

        try:
            consecutive_fatal_com = 0
            while True:
                engine = None
                close_owned_sw = True
                had_claimed = False
                builds_since_recycle = 0
                should_recycle = False
                try:
                    with self._aux_launch_lock:
                        primary_missing_snap: Optional[Tuple[int, Tuple[int, int, bool]]] = None
                        primary_missing_msg = ""
                        with self._cond:
                            if (
                                not self._aux_allowed_locked(worker_idx)
                                or self._aux_disabled_until_config_change
                                or worker_idx in self._tripped_aux_workers
                            ):
                                return
                            if 0 not in self._claimed_sw_pids:
                                self._aux_disabled_until_config_change = True
                                primary_missing_msg = (
                                    f"[并发保护] 主 SolidWorks 实例 PID 未知，无法确认辅助实例 #{worker_idx} 进程隔离，"
                                    "已自动退回安全单队列模式。"
                                )
                                primary_missing_snap = self._pool_status_snapshot_locked()
                            else:
                                base_cfg = dataclasses.replace(self.cfg)
                                avoid_pids = set(self._claimed_sw_pids.values())
                        if primary_missing_snap is not None:
                            _safe_emit(self, self.task_log, "", primary_missing_msg)
                            self._emit_pool_status(primary_missing_snap)
                            return
                        # SolidWorks 2026 requires minimized-visible + DocumentVisible(True) for FeatureRevolve2 and GB drawing PDF export.
                        aux_cfg = dataclasses.replace(
                            base_cfg,
                            sw_headless_mode=True,
                            sw_launch_policy="spawn_dedicated",
                            sw_close_on_exit=True,
                            sw_hide_documents=False,
                        )
                        engine = _instantiate_sw_engine(aux_cfg, manage_com=False)
                        _safe_emit(
                            self,
                            self.task_log,
                            "",
                            f"[并发建模] 正在后台拉起独立最小化 SolidWorks 实例 #{worker_idx}（首次启动约需 10-30 秒）...",
                        )
                        try:
                            ok, msg = _call_engine_connect(
                                engine,
                                avoid_pids=avoid_pids,
                                cancel_event=self._stop_event,
                                keep_minimized_visible=True,
                            )
                        except Exception as exc:
                            with self._cond:
                                self._aux_disabled_until_config_change = True
                                pool_snap = self._pool_status_snapshot_locked()
                            _safe_emit(
                                self,
                                self.task_log,
                                "",
                                f"[并发建模] 辅助实例 #{worker_idx} 连接异常: {exc}",
                            )
                            self._emit_pool_status(pool_snap)
                            return
                        if not ok:
                            with self._cond:
                                self._aux_disabled_until_config_change = True
                                pool_snap = self._pool_status_snapshot_locked()
                            _safe_emit(
                                self,
                                self.task_log,
                                "",
                                f"[并发建模] 辅助实例 #{worker_idx} 启动失败: {msg}",
                            )
                            self._emit_pool_status(pool_snap)
                            return

                        pid = _valid_pid(getattr(engine, "connected_pid", None))
                        collision = False
                        collision_msg = ""
                        with self._cond:
                            if pid is None or 0 not in self._claimed_sw_pids:
                                collision = True
                                self._aux_disabled_until_config_change = True
                                collision_msg = (
                                    f"[并发保护] 辅助建模实例 #{worker_idx} 无法确认进程 PID 隔离 "
                                    f"(aux_pid={pid}, primary_pid={self._claimed_sw_pids.get(0)})，"
                                    "已自动退回安全单队列模式。"
                                )
                            elif pid in self._claimed_sw_pids.values():
                                collision = True
                                self._aux_disabled_until_config_change = True
                                collision_msg = (
                                    f"[并发保护] 辅助建模实例 #{worker_idx} 复用到了已有 SolidWorks 进程 (PID={pid})，"
                                    "为防 COM 冲突已自动退回安全单队列模式。"
                                )
                            else:
                                self._claimed_sw_pids[worker_idx] = pid
                                had_claimed = True
                            pool_snap = self._pool_status_snapshot_locked()

                        if collision:
                            close_owned_sw = False
                            _safe_emit(self, self.task_log, "", collision_msg)
                            self._emit_pool_status(pool_snap)
                            return

                        _safe_emit(
                            self,
                            self.task_log,
                            "",
                            f"[并发建模] 辅助并发 SolidWorks 实例 #{worker_idx} 已就绪 ({msg})",
                        )
                        self._emit_pool_status(pool_snap)

                    while True:
                        if self._should_aux_exit(worker_idx):
                            break
                        item = self._pop_next_build_only(worker_idx, timeout=0.3)
                        if item is None:
                            continue
                        task, proj_id, cmd_cfg, cmd_gen, cmd_cancel = item
                        bkey = _build_key(proj_id, task.task_id)
                        engine.cfg = dataclasses.replace(
                            cmd_cfg,
                            sw_headless_mode=True,
                            sw_launch_policy="spawn_dedicated",
                            sw_close_on_exit=True,
                            sw_hide_documents=False,
                        )
                        err_msg: Optional[str] = None
                        try:
                            err_msg = self._execute_build_task(
                                engine,
                                task,
                                cmd_cfg,
                                cmd_gen,
                                cmd_cancel,
                                worker_idx=worker_idx,
                                project_id=proj_id,
                            )
                        finally:
                            with self._cond:
                                cur = self._active_builds.get(bkey)
                                if cur is not None and cur[1] is cmd_cancel:
                                    self._active_builds.pop(bkey, None)
                                    self._active_build_meta.pop(bkey, None)
                                    self._build_projects.pop(bkey, None)
                                self._cond.notify_all()
                        is_timeout_err = bool(err_msg) and _SW_TIMEOUT_ERROR_PREFIX in err_msg
                        is_fatal_com_err = bool(err_msg) and any(m in err_msg for m in _FATAL_COM_ERROR_MARKERS)
                        if err_msg is None:
                            consecutive_fatal_com = 0
                        elif is_timeout_err or is_fatal_com_err:
                            consecutive_fatal_com += 1
                            if consecutive_fatal_com >= 2:
                                with self._cond:
                                    self._tripped_aux_workers.add(worker_idx)
                                _safe_emit(
                                    self,
                                    self.task_log,
                                    "",
                                    f"[并发保护] 辅助并发实例 #{worker_idx} 连续 {consecutive_fatal_com} 次超时或致命 COM 异常，已自动停用该实例以防后续任务连环失败（其余正常实例继续工作）。",
                                )
                                should_recycle = False
                                break
                            is_alive_fn = getattr(engine, "_is_sw_alive", None)
                            sw_alive = (
                                False
                                if is_timeout_err
                                else (
                                    True
                                    if not callable(is_alive_fn)
                                    else bool(is_alive_fn(getattr(engine, "sw", None)))
                                )
                            )
                            if is_timeout_err or not sw_alive:
                                should_recycle = self.pending_build_count() > 0
                                break
                        else:
                            consecutive_fatal_com = 0

                        builds_since_recycle += 1
                        recycle_every = max(0, int(getattr(cmd_cfg, "sw_aux_recycle_every", 0) or 0))
                        if (
                            recycle_every > 0
                            and builds_since_recycle >= recycle_every
                            and self.pending_build_count() > 0
                            and not self._should_aux_exit(worker_idx)
                        ):
                            _safe_emit(
                                self,
                                self.task_log,
                                "",
                                f"[内存回收] 辅助并发实例 #{worker_idx} 已连续完成 {builds_since_recycle} 个零件，正在优雅重启以释放 SolidWorks 虚拟内存与 GDI 句柄...",
                            )
                            should_recycle = True
                            break
                finally:
                    try:
                        _safe_engine_shutdown(engine, close_owned_sw=close_owned_sw)
                        engine = None
                    finally:
                        pool_snap = None
                        with self._cond:
                            popped = self._claimed_sw_pids.pop(worker_idx, None)
                            if popped is not None or had_claimed:
                                pool_snap = self._pool_status_snapshot_locked()
                            if (
                                not should_recycle
                                and self._aux_threads.get(worker_idx) is threading.current_thread()
                            ):
                                self._aux_threads.pop(worker_idx, None)
                            self._cond.notify_all()
                        if pool_snap is not None:
                            self._emit_pool_status(pool_snap)

                with self._cond:
                    stop_recycle = (
                        not should_recycle
                        or not self._aux_allowed_locked(worker_idx)
                        or self._aux_disabled_until_config_change
                        or worker_idx in self._tripped_aux_workers
                    )
                if stop_recycle:
                    break
        finally:
            with self._cond:
                if self._aux_threads.get(worker_idx) is threading.current_thread():
                    self._aux_threads.pop(worker_idx, None)
                self._cond.notify_all()
            if com_initialized and _pythoncom is not None:
                try:
                    _pythoncom.CoUninitialize()
                except Exception:
                    pass

    def _connect_primary_local(self, engine, cmd_cfg: AppConfig) -> Tuple[bool, str]:
        """Connect primary local SolidWorks engine and update pool tracking state."""
        connect_avoid: Optional[Set[int]] = (
            set()
            if (cmd_cfg.sw_headless_mode and cmd_cfg.sw_launch_policy == "spawn_dedicated")
            else None
        )
        ok, msg = _call_engine_connect(
            engine,
            avoid_pids=connect_avoid,
            cancel_event=self._stop_event,
        )
        with self._cond:
            self._primary_connected = bool(ok)
            pid = _valid_pid(getattr(engine, "connected_pid", None))
            if ok and pid is not None:
                self._claimed_sw_pids[0] = pid
            else:
                self._claimed_sw_pids.pop(0, None)
            if ok:
                self._ensure_aux_workers_locked()
            pool_snap = self._pool_status_snapshot_locked()
        _safe_emit(self, self.sw_connection_changed, ok, msg)
        self._emit_pool_status(pool_snap)
        return bool(ok), str(msg)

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
            self._ensure_watchdog_started()
            with self._cond:
                init_cfg = dataclasses.replace(self.cfg)
            engine = _instantiate_sw_engine(init_cfg, manage_com=False)

            if init_cfg.sw_execution_mode == "disabled":
                ok, msg = _sw_mode_idle_status(init_cfg)
                with self._cond:
                    self._primary_connected = False
                    self._claimed_sw_pids.pop(0, None)
                    pool_snap = self._pool_status_snapshot_locked()
                _safe_emit(self, self.sw_connection_changed, ok, msg)
                self._emit_pool_status(pool_snap)
            elif init_cfg.sw_execution_mode == "remote":
                if init_cfg.sw_connect_on_startup and (init_cfg.sw_remote_url or "").strip():
                    ok, msg = _probe_remote_health(init_cfg)
                else:
                    ok, msg = _sw_mode_idle_status(init_cfg)
                with self._cond:
                    self._primary_connected = False
                    self._claimed_sw_pids.pop(0, None)
                    pool_snap = self._pool_status_snapshot_locked()
                _safe_emit(self, self.sw_connection_changed, ok, msg)
                self._emit_pool_status(pool_snap)
            elif init_cfg.sw_connect_on_startup:
                self._connect_primary_local(engine, init_cfg)
            else:
                ok, msg = _sw_mode_idle_status(init_cfg)
                with self._cond:
                    self._primary_connected = False
                    self._claimed_sw_pids.pop(0, None)
                    pool_snap = self._pool_status_snapshot_locked()
                _safe_emit(self, self.sw_connection_changed, ok, msg)
                self._emit_pool_status(pool_snap)

            while True:
                item = self._pop_next_command(timeout=0.3)
                if item is None:
                    continue
                cmd, payload, cmd_cfg, cmd_gen, cmd_cancel = item
                engine.cfg = cmd_cfg
                if cmd == "quit":
                    break

                try:
                    if cmd == "check":
                        if cmd_cfg.sw_execution_mode == "disabled":
                            ok, msg = _sw_mode_idle_status(cmd_cfg)
                            with self._cond:
                                self._primary_connected = False
                                self._claimed_sw_pids.pop(0, None)
                                pool_snap = self._pool_status_snapshot_locked()
                            _safe_emit(self, self.sw_connection_changed, ok, msg)
                            self._emit_pool_status(pool_snap)
                        elif cmd_cfg.sw_execution_mode == "remote":
                            ok, msg = _probe_remote_health(cmd_cfg)
                            with self._cond:
                                self._primary_connected = False
                                self._claimed_sw_pids.pop(0, None)
                                pool_snap = self._pool_status_snapshot_locked()
                            _safe_emit(self, self.sw_connection_changed, ok, msg)
                            self._emit_pool_status(pool_snap)
                        else:
                            self._connect_primary_local(engine, cmd_cfg)
                        continue

                    if cmd == "open":
                        if cmd_cfg.sw_execution_mode == "disabled":
                            _safe_emit(
                                self,
                                self.task_log,
                                "",
                                "当前处于「仅识图与工艺模式（免 SW）」，无法在 SolidWorks 中打开文件。",
                            )
                            continue
                        if cmd_cfg.sw_execution_mode == "remote":
                            _safe_emit(
                                self,
                                self.task_log,
                                "",
                                "当前使用远程 SW 建模机，不支持直接在本机 SolidWorks 界面打开文件。",
                            )
                            continue
                        if not self._primary_connected:
                            ok_open, msg_open = self._connect_primary_local(engine, cmd_cfg)
                            if not ok_open:
                                _safe_emit(self, self.task_log, "", f"打开文件失败（SolidWorks 连接失败）: {msg_open}")
                                continue
                        try:
                            engine.open_document_in_ui(str(payload))
                            _safe_emit(self, self.task_log, "", f"已在 SolidWorks 中打开: {payload}")
                        except Exception as e:
                            _safe_emit(self, self.task_log, "", f"打开文件失败: {e}")
                        continue

                    if cmd == "build":
                        if isinstance(payload, tuple) and len(payload) == 2:
                            task, proj_id = payload
                        else:
                            task = payload  # type: ignore[assignment]
                            proj_id = ""
                        if cmd_cancel is None:
                            cmd_cancel = threading.Event()
                        if cmd_gen is None:
                            with self._cond:
                                cmd_gen = self._build_generation
                        if cmd_cfg.sw_execution_mode == "disabled":
                            self._emit_task_started(task.task_id, project_id=proj_id)
                            self._emit_task_failed(
                                task.task_id,
                                "当前为「仅识图与工艺模式（免 SW）」，请在【系统设置 -> SolidWorks 建模机与输出】中切换为「本机 SolidWorks」或「远程 SW 建模机」后再执行建模。",
                                project_id=proj_id,
                            )
                            continue
                        if cmd_cfg.sw_execution_mode == "remote":
                            self._execute_build_task(
                                engine,
                                task,
                                cmd_cfg,
                                cmd_gen,
                                cmd_cancel,
                                worker_idx=0,
                                project_id=proj_id,
                                use_remote=True,
                            )
                            continue
                        ensure_cb = (
                            (lambda _e=engine, _c=cmd_cfg: self._connect_primary_local(_e, _c))
                            if not self._primary_connected
                            else None
                        )
                        build_err = self._execute_build_task(
                            engine,
                            task,
                            cmd_cfg,
                            cmd_gen,
                            cmd_cancel,
                            worker_idx=0,
                            project_id=proj_id,
                            use_remote=False,
                            ensure_connected_cb=ensure_cb,
                        )
                        if (
                            build_err
                            and _SW_TIMEOUT_ERROR_PREFIX in build_err
                            and bool(getattr(engine, "_owns_sw_process", False))
                        ):
                            with self._aux_launch_lock:
                                _safe_engine_shutdown(engine, close_owned_sw=True)
                                with self._cond:
                                    self._primary_connected = False
                                    self._claimed_sw_pids.pop(0, None)
                                    pool_snap = self._pool_status_snapshot_locked()
                                    should_reconn = not self._stop_flag
                                    reconn_cfg = dataclasses.replace(self.cfg)
                                    aux_pids = {
                                        p for idx, p in self._claimed_sw_pids.items() if idx != 0
                                    }
                                self._emit_pool_status(pool_snap)
                                if should_reconn:
                                    if aux_pids:
                                        connect_cfg = dataclasses.replace(
                                            reconn_cfg,
                                            sw_headless_mode=True,
                                            sw_launch_policy="spawn_dedicated",
                                            sw_hide_documents=False,
                                        )
                                        reconn_avoid: Optional[Set[int]] = set(aux_pids)
                                    else:
                                        connect_cfg = reconn_cfg
                                        reconn_avoid = (
                                            set()
                                            if (
                                                reconn_cfg.sw_headless_mode
                                                and reconn_cfg.sw_launch_policy == "spawn_dedicated"
                                            )
                                            else None
                                        )
                                    engine = _instantiate_sw_engine(connect_cfg, manage_com=False)
                                    ok_r, msg_r = _call_engine_connect(
                                        engine,
                                        avoid_pids=reconn_avoid,
                                        cancel_event=self._stop_event,
                                        keep_minimized_visible=True if aux_pids and not reconn_cfg.sw_headless_mode else None,
                                    )
                                    pid_r = _valid_pid(getattr(engine, "connected_pid", None))
                                    pid_collision = False
                                    with self._cond:
                                        live_aux_pids = {
                                            p for idx, p in self._claimed_sw_pids.items() if idx != 0
                                        }
                                        if ok_r and pid_r is not None and pid_r in live_aux_pids:
                                            pid_collision = True
                                            self._primary_connected = False
                                            self._claimed_sw_pids.pop(0, None)
                                        elif ok_r:
                                            self._primary_connected = True
                                            if pid_r is not None:
                                                self._claimed_sw_pids[0] = pid_r
                                            else:
                                                self._claimed_sw_pids.pop(0, None)
                                        else:
                                            self._primary_connected = False
                                            self._claimed_sw_pids.pop(0, None)
                                        pool_snap_r = self._pool_status_snapshot_locked()
                                    if pid_collision:
                                        # Never call ExitApp on a live auxiliary worker's SW process!
                                        _safe_engine_shutdown(engine, close_owned_sw=False)
                                        ok_r = False
                                        msg_r = (
                                            f"[并发保护] 主实例超时重连命中已有辅助实例进程 (PID={pid_r})，"
                                            "已安全断开避免进程冲突。"
                                        )
                                    elif ok_r:
                                        engine.cfg = reconn_cfg
                                    _safe_emit(self, self.sw_connection_changed, ok_r, msg_r)
                                    self._emit_pool_status(pool_snap_r)
                finally:
                    with self._cond:
                        self._primary_active_cmd = None
                        if cmd == "build":
                            if isinstance(payload, tuple) and len(payload) == 2:
                                p_task, p_proj = payload
                            elif isinstance(payload, TaskRecord):
                                p_task, p_proj = payload, ""
                            else:
                                p_task, p_proj = None, ""
                            if isinstance(p_task, TaskRecord):
                                bkey = _build_key(p_proj, p_task.task_id)
                                cur = self._active_builds.get(bkey)
                                if cur is not None and cur[1] is cmd_cancel:
                                    self._active_builds.pop(bkey, None)
                                    self._active_build_meta.pop(bkey, None)
                                    self._build_projects.pop(bkey, None)
                        self._cond.notify_all()
        finally:
            try:
                with self._cond:
                    self._primary_connected = False
                    self._claimed_sw_pids.pop(0, None)
                    pool_snap = self._pool_status_snapshot_locked()
                self._emit_pool_status(pool_snap)
                _safe_engine_shutdown(engine, close_owned_sw=None)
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


@dataclasses.dataclass
class PackageReconcileResult:
    """Result payload emitted by `PackageReconcileArchiveWorker` back to the GUI thread."""

    batch_tasks: List[TaskRecord]
    initial_by_id: Dict[str, TaskRecord]
    report: ReconciliationReport
    orig_name_low_by_id: Dict[str, str]
    auto_guessed_ids: Set[str]
    copied_count: int
    copy_errors: List[Tuple[str, str]]
    already_in_tasks: bool
    cancelled: bool


class PackageReconcileArchiveWorker(QThread):
    """Background worker offloading package-mode MD5 reconciliation & source archiving."""

    progress = Signal(int, int, str)  # done, total, stage_or_filename
    archive_finished = Signal(int, object)  # generation, PackageReconcileResult
    archive_failed = Signal(int, str)  # generation, error_message

    def __init__(
        self,
        *,
        generation: int,
        active_package: EquipmentProjectPackage,
        batch_tasks: Sequence[TaskRecord],
        existing_tasks: Sequence[TaskRecord],
        scanned_dirs: Optional[Sequence[str]] = None,
        extra_modified: Optional[Sequence[ReconcileModifiedItem]] = None,
        last_bom_path: str = "",
        auto_guessed_ids: Optional[Set[str]] = None,
        already_in_tasks: bool = True,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self.generation: int = int(generation)
        self._pkg: EquipmentProjectPackage = active_package
        self._batch_tasks: List[TaskRecord] = [t.model_copy(deep=True) for t in batch_tasks]
        self._initial_by_id: Dict[str, TaskRecord] = {
            t.task_id: t.model_copy(deep=True) for t in self._batch_tasks
        }
        self._existing_tasks: List[TaskRecord] = [t.model_copy(deep=True) for t in existing_tasks]
        self._scanned_dirs: Optional[List[str]] = list(scanned_dirs) if scanned_dirs is not None else None
        self._extra_modified: List[ReconcileModifiedItem] = list(extra_modified or ())
        self._last_bom_path: str = str(last_bom_path or "")
        self._auto_guessed_ids: Set[str] = set(auto_guessed_ids or ())
        self._already_in_tasks: bool = bool(already_in_tasks)
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def shutdown(self, timeout_ms: int = 3000) -> bool:
        self.cancel()
        return bool(self.wait(timeout_ms))

    def run(self) -> None:
        total = len(self._batch_tasks)
        copied_count = 0
        copy_errors: List[Tuple[str, str]] = []
        orig_name_low_by_id: Dict[str, str] = {}
        cancelled = False
        try:
            for t in self._batch_tasks:
                if t.task_id in self._auto_guessed_ids:
                    t.manual_non_part = False

            _safe_emit(self, self.progress, 0, total, "MD5比对...")
            report = reconcile_imported_tasks(
                self._batch_tasks,
                active_package=self._pkg,
                scanned_dirs=self._scanned_dirs,
                existing_tasks=self._existing_tasks,
            )
            if self._extra_modified:
                report.modified_files = list(self._extra_modified) + list(report.modified_files)

            if self._cancel_event.is_set():
                cancelled = True
            else:
                snaps_by_dir: Dict[str, Dict[str, Dict]] = {}
                for t in self._batch_tasks:
                    orig_src = t.source_path or t.image_path
                    if not orig_src or not os.path.isfile(orig_src):
                        continue
                    p_src = Path(orig_src)
                    if not self._pkg.to_rel_path(orig_src):
                        snaps_by_dir.setdefault(str(p_src.parent), {})[p_src.name] = {
                            "file_md5": t.file_md5,
                            "file_size": t.file_size,
                            "mtime_ns": t.file_mtime_ns,
                            "drawing_number": t.drawing_number,
                            "part_name": t.part_name,
                        }
                for folder_s, fmap in snaps_by_dir.items():
                    if self._cancel_event.is_set():
                        cancelled = True
                        break
                    self._pkg.save_folder_snapshot(
                        folder_s,
                        fmap,
                        bom_path=self._last_bom_path,
                        merge_existing=True,
                    )

            for idx, t in enumerate(self._batch_tasks, start=1):
                orig_src = t.source_path or t.image_path
                orig_name = Path(orig_src).name if orig_src else ""
                orig_name_low_by_id[t.task_id] = orig_name.lower()
                if self._cancel_event.is_set():
                    cancelled = True
                    break
                _safe_emit(self, self.progress, idx, total, orig_name or t.drawing_number or t.task_id)
                if orig_src and os.path.isfile(orig_src):
                    try:
                        was_same_img = bool(t.image_path) and os.path.normcase(
                            os.path.abspath(t.image_path)
                        ) == os.path.normcase(os.path.abspath(orig_src))
                        was_same_dxf = bool(t.dxf_path) and os.path.normcase(
                            os.path.abspath(t.dxf_path)
                        ) == os.path.normcase(os.path.abspath(orig_src))
                        copied, md5_h, sz, m_ns, did_copy = self._pkg.import_source_file(
                            orig_src,
                            source_group=t.source_group,
                            file_md5=t.file_md5,
                        )
                        if did_copy:
                            copied_count += 1
                        t.source_path = str(copied)
                        t.file_md5 = md5_h
                        t.file_size = sz
                        t.file_mtime_ns = m_ns
                        if t.source_kind == "image" or was_same_img:
                            t.image_path = str(copied)
                        if was_same_dxf:
                            t.dxf_path = str(copied)
                    except (ProjectStoreError, OSError) as exc:
                        copy_errors.append((orig_name or orig_src, str(exc)))

            result = PackageReconcileResult(
                batch_tasks=self._batch_tasks,
                initial_by_id=self._initial_by_id,
                report=report,
                orig_name_low_by_id=orig_name_low_by_id,
                auto_guessed_ids=self._auto_guessed_ids,
                copied_count=copied_count,
                copy_errors=copy_errors,
                already_in_tasks=self._already_in_tasks,
                cancelled=cancelled,
            )
            _safe_emit(self, self.archive_finished, self.generation, result)
        except Exception as exc:
            logger.exception("PackageReconcileArchiveWorker failed")
            _safe_emit(self, self.archive_failed, self.generation, str(exc))


class ProjectSWProxy(QObject):
    """Per-project facade over a shared `SolidWorksQueueWorker`.

    Exposes the same signals and build-queue methods as `SolidWorksQueueWorker`,
    strictly filtered and scoped to `project_id`, while making `quit()`/`wait()`/
    `shutdown()` safe no-ops so closing one project tab never stops sibling tabs.
    """

    sw_connection_changed = Signal(bool, str)
    sw_pool_status_changed = Signal(int, int, bool)
    task_started = Signal(str)
    task_log = Signal(str, str)
    task_usage = Signal(str, object)
    task_finished = Signal(str, object, str)
    task_skipped = Signal(str, str)
    task_failed = Signal(str, str)

    def __init__(
        self,
        worker: SolidWorksQueueWorker,
        project_id: str,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        if not str(project_id or "").strip():
            raise ValueError("ProjectSWProxy requires a non-empty project_id.")
        self._worker = worker
        self.project_id: str = str(project_id).strip()
        self._detached: bool = False
        self._connections: List[Tuple[object, object]] = []

        self._bind(worker.sw_connection_changed, self._on_sw_connection_changed)
        if hasattr(worker, "sw_pool_status_changed"):
            self._bind(worker.sw_pool_status_changed, self._on_sw_pool_status_changed)
        self._bind(worker.project_task_started, self._on_project_task_started)
        self._bind(worker.project_task_log, self._on_project_task_log)
        self._bind(worker.project_task_usage, self._on_project_task_usage)
        self._bind(worker.project_task_finished, self._on_project_task_finished)
        self._bind(worker.project_task_skipped, self._on_project_task_skipped)
        self._bind(worker.project_task_failed, self._on_project_task_failed)

    def _bind(self, sig, slot) -> None:
        sig.connect(slot)
        self._connections.append((sig, slot))

    def detach(self) -> None:
        """Disconnect all signals from the shared worker cleanly."""
        if self._detached:
            return
        self._detached = True
        for sig, slot in self._connections:
            try:
                if shiboken6.isValid(self._worker):
                    sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._connections.clear()

    def close_proxy(self) -> None:
        """Alias for `detach()` when closing a project tab."""
        self.detach()

    def _on_sw_connection_changed(self, ok: bool, msg: str) -> None:
        if not self._detached:
            _safe_emit(self, self.sw_connection_changed, ok, msg)

    def _on_sw_pool_status_changed(self, ready: int, target: int, fallback: bool) -> None:
        if not self._detached:
            _safe_emit(self, self.sw_pool_status_changed, ready, target, fallback)

    def _on_project_task_started(self, project_id: str, tid: str) -> None:
        if not self._detached and project_id == self.project_id:
            _safe_emit(self, self.task_started, tid)

    def _on_project_task_log(self, project_id: str, tid: str, message: str) -> None:
        if not self._detached and project_id == self.project_id:
            _safe_emit(self, self.task_log, tid, message)

    def _on_project_task_usage(self, project_id: str, tid: str, usage: object) -> None:
        if not self._detached and project_id == self.project_id:
            _safe_emit(self, self.task_usage, tid, usage)

    def _on_project_task_finished(
        self,
        project_id: str,
        tid: str,
        out: object,
        final_script: str,
    ) -> None:
        if not self._detached and project_id == self.project_id:
            _safe_emit(self, self.task_finished, tid, out, final_script)

    def _on_project_task_skipped(self, project_id: str, tid: str, reason: str) -> None:
        if not self._detached and project_id == self.project_id:
            _safe_emit(self, self.task_skipped, tid, reason)

    def _on_project_task_failed(self, project_id: str, tid: str, error: str) -> None:
        if not self._detached and project_id == self.project_id:
            _safe_emit(self, self.task_failed, tid, error)

    def start(self) -> None:
        if not self._worker.isRunning():
            self._worker.start()

    def isRunning(self) -> bool:
        return bool(self._worker.isRunning())

    def quit(self) -> None:
        # Shared worker lifecycle is owned by MultiProjectShellWindow.
        return None

    def wait(self, _timeout_ms: int = -1) -> bool:
        return True

    def shutdown(self, _timeout_ms: int = 6000) -> bool:
        self.cancel_project()
        self.detach()
        return True

    def update_config(self, cfg: AppConfig) -> None:
        self._last_cfg: Optional[AppConfig] = dataclasses.replace(cfg)
        self._worker.update_project_config(self.project_id, cfg)

    def enqueue_check_connection(self) -> bool:
        return self._worker.enqueue_check_connection()

    def enqueue_open_file(self, filepath: str) -> bool:
        return self._worker.enqueue_open_file(filepath)

    def enqueue_build(
        self,
        task: TaskRecord,
        *,
        high_priority: bool = False,
        repair_mode: str = "rebuild_3d",
        reannotate_only: bool = False,
        patch_payload: Optional[Dict[str, Any]] = None,
        project_id: str = "",
        cfg_snapshot: Optional[AppConfig] = None,
    ) -> bool:
        _ = project_id
        snap = cfg_snapshot if cfg_snapshot is not None else getattr(self, "_last_cfg", None)
        return self._worker.enqueue_build(
            task,
            high_priority=high_priority,
            repair_mode=repair_mode,
            reannotate_only=reannotate_only,
            patch_payload=patch_payload,
            project_id=self.project_id,
            cfg_snapshot=snap,
        )

    def cancel_project(self, project_id: Optional[str] = None) -> int:
        return self._worker.cancel_project(project_id if project_id is not None else self.project_id)

    def clear_pending_builds(self) -> int:
        return self.cancel_project()

    def cancel_all_builds(self) -> int:
        return self.cancel_project()

    def is_building(self) -> bool:
        return bool(self._worker.active_build_task_ids(self.project_id))

    def active_build_task_id(self) -> Optional[str]:
        return self._worker.active_build_task_id(self.project_id)

    def active_build_task_ids(self) -> Set[str]:
        return self._worker.active_build_task_ids(self.project_id)

    def pending_build_count(self) -> int:
        return self._worker.pending_build_count(self.project_id)

    def is_busy_with_builds(self) -> bool:
        return self._worker.is_busy_with_builds(self.project_id)

    def active_worker_count(self) -> int:
        return self._worker.active_worker_count()

    def ready_worker_count(self) -> int:
        return self._worker.ready_worker_count()

    def is_stopping(self) -> bool:
        return self._worker.is_stopping()

    def pause_builds(self) -> None:
        self._worker.pause_builds(self.project_id)

    def resume_builds(self) -> None:
        self._worker.resume_builds(self.project_id)

    def is_builds_paused(self) -> bool:
        return self._worker.is_builds_paused(self.project_id)

    def list_queue_snapshot(self) -> List[Dict[str, Any]]:
        return self._worker.list_queue_snapshot(self.project_id)

    def promote_pending_build(self, task_id: str) -> bool:
        return self._worker.promote_pending_build(task_id, self.project_id)

    def move_pending_build(self, task_id: str, delta: int) -> bool:
        return self._worker.move_pending_build(task_id, delta, self.project_id)

    def remove_pending_build(self, task_id: str) -> bool:
        return self._worker.remove_pending_build(task_id, self.project_id)

    def clear_pending_builds_only(self) -> List[str]:
        return self._worker.clear_pending_builds_only(self.project_id)

    def reorder_pending_builds(self, ordered_task_ids: Sequence[str]) -> int:
        return self._worker.reorder_pending_builds(ordered_task_ids, self.project_id)

