"""Zero-Qt Headless SolidWorks CAD runner & SaaS worker CLI.

Strictly independent of PySide6 so it can execute inside Windows Server / SaaS worker
processes, CI pipelines, or subprocess queues without initializing any Qt GUI stack.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import inspect
import json
import os
from pathlib import Path
import sys
import time
import traceback
import uuid
from typing import Callable, Dict, List, Literal, Optional, Sequence, Tuple

from pydantic import BaseModel, Field

from .cad_ingest import RASTER_EXTS, extract_bom_fallback_from_title_attrs, ingest_source_file
from .config import AppConfig, atomic_write_text
from .excel_tracker import (
    guess_drawing_no_from_filename,
    is_placeholder_drawing_no,
    resolve_best_drawing_no,
)
from .physics_validator import (
    is_better_or_equal_spec_candidate,
    needs_qa_repair,
    needs_spec_self_check_retry,
    validate_blueprint_spec,
)
from .schemas import (
    BlueprintSpec,
    QAReport,
    TokenUsageStats,
    format_non_part_skip_reason,
    is_non_part_spec,
)
from .sw_engine import BuildOutput, CustomScriptExecutionError, SolidWorksEngine, sanitize_filename
from .version import APP_VERSION


def _filter_supported_kwargs(fn: object, optional_kwargs: Dict[str, object]) -> Dict[str, object]:
    """Return only optional kwargs accepted by callable `fn` (preserves compatibility with fake/legacy agents)."""
    if not optional_kwargs:
        return {}
    try:
        sig_params = inspect.signature(fn).parameters  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {}
    has_vkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
    if has_vkw:
        return dict(optional_kwargs)
    return {k: v for k, v in optional_kwargs.items() if k in sig_params}


# ----------------------------------------------------------------------
# Pydantic v2 SaaS Contract Models
# ----------------------------------------------------------------------
class HeadlessJobRequest(BaseModel):
    """Structured input contract for headless SolidWorks worker jobs."""

    job_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:12])
    mode: Literal["build_from_spec", "batch_specs", "full_pipeline", "health_check"] = "build_from_spec"
    input_files: List[str] = Field(default_factory=list)
    spec_inline: Optional[BlueprintSpec] = None
    custom_script: str = ""
    source_dxf_path: str = ""
    output_dir: Optional[str] = None
    export_sldprt: Optional[bool] = None
    export_step: Optional[bool] = None
    export_slddrw: Optional[bool] = None
    export_pdf: Optional[bool] = None
    export_dwg: Optional[bool] = None
    run_qa: bool = False
    spec_self_check_retries: Optional[int] = None
    qa_repair_rounds: Optional[int] = None
    qa_pass_score_threshold: Optional[int] = None
    sw_headless_mode: bool = True
    sw_launch_policy: Optional[Literal["attach_or_spawn", "spawn_dedicated"]] = None
    sw_hide_documents: Optional[bool] = None
    sw_suppress_dialogs: Optional[bool] = None
    sw_export_previews_in_headless: Optional[bool] = None
    sw_close_on_exit: Optional[bool] = None


class HeadlessTaskArtifacts(BaseModel):
    """Output file paths produced for a single CAD build task."""

    sldprt: str = ""
    step: str = ""
    slddrw: str = ""
    pdf: str = ""
    dwg: str = ""
    preview_3d: str = ""
    preview_drw: str = ""
    spec_json: str = ""


class HeadlessTaskResult(BaseModel):
    """Execution result for one part/drawing item inside a headless job."""

    task_id: str
    source: str = ""
    drawing_number: str = ""
    part_name: str = ""
    status: Literal["ok", "skipped", "failed"]
    elapsed_sec: float = 0.0
    calculated_mass_kg: float = 0.0
    artifacts: HeadlessTaskArtifacts = Field(default_factory=HeadlessTaskArtifacts)
    features: List[str] = Field(default_factory=list)
    qa_passed: Optional[bool] = None
    qa_score: Optional[int] = None
    qa_repair_rounds_used: int = 0
    qa_summary: str = ""
    token_usage: Optional[TokenUsageStats] = None
    error: str = ""
    logs: List[str] = Field(default_factory=list)


class HeadlessJobResponse(BaseModel):
    """Structured JSON response contract for headless SaaS worker jobs."""

    schema_version: str = "1.0"
    job_id: str
    mode: str
    status: Literal["ok", "partial", "failed"]
    sw_connected: bool = False
    sw_version: str = ""
    sw_headless: bool = True
    started_at: str
    finished_at: str
    elapsed_sec: float = 0.0
    total: int = 0
    succeeded: int = 0
    skipped: int = 0
    failed: int = 0
    total_tokens: int = 0
    results: List[HeadlessTaskResult] = Field(default_factory=list)
    error: str = ""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_shutdown_engine(engine: object) -> None:
    shutdown_fn = getattr(engine, "shutdown", None)
    if callable(shutdown_fn):
        shutdown_fn()


def _persist_spec_json(spec: BlueprintSpec, output_dir: str, task_id: str) -> str:
    cleaned_dir = (output_dir or "").strip()
    if not cleaned_dir:
        return ""
    spec_dir = Path(cleaned_dir) / "_specs"
    spec_dir.mkdir(parents=True, exist_ok=True)
    raw_stem = "_".join(p for p in ((spec.drawing_number or "").strip(), (spec.part_name or "").strip()) if p)
    stem = sanitize_filename(raw_stem) if raw_stem else task_id
    target = spec_dir / f"{stem}_spec.json"
    atomic_write_text(target, spec.model_dump_json(indent=2), encoding="utf-8")
    return str(target)


def _load_spec_from_file(path: Path) -> Tuple[BlueprintSpec, str, str]:
    """Load a BlueprintSpec from raw spec JSON or an envelope dict with {'spec': ...}."""
    if not path.is_file():
        raise FileNotFoundError(f"规格 JSON 文件不存在: {path}")
    raw_text = path.read_text(encoding="utf-8")
    data = json.loads(raw_text)
    if isinstance(data, dict) and "spec" in data and isinstance(data["spec"], dict):
        spec = BlueprintSpec.model_validate(data["spec"])
        script = str(data.get("custom_script") or "")
        dxf = str(data.get("source_dxf_path") or "")
        return spec, script, dxf
    return BlueprintSpec.model_validate(data), "", ""


def _aggregate_status(
    results: Sequence[HeadlessTaskResult],
) -> Tuple[int, int, int, int, Literal["ok", "partial", "failed"]]:
    total = len(results)
    succeeded = sum(1 for r in results if r.status == "ok")
    skipped = sum(1 for r in results if r.status == "skipped")
    failed = total - succeeded - skipped
    if total > 0 and failed == 0:
        return total, succeeded, skipped, failed, "ok"
    if failed > 0 and (succeeded + skipped) > 0:
        return total, succeeded, skipped, failed, "partial"
    return total, succeeded, skipped, failed, "failed"


class HeadlessCADRunner:
    """Orchestrates zero-Qt SolidWorks headless jobs for CLI and future SaaS workers."""

    def __init__(
        self,
        base_cfg: Optional[AppConfig] = None,
        engine_factory: Optional[Callable[[AppConfig], SolidWorksEngine]] = None,
        agent_factory: Optional[Callable[[AppConfig], object]] = None,
    ) -> None:
        self.base_cfg = base_cfg if base_cfg is not None else AppConfig.load()
        self._engine_factory = engine_factory or SolidWorksEngine
        self._agent_factory = agent_factory or self._default_agent_factory

    @staticmethod
    def _default_agent_factory(cfg: AppConfig) -> object:
        if cfg.ai_engine == "antigravity_bridge":
            raise ValueError(
                "无头模式不支持交互式 'antigravity_bridge' 桥接引擎，"
                "请改用 'antigravity_cli'、'gemini_api'、'openai_api' 或 'codex_cli'。"
            )
        if cfg.ai_engine == "antigravity_cli":
            from .antigravity_agent import AntigravityCLIAgent

            return AntigravityCLIAgent(cfg)
        if cfg.ai_engine == "openai_api":
            from .openai_agent import OpenAICompatibleAgent

            return OpenAICompatibleAgent(cfg)
        if cfg.ai_engine == "codex_cli":
            from .openai_agent import CodexCLIAgent

            return CodexCLIAgent(cfg)
        from .gemini_agent import GeminiBlueprintAgent

        return GeminiBlueprintAgent(cfg)

    def _build_job_config(self, request: HeadlessJobRequest) -> AppConfig:
        """Clone base_cfg without mutating it and overlay explicit per-job overrides."""
        updates: dict = {"sw_headless_mode": bool(request.sw_headless_mode)}
        if request.output_dir is not None:
            cleaned_out = request.output_dir.strip()
            if cleaned_out:
                updates["output_dir"] = cleaned_out
                updates["parts_output_dir"] = ""
                updates["drawings_output_dir"] = ""

        override_fields = (
            "export_sldprt",
            "export_step",
            "export_slddrw",
            "export_pdf",
            "export_dwg",
            "sw_launch_policy",
            "sw_hide_documents",
            "sw_suppress_dialogs",
            "sw_export_previews_in_headless",
            "sw_close_on_exit",
        )
        for field_name in override_fields:
            val = getattr(request, field_name)
            if val is not None:
                updates[field_name] = val

        if request.spec_self_check_retries is not None:
            updates["auto_spec_self_check_retries"] = request.spec_self_check_retries
        if request.qa_repair_rounds is not None:
            updates["auto_qa_repair_rounds"] = request.qa_repair_rounds
        if request.qa_pass_score_threshold is not None:
            updates["qa_pass_score_threshold"] = request.qa_pass_score_threshold
        return replace(self.base_cfg, **updates)

    def run_job(
        self,
        request: HeadlessJobRequest,
        progress_cb: Optional[Callable[[str], None]] = None,
    ) -> HeadlessJobResponse:
        started_at = _utc_now_iso()
        t0 = time.monotonic()
        job_cfg = self._build_job_config(request)

        def emit(msg: str) -> None:
            if progress_cb is not None:
                progress_cb(msg)

        if request.mode == "health_check":
            return self._run_health_check(request, job_cfg, started_at, t0, emit)
        if request.mode in ("build_from_spec", "batch_specs"):
            return self._run_spec_batch(request, job_cfg, started_at, t0, emit)
        if request.mode == "full_pipeline":
            return self._run_full_pipeline(request, job_cfg, started_at, t0, emit)

        finished_at = _utc_now_iso()
        return HeadlessJobResponse(
            job_id=request.job_id,
            mode=request.mode,
            status="failed",
            sw_connected=False,
            sw_headless=bool(job_cfg.sw_headless_mode),
            started_at=started_at,
            finished_at=finished_at,
            elapsed_sec=round(time.monotonic() - t0, 3),
            error=f"不支持的运行模式: {request.mode}",
        )

    def _run_health_check(
        self,
        request: HeadlessJobRequest,
        job_cfg: AppConfig,
        started_at: str,
        t0: float,
        emit: Callable[[str], None],
    ) -> HeadlessJobResponse:
        engine = None
        sw_connected = False
        sw_version = ""
        conn_msg = ""
        logs: List[str] = []

        try:
            engine = self._engine_factory(job_cfg)
            emit("正在检测 SolidWorks 无头连接...")
            sw_connected, conn_msg = engine.connect()
            sw_version = str(getattr(engine, "connected_version", "") or "")
            logs.append(conn_msg)
            emit(conn_msg)

            resolve_fn = getattr(engine, "_resolve_template", None)
            for role, tpl_path in (
                ("part", job_cfg.part_template),
                ("a3", job_cfg.drawing_a3_template),
                ("a4", job_cfg.drawing_a4_template),
            ):
                if callable(resolve_fn):
                    try:
                        resolved = resolve_fn(tpl_path, role, logs=logs)
                        logs.append(f"模板[{role}] OK: {resolved}")
                    except Exception as exc:
                        logs.append(f"模板[{role}] 缺失: {exc}")
                elif tpl_path and os.path.isfile(tpl_path):
                    logs.append(f"模板[{role}] OK: {tpl_path}")
                else:
                    logs.append(f"模板[{role}] 缺失: {tpl_path or '(未配置)'}")
        except Exception as exc:
            sw_connected = False
            conn_msg = f"SolidWorks 健康检查异常: {exc}"
            logs.append(conn_msg)
        finally:
            if engine is not None:
                _safe_shutdown_engine(engine)

        elapsed = round(time.monotonic() - t0, 3)
        task_res = HeadlessTaskResult(
            task_id="health_check",
            source="solidworks",
            status="ok" if sw_connected else "failed",
            elapsed_sec=elapsed,
            error="" if sw_connected else conn_msg,
            logs=logs,
        )
        return HeadlessJobResponse(
            job_id=request.job_id,
            mode=request.mode,
            status="ok" if sw_connected else "failed",
            sw_connected=sw_connected,
            sw_version=sw_version,
            sw_headless=bool(job_cfg.sw_headless_mode),
            started_at=started_at,
            finished_at=_utc_now_iso(),
            elapsed_sec=elapsed,
            total=1,
            succeeded=1 if sw_connected else 0,
            failed=0 if sw_connected else 1,
            results=[task_res],
            error="" if sw_connected else conn_msg,
        )

    def _run_spec_batch(
        self,
        request: HeadlessJobRequest,
        job_cfg: AppConfig,
        started_at: str,
        t0: float,
        emit: Callable[[str], None],
    ) -> HeadlessJobResponse:
        # Prepare work queue: (task_id, source, spec_or_none, load_err, custom_script, source_dxf_path)
        work_items: List[Tuple[str, str, Optional[BlueprintSpec], str, str, str]] = []
        idx = 1

        if request.spec_inline is not None:
            work_items.append(
                (
                    f"spec_{idx:03d}",
                    "<inline>",
                    request.spec_inline,
                    "",
                    request.custom_script,
                    request.source_dxf_path,
                )
            )
            idx += 1

        expanded_paths: List[Path] = []
        for raw_in in request.input_files:
            p = Path(raw_in)
            if p.is_dir():
                dir_jsons = sorted(p.glob("*.json"), key=lambda x: x.name.lower())
                if not dir_jsons:
                    work_items.append(
                        (
                            f"spec_{idx:03d}",
                            str(p),
                            None,
                            f"目录中未找到任何 .json 规格文件: {p}",
                            "",
                            "",
                        )
                    )
                    idx += 1
                else:
                    expanded_paths.extend(dir_jsons)
            else:
                expanded_paths.append(p)

        for spec_path in expanded_paths:
            tid = f"spec_{idx:03d}"
            idx += 1
            try:
                spec, file_script, file_dxf = _load_spec_from_file(spec_path)
                work_items.append(
                    (
                        tid,
                        str(spec_path),
                        spec,
                        "",
                        file_script or request.custom_script,
                        file_dxf or request.source_dxf_path,
                    )
                )
            except Exception as exc:
                work_items.append((tid, str(spec_path), None, f"规格 JSON 解析失败: {exc}", "", ""))

        if not work_items:
            return HeadlessJobResponse(
                job_id=request.job_id,
                mode=request.mode,
                status="failed",
                sw_connected=False,
                sw_headless=bool(job_cfg.sw_headless_mode),
                started_at=started_at,
                finished_at=_utc_now_iso(),
                elapsed_sec=round(time.monotonic() - t0, 3),
                error="未提供任何规格 JSON 文件或 spec_inline。",
            )

        results: List[HeadlessTaskResult] = []
        has_valid_spec = any(item[2] is not None for item in work_items)
        if not has_valid_spec:
            for tid, src, _spec, load_err, _scr, _dxf in work_items:
                results.append(HeadlessTaskResult(task_id=tid, source=src, status="failed", error=load_err))
            total, succeeded, skipped, failed, status = _aggregate_status(results)
            return HeadlessJobResponse(
                job_id=request.job_id,
                mode=request.mode,
                status=status,
                sw_connected=False,
                sw_headless=bool(job_cfg.sw_headless_mode),
                started_at=started_at,
                finished_at=_utc_now_iso(),
                elapsed_sec=round(time.monotonic() - t0, 3),
                total=total,
                succeeded=succeeded,
                skipped=skipped,
                failed=failed,
                results=results,
                error="所有输入规格 JSON 均校验失败。",
            )

        has_buildable_spec = any(
            item[2] is not None and not is_non_part_spec(item[2]) for item in work_items
        )
        if not has_buildable_spec:
            for tid, src, spec, load_err, _scr, _dxf in work_items:
                if spec is None:
                    results.append(HeadlessTaskResult(task_id=tid, source=src, status="failed", error=load_err))
                    continue
                reason = format_non_part_skip_reason(spec)
                spec_json_path = _persist_spec_json(spec, job_cfg.output_dir, tid)
                emit(f"[{spec.drawing_number}] 已跳过非零件图: {reason}")
                results.append(
                    HeadlessTaskResult(
                        task_id=tid,
                        source=src,
                        drawing_number=spec.drawing_number,
                        part_name=spec.part_name,
                        status="skipped",
                        artifacts=HeadlessTaskArtifacts(spec_json=spec_json_path),
                        error=reason,
                        logs=[f"已跳过非零件图: {reason}"],
                    )
                )
            total, succeeded, skipped, failed, status = _aggregate_status(results)
            return HeadlessJobResponse(
                job_id=request.job_id,
                mode=request.mode,
                status=status,
                sw_connected=False,
                sw_headless=bool(job_cfg.sw_headless_mode),
                started_at=started_at,
                finished_at=_utc_now_iso(),
                elapsed_sec=round(time.monotonic() - t0, 3),
                total=total,
                succeeded=succeeded,
                skipped=skipped,
                failed=failed,
                results=results,
            )

        engine = None
        sw_connected = False
        sw_version = ""
        top_error = ""

        try:
            try:
                engine = self._engine_factory(job_cfg)
                ok, conn_msg = engine.connect()
                sw_connected = bool(ok)
                sw_version = str(getattr(engine, "connected_version", "") or "")
            except Exception as exc:
                sw_connected = False
                conn_msg = f"SolidWorks 连接异常: {exc}"
            emit(conn_msg)
            if not sw_connected:
                top_error = conn_msg
                for tid, src, spec, load_err, _scr, _dxf in work_items:
                    results.append(
                        HeadlessTaskResult(
                            task_id=tid,
                            source=src,
                            drawing_number=spec.drawing_number if spec else "",
                            part_name=spec.part_name if spec else "",
                            status="failed",
                            error=load_err or conn_msg,
                        )
                    )
            else:
                for tid, src, spec, load_err, script, dxf_path in work_items:
                    if spec is None:
                        results.append(HeadlessTaskResult(task_id=tid, source=src, status="failed", error=load_err))
                        continue
                    item_t0 = time.monotonic()
                    item_logs: List[str] = []
                    if is_non_part_spec(spec):
                        reason = format_non_part_skip_reason(spec)
                        spec_json_path = _persist_spec_json(spec, job_cfg.output_dir, tid)
                        item_logs.append(f"已跳过非零件图: {reason}")
                        emit(f"[{spec.drawing_number}] 已跳过非零件图: {reason}")
                        results.append(
                            HeadlessTaskResult(
                                task_id=tid,
                                source=src,
                                drawing_number=spec.drawing_number,
                                part_name=spec.part_name,
                                status="skipped",
                                elapsed_sec=round(time.monotonic() - item_t0, 3),
                                artifacts=HeadlessTaskArtifacts(spec_json=spec_json_path),
                                error=reason,
                                logs=item_logs,
                            )
                        )
                        continue
                    try:
                        emit(f"[{spec.drawing_number}] 开始无头构建 ({spec.category})...")
                        out: BuildOutput = engine.build_part_and_drawing(
                            spec,
                            custom_script=script,
                            source_dxf_path=dxf_path,
                            log_cb=lambda m, _l=item_logs, _d=spec.drawing_number: (_l.append(m), emit(f"[{_d}] {m}")),
                        )
                        spec_json_path = _persist_spec_json(spec, job_cfg.output_dir, tid)
                        merged_logs = list(out.log_lines) if out.log_lines else item_logs
                        results.append(
                            HeadlessTaskResult(
                                task_id=tid,
                                source=src,
                                drawing_number=spec.drawing_number,
                                part_name=spec.part_name,
                                status="ok",
                                elapsed_sec=round(time.monotonic() - item_t0, 3),
                                calculated_mass_kg=float(out.calculated_mass_kg),
                                artifacts=HeadlessTaskArtifacts(
                                    sldprt=out.part_path,
                                    step=out.step_path,
                                    slddrw=out.drawing_path,
                                    pdf=out.pdf_path,
                                    dwg=out.dwg_path,
                                    preview_3d=out.preview_3d_path,
                                    preview_drw=out.preview_drw_path,
                                    spec_json=spec_json_path,
                                ),
                                features=list(out.features),
                                logs=merged_logs,
                            )
                        )
                    except Exception as exc:
                        err_msg = str(exc)
                        item_logs.append(f"构建失败: {err_msg}")
                        emit(f"[{spec.drawing_number}] 构建失败: {err_msg}")
                        results.append(
                            HeadlessTaskResult(
                                task_id=tid,
                                source=src,
                                drawing_number=spec.drawing_number,
                                part_name=spec.part_name,
                                status="failed",
                                elapsed_sec=round(time.monotonic() - item_t0, 3),
                                error=err_msg,
                                logs=item_logs,
                            )
                        )
        finally:
            if engine is not None:
                _safe_shutdown_engine(engine)

        total, succeeded, skipped, failed, status = _aggregate_status(results)
        return HeadlessJobResponse(
            job_id=request.job_id,
            mode=request.mode,
            status=status,
            sw_connected=sw_connected,
            sw_version=sw_version,
            sw_headless=bool(job_cfg.sw_headless_mode),
            started_at=started_at,
            finished_at=_utc_now_iso(),
            elapsed_sec=round(time.monotonic() - t0, 3),
            total=total,
            succeeded=succeeded,
            skipped=skipped,
            failed=failed,
            results=results,
            error=top_error,
        )

    def _run_full_pipeline(
        self,
        request: HeadlessJobRequest,
        job_cfg: AppConfig,
        started_at: str,
        t0: float,
        emit: Callable[[str], None],
    ) -> HeadlessJobResponse:
        if not request.input_files:
            return HeadlessJobResponse(
                job_id=request.job_id,
                mode=request.mode,
                status="failed",
                sw_connected=False,
                sw_headless=bool(job_cfg.sw_headless_mode),
                started_at=started_at,
                finished_at=_utc_now_iso(),
                elapsed_sec=round(time.monotonic() - t0, 3),
                error="full_pipeline 模式需要提供至少一个蓝图或 CAD 输入文件。",
            )

        try:
            agent = self._agent_factory(job_cfg)
        except Exception as exc:
            err_msg = f"识图智能体初始化失败: {exc}"
            emit(err_msg)
            failed_results = [
                HeadlessTaskResult(
                    task_id=f"pipe_{idx:03d}",
                    source=src_path,
                    status="failed",
                    error=err_msg,
                )
                for idx, src_path in enumerate(request.input_files, start=1)
            ]
            total, succeeded, skipped, failed, status = _aggregate_status(failed_results)
            return HeadlessJobResponse(
                job_id=request.job_id,
                mode=request.mode,
                status=status,
                sw_connected=False,
                sw_headless=bool(job_cfg.sw_headless_mode),
                started_at=started_at,
                finished_at=_utc_now_iso(),
                elapsed_sec=round(time.monotonic() - t0, 3),
                total=total,
                succeeded=succeeded,
                skipped=skipped,
                failed=failed,
                results=failed_results,
                error=err_msg,
            )

        engine = None
        sw_connected = False
        sw_version = ""
        top_error = ""
        results: List[HeadlessTaskResult] = []

        try:
            try:
                engine = self._engine_factory(job_cfg)
                ok, conn_msg = engine.connect()
                sw_connected = bool(ok)
                sw_version = str(getattr(engine, "connected_version", "") or "")
            except Exception as exc:
                sw_connected = False
                conn_msg = f"SolidWorks 连接异常: {exc}"
            emit(conn_msg)
            if not sw_connected:
                top_error = conn_msg
                for idx, src_path in enumerate(request.input_files, start=1):
                    results.append(
                        HeadlessTaskResult(
                            task_id=f"pipe_{idx:03d}",
                            source=src_path,
                            status="failed",
                            error=conn_msg,
                        )
                    )
            else:
                consume_fn = getattr(agent, "consume_usage", None)
                if not callable(consume_fn):
                    consume_fn = getattr(agent, "drain_usage", None)

                def _drain_agent_usage() -> Optional[TokenUsageStats]:
                    if not callable(consume_fn):
                        return None
                    try:
                        snap = consume_fn()
                    except Exception:
                        return None
                    if isinstance(snap, TokenUsageStats) and snap.has_usage():
                        return snap
                    return None

                def _make_skipped_result(
                    tid: str,
                    src_path: str,
                    spec: BlueprintSpec,
                    item_t0: float,
                    item_logs: List[str],
                ) -> HeadlessTaskResult:
                    reason = format_non_part_skip_reason(spec)
                    spec_json_path = _persist_spec_json(spec, job_cfg.output_dir, tid)
                    skip_msg = f"已跳过非零件图: {reason}"
                    item_logs.append(skip_msg)
                    emit(f"[{spec.drawing_number}] {skip_msg}")
                    return HeadlessTaskResult(
                        task_id=tid,
                        source=src_path,
                        drawing_number=spec.drawing_number,
                        part_name=spec.part_name,
                        status="skipped",
                        elapsed_sec=round(time.monotonic() - item_t0, 3),
                        artifacts=HeadlessTaskArtifacts(spec_json=spec_json_path),
                        token_usage=_drain_agent_usage(),
                        error=reason,
                        logs=item_logs,
                    )

                for idx, src_path in enumerate(request.input_files, start=1):
                    tid = f"pipe_{idx:03d}"
                    item_t0 = time.monotonic()
                    item_logs: List[str] = []
                    spec: Optional[BlueprintSpec] = None
                    _drain_agent_usage()
                    try:
                        if not os.path.isfile(src_path):
                            raise FileNotFoundError(f"输入蓝图/CAD 文件不存在: {src_path}")

                        ext = Path(src_path).suffix.lower()
                        part_crop_path = ""
                        tb_fb = {}
                        if ext in RASTER_EXTS:
                            render_png = os.path.abspath(src_path)
                            dxf_path = request.source_dxf_path
                            vector_summary = ""
                        else:
                            emit(f"[{Path(src_path).name}] 正在解析 CAD/文档格式 ({ext.upper()})...")
                            ing = ingest_source_file(src_path, job_cfg.output_dir)
                            render_png = ing.render_png_path
                            dxf_path = ing.dxf_path or request.source_dxf_path
                            vector_summary = ing.vector_summary
                            part_crop_path = getattr(ing, "part_crop_png_path", "") or ""
                            tb_fb = extract_bom_fallback_from_title_attrs(
                                getattr(ing, "title_block_attrs", {}) or {}
                            )

                        bom_hint = dict(tb_fb)
                        tb_dno = (bom_hint.get("drawing_number") or "").strip()
                        guessed_dno = guess_drawing_no_from_filename(src_path) if src_path else ""
                        fallback_dno = (
                            tb_dno
                            if (tb_dno and not is_placeholder_drawing_no(tb_dno))
                            else (guessed_dno if (guessed_dno and not is_placeholder_drawing_no(guessed_dno)) else "")
                        )
                        if fallback_dno and not tb_dno:
                            bom_hint["drawing_number"] = fallback_dno
                        if vector_summary:
                            bom_hint["vector_summary"] = vector_summary
                        if dxf_path:
                            bom_hint["dxf_path"] = dxf_path
                        if part_crop_path:
                            bom_hint["part_crop_path"] = part_crop_path

                        emit(f"[{Path(src_path).name}] 正在执行 AI 识图...")
                        spec, applied_rot = agent.analyze_blueprint(
                            render_png,
                            current_rotation_deg=0,
                            bom_hint=bom_hint or None,
                            auto_retry_upright=True,
                            progress_cb=lambda m, _l=item_logs: (_l.append(m), emit(m)),
                        )
                        best_dno = resolve_best_drawing_no(spec.drawing_number, fallback_dno, src_path, render_png)
                        if best_dno and best_dno != spec.drawing_number:
                            spec = spec.model_copy(update={"drawing_number": best_dno})
                        val = validate_blueprint_spec(spec)
                        for warn in val.warnings:
                            item_logs.append(f"[物理校验警告] {warn}")

                        if is_non_part_spec(spec):
                            results.append(_make_skipped_result(tid, src_path, spec, item_t0, item_logs))
                            continue

                        # Stage 1: Physics / Completeness Spec Self-Check Loop
                        max_self_checks = max(0, int(job_cfg.auto_spec_self_check_retries))
                        for sc_round in range(1, max_self_checks + 1):
                            need_sc, sc_reasons = needs_spec_self_check_retry(spec, val)
                            if not need_sc:
                                break
                            reason_text = "\n".join(f"- {r}" for r in sc_reasons)
                            msg_sc = (
                                f"[{spec.drawing_number}] 阶段1识图自检触发第 {sc_round}/{max_self_checks} 轮重读："
                                + "；".join(sc_reasons)
                            )
                            item_logs.append(msg_sc)
                            emit(msg_sc)
                            try:
                                sc_kw = _filter_supported_kwargs(
                                    agent.analyze_blueprint,
                                    {"repair_feedback": reason_text, "previous_spec": spec},
                                )
                                cand_spec, _cand_rot = agent.analyze_blueprint(
                                    render_png,
                                    current_rotation_deg=applied_rot,
                                    bom_hint=bom_hint or None,
                                    auto_retry_upright=False,
                                    progress_cb=lambda m, _l=item_logs: (_l.append(m), emit(m)),
                                    **sc_kw,
                                )
                                cand_best_dno = resolve_best_drawing_no(
                                    cand_spec.drawing_number, fallback_dno, src_path, render_png
                                )
                                if cand_best_dno and cand_best_dno != cand_spec.drawing_number:
                                    cand_spec = cand_spec.model_copy(update={"drawing_number": cand_best_dno})
                                cand_val = validate_blueprint_spec(cand_spec)
                                if is_better_or_equal_spec_candidate(cand_spec, cand_val, spec, val):
                                    spec = cand_spec
                                    val = cand_val
                                    msg_acc = (
                                        f"[{spec.drawing_number}] 阶段1自检第 {sc_round} 轮已采纳修正规格"
                                        f"（警告 {len(val.warnings)} 条，置信度 {spec.confidence:.2f}）。"
                                    )
                                    item_logs.append(msg_acc)
                                    emit(msg_acc)
                                    if is_non_part_spec(spec):
                                        break
                                else:
                                    msg_rej = (
                                        f"[{spec.drawing_number}] 阶段1自检第 {sc_round} 轮候选规格未优于原结果，保留原规格。"
                                    )
                                    item_logs.append(msg_rej)
                                    emit(msg_rej)
                            except Exception as sc_exc:
                                msg_sc_err = (
                                    f"[{spec.drawing_number}] 阶段1自检第 {sc_round} 轮重读失败（保留原规格）: {sc_exc}"
                                )
                                item_logs.append(msg_sc_err)
                                emit(msg_sc_err)
                                break

                        if is_non_part_spec(spec):
                            results.append(_make_skipped_result(tid, src_path, spec, item_t0, item_logs))
                            continue

                        def _gen_script_kw() -> dict:
                            if not part_crop_path:
                                return {}
                            return _filter_supported_kwargs(
                                agent.generate_custom_sw_script,
                                {"part_crop_path": part_crop_path},
                            )

                        # Stage 2: Build + CustomScriptExecutionError Self-Repair Helper
                        def _build_with_stage2_repair(
                            cur_spec: BlueprintSpec,
                            cur_script: str,
                        ) -> Tuple[BuildOutput, str]:
                            retries = (
                                max(0, int(job_cfg.auto_repair_script_retries))
                                if cur_spec.category == "custom_script"
                                else 0
                            )
                            built_out: Optional[BuildOutput] = None
                            active_script = cur_script
                            for attempt in range(retries + 1):
                                try:
                                    built_out = engine.build_part_and_drawing(
                                        cur_spec,
                                        custom_script=active_script,
                                        source_dxf_path=dxf_path,
                                        log_cb=lambda m, _l=item_logs, _d=cur_spec.drawing_number: (
                                            _l.append(m),
                                            emit(f"[{_d}] {m}"),
                                        ),
                                    )
                                    break
                                except Exception as build_exc:
                                    if (
                                        cur_spec.category == "custom_script"
                                        and isinstance(build_exc, CustomScriptExecutionError)
                                        and attempt < retries
                                    ):
                                        last_err = f"{build_exc}\n{traceback.format_exc(limit=4)}"
                                        msg_rep = f"自定义脚本第 {attempt + 1} 次构建失败，正在自动修复: {build_exc}"
                                        item_logs.append(msg_rep)
                                        emit(f"[{cur_spec.drawing_number}] {msg_rep}")
                                        fixed = agent.generate_custom_sw_script(
                                            cur_spec,
                                            image_path=render_png,
                                            rotation_deg=applied_rot,
                                            previous_error=last_err,
                                            previous_code=active_script,
                                            source_dxf_path=dxf_path,
                                            vector_summary=vector_summary,
                                            progress_cb=lambda m, _l=item_logs: (_l.append(m), emit(m)),
                                            **_gen_script_kw(),
                                        )
                                        active_script = fixed.python_code
                                    else:
                                        raise
                            assert built_out is not None
                            return built_out, active_script

                        script = request.custom_script or ""
                        if spec.category == "custom_script" and not script.strip():
                            emit(f"[{spec.drawing_number}] 正在生成异形件 SolidWorks 脚本...")
                            gen = agent.generate_custom_sw_script(
                                spec,
                                image_path=render_png,
                                rotation_deg=applied_rot,
                                source_dxf_path=dxf_path,
                                vector_summary=vector_summary,
                                progress_cb=lambda m, _l=item_logs: (_l.append(m), emit(m)),
                                **_gen_script_kw(),
                            )
                            script = gen.python_code

                        out, script = _build_with_stage2_repair(spec, script)
                        spec_json_path = _persist_spec_json(spec, job_cfg.output_dir, tid)

                        # Stage 3: Visual QA + Closed-Loop Self-Correction
                        qa_passed: Optional[bool] = None
                        qa_score: Optional[int] = None
                        qa_summary = ""
                        qa_repair_rounds_used = 0

                        def _has_qa_preview(build_out: BuildOutput) -> bool:
                            return (
                                (bool(build_out.preview_drw_path) and os.path.isfile(build_out.preview_drw_path))
                                or (bool(build_out.preview_3d_path) and os.path.isfile(build_out.preview_3d_path))
                            )

                        def _run_qa(cur_spec: BlueprintSpec, build_out: BuildOutput) -> QAReport:
                            qa_extra = _filter_supported_kwargs(
                                agent.qa_compare_drawing,
                                {
                                    "generated_3d_png_path": build_out.preview_3d_path,
                                    "part_crop_path": part_crop_path,
                                },
                            )
                            return agent.qa_compare_drawing(
                                orig_image_path=render_png,
                                orig_rotation_deg=applied_rot,
                                generated_drw_png_path=build_out.preview_drw_path,
                                spec=cur_spec,
                                progress_cb=lambda m, _l=item_logs: (_l.append(m), emit(m)),
                                **qa_extra,
                            )

                        if request.run_qa:
                            if _has_qa_preview(out):
                                emit(f"[{spec.drawing_number}] 正在执行视觉 QA 复核...")
                                qa_report: QAReport = _run_qa(spec, out)
                                qa_passed = bool(qa_report.passed)
                                qa_score = int(qa_report.score)
                                qa_summary = str(qa_report.summary or "")
                                item_logs.append(
                                    f"视觉 QA 完成: passed={qa_passed}, score={qa_score} ({qa_report.summary})"
                                )

                                max_qa_rounds = max(0, int(job_cfg.auto_qa_repair_rounds))
                                pass_threshold = int(job_cfg.qa_pass_score_threshold)
                                for qa_round in range(1, max_qa_rounds + 1):
                                    need_qa_fix, qa_feedback = needs_qa_repair(qa_report, pass_threshold)
                                    if not need_qa_fix:
                                        break
                                    prev_score = int(qa_report.score)
                                    msg_qa_start = (
                                        f"[{spec.drawing_number}] 视觉 QA 第 {qa_round}/{max_qa_rounds} 轮闭环纠错"
                                        f"（当前 {prev_score} 分）：{qa_feedback}"
                                    )
                                    item_logs.append(msg_qa_start)
                                    emit(msg_qa_start)
                                    # Phase 1: Repair spec/script & rebuild in SolidWorks
                                    try:
                                        an_extra = _filter_supported_kwargs(
                                            agent.analyze_blueprint,
                                            {"repair_feedback": qa_feedback, "previous_spec": spec},
                                        )
                                        cand_spec, _cand_rot = agent.analyze_blueprint(
                                            render_png,
                                            current_rotation_deg=applied_rot,
                                            bom_hint=bom_hint or None,
                                            auto_retry_upright=False,
                                            progress_cb=lambda m, _l=item_logs: (_l.append(m), emit(m)),
                                            **an_extra,
                                        )
                                        cand_best_dno = resolve_best_drawing_no(
                                            cand_spec.drawing_number, fallback_dno, src_path, render_png
                                        )
                                        if cand_best_dno and cand_best_dno != cand_spec.drawing_number:
                                            cand_spec = cand_spec.model_copy(update={"drawing_number": cand_best_dno})
                                        if is_non_part_spec(cand_spec):
                                            msg_np = (
                                                f"[{spec.drawing_number}] 视觉 QA 第 {qa_round} 轮将图纸重分类为非零件图"
                                                "（保留上一轮有效构建产物与 QA 报告）。"
                                            )
                                            item_logs.append(msg_np)
                                            emit(msg_np)
                                            break
                                        if cand_spec.category == "custom_script":
                                            emit(f"[{cand_spec.drawing_number}] 正在根据视觉 QA 反馈重新生成异形件 SW 脚本...")
                                            cand_gen = agent.generate_custom_sw_script(
                                                cand_spec,
                                                image_path=render_png,
                                                rotation_deg=applied_rot,
                                                previous_error=qa_feedback,
                                                previous_code=script,
                                                source_dxf_path=dxf_path,
                                                vector_summary=vector_summary,
                                                progress_cb=lambda m, _l=item_logs: (_l.append(m), emit(m)),
                                                **_gen_script_kw(),
                                            )
                                            cand_script = cand_gen.python_code
                                        else:
                                            cand_script = ""

                                        cand_out, cand_script = _build_with_stage2_repair(cand_spec, cand_script)
                                    except Exception as qa_rep_exc:
                                        msg_err = (
                                            f"[{spec.drawing_number}] 视觉 QA 第 {qa_round} 轮自动纠错失败"
                                            f"（保留上一轮有效构建产物与 QA 报告）: {qa_rep_exc}"
                                        )
                                        item_logs.append(msg_err)
                                        emit(msg_err)
                                        break

                                    # Phase 2: Commit rebuilt artifacts & run post-rebuild verification QA
                                    spec = cand_spec
                                    script = cand_script
                                    out = cand_out
                                    spec_json_path = _persist_spec_json(spec, job_cfg.output_dir, tid)
                                    qa_repair_rounds_used += 1

                                    if not _has_qa_preview(out):
                                        qa_passed = None
                                        qa_score = None
                                        qa_summary = f"第 {qa_round} 轮重建成功但复核 QA 未完成: 缺少工程图与 3D 预览图"
                                        msg_no_prev = (
                                            f"[{spec.drawing_number}] 视觉 QA 第 {qa_round} 轮重建成功（已保留新构建产物），"
                                            "但缺少预览图导致复核 QA 跳过（已清除上一轮旧 QA 评分）。"
                                        )
                                        item_logs.append(msg_no_prev)
                                        emit(msg_no_prev)
                                        break

                                    try:
                                        qa_report = _run_qa(spec, out)
                                    except Exception as re_qa_exc:
                                        qa_passed = None
                                        qa_score = None
                                        qa_summary = f"第 {qa_round} 轮重建成功但复核 QA 未完成: {re_qa_exc}"
                                        msg_re_qa_err = (
                                            f"[{spec.drawing_number}] 视觉 QA 第 {qa_round} 轮重建成功（已保留新构建产物），"
                                            f"但复核 QA 执行失败（已清除上一轮旧 QA 评分）: {re_qa_exc}"
                                        )
                                        item_logs.append(msg_re_qa_err)
                                        emit(msg_re_qa_err)
                                        break

                                    qa_passed = bool(qa_report.passed)
                                    qa_score = int(qa_report.score)
                                    qa_summary = str(qa_report.summary or "")
                                    msg_prog = (
                                        f"[{spec.drawing_number}] 视觉 QA 闭环进展："
                                        f"第{qa_round}轮QA={prev_score}分 -> 纠错后第{qa_round + 1}轮QA={qa_score}分"
                                        f"（passed={qa_passed}）"
                                    )
                                    item_logs.append(msg_prog)
                                    emit(msg_prog)
                                    if not needs_qa_repair(qa_report, pass_threshold)[0]:
                                        break
                            else:
                                item_logs.append("[警告] 已请求视觉 QA，但缺少工程图与 3D 预览 PNG，已跳过 QA。")

                        merged_logs = item_logs + [m for m in out.log_lines if m not in item_logs]
                        item_usage = _drain_agent_usage()
                        results.append(
                            HeadlessTaskResult(
                                task_id=tid,
                                source=src_path,
                                drawing_number=spec.drawing_number,
                                part_name=spec.part_name,
                                status="ok",
                                elapsed_sec=round(time.monotonic() - item_t0, 3),
                                calculated_mass_kg=float(out.calculated_mass_kg),
                                artifacts=HeadlessTaskArtifacts(
                                    sldprt=out.part_path,
                                    step=out.step_path,
                                    slddrw=out.drawing_path,
                                    pdf=out.pdf_path,
                                    dwg=out.dwg_path,
                                    preview_3d=out.preview_3d_path,
                                    preview_drw=out.preview_drw_path,
                                    spec_json=spec_json_path,
                                ),
                                features=list(out.features),
                                qa_passed=qa_passed,
                                qa_score=qa_score,
                                qa_repair_rounds_used=qa_repair_rounds_used,
                                qa_summary=qa_summary,
                                token_usage=item_usage,
                                logs=merged_logs,
                            )
                        )
                    except Exception as exc:
                        err_msg = str(exc)
                        item_logs.append(f"流水线失败: {err_msg}")
                        emit(f"[{Path(src_path).name}] 失败: {err_msg}")
                        item_usage = _drain_agent_usage()
                        results.append(
                            HeadlessTaskResult(
                                task_id=tid,
                                source=src_path,
                                drawing_number=spec.drawing_number if spec else "",
                                part_name=spec.part_name if spec else "",
                                status="failed",
                                elapsed_sec=round(time.monotonic() - item_t0, 3),
                                token_usage=item_usage,
                                error=err_msg,
                                logs=item_logs,
                            )
                        )
        finally:
            if engine is not None:
                _safe_shutdown_engine(engine)

        total, succeeded, skipped, failed, status = _aggregate_status(results)
        total_tokens = sum(r.token_usage.resolved_total() for r in results if r.token_usage is not None)
        return HeadlessJobResponse(
            job_id=request.job_id,
            mode=request.mode,
            status=status,
            sw_connected=sw_connected,
            sw_version=sw_version,
            sw_headless=bool(job_cfg.sw_headless_mode),
            started_at=started_at,
            finished_at=_utc_now_iso(),
            elapsed_sec=round(time.monotonic() - t0, 3),
            total=total,
            succeeded=succeeded,
            skipped=skipped,
            failed=failed,
            total_tokens=total_tokens,
            results=results,
            error=top_error,
        )


# ----------------------------------------------------------------------
# CLI Entrypoint (Zero-Qt)
# ----------------------------------------------------------------------
def _safe_write_text(stream, text: str) -> None:
    """Write text safely to stdio streams, handling None and non-UTF8 (cp1252/ascii) consoles."""
    if stream is None or not text:
        return
    try:
        stream.write(text)
        stream.flush()
        return
    except UnicodeEncodeError:
        pass
    encoding = getattr(stream, "encoding", None) or "ascii"
    try:
        safe_text = text.encode(encoding, errors="replace").decode(encoding, errors="replace")
        stream.write(safe_text)
        stream.flush()
    except (UnicodeEncodeError, LookupError):
        ascii_text = text.encode("ascii", errors="replace").decode("ascii")
        stream.write(ascii_text)
        stream.flush()


class _SafeArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass resilient to cp1252/ascii consoles and None stdio streams."""

    def _print_message(self, message: str, file=None) -> None:
        if not message:
            return
        target = sys.stderr if file is None else file
        _safe_write_text(target, message)


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(
        prog="bp2sw --headless",
        description=f"Blueprint-to-SolidWorks Studio v{APP_VERSION} — 无头 SolidWorks SaaS Worker CLI (Zero-Qt)",
    )
    parser.add_argument("--headless", action="store_true", help="无头模式入口标记（由 main.py 透传）")
    parser.add_argument("--health", action="store_true", help="执行 SolidWorks 无头连接与模板健康检查")
    parser.add_argument(
        "--job",
        metavar="REQUEST_JSON",
        help="从 JSON 文件加载 HeadlessJobRequest（传入 '-' 表示从标准输入读取）",
    )
    parser.add_argument(
        "--spec",
        action="append",
        default=[],
        metavar="SPEC_JSON",
        help="单个结构化规格 JSON 文件路径（可重复指定）",
    )
    parser.add_argument("--batch-specs", metavar="DIR", help="包含多个规格 JSON 的目录路径")
    parser.add_argument(
        "--blueprint",
        action="append",
        default=[],
        metavar="FILE",
        help="蓝图或 CAD 源文件路径（可重复指定，执行识图+建模+出图全流程）",
    )
    parser.add_argument("--out", metavar="DIR", help="输出根目录路径")
    parser.add_argument("--step", action="store_true", help="导出通用 3D (.STEP)")
    parser.add_argument("--pdf", action="store_true", help="导出国标工程图 (.pdf)")
    parser.add_argument("--dwg", action="store_true", help="导出 AutoCAD 图纸 (.dwg)")
    parser.add_argument("--no-sldprt", action="store_true", help="不保留 .SLDPRT（仅输出其他格式时有效）")
    parser.add_argument("--no-drw", action="store_true", help="不导出 .SLDDRW 工程图文件")
    parser.add_argument("--no-previews", action="store_true", help="无头模式下跳过 3D/工程图 PNG 预览导出")
    parser.add_argument("--qa", action="store_true", help="full_pipeline 模式下执行视觉质检 QA")
    parser.add_argument(
        "--spawn-isolated",
        action="store_true",
        help="使用 DispatchEx 拉起独立隔离的无头 SolidWorks 实例",
    )
    parser.add_argument(
        "--close-sw",
        action="store_true",
        help="任务结束后自动关闭本工具自行启动的无头 SolidWorks 实例（不影响已有桌面实例）",
    )
    parser.add_argument(
        "--visible-sw",
        action="store_true",
        help="调试选项：以可见窗口模式运行 SolidWorks（关闭无头隐藏）",
    )
    parser.add_argument("--result-json", metavar="PATH", help="将结构化 HeadlessJobResponse JSON 写入指定文件")
    return parser


def _write_stdout_json(resp: HeadlessJobResponse) -> None:
    if sys.stdout is None:
        return
    payload = resp.model_dump_json(indent=2) + "\n"
    try:
        sys.stdout.write(payload)
        sys.stdout.flush()
    except UnicodeEncodeError:
        ascii_payload = json.dumps(resp.model_dump(), indent=2, ensure_ascii=True) + "\n"
        _safe_write_text(sys.stdout, ascii_payload)


def _write_stderr(msg: str) -> None:
    _safe_write_text(sys.stderr, msg + "\n")


def _request_from_cli_args(args: argparse.Namespace) -> HeadlessJobRequest:
    if args.job:
        if args.job == "-":
            if sys.stdin is None:
                raise ValueError("标准输入不可用 (sys.stdin is None)")
            raw_json = sys.stdin.read()
        else:
            raw_json = Path(args.job).read_text(encoding="utf-8")
        req = HeadlessJobRequest.model_validate_json(raw_json)
        updates: dict = {}
        extra_inputs = list(req.input_files)
        if args.spec:
            extra_inputs.extend(args.spec)
        if args.batch_specs:
            extra_inputs.append(args.batch_specs)
        if args.blueprint:
            extra_inputs.extend(args.blueprint)
        if extra_inputs != req.input_files:
            updates["input_files"] = extra_inputs
        if args.out:
            updates["output_dir"] = args.out
        if args.step:
            updates["export_step"] = True
        if args.pdf:
            updates["export_pdf"] = True
        if args.dwg:
            updates["export_dwg"] = True
        if args.no_sldprt:
            updates["export_sldprt"] = False
        if args.no_drw:
            updates["export_slddrw"] = False
        if args.no_previews:
            updates["sw_export_previews_in_headless"] = False
        if args.qa:
            updates["run_qa"] = True
        if args.spawn_isolated:
            updates["sw_launch_policy"] = "spawn_dedicated"
        if args.close_sw:
            updates["sw_close_on_exit"] = True
        if args.visible_sw:
            updates["sw_headless_mode"] = False
        return req.model_copy(update=updates) if updates else req

    has_health = bool(args.health)
    has_specs = bool(args.spec or args.batch_specs)
    has_bp = bool(args.blueprint)
    chosen_modes = sum((has_health, has_specs, has_bp))
    if chosen_modes == 0:
        raise ValueError("必须指定至少一种执行模式：--health、--job、--spec/--batch-specs 或 --blueprint。")
    if chosen_modes > 1:
        raise ValueError("--health、--spec/--batch-specs 与 --blueprint 不能同时混用。")

    input_files: List[str] = []
    if has_health:
        mode: Literal["build_from_spec", "batch_specs", "full_pipeline", "health_check"] = "health_check"
    elif has_bp:
        mode = "full_pipeline"
        input_files = list(args.blueprint)
    else:
        input_files = list(args.spec)
        if args.batch_specs:
            input_files.append(args.batch_specs)
        mode = "batch_specs" if (args.batch_specs or len(input_files) > 1) else "build_from_spec"

    return HeadlessJobRequest(
        mode=mode,
        input_files=input_files,
        output_dir=args.out,
        export_sldprt=False if args.no_sldprt else None,
        export_step=True if args.step else None,
        export_slddrw=False if args.no_drw else None,
        export_pdf=True if args.pdf else None,
        export_dwg=True if args.dwg else None,
        run_qa=bool(args.qa),
        sw_headless_mode=not bool(args.visible_sw),
        sw_launch_policy="spawn_dedicated" if args.spawn_isolated else None,
        sw_export_previews_in_headless=False if args.no_previews else None,
        sw_close_on_exit=True if args.close_sw else None,
    )


def run_headless_cli(
    argv: List[str],
    runner: Optional[HeadlessCADRunner] = None,
) -> int:
    """Parse headless CLI args, execute the job, emit JSON response, and return exit code 0/1/2."""
    parser = _build_cli_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return 0 if code == 0 else 1

    try:
        request = _request_from_cli_args(args)
    except Exception as exc:
        _write_stderr(f"[bp2sw-headless] 参数或请求 JSON 错误: {exc}")
        return 1

    active_runner = runner if runner is not None else HeadlessCADRunner()
    try:
        response = active_runner.run_job(
            request,
            progress_cb=lambda msg: _write_stderr(f"[bp2sw-headless] {msg}"),
        )
    except Exception as exc:
        now_iso = _utc_now_iso()
        response = HeadlessJobResponse(
            job_id=request.job_id,
            mode=request.mode,
            status="failed",
            sw_connected=False,
            sw_headless=bool(request.sw_headless_mode),
            started_at=now_iso,
            finished_at=now_iso,
            elapsed_sec=0.0,
            error=f"无头作业执行未捕获异常: {exc}",
        )

    if args.result_json:
        out_path = Path(args.result_json)
        atomic_write_text(out_path, response.model_dump_json(indent=2), encoding="utf-8")

    _write_stdout_json(response)

    if response.status == "ok":
        return 0
    if response.status == "partial":
        return 2
    return 1


if __name__ == "__main__":
    sys.exit(run_headless_cli(sys.argv[1:]))
