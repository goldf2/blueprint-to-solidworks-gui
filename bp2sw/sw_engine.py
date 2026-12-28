"""
SolidWorks 2025/2026 COM Parametric Modeling & GB Engineering Drawing Engine.

Battle-tested against Chinese SolidWorks 2025/2026 (v33/v34):
- Safe CDispatch unwrap helper (never calls CDispatch.__call__ or bool())
- AddToDB=True during sketches to prevent UI snapping bugs
- Auto-resolves localized view names (*前视/*左视/*等轴测 or *Front/*Left/*Isometric)
- Full Section View A-A, ModelToViewTransform exact dimensioning, GB $PRPSHEET title blocks
"""

from __future__ import annotations

from contextlib import contextmanager
import ast
import logging
import math
import os
import re
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, List, Optional, Tuple

import pythoncom
import win32com.client

logger = logging.getLogger(__name__)

from .config import (
    AppConfig,
    detect_solidworks_templates,
    solidworks_year_from_revision,
)
from .schemas import (
    BlueprintSpec,
    BushingOrFlangeSpec,
    PlateSpec,
    ProfileTubeSpec,
    ShaftOrBoltSpec,
    VPulleySpec,
)

MAT_DB = "solidworks materials.sldmat"

SW_PROG_IDS: Tuple[str, ...] = (
    "SldWorks.Application",
    "SldWorks.Application.34",  # SolidWorks 2026
    "SldWorks.Application.33",  # SolidWorks 2025
    "SldWorks.Application.32",  # SolidWorks 2024
    "SldWorks.Application.31",  # SolidWorks 2023
)
_SW_DEFAULT_TEMPLATE_PART = 8      # swDefaultTemplatePart
_SW_DEFAULT_TEMPLATE_DRAWING = 10  # swDefaultTemplateDrawing
_SW_INPUT_DIM_VAL_ON_CREATE = 10   # swUserPreferenceToggle_e.swInputDimValOnCreate
_SW_SAVE_AS_OPTIONS_SILENT = 1     # swSaveAsOptions_e.swSaveAsOptions_Silent
_SW_DOC_TYPES: Tuple[int, ...] = (1, 2, 3)  # Part, Assembly, Drawing


def unwrap(v):
    """Safely unwrap a 0-arg COM getter without invoking CDispatch.__call__."""
    if callable(v) and not hasattr(v, "_oleobj_"):
        return v()
    return v


def sanitize_filename(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]+', "_", (name or "Part").strip())


def parse_scale(scale_str: str) -> Tuple[float, float]:
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)\s*$", str(scale_str or "1:1"))
    if m:
        num, den = float(m.group(1)), float(m.group(2))
        if num > 0 and den > 0:
            return num, den
    return 1.0, 1.0


_FORBIDDEN_CALL_NAMES = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "open",
        "input",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "breakpoint",
    }
)


_FORBIDDEN_REF_NAMES = frozenset({"win32com", "pythoncom"})


def _validate_custom_script_ast(code: str) -> None:
    """Validate AI-generated SolidWorks custom script AST against unsafe imports/calls/dunders.

    Note: `sw` and `doc` remain trusted SolidWorks COM proxies; this check guards against
    Python/COM module escapes rather than arbitrary SolidWorks API calls.
    """
    tree = ast.parse(code)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name != "math":
                    raise ValueError(f"自定义脚本禁止导入模块: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.level != 0 or node.module != "math":
                raise ValueError(f"自定义脚本禁止从模块导入: {node.module or '.'}")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                raise ValueError(f"自定义脚本禁止访问双下划线属性: {node.attr}")
        elif isinstance(node, ast.Name):
            if node.id.startswith("__") and node.id.endswith("__"):
                raise ValueError(f"自定义脚本禁止访问双下划线标识符: {node.id}")
            if node.id in _FORBIDDEN_REF_NAMES:
                raise ValueError(f"自定义脚本禁止直接引用模块: {node.id}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_CALL_NAMES:
                raise ValueError(f"自定义脚本禁止调用危险函数: {node.func.id}")


@dataclass
class BuildOutput:
    part_path: str
    drawing_path: str
    pdf_path: str
    preview_3d_path: str
    preview_drw_path: str
    calculated_mass_kg: float
    features: List[str]
    log_lines: List[str]
    step_path: str = ""
    dwg_path: str = ""


class SolidWorksEngine:
    """Single-threaded STA SolidWorks COM controller."""

    def __init__(self, cfg: AppConfig, manage_com: bool = True):
        self.cfg = cfg
        self._manage_com = bool(manage_com)
        self.sw = None
        self._empty = None
        self.connected_version: str = ""
        self.connected_year: Optional[int] = None
        self._owns_sw_process: bool = False
        self._coinitialized: bool = False

    @property
    def is_headless(self) -> bool:
        return bool(self.cfg.sw_headless_mode)

    @staticmethod
    def _try_set_com_attr(obj, attr: str, value) -> bool:
        try:
            setattr(obj, attr, value)
            return True
        except Exception as exc:
            logger.debug("Optional SolidWorks COM attribute %s=%r skipped: %s", attr, value, exc)
            return False

    @staticmethod
    def _is_sw_alive(app) -> bool:
        if app is None:
            return False
        try:
            _ = unwrap(app.RevisionNumber)
            return True
        except Exception:
            return False

    @staticmethod
    def _try_exit_app(app) -> None:
        if app is None:
            return
        try:
            app.ExitApp()
        except Exception as exc:
            logger.debug("ExitApp cleanup skipped: %s", exc)

    @classmethod
    def _configure_headless_owned_app(cls, app) -> None:
        app.Visible = False
        cls._try_set_com_attr(app, "UserControl", False)
        cls._try_set_com_attr(app, "FrameState", 1)

    def _finalize_connection(self, app, owns_process: bool) -> Tuple[bool, str]:
        ver = str(unwrap(app.RevisionNumber))
        year = solidworks_year_from_revision(ver)
        self.sw = app
        self._owns_sw_process = owns_process
        self.connected_version = ver
        self.connected_year = year
        base = f"已连接 SolidWorks {year} (v{ver})" if year is not None else f"已连接 SolidWorks {ver}"
        if self.cfg.sw_headless_mode:
            tag = "[无头模式-独立实例]" if owns_process else "[无头模式-静默文档]"
            return True, f"{base} {tag}"
        return True, base

    def connect(self) -> Tuple[bool, str]:
        if self._manage_com and not self._coinitialized:
            pythoncom.CoInitialize()
            self._coinitialized = True
        self._empty = win32com.client.VARIANT(pythoncom.VT_DISPATCH, None)

        # Reuse an already-live COM connection where appropriate to avoid leaking hidden
        # instances or losing ownership of an engine-spawned SW process.
        if self.sw is not None:
            if self._is_sw_alive(self.sw):
                if self._owns_sw_process:
                    if self.cfg.sw_headless_mode:
                        return self._finalize_connection(self.sw, owns_process=True)
                    # Switching owned headless SW -> interactive: reveal existing owned instance
                    try:
                        self.sw.Visible = True
                        self._try_set_com_attr(self.sw, "UserControl", True)
                        self._try_set_com_attr(self.sw, "FrameState", 0)
                        return self._finalize_connection(self.sw, owns_process=True)
                    except Exception as exc:
                        logger.debug("Failed to reveal owned headless SW on mode switch: %s", exc)
                        self._try_exit_app(self.sw)
                        self.sw = None
                        self._owns_sw_process = False
                else:
                    # Non-owned user desktop SW: NEVER call ExitApp() or set Visible=False
                    if self.cfg.sw_headless_mode and self.cfg.sw_launch_policy == "spawn_dedicated":
                        # Detach cleanly before spawning an isolated dedicated instance
                        self.sw = None
                    elif self.cfg.sw_headless_mode:
                        return self._finalize_connection(self.sw, owns_process=False)
                    else:
                        self.sw.Visible = True
                        self._try_set_com_attr(self.sw, "UserControl", True)
                        return self._finalize_connection(self.sw, owns_process=False)
            else:
                self.sw = None
                self._owns_sw_process = False

        if self.cfg.sw_headless_mode:
            if self.cfg.sw_launch_policy == "spawn_dedicated":
                spawn_getters = (
                    (lambda pid: win32com.client.DispatchEx(pid)),
                    (lambda pid: win32com.client.Dispatch(pid)),
                )
                for getter in spawn_getters:
                    for prog_id in SW_PROG_IDS:
                        spawned_app = None
                        try:
                            app = getter(prog_id)
                            if app is not None:
                                spawned_app = app
                                self._configure_headless_owned_app(app)
                                return self._finalize_connection(app, owns_process=True)
                        except Exception as exc:
                            logger.debug("Headless dedicated spawn failed for %s: %s", prog_id, exc)
                            self._try_exit_app(spawned_app)
                            continue
            else:
                # attach_or_spawn: attach to running SW first WITHOUT flipping Visible=False
                for prog_id in SW_PROG_IDS:
                    try:
                        app = win32com.client.GetObject(Class=prog_id)
                        if app is not None:
                            return self._finalize_connection(app, owns_process=False)
                    except Exception as exc:
                        logger.debug("Headless attach failed for %s: %s", prog_id, exc)
                        continue
                for prog_id in SW_PROG_IDS:
                    spawned_app = None
                    try:
                        app = win32com.client.Dispatch(prog_id)
                        if app is not None:
                            spawned_app = app
                            self._configure_headless_owned_app(app)
                            return self._finalize_connection(app, owns_process=True)
                    except Exception as exc:
                        logger.debug("Headless fallback spawn failed for %s: %s", prog_id, exc)
                        self._try_exit_app(spawned_app)
                        continue
        else:
            # Interactive mode: preserve existing attach-first behavior
            for prog_id in SW_PROG_IDS:
                try:
                    app = win32com.client.GetObject(Class=prog_id)
                    if app is not None:
                        app.Visible = True
                        self._try_set_com_attr(app, "UserControl", True)
                        return self._finalize_connection(app, owns_process=False)
                except Exception as exc:
                    logger.debug("Interactive attach failed for %s: %s", prog_id, exc)
                    continue
            for prog_id in SW_PROG_IDS:
                spawned_app = None
                try:
                    app = win32com.client.Dispatch(prog_id)
                    if app is not None:
                        spawned_app = app
                        app.Visible = True
                        self._try_set_com_attr(app, "UserControl", True)
                        return self._finalize_connection(app, owns_process=True)
                except Exception as exc:
                    logger.debug("Interactive spawn failed for %s: %s", prog_id, exc)
                    self._try_exit_app(spawned_app)
                    continue

        self.sw = None
        self._owns_sw_process = False
        self.connected_version = ""
        self.connected_year = None
        return False, "无法连接 SolidWorks，请先启动 SolidWorks (2025 / 2026 或兼容版本)。"

    def shutdown(self, close_owned_sw: Optional[bool] = None) -> None:
        """Idempotently release COM references and optionally exit only an engine-owned SW instance."""
        should_exit = self._owns_sw_process and (
            self.cfg.sw_close_on_exit if close_owned_sw is None else bool(close_owned_sw)
        )
        sw_app = self.sw
        if sw_app is not None and should_exit:
            self._try_exit_app(sw_app)
        self.sw = None
        self._empty = None
        self._owns_sw_process = False
        self.connected_version = ""
        self.connected_year = None
        if self._coinitialized:
            try:
                pythoncom.CoUninitialize()
            except Exception as exc:
                logger.debug("CoUninitialize failed during SolidWorksEngine.shutdown: %s", exc)
            finally:
                self._coinitialized = False

    @contextmanager
    def _headless_build_guard(self, logs: Optional[List[str]] = None) -> Iterator[None]:
        """Suppress dialogs and hide newly opened documents during headless builds, always restoring in finally."""
        if not self.cfg.sw_headless_mode or self.sw is None:
            yield
            return

        prev_input_dim: Optional[bool] = None
        changed_input_dim = False
        set_cmd_in_progress = False
        hidden_doc_types: List[int] = []

        try:
            if self.cfg.sw_suppress_dialogs:
                try:
                    prev_input_dim = bool(self.sw.GetUserPreferenceToggle(_SW_INPUT_DIM_VAL_ON_CREATE))
                    self.sw.SetUserPreferenceToggle(_SW_INPUT_DIM_VAL_ON_CREATE, False)
                    changed_input_dim = True
                except Exception as exc:
                    logger.debug("Failed to toggle swInputDimValOnCreate in headless guard: %s", exc)
                    if logs is not None:
                        logs.append(f"[提示] 无头模式设置尺寸输入弹窗开关失败: {exc}")
                set_cmd_in_progress = self._try_set_com_attr(self.sw, "CommandInProgress", True)

            if self.cfg.sw_hide_documents:
                for doc_type in _SW_DOC_TYPES:
                    try:
                        self.sw.DocumentVisible(False, doc_type)
                        hidden_doc_types.append(doc_type)
                    except Exception as exc:
                        logger.debug("DocumentVisible(False, %d) failed: %s", doc_type, exc)
                        if logs is not None:
                            logs.append(f"[提示] 隐藏文档类型 {doc_type} 失败: {exc}")
            yield
        finally:
            for doc_type in hidden_doc_types:
                try:
                    self.sw.DocumentVisible(True, doc_type)
                except Exception as exc:
                    logger.debug("DocumentVisible(True, %d) restore failed: %s", doc_type, exc)
            if changed_input_dim and prev_input_dim is not None:
                try:
                    self.sw.SetUserPreferenceToggle(_SW_INPUT_DIM_VAL_ON_CREATE, prev_input_dim)
                except Exception as exc:
                    logger.debug("Failed to restore swInputDimValOnCreate: %s", exc)
            if set_cmd_in_progress:
                self._try_set_com_attr(self.sw, "CommandInProgress", False)

    def _save_doc_silent(
        self,
        doc,
        path: str,
        logs: Optional[List[str]] = None,
        *,
        required: bool = True,
        label: str = "",
    ) -> bool:
        """Save doc silently via Extension.SaveAs3 when headless dialog suppression is active, else doc.SaveAs."""
        err_prefix = f"SolidWorks 保存 {label} 失败" if label else "SolidWorks 保存文件失败"
        if self.cfg.sw_headless_mode and self.cfg.sw_suppress_dialogs:
            ext = getattr(doc, "Extension", None)
            save_as3 = getattr(ext, "SaveAs3", None) if ext is not None else None
            if callable(save_as3):
                errs = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
                warns = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
                try:
                    ok = save_as3(path, 0, _SW_SAVE_AS_OPTIONS_SILENT, None, None, errs, warns)
                    if ok:
                        if not required or (os.path.isfile(path) and os.path.getsize(path) > 0):
                            return True
                        if logs is not None:
                            logs.append(f"SaveAs3 返回成功但文件缺失或为空，回退至 SaveAs: {Path(path).name}")
                    else:
                        err_val = getattr(errs, "value", errs)
                        if logs is not None:
                            logs.append(f"SaveAs3 返回 False (err={err_val})，回退至 SaveAs: {Path(path).name}")
                except Exception as exc:
                    logger.debug("SaveAs3 failed for %s, falling back to SaveAs: %s", path, exc)
                    if logs is not None:
                        logs.append(f"SaveAs3 不可用，回退至 SaveAs ({Path(path).name}): {exc}")
        res = doc.SaveAs(path)
        if isinstance(res, bool):
            save_ok = res
        elif isinstance(res, int):
            save_ok = res == 0
        else:
            save_ok = True
        if not save_ok:
            if logs is not None:
                logs.append(f"[错误] {err_prefix}: {path}")
            if required:
                raise RuntimeError(f"{err_prefix}: {path}")
            return False
        if required and not (os.path.isfile(path) and os.path.getsize(path) > 0):
            if logs is not None:
                logs.append(f"[错误] {err_prefix}（文件缺失或为空）: {path}")
            raise RuntimeError(f"{err_prefix}（文件缺失或为空）: {path}")
        return True

    def _save_doc(self, doc, path: str, label: str = "", logs: Optional[List[str]] = None) -> None:
        self._save_doc_silent(doc, path, logs, required=True, label=label)

    def _export_preview_png(self, doc, png_path: str, label: str, logs: List[str]) -> str:
        """Export a 3D or drawing preview PNG, respecting headless preview policies."""
        if not png_path:
            return ""
        if self.cfg.sw_headless_mode:
            if not self.cfg.sw_export_previews_in_headless:
                logs.append(f"无头模式已关闭预览导出，跳过 {label} 预览 PNG。")
                return ""
            try:
                os.remove(png_path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.debug("Could not clear pre-existing preview PNG %s: %s", png_path, exc)
            try:
                ok = self._save_doc_silent(doc, png_path, logs, required=False)
            except Exception as exc:
                logs.append(f"[警告] 无头模式导出 {label} 预览 PNG 失败（已忽略，不影响 CAD 输出）: {exc}")
                return ""
            if not ok or not os.path.isfile(png_path) or os.path.getsize(png_path) <= 0:
                logs.append(f"[警告] 无头模式未生成有效 {label} 预览 PNG（保存失败、文件缺失或为 0 字节，已忽略）: {Path(png_path).name}")
                return ""
            return png_path
        self._save_doc_silent(doc, png_path, logs, required=False)
        return png_path

    def _resolve_template(
        self,
        configured_path: str,
        role: str,
        logs: Optional[List[str]] = None,
    ) -> str:
        """Resolve an existing SolidWorks template path with local/COM fallbacks."""
        cfg_path = (configured_path or "").strip()
        if cfg_path and os.path.isfile(cfg_path):
            return cfg_path

        detected = detect_solidworks_templates(preferred_year=self.connected_year)
        fallback_roles = (role,) if role == "part" else (role, "a4" if role == "a3" else "a3")
        for cand_role in fallback_roles:
            cand = detected.get(cand_role, "")
            if cand and os.path.isfile(cand):
                if logs is not None:
                    logs.append(f"模板路径不存在，已自动切换为本机 SolidWorks 模板: {cand}")
                return cand

        if self.sw is not None:
            pref_id = _SW_DEFAULT_TEMPLATE_PART if role == "part" else _SW_DEFAULT_TEMPLATE_DRAWING
            try:
                pref_path = str(self.sw.GetUserPreferenceStringValue(pref_id) or "").strip()
                if pref_path and os.path.isfile(pref_path):
                    if logs is not None:
                        logs.append(f"模板路径不存在，已自动切换为 SolidWorks 默认模板: {pref_path}")
                    return pref_path
            except Exception as exc:
                if logs is not None:
                    logs.append(f"读取 SolidWorks 默认模板首选项失败 (id={pref_id}): {exc}")

        missing_label = cfg_path or f"(未配置 {role} 模板)"
        raise FileNotFoundError(
            f"找不到 SolidWorks 模板文件: {missing_label}。"
            "请在【系统设置】中配置有效路径，或点击【自动探测本机模板】。"
        )

    def ensure_connected(self):
        if self.sw is None:
            ok, msg = self.connect()
            if not ok:
                raise RuntimeError(msg)
        else:
            try:
                _ = unwrap(self.sw.RevisionNumber)
            except Exception:
                ok, msg = self.connect()
                if not ok:
                    raise RuntimeError(msg)

    def open_document_in_ui(self, filepath: str) -> None:
        self.ensure_connected()
        ext = Path(filepath).suffix.lower()
        doc_type = {".sldprt": 1, ".sldasm": 2, ".slddrw": 3}.get(ext, 1)
        self._try_set_com_attr(self.sw, "Visible", True)
        self._try_set_com_attr(self.sw, "UserControl", True)
        try:
            self.sw.DocumentVisible(True, doc_type)
        except Exception as exc:
            logger.debug("DocumentVisible(True, %d) failed before OpenDoc6: %s", doc_type, exc)
        errs = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        warns = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        doc = self.sw.OpenDoc6(filepath, doc_type, 0, "", errs, warns)
        if doc is None:
            raise RuntimeError(f"SolidWorks 未能打开文件 (err={getattr(errs, 'value', errs)}): {filepath}")
        self.sw.ActivateDoc3(unwrap(doc.GetTitle), False, 0, errs)

    # ------------------------------------------------------------------
    # Low-level COM helpers
    # ------------------------------------------------------------------
    def _select_plane(self, doc, plane_key: str) -> bool:
        mapping = {
            "front": (["前视基准面", "Front Plane", "前基准面"], 0),
            "top": (["上视基准面", "Top Plane", "上基准面"], 1),
            "right": (["右视基准面", "Right Plane", "右基准面"], 2),
        }
        names, ref_idx = mapping.get(plane_key.lower(), (["前视基准面", "Front Plane"], 0))
        for n in names:
            if doc.Extension.SelectByID2(n, "PLANE", 0, 0, 0, False, 0, self._empty, 0):
                return True
        # Language-independent fallback by RefPlane index
        refs = []
        f = unwrap(doc.FirstFeature)
        while f is not None and len(refs) <= ref_idx:
            if unwrap(f.GetTypeName2) == "RefPlane":
                refs.append(f)
            f = unwrap(f.GetNextFeature)
        if ref_idx < len(refs):
            return bool(refs[ref_idx].Select2(False, 0))
        return False

    def _find_last_sketch(self, doc) -> Optional[str]:
        f = unwrap(doc.FirstFeature)
        last = None
        while f is not None:
            if unwrap(f.GetTypeName2) == "ProfileFeature":
                last = f.Name
            f = unwrap(f.GetNextFeature)
        return last

    def _extrude_boss(self, doc, sk_name: str, depth_mm: float, mid_plane: bool = False):
        doc.ClearSelection2(True)
        doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
        end_cond = 6 if mid_plane else 0
        return doc.FeatureManager.FeatureExtrusion2(
            True, False, False, end_cond, 0,
            depth_mm / 1000.0, 0.0,
            False, False, False, False, 0.0, 0.0,
            False, False, False, False,
            True, True, True, 0, 0.0, False,
        )

    def _extrude_cut_through_all(self, doc, sk_name: str):
        doc.ClearSelection2(True)
        doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
        feat = doc.FeatureManager.FeatureCut3(
            False, False, False, 1, 1, 0.0, 0.0,
            False, False, False, False, 0.0, 0.0,
            False, False, False, False,
            False, True, True,
            False, False, False,
            0, 0.0, False,
        )
        if feat is None:
            doc.ClearSelection2(True)
            doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
            feat = doc.FeatureManager.FeatureCut3(
                False, False, False, 0, 0, 0.5, 0.5,
                False, False, False, False, 0.0, 0.0,
                False, False, False, False,
                False, True, True,
                False, False, False,
                0, 0.0, False,
            )
        return feat

    def _extrude_cut_blind(self, doc, sk_name: str, depth_mm: float, flip_dir: bool = False):
        doc.ClearSelection2(True)
        doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
        return doc.FeatureManager.FeatureCut3(
            True, False, flip_dir, 0, 0, depth_mm / 1000.0, 0.0,
            False, False, False, False, 0.0, 0.0,
            False, False, False, False,
            False, True, True,
            False, False, False,
            0, 0.0, False,
        )

    def _revolve_boss(self, doc, sk_name: str, angle_deg: float = 360.0):
        doc.ClearSelection2(True)
        doc.Extension.SelectByID2(sk_name, "SKETCH", 0, 0, 0, False, 0, self._empty, 0)
        return doc.FeatureManager.FeatureRevolve2(
            True, True, False, False, False, False,
            0, 0, math.radians(angle_deg), 0.0,
            False, False, 0.01, 0.01, 0, 0.0, 0.0, True, True, True,
        )

    def _apply_material(self, doc, material_str: str) -> None:
        m = (material_str or "").upper()
        if any(k in m for k in ("HT250", "HT200", "QT", "铸铁")):
            cands = ["灰铸铁", "Gray Cast Iron"]
        elif any(k in m for k in ("45", "40CR", "1045")):
            cands = ["AISI 1045 钢，冷拔", "AISI 1045 Steel, cold drawn", "普通碳钢"]
        elif any(k in m for k in ("304", "316", "不锈钢")):
            cands = ["AISI 304", "普通碳钢"]
        elif any(k in m for k in ("6061", "AL", "铝")):
            cands = ["6061 合金", "6061 Alloy"]
        else:
            cands = ["普通碳钢", "Plain Carbon Steel"]
        for cname in cands:
            try:
                doc.SetMaterialPropertyName2("", MAT_DB, cname)
                break
            except Exception:
                continue

    def _resolve_model_view_names(self, part_doc) -> dict:
        names = list(unwrap(part_doc.GetModelViewNames) or [])
        def pick(cands, fallback):
            for c in cands:
                if c in names:
                    return c
            return fallback
        return {
            "front": pick(["*前视", "*Front"], "*前视"),
            "left": pick(["*左视", "*Left"], "*左视"),
            "right": pick(["*右视", "*Right"], "*右视"),
            "top": pick(["*上视", "*Top"], "*上视"),
            "iso": pick(["*等轴测", "*Isometric"], "*等轴测"),
        }

    # ------------------------------------------------------------------
    # Parametric 3D Builders
    # ------------------------------------------------------------------
    def _build_plate(self, doc, spec: PlateSpec, logs: List[str]):
        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, "front"), "无法选中前视基准面"
            sm.InsertSketch(True)
            L, W = spec.length_mm, spec.width_mm
            c = max(0.0, min(spec.corner_chamfer_mm, L / 3.0, W / 3.0))
            if c > 0.01:
                pts = [
                    (-L / 2 + c, 0), (L / 2 - c, 0),
                    (L / 2, c), (L / 2, W - c),
                    (L / 2 - c, W), (-L / 2 + c, W),
                    (-L / 2, W - c), (-L / 2, c),
                ]
                for i in range(len(pts)):
                    x1, y1 = pts[i]
                    x2, y2 = pts[(i + 1) % len(pts)]
                    sm.CreateLine(x1 / 1000.0, y1 / 1000.0, 0.0, x2 / 1000.0, y2 / 1000.0, 0.0)
            else:
                sm.CreateCornerRectangle(-L / 2000.0, 0.0, 0.0, L / 2000.0, W / 1000.0, 0.0)
            sm.InsertSketch(True)
            sk1 = self._find_last_sketch(doc)
            boss = self._extrude_boss(doc, sk1, spec.thickness_mm)
            assert boss is not None, "板件拉伸失败"
            boss.Name = f"板主体_{L:.0f}x{W:.0f}x{spec.thickness_mm:g}"
            logs.append(f"创建板件主体: {L}×{W}×{spec.thickness_mm} mm")

            # Cut through holes
            through_holes = [h for h in spec.holes if h.through_all or not h.depth_mm]
            blind_holes = [h for h in spec.holes if (not h.through_all) and h.depth_mm]

            if through_holes:
                assert self._select_plane(doc, "front")
                sm.InsertSketch(True)
                for h in through_holes:
                    hx = (h.x_mm - L / 2.0) if spec.origin_mode == "bottom_left" else h.x_mm
                    hy = h.y_mm
                    sm.CreateCircleByRadius(hx / 1000.0, hy / 1000.0, 0.0, (h.diameter_mm / 2.0) / 1000.0)
                sm.InsertSketch(True)
                sk_h = self._find_last_sketch(doc)
                cut_h = self._extrude_cut_through_all(doc, sk_h)
                if cut_h:
                    cut_h.Name = f"通孔_{len(through_holes)}处"
                logs.append(f"切除通孔 {len(through_holes)} 个")

            for idx, bh in enumerate(blind_holes, start=1):
                assert self._select_plane(doc, "front")
                sm.InsertSketch(True)
                hx = (bh.x_mm - L / 2.0) if spec.origin_mode == "bottom_left" else bh.x_mm
                sm.CreateCircleByRadius(hx / 1000.0, bh.y_mm / 1000.0, 0.0, (bh.diameter_mm / 2.0) / 1000.0)
                sm.InsertSketch(True)
                sk_b = self._find_last_sketch(doc)
                cb = self._extrude_cut_blind(doc, sk_b, bh.depth_mm or spec.thickness_mm)
                if cb:
                    cb.Name = f"盲孔_{idx}"

            # Cut oblong slots
            if spec.slots:
                assert self._select_plane(doc, "front")
                sm.InsertSketch(True)
                for sl in spec.slots:
                    x1 = (sl.x1_mm - L / 2.0) if spec.origin_mode == "bottom_left" else sl.x1_mm
                    x2 = (sl.x2_mm - L / 2.0) if spec.origin_mode == "bottom_left" else sl.x2_mm
                    sm.CreateSketchSlot(
                        0, 0, sl.width_mm / 1000.0,
                        x1 / 1000.0, sl.y1_mm / 1000.0, 0.0,
                        x2 / 1000.0, sl.y2_mm / 1000.0, 0.0,
                        0.0, 0.0, 0.0, 1, False,
                    )
                sm.InsertSketch(True)
                sk_s = self._find_last_sketch(doc)
                cut_s = self._extrude_cut_through_all(doc, sk_s)
                if cut_s:
                    cut_s.Name = f"长圆槽_{len(spec.slots)}处"
                logs.append(f"切除长圆槽 {len(spec.slots)} 个")
        finally:
            sm.AddToDB = False

    def _build_shaft_or_bolt(self, doc, spec: ShaftOrBoltSpec, logs: List[str]):
        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, "front"), "无法选中前视基准面"
            sm.InsertSketch(True)

            r_in = max(0.0, spec.bore_diameter_mm / 2.0)
            pts: List[Tuple[float, float]] = [(0.0, r_in)]
            cur_x = 0.0
            thread_targets = []

            for st in spec.steps:
                r = st.diameter_mm / 2.0
                lc = max(0.0, min(st.left_chamfer_mm, r - r_in - 0.1, st.length_mm / 3.0))
                rc = max(0.0, min(st.right_chamfer_mm, r - r_in - 0.1, st.length_mm / 3.0))
                if lc > 0.01:
                    pts.append((cur_x, max(r_in + 0.1, r - lc)))
                    pts.append((cur_x + lc, r))
                else:
                    pts.append((cur_x, r))
                if rc > 0.01:
                    pts.append((cur_x + st.length_mm - rc, r))
                    pts.append((cur_x + st.length_mm, max(r_in + 0.1, r - rc)))
                else:
                    pts.append((cur_x + st.length_mm, r))

                if st.is_threaded:
                    minor = st.thread_minor_dia_mm or (st.diameter_mm - 2.7)
                    thread_targets.append((cur_x + lc, r, st.length_mm - lc - rc, minor, st.thread_spec or f"M{st.diameter_mm:g}"))
                cur_x += st.length_mm

            pts.append((cur_x, r_in))

            # Clean consecutive duplicate points
            clean_pts = [pts[0]]
            for p in pts[1:]:
                if math.hypot(p[0] - clean_pts[-1][0], p[1] - clean_pts[-1][1]) > 1e-4:
                    clean_pts.append(p)

            for i in range(len(clean_pts)):
                x1, y1 = clean_pts[i]
                x2, y2 = clean_pts[(i + 1) % len(clean_pts)]
                sm.CreateLine(x1 / 1000.0, y1 / 1000.0, 0.0, x2 / 1000.0, y2 / 1000.0, 0.0)
            sm.CreateCenterLine(-0.01, 0.0, 0.0, (cur_x + 10.0) / 1000.0, 0.0, 0.0)
            sm.InsertSketch(True)

            sk1 = self._find_last_sketch(doc)
            rev = self._revolve_boss(doc, sk1, 360.0)
            assert rev is not None, "轴/螺栓旋转建模失败"
            rev.Name = f"旋转主体_L{cur_x:.0f}"
            logs.append(f"创建轴/螺栓主体: {len(spec.steps)} 段, 总长 {cur_x:g} mm")

            # Add cosmetic threads
            for tx, tr, tlen, tminor, tspec in thread_targets:
                doc.ClearSelection2(True)
                if doc.Extension.SelectByID2("", "EDGE", tx / 1000.0, tr / 1000.0, 0.0, False, 0, self._empty, 0):
                    try:
                        # BlindType=1 (UpToNext) auto-directs into solid cylinder
                        ct = doc.FeatureManager.InsertCosmeticThread2(1, tlen / 1000.0, tminor / 1000.0, tspec)
                        if ct:
                            logs.append(f"添加装饰螺纹线: {tspec} (小径 Ø{tminor:g})")
                    except Exception as e:
                        logs.append(f"装饰螺纹线提示: {e}")
        finally:
            sm.AddToDB = False

    def _build_v_pulley(self, doc, spec: VPulleySpec, logs: List[str]):
        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, "front"), "无法选中前视基准面"
            sm.InsertSketch(True)

            half_ang = math.radians(spec.groove_angle_deg / 2.0)
            r_bore = spec.bore_diameter_mm / 2.0
            r_hub = spec.hub_diameter_mm / 2.0
            r_root = spec.root_diameter_mm / 2.0
            r_pitch = spec.pitch_diameter_mm / 2.0
            r_out = spec.outer_diameter_mm / 2.0

            hw_pitch = spec.datum_width_mm / 2.0
            hw_out = hw_pitch + (r_out - r_pitch) * math.tan(half_ang)
            hw_root = max(0.5, hw_pitch - (r_pitch - r_root) * math.tan(half_ang))

            total_w = spec.total_width_mm
            rim_w = spec.rim_width_mm
            if spec.hub_side == "left":
                rim_x0, rim_x1 = total_w - rim_w, total_w
            elif spec.hub_side == "right":
                rim_x0, rim_x1 = 0.0, rim_w
            elif spec.hub_side == "both":
                pad = (total_w - rim_w) / 2.0
                rim_x0, rim_x1 = pad, pad + rim_w
            else:
                rim_x0, rim_x1 = 0.0, total_w

            # Compute groove centers from right rim face leftward
            n_g = max(1, spec.groove_count)
            g_right = rim_x1 - spec.right_groove_offset_mm
            g_centers = sorted([g_right - i * spec.groove_pitch_mm for i in range(n_g)])

            pts: List[Tuple[float, float]] = [(0.0, r_bore)]
            if rim_x0 > 0.01:
                pts.extend([(0.0, r_hub), (rim_x0, r_hub), (rim_x0, r_out)])
            else:
                pts.append((0.0, r_out))

            for gx in g_centers:
                pts.extend([
                    (gx - hw_out, r_out),
                    (gx - hw_root, r_root),
                    (gx + hw_root, r_root),
                    (gx + hw_out, r_out),
                ])

            if total_w - rim_x1 > 0.01:
                pts.extend([(rim_x1, r_out), (rim_x1, r_hub), (total_w, r_hub), (total_w, r_bore)])
            else:
                pts.extend([(total_w, r_out), (total_w, r_bore)])

            for i in range(len(pts)):
                x1, y1 = pts[i]
                x2, y2 = pts[(i + 1) % len(pts)]
                sm.CreateLine(x1 / 1000.0, y1 / 1000.0, 0.0, x2 / 1000.0, y2 / 1000.0, 0.0)
            sm.CreateCenterLine(-0.01, 0.0, 0.0, (total_w + 10.0) / 1000.0, 0.0, 0.0)
            sm.InsertSketch(True)

            sk1 = self._find_last_sketch(doc)
            rev = self._revolve_boss(doc, sk1, 360.0)
            assert rev is not None, "皮带轮旋转建模失败"
            rev.Name = f"皮带轮主体_{n_g}槽"
            logs.append(f"创建 {n_g} 槽 V 带轮: Ø{spec.outer_diameter_mm:g}/Ø{spec.pitch_diameter_mm:g}/Ø{spec.root_diameter_mm:g}, 宽 {total_w:g} mm")

            # Optional Keyway cut on Right Plane
            if spec.keyway_width_mm > 0.1 and spec.keyway_total_height_mm > spec.bore_diameter_mm:
                assert self._select_plane(doc, "right"), "无法选中右视基准面"
                sm.InsertSketch(True)
                kw_half = spec.keyway_width_mm / 2.0
                kw_top_y = spec.keyway_total_height_mm - r_bore  # bore bottom is -r_bore -> top is total_h - r_bore
                sm.CreateCornerRectangle(-kw_half / 1000.0, 0.0, 0.0, kw_half / 1000.0, kw_top_y / 1000.0, 0.0)
                sm.InsertSketch(True)
                sk2 = self._find_last_sketch(doc)
                cut_kw = self._extrude_cut_through_all(doc, sk2)
                if cut_kw:
                    cut_kw.Name = f"键槽_{spec.keyway_width_mm:g}x{spec.keyway_total_height_mm:g}"
                logs.append(f"切除键槽: 宽 {spec.keyway_width_mm:g}, 孔底至槽顶 {spec.keyway_total_height_mm:g} mm")
        finally:
            sm.AddToDB = False

    def _build_bushing_or_flange(self, doc, spec: BushingOrFlangeSpec, logs: List[str]):
        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, "front")
            sm.InsertSketch(True)
            r_out = spec.outer_diameter_mm / 2.0
            r_bore = max(0.0, spec.bore_diameter_mm / 2.0)
            L = spec.total_length_mm
            if spec.hub_diameter_mm > 0.1 and 0 < spec.hub_length_mm < L:
                r_hub = spec.hub_diameter_mm / 2.0
                flange_l = L - spec.hub_length_mm
                pts = [
                    (0.0, r_bore), (0.0, r_out), (flange_l, r_out),
                    (flange_l, r_hub), (L, r_hub), (L, r_bore),
                ]
            else:
                pts = [(0.0, r_bore), (0.0, r_out), (L, r_out), (L, r_bore)]

            for i in range(len(pts)):
                x1, y1 = pts[i]
                x2, y2 = pts[(i + 1) % len(pts)]
                sm.CreateLine(x1 / 1000.0, y1 / 1000.0, 0.0, x2 / 1000.0, y2 / 1000.0, 0.0)
            sm.CreateCenterLine(-0.01, 0.0, 0.0, (L + 10.0) / 1000.0, 0.0, 0.0)
            sm.InsertSketch(True)
            sk1 = self._find_last_sketch(doc)
            rev = self._revolve_boss(doc, sk1, 360.0)
            assert rev is not None, "套筒/法兰旋转建模失败"
            rev.Name = f"回转主体_Ø{spec.outer_diameter_mm:g}"
            logs.append(f"创建套筒/法兰主体: 外径 Ø{spec.outer_diameter_mm:g}, 孔 Ø{spec.bore_diameter_mm:g}, 长 {L:g} mm")

            if spec.bolt_hole_count > 0 and spec.bolt_circle_diameter_mm > 0 and spec.bolt_hole_diameter_mm > 0:
                assert self._select_plane(doc, "right")
                sm.InsertSketch(True)
                pcd_r = spec.bolt_circle_diameter_mm / 2.0
                hr = spec.bolt_hole_diameter_mm / 2.0
                for k in range(spec.bolt_hole_count):
                    ang = 2.0 * math.pi * k / spec.bolt_hole_count
                    sm.CreateCircleByRadius(
                        (pcd_r * math.cos(ang)) / 1000.0,
                        (pcd_r * math.sin(ang)) / 1000.0,
                        0.0,
                        hr / 1000.0,
                    )
                sm.InsertSketch(True)
                sk2 = self._find_last_sketch(doc)
                cut_b = self._extrude_cut_through_all(doc, sk2)
                if cut_b:
                    cut_b.Name = f"均布孔_{spec.bolt_hole_count}xØ{spec.bolt_hole_diameter_mm:g}"
                logs.append(f"切除法兰均布孔 {spec.bolt_hole_count}×Ø{spec.bolt_hole_diameter_mm:g} (PCD Ø{spec.bolt_circle_diameter_mm:g})")
        finally:
            sm.AddToDB = False

    def _build_profile_tube(self, doc, spec: ProfileTubeSpec, logs: List[str]):
        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, "right")
            sm.InsertSketch(True)
            W, H, t = spec.width_mm, spec.height_mm, spec.wall_thickness_mm
            if spec.profile_type == "round_pipe":
                sm.CreateCircleByRadius(0.0, 0.0, 0.0, (W / 2.0) / 1000.0)
                if W / 2.0 - t > 0.5:
                    sm.CreateCircleByRadius(0.0, 0.0, 0.0, (W / 2.0 - t) / 1000.0)
            elif spec.profile_type == "channel":
                pts = [
                    (-W / 2, -H / 2), (W / 2, -H / 2), (W / 2, -H / 2 + t),
                    (-W / 2 + t, -H / 2 + t), (-W / 2 + t, H / 2 - t),
                    (W / 2, H / 2 - t), (W / 2, H / 2), (-W / 2, H / 2),
                ]
                for i in range(len(pts)):
                    x1, y1 = pts[i]
                    x2, y2 = pts[(i + 1) % len(pts)]
                    sm.CreateLine(x1 / 1000.0, y1 / 1000.0, 0.0, x2 / 1000.0, y2 / 1000.0, 0.0)
            else:  # square_tube / rect_tube
                sm.CreateCornerRectangle(-W / 2000.0, -H / 2000.0, 0.0, W / 2000.0, H / 2000.0, 0.0)
                if W - 2 * t > 1.0 and H - 2 * t > 1.0:
                    sm.CreateCornerRectangle(-(W / 2 - t) / 1000.0, -(H / 2 - t) / 1000.0, 0.0, (W / 2 - t) / 1000.0, (H / 2 - t) / 1000.0, 0.0)
            sm.InsertSketch(True)
            sk1 = self._find_last_sketch(doc)
            boss = self._extrude_boss(doc, sk1, spec.length_mm, mid_plane=True)
            assert boss is not None, "型材拉伸失败"
            boss.Name = f"型材_{W:g}x{H:g}x{t:g}_L{spec.length_mm:g}"
            logs.append(f"创建型材: {spec.profile_type} {W:g}×{H:g}×{t:g}, 长 {spec.length_mm:g} mm")

            if spec.holes:
                assert self._select_plane(doc, "front")
                sm.InsertSketch(True)
                for h in spec.holes:
                    hx = h.x_mm - spec.length_mm / 2.0
                    hy = h.y_mm - H / 2.0
                    sm.CreateCircleByRadius(hx / 1000.0, hy / 1000.0, 0.0, (h.diameter_mm / 2.0) / 1000.0)
                sm.InsertSketch(True)
                sk2 = self._find_last_sketch(doc)
                cut_h = self._extrude_cut_through_all(doc, sk2)
                if cut_h:
                    cut_h.Name = f"型材孔_{len(spec.holes)}处"
                logs.append(f"切除型材安装孔 {len(spec.holes)} 个")
        finally:
            sm.AddToDB = False

    def _import_dxf_sketch(
        self,
        doc,
        dxf_path: str,
        plane: str = "front",
        offset_xy_mm: Tuple[float, float] = (0.0, 0.0),
        bbox_filter_mm: Optional[Tuple[float, float, float, float]] = None,
        layer_include: Optional[List[str]] = None,
        spline_tol_mm: float = 0.12,
        scale: float = 1.0,
    ) -> str:
        """
        Import 2D vector entities (SPLINE / LINE / ARC / CIRCLE / LWPOLYLINE / ELLIPSE) from a DXF
        (or AutoCAD-converted DWG) directly into a native SolidWorks 2025/2026 sketch on `plane` (in meters).
        Preserves exact NURBS SPLINE curves via `sm.CreateSpline2` with zero popup dialogs!
        """
        import ezdxf
        from ezdxf import recover as ezdxf_recover

        try:
            dxf_doc = ezdxf.readfile(dxf_path)
        except Exception:
            dxf_doc, _ = ezdxf_recover.readfile(dxf_path)

        msp = dxf_doc.modelspace()
        ox, oy = offset_xy_mm
        inc_layers = {s.lower() for s in layer_include} if layer_include else None

        def _in_box(x: float, y: float) -> bool:
            if not bbox_filter_mm:
                return True
            x0, y0, x1, y1 = bbox_filter_mm
            return (x0 - 1e-3) <= x <= (x1 + 1e-3) and (y0 - 1e-3) <= y <= (y1 + 1e-3)

        def _tx(x: float, y: float) -> Tuple[float, float]:
            return ((x + ox) * scale / 1000.0, (y + oy) * scale / 1000.0)

        sm = doc.SketchManager
        prev_db = sm.AddToDB
        sm.AddToDB = True
        try:
            assert self._select_plane(doc, plane), f"无法选中基准面: {plane}"
            sm.InsertSketch(True)

            def _emit_entity(ent):
                et = ent.dxftype()
                if inc_layers is not None:
                    lyr = str(getattr(ent.dxf, "layer", "") or "").lower()
                    if lyr not in inc_layers:
                        return
                if et == "LINE":
                    s, e = ent.dxf.start, ent.dxf.end
                    if not (_in_box(s.x, s.y) and _in_box(e.x, e.y)):
                        return
                    x1, y1 = _tx(s.x, s.y)
                    x2, y2 = _tx(e.x, e.y)
                    if math.hypot(x2 - x1, y2 - y1) > 1e-6:
                        sm.CreateLine(x1, y1, 0.0, x2, y2, 0.0)
                elif et == "CIRCLE":
                    c = ent.dxf.center
                    r = float(ent.dxf.radius)
                    if not _in_box(c.x, c.y):
                        return
                    cx, cy = _tx(c.x, c.y)
                    sm.CreateCircleByRadius(cx, cy, 0.0, r * scale / 1000.0)
                elif et == "ARC":
                    c = ent.dxf.center
                    r = float(ent.dxf.radius)
                    a1 = math.radians(float(ent.dxf.start_angle))
                    a2 = math.radians(float(ent.dxf.end_angle))
                    sweep = (a2 - a1) % (2.0 * math.pi)
                    if sweep < 1e-6:
                        return
                    am = a1 + sweep / 2.0
                    p1 = (c.x + r * math.cos(a1), c.y + r * math.sin(a1))
                    p2 = (c.x + r * math.cos(a2), c.y + r * math.sin(a2))
                    pm = (c.x + r * math.cos(am), c.y + r * math.sin(am))
                    if not (_in_box(*p1) and _in_box(*p2)):
                        return
                    x1, y1 = _tx(*p1)
                    x2, y2 = _tx(*p2)
                    xm, ym = _tx(*pm)
                    sm.Create3PointArc(x1, y1, 0.0, x2, y2, 0.0, xm, ym, 0.0)
                elif et in ("SPLINE", "ELLIPSE"):
                    pts = list(ent.flattening(max(0.03, float(spline_tol_mm))))
                    if len(pts) < 2:
                        return
                    if bbox_filter_mm and not all(_in_box(p.x, p.y) for p in pts[:: max(1, len(pts) // 8)]):
                        return
                    flat = []
                    for p in pts:
                        px, py = _tx(p.x, p.y)
                        flat.extend([px, py, 0.0])
                    var_pts = win32com.client.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, flat)
                    sm.CreateSpline2(var_pts, True)
                elif et in ("LWPOLYLINE", "POLYLINE"):
                    try:
                        for sub in ent.virtual_entities():
                            _emit_entity(sub)
                    except Exception:
                        pass

            for e in msp:
                if e.dxftype() in ("TEXT", "MTEXT", "DIMENSION", "HATCH", "LEADER", "MLEADER", "POINT"):
                    continue
                if e.dxftype() == "INSERT":
                    try:
                        for sub in e.virtual_entities():
                            _emit_entity(sub)
                    except Exception:
                        pass
                else:
                    _emit_entity(e)

            sm.InsertSketch(True)
            sk = self._find_last_sketch(doc)
            assert sk, "DXF/样条草图导入后未找到有效草图特征。"
            return sk
        finally:
            sm.AddToDB = prev_db

    def _run_custom_script(self, doc, code: str, logs: List[str], source_dxf_path: str = ""):
        _validate_custom_script_ast(code)

        def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "math" and level == 0:
                return math
            raise ImportError(f"自定义脚本禁止导入模块: {name}")

        def _select_plane_helper(d, names):
            seq = [names] if isinstance(names, str) else list(names)
            lowered = [str(n).lower() for n in seq]
            if any("top" in n or "上" in n for n in lowered):
                return self._select_plane(d, "top")
            if any("right" in n or "右" in n for n in lowered):
                return self._select_plane(d, "right")
            return self._select_plane(d, "front")

        safe_builtins = {
            "abs": abs,
            "all": all,
            "any": any,
            "bool": bool,
            "dict": dict,
            "enumerate": enumerate,
            "float": float,
            "int": int,
            "isinstance": isinstance,
            "len": len,
            "list": list,
            "map": map,
            "max": max,
            "min": min,
            "pow": pow,
            "range": range,
            "reversed": reversed,
            "round": round,
            "set": set,
            "sorted": sorted,
            "str": str,
            "sum": sum,
            "tuple": tuple,
            "zip": zip,
            "Exception": Exception,
            "RuntimeError": RuntimeError,
            "ValueError": ValueError,
            "AssertionError": AssertionError,
            "TypeError": TypeError,
            "ZeroDivisionError": ZeroDivisionError,
            "KeyError": KeyError,
            "IndexError": IndexError,
            "print": lambda *a, **kw: logs.append(" ".join(str(x) for x in a)),
            "__import__": _safe_import,
        }

        sm = doc.SketchManager
        sm.AddToDB = True
        try:
            env = {
                "__builtins__": safe_builtins,
                "sw": self.sw,
                "doc": doc,
                "sm": sm,
                "fm": doc.FeatureManager,
                "empty": self._empty,
                "math": math,
                "VARIANT": win32com.client.VARIANT,
                "VT_ARRAY": pythoncom.VT_ARRAY,
                "VT_DISPATCH": pythoncom.VT_DISPATCH,
                "VT_R8": pythoncom.VT_R8,
                "VT_I4": pythoncom.VT_I4,
                "VT_BSTR": pythoncom.VT_BSTR,
                "VT_BYREF": pythoncom.VT_BYREF,
                "make_variant": lambda vt, val: win32com.client.VARIANT(vt, val),
                "unwrap": unwrap,
                "source_dxf_path": source_dxf_path,
                "import_dxf_sketch": lambda d, path=source_dxf_path, plane="front", **kw: self._import_dxf_sketch(d, path, plane=plane, **kw),
                "select_plane": _select_plane_helper,
                "find_last_sketch": self._find_last_sketch,
                "extrude_boss": self._extrude_boss,
                "extrude_cut_through_all": self._extrude_cut_through_all,
                "extrude_cut_blind": self._extrude_cut_blind,
                "revolve_boss": self._revolve_boss,
            }
            exec(code, env)
            logs.append("自定义 SolidWorks 建模脚本执行完成")
        finally:
            sm.AddToDB = False

    # ------------------------------------------------------------------
    # GB Engineering Drawing Generation
    # ------------------------------------------------------------------
    def _m2s(self, view, x_mm: float, y_mm: float, z_mm: float) -> Tuple[float, float]:
        mt = unwrap(view.ModelToViewTransform)
        d = mt.ArrayData
        x, y, z = x_mm / 1000.0, y_mm / 1000.0, z_mm / 1000.0
        s = d[12]
        return (
            float(s * (x * d[0] + y * d[3] + z * d[6]) + d[9]),
            float(s * (x * d[1] + y * d[4] + z * d[7]) + d[10]),
        )

    def _add_note(self, drw, text: str, x_mm: float, y_mm: float, font_mm: float = 3.5):
        drw.ClearSelection2(True)
        note = drw.InsertNote(text)
        if note:
            ann = unwrap(note.GetAnnotation)
            if ann:
                ann.SetPosition2(x_mm / 1000.0, y_mm / 1000.0, 0.0)
                tf = ann.GetTextFormat(0)
                if tf:
                    tf.CharHeight = font_mm / 1000.0
                    ann.SetTextFormat(0, False, tf)
        return note

    def _add_dim_model(
        self,
        drw,
        view,
        p1_mm,
        p2_mm,
        txt_mm,
        e1_type="EDGE",
        e2_type="EDGE",
        prefix="",
        suffix="",
        override_text=None,
    ):
        drw.ActivateView(view.Name)
        drw.ClearSelection2(True)
        s1 = self._m2s(view, *p1_mm)
        ok1 = drw.Extension.SelectByID2("", e1_type, s1[0], s1[1], 0.0, False, 0, self._empty, 0)
        if not ok1 and e1_type == "EDGE":
            ok1 = drw.Extension.SelectByID2("", "SILHOUETTE", s1[0], s1[1], 0.0, False, 0, self._empty, 0)
        if not ok1 and e1_type == "EDGE":
            ok1 = drw.Extension.SelectByID2("", "", s1[0], s1[1], 0.0, False, 0, self._empty, 0)
        ok2 = True
        if p2_mm is not None:
            s2 = self._m2s(view, *p2_mm)
            ok2 = drw.Extension.SelectByID2("", e2_type, s2[0], s2[1], 0.0, True, 0, self._empty, 0)
            if not ok2 and e2_type == "EDGE":
                ok2 = drw.Extension.SelectByID2("", "SILHOUETTE", s2[0], s2[1], 0.0, True, 0, self._empty, 0)
            if not ok2 and e2_type == "EDGE":
                ok2 = drw.Extension.SelectByID2("", "", s2[0], s2[1], 0.0, True, 0, self._empty, 0)
        if not (ok1 and ok2):
            return None
        dd = drw.AddDimension2(txt_mm[0] / 1000.0, txt_mm[1] / 1000.0, 0.0)
        if dd:
            try:
                if override_text is not None:
                    dd.SetText(0, override_text)
                else:
                    if prefix:
                        dd.SetText(1, prefix)
                    if suffix:
                        dd.SetText(2, suffix)
            except Exception:
                pass
        return dd

    def _add_centermark(self, drw, view, p_mm):
        drw.ActivateView(view.Name)
        drw.ClearSelection2(True)
        s = self._m2s(view, *p_mm)
        if drw.Extension.SelectByID2("", "EDGE", s[0], s[1], 0.0, False, 0, self._empty, 0):
            try:
                drw.InsertCenterMark3(0, False, False)
            except Exception:
                pass

    def _create_gb_drawing(
        self,
        part_path: str,
        view_names: dict,
        spec: BlueprintSpec,
        drw_path: str,
        pdf_path: str,
        dwg_path: str,
        drw_png_path: str,
        logs: List[str],
    ):
        use_a3 = spec.recommended_sheet_size == "A3" or spec.category in ("v_pulley", "plate_with_holes")
        role = "a3" if use_a3 else "a4"
        configured_tpl = self.cfg.drawing_a3_template if use_a3 else self.cfg.drawing_a4_template
        tpl = self._resolve_template(configured_tpl, role, logs=logs)

        drw = self.sw.NewDocument(tpl, 0, 0, 0)
        assert drw is not None, f"无法打开工程图模板: {tpl}"
        try:
            sheet = unwrap(drw.GetCurrentSheet)
            sh_props = unwrap(sheet.GetProperties2)
            sh_w_mm = sh_props[5] * 1000.0
            sh_h_mm = sh_props[6] * 1000.0

            num, den = parse_scale(spec.recommended_scale)
            scale_dec = num / den

            # Category-specialized views & annotations
            if spec.category == "v_pulley" and spec.v_pulley:
                vp = spec.v_pulley
                v_end = drw.CreateDrawViewFromModelView3(part_path, view_names["left"], (sh_w_mm * 0.61) / 1000.0, (sh_h_mm * 0.60) / 1000.0, 0.0)
                sheet.SetScale(num, den, False, False)
                if v_end:
                    v_end.UseSheetScale = 1
                _ = unwrap(drw.EditRebuild3)

                v_sec = None
                if v_end:
                    drw.ActivateView(v_end.Name)
                    rad_m = (vp.outer_diameter_mm / 2.0 + 10.0) / 1000.0
                    drw.SketchManager.CreateLine(0.0, -rad_m, 0.0, 0.0, rad_m, 0.0)
                    v_sec = drw.CreateSectionViewAt5((sh_w_mm * 0.27) / 1000.0, (sh_h_mm * 0.60) / 1000.0, 0.0, "A", 0, None, 0.0)
                    if v_sec:
                        v_sec.UseSheetScale = 1

                v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * 0.87) / 1000.0, (sh_h_mm * 0.69) / 1000.0, 0.0)
                if v_iso:
                    v_iso.ScaleDecimal = min(0.5, scale_dec * 0.45)
                    v_iso.SetDisplayMode4(False, 3, False, True, False)

                _ = unwrap(drw.EditRebuild3)

                if v_sec:
                    p_hub = self._m2s(v_sec, 0, vp.hub_diameter_mm / 2.0, 0)
                    p_rim = self._m2s(v_sec, vp.total_width_mm, vp.outer_diameter_mm / 2.0, 0)
                    x_min = min(p_hub[0], p_rim[0]) * 1000.0
                    x_max = max(p_hub[0], p_rim[0]) * 1000.0
                    xc = (x_min + x_max) / 2.0
                    yc = self._m2s(v_sec, vp.total_width_mm / 2.0, 0, 0)[1] * 1000.0
                    r_out_s = (vp.outer_diameter_mm / 2.0) * scale_dec
                    y_top, y_bot = yc + r_out_s, yc - r_out_s

                    # Bore axis centerline
                    drw.ActivateView(v_sec.Name)
                    s1 = self._m2s(v_sec, vp.total_width_mm / 2.0, vp.bore_diameter_mm / 2.0, 0)
                    s2 = self._m2s(v_sec, vp.total_width_mm / 2.0, -vp.bore_diameter_mm / 2.0, 0)
                    drw.ClearSelection2(True)
                    drw.Extension.SelectByID2("", "EDGE", s1[0], s1[1], 0.0, False, 0, self._empty, 0)
                    drw.Extension.SelectByID2("", "EDGE", s2[0], s2[1], 0.0, True, 0, self._empty, 0)
                    try:
                        drw.InsertCenterLine2()
                    except Exception:
                        pass

                    # Lift A-A label clear of top dimensions
                    try:
                        for n in unwrap(v_sec.GetNotes) or []:
                            if "A" in str(unwrap(n.GetText)):
                                unwrap(n.GetAnnotation).SetPosition2(xc / 1000.0, (y_top + 36) / 1000.0, 0.0)
                    except Exception:
                        pass

                    # Axial & radial dimensions
                    rim_x0 = (vp.total_width_mm - vp.rim_width_mm) if vp.hub_side == "left" else 0.0
                    rim_x1 = vp.total_width_mm if vp.hub_side in ("left", "none") else vp.rim_width_mm
                    self._add_dim_model(drw, v_sec, (rim_x0, -vp.root_diameter_mm * 0.4, 0), (rim_x1, -vp.root_diameter_mm * 0.4, 0), (xc, y_bot - 12))
                    self._add_dim_model(drw, v_sec, (0, -vp.hub_diameter_mm * 0.35, 0), (vp.total_width_mm, -vp.hub_diameter_mm * 0.45, 0), (xc, y_bot - 24))
                    self._add_dim_model(drw, v_sec, (rim_x1 - 3, vp.outer_diameter_mm / 2.0, 0), (rim_x1 - 3, -vp.outer_diameter_mm / 2.0, 0), (x_max + 28, yc), prefix="<MOD-DIAM>")
                    g_last = rim_x1 - vp.right_groove_offset_mm
                    self._add_dim_model(drw, v_sec, (g_last, vp.root_diameter_mm / 2.0, 0), (g_last, -vp.root_diameter_mm / 2.0, 0), (x_max + 14, yc), prefix="<MOD-DIAM>")
                    if vp.hub_diameter_mm > vp.bore_diameter_mm:
                        hx_probe = (rim_x0 / 2.0) if rim_x0 > 1 else (vp.total_width_mm - 2)
                        self._add_dim_model(drw, v_sec, (hx_probe, vp.hub_diameter_mm / 2.0, 0), (hx_probe, -vp.hub_diameter_mm / 2.0, 0), (x_min - 22, yc), prefix="<MOD-DIAM>")

                    # Groove pitch & angle
                    half_ang = math.radians(vp.groove_angle_deg / 2.0)
                    hw_out = vp.datum_width_mm / 2.0 + (vp.outer_diameter_mm - vp.pitch_diameter_mm) / 2.0 * math.tan(half_ang)
                    hw_root = max(0.5, vp.datum_width_mm / 2.0 - (vp.pitch_diameter_mm - vp.root_diameter_mm) / 2.0 * math.tan(half_ang))
                    y_mid_flank = (vp.outer_diameter_mm + vp.root_diameter_mm) / 4.0
                    g_x_mid = self._m2s(v_sec, g_last, vp.outer_diameter_mm / 2.0, 0)[0] * 1000.0
                    self._add_dim_model(drw, v_sec, (g_last - (hw_out + hw_root) / 2.0, y_mid_flank, 0), (g_last + (hw_out + hw_root) / 2.0, y_mid_flank, 0), (g_x_mid - 10, y_top + 22), suffix=vp.groove_angle_tol)
                    if vp.groove_count >= 2:
                        g_prev = g_last - vp.groove_pitch_mm
                        gx_p = self._m2s(v_sec, (g_prev + g_last) / 2.0, vp.outer_diameter_mm / 2.0, 0)[0] * 1000.0
                        self._add_dim_model(drw, v_sec, (g_prev - hw_root, vp.root_diameter_mm / 2.0, 0), (g_last - hw_root, vp.root_diameter_mm / 2.0, 0), (gx_p, y_top + 10), e1_type="VERTEX", e2_type="VERTEX", suffix=vp.groove_pitch_tol)

                if v_end:
                    ec = self._m2s(v_end, 0, 0, 0)
                    ecx, ecy = ec[0] * 1000.0, ec[1] * 1000.0
                    self._add_dim_model(drw, v_end, (0, -vp.bore_diameter_mm / 2.0, 0), None, (ecx - 50, ecy - 50), suffix=vp.bore_tolerance)
                    if vp.keyway_width_mm > 0.1 and vp.keyway_total_height_mm > vp.bore_diameter_mm:
                        kw_top = vp.keyway_total_height_mm - vp.bore_diameter_mm / 2.0
                        kw_mid = (vp.bore_diameter_mm / 2.0 + kw_top) / 2.0
                        self._add_dim_model(drw, v_end, (0, kw_mid, -vp.keyway_width_mm / 2.0), (0, kw_mid, vp.keyway_width_mm / 2.0), (ecx, ecy + 46), suffix=vp.keyway_width_tol)
                        self._add_dim_model(drw, v_end, (0, kw_top, 0), (0, -vp.bore_diameter_mm / 2.0, 0), (ecx + 46, ecy + 2), override_text=f"{vp.keyway_total_height_mm:g} ({vp.keyway_height_tol})")
                    self._add_centermark(drw, v_end, (vp.total_width_mm, 0, vp.outer_diameter_mm / 2.0))

            elif spec.category == "plate_with_holes" and spec.plate:
                p = spec.plate
                # Auto choose clean scale if recommended doesn't fit nicely
                max_draw_w = sh_w_mm * 0.66
                if p.length_mm * scale_dec > max_draw_w:
                    den = math.ceil(p.length_mm / max_draw_w)
                    num, scale_dec = 1.0, 1.0 / den

                v_front = drw.CreateDrawViewFromModelView3(part_path, view_names["front"], (sh_w_mm * 0.44) / 1000.0, (sh_h_mm * 0.76) / 1000.0, 0.0)
                sheet.SetScale(num, den, False, False)
                if v_front:
                    v_front.UseSheetScale = 1
                _ = unwrap(drw.EditRebuild3)

                v_right = drw.CreateUnfoldedViewAt3((sh_w_mm * 0.87) / 1000.0, (sh_h_mm * 0.76) / 1000.0, 0.0, False)
                if v_right:
                    v_right.UseSheetScale = 1

                v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * 0.37) / 1000.0, (sh_h_mm * 0.42) / 1000.0, 0.0)
                if v_iso:
                    v_iso.ScaleDecimal = min(0.25, scale_dec * 0.75)
                    v_iso.SetDisplayMode4(False, 3, False, True, False)

                _ = unwrap(drw.EditRebuild3)

                if v_front:
                    L, W, t = p.length_mm, p.width_mm, p.thickness_mm
                    p_bl = self._m2s(v_front, -L / 2.0, 0, t)
                    p_tr = self._m2s(v_front, L / 2.0, W, t)
                    x0, y0 = p_bl[0] * 1000.0, p_bl[1] * 1000.0
                    x1, y1 = p_tr[0] * 1000.0, p_tr[1] * 1000.0
                    xc, yc = (x0 + x1) / 2.0, (y0 + y1) / 2.0

                    self._add_dim_model(drw, v_front, (-L / 2.0, W / 2.0, t), (L / 2.0, W / 2.0, t), (xc, y0 - 24))
                    # Pick an X clear of any holes near bottom edge so height always measures exact W (not W - hole_y)
                    probe_x = L * 0.13
                    self._add_dim_model(drw, v_front, (probe_x, W, t), (probe_x, 0, t), (x1 + 16, yc))

                    if p.holes:
                        # Group holes by Y row so multi-row plates dimension cleanly without diagonal crossing
                        rows: dict = {}
                        for h in p.holes:
                            hx = (h.x_mm - L / 2.0) if p.origin_mode == "bottom_left" else h.x_mm
                            rows.setdefault(round(h.y_mm, 1), []).append((hx, h.y_mm, h.diameter_mm))

                        all_h_pts = []
                        sorted_ys = sorted(rows.keys())
                        first_row = sorted(rows[sorted_ys[0]], key=lambda item: item[0])
                        h0 = first_row[0]
                        prefix_h = f"{len(p.holes)}×<MOD-DIAM>" if len(p.holes) > 1 else "<MOD-DIAM>"
                        self._add_dim_model(drw, v_front, (h0[0], h0[1] + h0[2] / 2.0, t), None, (x0 + 12, y1 + 15), prefix=prefix_h)

                        # Chain horizontal pitches along the bottom-most row
                        for i in range(len(first_row) - 1):
                            ha, hb = first_row[i], first_row[i + 1]
                            if abs(hb[0] - ha[0]) > 1.0:
                                mid_x = self._m2s(v_front, (ha[0] + hb[0]) / 2.0, ha[1], t)[0] * 1000.0
                                self._add_dim_model(drw, v_front, (ha[0], ha[1] + ha[2] / 2.0, t), (hb[0], hb[1] + hb[2] / 2.0, t), (mid_x, y0 - 12))
                        h_last = first_row[-1]
                        mid_r = self._m2s(v_front, (h_last[0] + L / 2.0) / 2.0, h_last[1], t)[0] * 1000.0
                        self._add_dim_model(drw, v_front, (h_last[0], h_last[1] + h_last[2] / 2.0, t), (L / 2.0, W / 2.0, t), (mid_r, y0 - 12))

                        # Vertical offset from bottom edge for each distinct row (up to 3 rows)
                        for r_idx, yk in enumerate(sorted_ys[:3]):
                            rep = sorted(rows[yk], key=lambda item: item[0])[0]
                            self._add_dim_model(drw, v_front, (rep[0], rep[1] + rep[2] / 2.0, t), (-L / 2.0 + 20, 0, t), (x0 - 14 - r_idx * 10, y0 + 2 + r_idx * 10))

                        for yk in sorted_ys:
                            all_h_pts.extend(rows[yk])
                        for hx, hy, hd in all_h_pts:
                            self._add_centermark(drw, v_front, (hx, hy + hd / 2.0, t))

                if v_right:
                    L, W, t = p.length_mm, p.width_mm, p.thickness_mm
                    p_rl = self._m2s(v_right, L / 2.0, W / 2.0, 0)
                    p_rr = self._m2s(v_right, L / 2.0, W / 2.0, t)
                    ry_bot = self._m2s(v_right, L / 2.0, 0, 0)[1] * 1000.0
                    self._add_dim_model(drw, v_right, (L / 2.0, W / 2.0, 0), (L / 2.0, W / 2.0, t), ((p_rl[0] + p_rr[0]) * 500.0, ry_bot - 14), prefix="t=")

            elif spec.category == "shaft_or_bolt" and spec.shaft_or_bolt:
                s = spec.shaft_or_bolt
                L = sum(st.length_mm for st in s.steps) or s.total_length_mm
                max_draw_w = sh_w_mm * 0.62
                if L * scale_dec > max_draw_w:
                    den = math.ceil(L / max_draw_w)
                    num, scale_dec = 1.0, 1.0 / den

                v_front = drw.CreateDrawViewFromModelView3(part_path, view_names["front"], (sh_w_mm * 0.42) / 1000.0, (sh_h_mm * 0.74) / 1000.0, 0.0)
                sheet.SetScale(num, den, False, False)
                if v_front:
                    v_front.UseSheetScale = 1
                _ = unwrap(drw.EditRebuild3)

                v_right = drw.CreateUnfoldedViewAt3((sh_w_mm * 0.85) / 1000.0, (sh_h_mm * 0.74) / 1000.0, 0.0, False)
                if v_right:
                    v_right.UseSheetScale = 1

                v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * 0.23) / 1000.0, (sh_h_mm * 0.42) / 1000.0, 0.0)
                if v_iso:
                    v_iso.ScaleDecimal = min(0.55, scale_dec * 0.55)
                    v_iso.SetDisplayMode4(False, 3, False, True, False)

                try:
                    drw.Extension.SetUserPreferenceToggle(29, 0, True)
                    drw.InsertModelAnnotations3(0, 16, True, True, False, False)
                except Exception:
                    pass

                _ = unwrap(drw.EditRebuild3)

                if v_front:
                    p_l = self._m2s(v_front, 0, 0, 0)
                    p_r = self._m2s(v_front, L, 0, 0)
                    x0, x1 = p_l[0] * 1000.0, p_r[0] * 1000.0
                    yc = p_l[1] * 1000.0
                    r0 = s.steps[0].diameter_mm / 2.0
                    r_end = s.steps[-1].diameter_mm / 2.0
                    # Probe slightly outside the left/right chamfered end faces (-0.4 / L+0.4)
                    # so SelectByID2 always snaps to the true x=0 and x=L end faces instead of chamfer shoulders!
                    self._add_dim_model(drw, v_front, (-0.4, 0, 0), (L + 0.4, 0, 0), ((x0 + x1) / 2.0, yc - 25))
                    # Multi-step axial lengths & step diameters (use top/bottom horizontal silhouette edges at step midpoint!)
                    cx_step = 0.0
                    for idx_st, st in enumerate(s.steps):
                        x_next = cx_step + st.length_mm
                        x_mid = (cx_step + x_next) / 2.0
                        mid_s = self._m2s(v_front, x_mid, 0, 0)[0] * 1000.0
                        r_st = st.diameter_mm / 2.0
                        if len(s.steps) > 1 and idx_st < len(s.steps) - 1:
                            p_left_x = -0.4 if idx_st == 0 else cx_step
                            p_left_y = 0.0 if idx_st == 0 else r_st * 0.5
                            self._add_dim_model(drw, v_front, (p_left_x, p_left_y, 0), (x_next, r_st * 0.5, 0), (mid_s, yc - 14))
                        # Step diameter: pick this step's unique exposed vertical face (shoulder > neighbor radius)
                        # so SelectByID2 selects ONLY this cylinder's exact diameter edge (zero overlap with adjacent steps!)
                        r_prev = s.steps[idx_st - 1].diameter_mm / 2.0 if idx_st > 0 else 0.0
                        r_next = s.steps[idx_st + 1].diameter_mm / 2.0 if idx_st < len(s.steps) - 1 else 0.0
                        if idx_st == 0 and len(s.steps) > 1:
                            txt_pos = (x0 - 18, yc)
                        elif idx_st == len(s.steps) - 1:
                            txt_pos = (x1 + 16, yc)
                        else:
                            txt_pos = (mid_s, yc + r_st * scale_dec + 14 + (idx_st % 2) * 8)

                        if r_st > r_prev + 0.05:
                            px_d = cx_step + (st.left_chamfer_mm if st.left_chamfer_mm > 0.01 else 0.0)
                            py_d = (r_st + r_prev) / 2.0
                        elif r_st > r_next + 0.05:
                            px_d = x_next - (st.right_chamfer_mm if st.right_chamfer_mm > 0.01 else 0.0)
                            py_d = (r_st + r_next) / 2.0
                        else:
                            px_d = x_next - (st.right_chamfer_mm if st.right_chamfer_mm > 0.01 else 0.0)
                            py_d = r_st * 0.5

                        if st.is_threaded:
                            self._add_dim_model(drw, v_front, (px_d, py_d, 0), None, txt_pos, override_text=st.thread_spec or f"M{st.diameter_mm:g}")
                        else:
                            self._add_dim_model(drw, v_front, (px_d, py_d, 0), None, txt_pos, prefix="<MOD-DIAM>", suffix=st.tolerance or "")
                        cx_step = x_next
                    # Draw full-span horizontal centerline AFTER dimensioning so it never intercepts edge picks
                    drw.ActivateView(v_front.Name)
                    vp = unwrap(v_front.Position)
                    drw.SketchManager.CreateCenterLine(p_l[0] - vp[0] - 0.006, 0.0, 0.0, p_r[0] - vp[0] + 0.006, 0.0, 0.0)

                if v_right:
                    self._add_centermark(drw, v_right, (L, 0, s.steps[-1].diameter_mm / 2.0))

            elif spec.category == "bushing_or_flange" and spec.bushing_or_flange:
                bf = spec.bushing_or_flange
                max_dim = max(bf.outer_diameter_mm, bf.total_length_mm)
                if max_dim * scale_dec > sh_h_mm * 0.45:
                    den = math.ceil(max_dim / (sh_h_mm * 0.42))
                    num, scale_dec = 1.0, 1.0 / den

                v_end = drw.CreateDrawViewFromModelView3(part_path, view_names["left"], (sh_w_mm * 0.62) / 1000.0, (sh_h_mm * 0.64) / 1000.0, 0.0)
                sheet.SetScale(num, den, False, False)
                if v_end:
                    v_end.UseSheetScale = 1
                _ = unwrap(drw.EditRebuild3)

                v_sec = None
                if v_end:
                    drw.ActivateView(v_end.Name)
                    rad_m = (bf.outer_diameter_mm / 2.0 + 8.0) / 1000.0
                    drw.SketchManager.CreateLine(0.0, -rad_m, 0.0, 0.0, rad_m, 0.0)
                    v_sec = drw.CreateSectionViewAt5((sh_w_mm * 0.28) / 1000.0, (sh_h_mm * 0.64) / 1000.0, 0.0, "A", 0, None, 0.0)
                    if v_sec:
                        v_sec.UseSheetScale = 1

                v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * 0.86) / 1000.0, (sh_h_mm * 0.72) / 1000.0, 0.0)
                if v_iso:
                    v_iso.ScaleDecimal = min(0.55, scale_dec * 0.55)
                    v_iso.SetDisplayMode4(False, 3, False, True, False)
                _ = unwrap(drw.EditRebuild3)

                if v_sec:
                    p0 = self._m2s(v_sec, 0, bf.outer_diameter_mm / 2.0, 0)
                    p1 = self._m2s(v_sec, bf.total_length_mm, bf.outer_diameter_mm / 2.0, 0)
                    x_min, x_max = min(p0[0], p1[0]) * 1000.0, max(p0[0], p1[0]) * 1000.0
                    xc = (x_min + x_max) / 2.0
                    yc = self._m2s(v_sec, bf.total_length_mm / 2.0, 0, 0)[1] * 1000.0
                    r_s = (bf.outer_diameter_mm / 2.0) * scale_dec
                    r_out = bf.outer_diameter_mm / 2.0
                    r_bore = max(0.0, bf.bore_diameter_mm / 2.0)
                    has_hub = bf.hub_diameter_mm > 0.1 and 0 < bf.hub_length_mm < bf.total_length_mm
                    r_right = (bf.hub_diameter_mm / 2.0) if has_hub else r_out
                    y_probe_l = (r_bore + r_out) / 2.0
                    y_probe_r = (r_bore + r_right) / 2.0
                    # Bore centerline
                    if bf.bore_diameter_mm > 0.1:
                        drw.ActivateView(v_sec.Name)
                        sc1 = self._m2s(v_sec, bf.total_length_mm / 2.0, r_bore, 0)
                        sc2 = self._m2s(v_sec, bf.total_length_mm / 2.0, -r_bore, 0)
                        drw.ClearSelection2(True)
                        drw.Extension.SelectByID2("", "EDGE", sc1[0], sc1[1], 0.0, False, 0, self._empty, 0)
                        drw.Extension.SelectByID2("", "EDGE", sc2[0], sc2[1], 0.0, True, 0, self._empty, 0)
                        try:
                            drw.InsertCenterLine2()
                        except Exception:
                            pass
                    # Total length + flange thickness (if stepped)
                    self._add_dim_model(drw, v_sec, (0, y_probe_l, 0), (bf.total_length_mm, y_probe_r, 0), (xc, yc - r_s - 20))
                    if has_hub:
                        flange_l = bf.total_length_mm - bf.hub_length_mm
                        xf_mid = self._m2s(v_sec, flange_l / 2.0, 0, 0)[0] * 1000.0
                        self._add_dim_model(drw, v_sec, (0, y_probe_l, 0), (flange_l, (r_right + r_out) / 2.0, 0), (xf_mid, yc - r_s - 10))
                        # Hub OD
                        self._add_dim_model(drw, v_sec, (flange_l + bf.hub_length_mm / 2.0, r_right, 0), (flange_l + bf.hub_length_mm / 2.0, -r_right, 0), (x_max + 14, yc), prefix="<MOD-DIAM>")
                    # Outer flange OD
                    x_od_probe = (bf.total_length_mm - bf.hub_length_mm) / 2.0 if has_hub else bf.total_length_mm / 2.0
                    self._add_dim_model(drw, v_sec, (x_od_probe, r_out, 0), (x_od_probe, -r_out, 0), (x_max + (26 if has_hub else 18), yc), prefix="<MOD-DIAM>")
                    if bf.bore_diameter_mm > 0.1:
                        self._add_dim_model(drw, v_sec, (bf.total_length_mm / 2.0, r_bore, 0), (bf.total_length_mm / 2.0, -r_bore, 0), (x_min - 18, yc), prefix="<MOD-DIAM>")
                if v_end:
                    ec = self._m2s(v_end, 0, 0, 0)
                    ecx, ecy = ec[0] * 1000.0, ec[1] * 1000.0
                    self._add_centermark(drw, v_end, (0, 0, bf.outer_diameter_mm / 2.0))
                    if bf.bolt_hole_count > 0 and bf.bolt_circle_diameter_mm > 0 and bf.bolt_hole_diameter_mm > 0:
                        hr_x = bf.bolt_circle_diameter_mm / 2.0 + bf.bolt_hole_diameter_mm / 2.0
                        self._add_dim_model(drw, v_end, (0, 0, hr_x), None, (ecx + 38, ecy + 36), prefix=f"{bf.bolt_hole_count}×<MOD-DIAM>")

            elif spec.category == "profile_tube" and spec.profile_tube:
                pt = spec.profile_tube
                max_draw_w = sh_w_mm * 0.58
                if pt.length_mm * scale_dec > max_draw_w:
                    den = math.ceil(pt.length_mm / max_draw_w)
                    num, scale_dec = 1.0, 1.0 / den

                v_front = drw.CreateDrawViewFromModelView3(part_path, view_names["front"], (sh_w_mm * 0.38) / 1000.0, (sh_h_mm * 0.72) / 1000.0, 0.0)
                sheet.SetScale(num, den, False, False)
                if v_front:
                    v_front.UseSheetScale = 1
                _ = unwrap(drw.EditRebuild3)

                v_right = drw.CreateUnfoldedViewAt3((sh_w_mm * 0.80) / 1000.0, (sh_h_mm * 0.72) / 1000.0, 0.0, False)
                if v_right:
                    v_right.UseSheetScale = 1

                v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * 0.28) / 1000.0, (sh_h_mm * 0.38) / 1000.0, 0.0)
                if v_iso:
                    v_iso.ScaleDecimal = min(0.35, scale_dec * 0.75)
                    v_iso.SetDisplayMode4(False, 3, False, True, False)
                _ = unwrap(drw.EditRebuild3)

                if v_front:
                    L, H, W = pt.length_mm, pt.height_mm, pt.width_mm
                    pl = self._m2s(v_front, -L / 2.0, -H / 2.0, W / 2.0)
                    pr = self._m2s(v_front, L / 2.0, H / 2.0, W / 2.0)
                    xc = (pl[0] + pr[0]) * 500.0
                    y0 = min(pl[1], pr[1]) * 1000.0
                    self._add_dim_model(drw, v_front, (-L / 2.0, 0, W / 2.0), (L / 2.0, 0, W / 2.0), (xc, y0 - 16))
                if v_right:
                    L, H, W, t_wall = pt.length_mm, pt.height_mm, pt.width_mm, pt.wall_thickness_mm
                    ec = self._m2s(v_right, L / 2.0, 0, 0)
                    ecx, ecy = ec[0] * 1000.0, ec[1] * 1000.0
                    if pt.profile_type == "round_pipe":
                        self._add_dim_model(drw, v_right, (L / 2.0, 0, W / 2.0), None, (ecx + 22, ecy + 22), prefix="<MOD-DIAM>")
                    else:
                        # Probe slightly outside the outer walls so SelectByID2 strictly snaps to outer walls (never inner hollow walls!)
                        pad = max(0.8, min(t_wall * 0.25, 1.5))
                        self._add_dim_model(drw, v_right, (L / 2.0, 0, -(W / 2.0 + pad)), (L / 2.0, 0, W / 2.0 + pad), (ecx, ecy - H * scale_dec / 2.0 - 14))
                        self._add_dim_model(drw, v_right, (L / 2.0, H / 2.0 + pad, 0), (L / 2.0, -(H / 2.0 + pad), 0), (ecx + W * scale_dec / 2.0 + 16, ecy))

            else:
                # Smart auto-scaled views for custom_script parts using actual 3D bounding box & feature type!
                bbox = view_names.get("_bbox_mm")
                bbox_raw = view_names.get("_bbox_raw_mm")
                is_revolved = bool(view_names.get("_has_revolve")) and bbox and abs(bbox[1] - bbox[2]) < max(bbox[1], bbox[2], 1.0) * 0.15

                if is_revolved and bbox:
                    dx, dy, dz = bbox
                    max_d = max(dy, dz)
                    need_den = max(max_d / (sh_h_mm * 0.44), (dx + max_d) / (sh_w_mm * 0.62), 1.0)
                    if need_den > 1.0:
                        for std_den in (1.5, 2, 2.5, 4, 5, 10, 20):
                            if std_den >= need_den:
                                num, den = 1.0, float(std_den)
                                scale_dec = num / den
                                break

                    v_end = drw.CreateDrawViewFromModelView3(part_path, view_names["left"], (sh_w_mm * 0.60) / 1000.0, (sh_h_mm * 0.64) / 1000.0, 0.0)
                    sheet.SetScale(num, den, False, False)
                    if v_end:
                        v_end.UseSheetScale = 1
                    _ = unwrap(drw.EditRebuild3)

                    v_sec = None
                    if v_end:
                        drw.ActivateView(v_end.Name)
                        rad_m = (max_d / 2.0 + 8.0) / 1000.0
                        drw.SketchManager.CreateLine(0.0, -rad_m, 0.0, 0.0, rad_m, 0.0)
                        v_sec = drw.CreateSectionViewAt5((sh_w_mm * 0.27) / 1000.0, (sh_h_mm * 0.64) / 1000.0, 0.0, "A", 0, None, 0.0)
                        if v_sec:
                            v_sec.UseSheetScale = 1

                    v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * 0.85) / 1000.0, (sh_h_mm * 0.72) / 1000.0, 0.0)
                    if v_iso:
                        v_iso.ScaleDecimal = min(0.65, scale_dec * 0.65)
                        v_iso.SetDisplayMode4(False, 3, False, True, False)
                    _ = unwrap(drw.EditRebuild3)

                    if v_sec and bbox_raw:
                        xmin_b, ymin_b, zmin_b, xmax_b, ymax_b, zmax_b = bbox_raw
                        p_l = self._m2s(v_sec, xmin_b, 0, 0)
                        p_r = self._m2s(v_sec, xmax_b, 0, 0)
                        sx_min, sx_max = min(p_l[0], p_r[0]) * 1000.0, max(p_l[0], p_r[0]) * 1000.0
                        sxc = (sx_min + sx_max) / 2.0
                        syc = p_l[1] * 1000.0
                        r_s = (max_d / 2.0) * scale_dec
                        # Overall axial width on section view
                        self._add_dim_model(drw, v_sec, (xmin_b - 0.5, 0, 0), (xmax_b + 0.5, 0, 0), (sxc, syc - r_s - 16))
                        # Keep A-A label cleanly below top-left border box
                        try:
                            for n in unwrap(v_sec.GetNotes) or []:
                                if "A" in str(unwrap(n.GetText)):
                                    unwrap(n.GetAnnotation).SetPosition2(sxc / 1000.0, min((syc + r_s + 14), sh_h_mm - 26.0) / 1000.0, 0.0)
                        except Exception:
                            pass
                    if v_end and bbox_raw:
                        ec = self._m2s(v_end, bbox_raw[0], 0, 0)
                        ecx, ecy = ec[0] * 1000.0, ec[1] * 1000.0
                        r_s = (max_d / 2.0) * scale_dec
                        # Dimension exact outer circle diameter on End View top-left whitespace (clear of isometric!)
                        self._add_dim_model(drw, v_end, (bbox_raw[0], 0, bbox_raw[5]), None, (ecx - r_s - 8, ecy + r_s + 8))
                        self._add_centermark(drw, v_end, (bbox_raw[0], 0, bbox_raw[5]))
                else:
                    if bbox:
                        dx, dy, dz = bbox
                        max_w_span = max(dx, dz, 10.0)
                        max_h_span = max(dy, dz, 10.0)
                        need_den = max(max_w_span / (sh_w_mm * 0.34), max_h_span / (sh_h_mm * 0.38), 1.0)
                        if need_den > 1.0:
                            for std_den in (1.5, 2, 2.5, 4, 5, 10, 20):
                                if std_den >= need_den:
                                    num, den = 1.0, float(std_den)
                                    scale_dec = num / den
                                    break

                    v_front = drw.CreateDrawViewFromModelView3(part_path, view_names["front"], (sh_w_mm * 0.28) / 1000.0, (sh_h_mm * 0.68) / 1000.0, 0.0)
                    sheet.SetScale(num, den, False, False)
                    if v_front:
                        v_front.UseSheetScale = 1
                    _ = unwrap(drw.EditRebuild3)
                    v_right = drw.CreateUnfoldedViewAt3((sh_w_mm * 0.60) / 1000.0, (sh_h_mm * 0.68) / 1000.0, 0.0, False)
                    if v_right:
                        v_right.UseSheetScale = 1
                    v_top = drw.CreateUnfoldedViewAt3((sh_w_mm * 0.28) / 1000.0, (sh_h_mm * 0.35) / 1000.0, 0.0, False)
                    if v_top:
                        v_top.UseSheetScale = 1
                    v_iso = drw.CreateDrawViewFromModelView3(part_path, view_names["iso"], (sh_w_mm * 0.84) / 1000.0, (sh_h_mm * 0.72) / 1000.0, 0.0)
                    if v_iso:
                        v_iso.ScaleDecimal = min(0.55, scale_dec * 0.75)
                        v_iso.SetDisplayMode4(False, 3, False, True, False)
                    try:
                        drw.InsertModelAnnotations3(0, 32768 + 8 + 16, True, True, False, False)
                    except Exception:
                        pass

            # Technical requirements block & roughness corner note
            tech_lines = ["技术要求："]
            if spec.technical_notes:
                for idx, line in enumerate(spec.technical_notes, start=1):
                    clean = re.sub(r"^\d+[\.、\s]+", "", line.strip())
                    tech_lines.append(f"{idx}. {clean}")
            else:
                tech_lines.append(f"1. 材料：{spec.material}；")
                if spec.heat_treatment:
                    tech_lines.append(f"2. {spec.heat_treatment}；")
                tech_lines.append(f"3. 其余表面粗糙度 {spec.default_roughness}，锐边倒钝；未注公差按 GB/T 1804-m。")

            if use_a3:
                tech_x, tech_y = 32.0, 68.0
            elif spec.category == "bushing_or_flange" or view_names.get("_has_revolve"):
                tech_x, tech_y = 32.0, 82.0
            else:
                tech_x, tech_y = 146.0, 104.0
            self._add_note(drw, "\n".join(tech_lines), tech_x, tech_y, font_mm=3.5 if use_a3 else 3.1)
            self._add_note(drw, f"其余 {spec.default_roughness}\n锐边倒钝", sh_w_mm - 56.0, sh_h_mm - 14.0, font_mm=3.5)

            _ = unwrap(drw.EditRebuild3)
            drw.ForceRebuild3(False)
            errs_act = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
            try:
                self.sw.ActivateDoc3(unwrap(drw.GetTitle), False, 0, errs_act)
            except Exception as exc:
                logger.debug("ActivateDoc3 on drawing skipped: %s", exc)
            if self.cfg.sw_headless_mode:
                try:
                    _ = unwrap(drw.ViewZoomtofit2)
                except Exception as exc:
                    logger.debug("ViewZoomtofit2 on headless drawing skipped: %s", exc)
            else:
                _ = unwrap(drw.ViewZoomtofit2)

            saved_names = []
            if self.cfg.export_slddrw and drw_path:
                self._save_doc_silent(drw, drw_path, logs)
                saved_names.append(Path(drw_path).name)
            if self.cfg.export_pdf and pdf_path:
                self._save_doc_silent(drw, pdf_path, logs)
                saved_names.append(Path(pdf_path).name)
            if self.cfg.export_dwg and dwg_path:
                self._save_doc_silent(drw, dwg_path, logs)
                saved_names.append(Path(dwg_path).name)
            actual_drw_png = self._export_preview_png(drw, drw_png_path, "工程图", logs)
            if saved_names:
                logs.append(f"已生成国标工程图: {' & '.join(saved_names)}")
            elif actual_drw_png:
                logs.append(f"已生成国标工程图: {Path(actual_drw_png).name}")
            else:
                logs.append("已完成国标工程图构建（未导出预览图）")
            return actual_drw_png
        finally:
            self.sw.CloseDoc(unwrap(drw.GetTitle))

    # ------------------------------------------------------------------
    # Full Part + Drawing Entry Point
    # ------------------------------------------------------------------
    def build_part_and_drawing(
        self,
        spec: BlueprintSpec,
        custom_script: str = "",
        source_dxf_path: str = "",
        log_cb: Optional[Callable[[str], None]] = None,
        output_subdir: str = "",
        preview_tag: str = "",
    ) -> BuildOutput:
        self.ensure_connected()
        logs: List[str] = []

        def emit(msg: str):
            logs.append(msg)
            if log_cb:
                log_cb(msg)

        out_root = Path(self.cfg.output_dir)
        parts_dir = self.cfg.resolve_parts_dir()
        drws_dir = self.cfg.resolve_drawings_dir()
        subdir_clean = ""
        if output_subdir and output_subdir.strip():
            subdir_clean = sanitize_filename(
                output_subdir.replace("/", "_").replace("\\", "_")
            ).strip(". ")[:48]
            if subdir_clean and subdir_clean not in (".", ".."):
                cand_parts = (parts_dir / subdir_clean).resolve()
                cand_drws = (drws_dir / subdir_clean).resolve()
                if cand_parts.is_relative_to(parts_dir.resolve()) and cand_drws.is_relative_to(drws_dir.resolve()):
                    parts_dir = parts_dir / subdir_clean
                    drws_dir = drws_dir / subdir_clean
        prev_dir = out_root / "_previews"
        for d in (out_root, parts_dir, drws_dir, prev_dir):
            d.mkdir(parents=True, exist_ok=True)

        base_name = sanitize_filename(f"{spec.drawing_number}_{spec.part_name}")
        prev_suffix = f"_{sanitize_filename(preview_tag)[:16]}" if (preview_tag and preview_tag.strip()) else ""
        need_keep_prt = bool(self.cfg.export_sldprt or self.cfg.export_slddrw)
        need_drw = bool(self.cfg.export_slddrw or self.cfg.export_pdf or self.cfg.export_dwg)
        if not (need_keep_prt or self.cfg.export_step or need_drw):
            raise ValueError("当前设置未勾选任何导出类型（SLDPRT / STEP / SLDDRW / PDF / DWG），请至少勾选一项。")

        actual_part_path = str(parts_dir / f"{base_name}.SLDPRT") if need_keep_prt else str(prev_dir / f"_tmp_{base_name}{prev_suffix}.SLDPRT")
        step_path = str(parts_dir / f"{base_name}.STEP") if self.cfg.export_step else ""
        drw_path = str(drws_dir / f"{base_name}.SLDDRW") if self.cfg.export_slddrw else ""
        pdf_path = str(drws_dir / f"{base_name}.pdf") if self.cfg.export_pdf else ""
        dwg_path = str(drws_dir / f"{base_name}.dwg") if self.cfg.export_dwg else ""
        prev_3d = str(prev_dir / f"{base_name}{prev_suffix}_3d.png")
        prev_drw = str(prev_dir / f"{base_name}{prev_suffix}_drw.png") if need_drw else ""

        part_tpl = self._resolve_template(self.cfg.part_template, "part", logs=logs)
        with self._headless_build_guard(logs):
            doc = self.sw.NewDocument(part_tpl, 0, 0, 0)
            assert doc is not None, f"无法使用零件模板创建文档: {part_tpl}"

            try:
                emit(f"正在构建 3D 模型: {base_name} (模板={spec.category})")
                if spec.category == "plate_with_holes" and spec.plate:
                    self._build_plate(doc, spec.plate, logs)
                elif spec.category == "shaft_or_bolt" and spec.shaft_or_bolt:
                    self._build_shaft_or_bolt(doc, spec.shaft_or_bolt, logs)
                elif spec.category == "v_pulley" and spec.v_pulley:
                    self._build_v_pulley(doc, spec.v_pulley, logs)
                elif spec.category == "bushing_or_flange" and spec.bushing_or_flange:
                    self._build_bushing_or_flange(doc, spec.bushing_or_flange, logs)
                elif spec.category == "profile_tube" and spec.profile_tube:
                    self._build_profile_tube(doc, spec.profile_tube, logs)
                elif custom_script.strip():
                    self._run_custom_script(doc, custom_script, logs, source_dxf_path=source_dxf_path)
                else:
                    raise ValueError(f"类别 '{spec.category}' 缺少对应参数或自定义 SolidWorks 脚本。")

                self._apply_material(doc, spec.material)
                _ = unwrap(doc.EditRebuild3)

                # Calculate actual 3D mass
                mass_kg = 0.0
                try:
                    mp = unwrap(doc.Extension.CreateMassProperty2)
                    if mp:
                        _ = unwrap(mp.Recalculate)
                        mass_kg = float(mp.Mass)
                except Exception as exc:
                    logger.debug("CreateMassProperty2 failed: %s", exc)

                if mass_kg <= 1e-6:
                    raise RuntimeError("3D 建模结果实体质量为 0（可能草图未闭合、旋转轴错误或特征创建失败），已中止空零件出图。")

                # Populate GB title block custom properties ($PRPSHEET)
                wt_display = f"{spec.blueprint_weight_kg:g} kg" if spec.blueprint_weight_kg else f"{mass_kg:.2f} kg"
                cpm = doc.Extension.CustomPropertyManager("")
                for k, v in {
                    "代号": spec.drawing_number,
                    "名称": spec.part_name,
                    "材料": spec.material,
                    "零件号": spec.machine_model or self.cfg.machine_model_default,
                    "质量": wt_display,
                    "第X张": "1",
                    "共X张": "1",
                    "版本": "A",
                }.items():
                    cpm.Add3(k, 30, str(v), 1)

                view_names = self._resolve_model_view_names(doc)

                # Save part & 3D preview (re-activate doc before PNG export so concurrent UI clicks never hijack snapshot)
                errs_p = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
                try:
                    self.sw.ActivateDoc3(unwrap(doc.GetTitle), False, 0, errs_p)
                except Exception as exc:
                    logger.debug("ActivateDoc3 on part skipped: %s", exc)
                if self.cfg.sw_headless_mode:
                    if self.cfg.sw_export_previews_in_headless:
                        try:
                            doc.ShowNamedView2(view_names["iso"], 7)
                            _ = unwrap(doc.ViewZoomtofit2)
                        except Exception as exc:
                            logger.debug("Headless viewport orient skipped: %s", exc)
                else:
                    doc.ShowNamedView2(view_names["iso"], 7)
                    _ = unwrap(doc.ViewZoomtofit2)

                self._save_doc_silent(doc, actual_part_path, logs)
                prev_3d = self._export_preview_png(doc, prev_3d, "3D 模型", logs)
                if step_path:
                    self._save_doc_silent(doc, step_path, logs)
                    emit(f"已导出 3D STEP: {Path(step_path).name}")
                if need_keep_prt:
                    emit(f"已保存 3D 零件: {Path(actual_part_path).name} (计算质量 {mass_kg:.3f} kg)")
                else:
                    emit(f"已完成 3D 建模计算 (质量 {mass_kg:.3f} kg，按配置未保留 .SLDPRT)")

                # Collect feature list & bounding box before closing part
                feats = []
                f = unwrap(doc.FirstFeature)
                while f is not None:
                    ft = unwrap(f.GetTypeName2)
                    if ft in ("Extrusion", "Revolution", "ICE", "Fillet", "Chamfer", "CosmeticThread"):
                        feats.append(f"{f.Name}({ft})")
                    f = unwrap(f.GetNextFeature)
                view_names["_has_revolve"] = any("(Revolution)" in x for x in feats)
                try:
                    pb = doc.GetPartBox(True)
                    if pb and len(pb) >= 6:
                        view_names["_bbox_raw_mm"] = tuple(float(v) * 1000.0 for v in pb[:6])
                        view_names["_bbox_mm"] = (
                            abs(pb[3] - pb[0]) * 1000.0,
                            abs(pb[4] - pb[1]) * 1000.0,
                            abs(pb[5] - pb[2]) * 1000.0,
                        )
                except Exception as exc:
                    logger.debug("GetPartBox skipped: %s", exc)

                # Create GB drawing only if at least one drawing output (.SLDDRW / .pdf / .dwg) is enabled!
                if need_drw:
                    emit(f"正在生成国标工程图 ({spec.recommended_sheet_size}, {spec.recommended_scale})...")
                    prev_drw = self._create_gb_drawing(
                        actual_part_path, view_names, spec, drw_path, pdf_path, dwg_path, prev_drw, logs
                    )
                else:
                    emit("按导出类型配置跳过工程图生成（仅输出 3D 模型）。")
            finally:
                self.sw.CloseDoc(unwrap(doc.GetTitle))
                if not need_keep_prt:
                    try:
                        os.remove(actual_part_path)
                    except OSError:
                        pass

        return BuildOutput(
            part_path=actual_part_path if need_keep_prt else "",
            step_path=step_path,
            drawing_path=drw_path,
            pdf_path=pdf_path,
            dwg_path=dwg_path,
            preview_3d_path=prev_3d,
            preview_drw_path=prev_drw,
            calculated_mass_kg=mass_kg,
            features=feats,
            log_lines=logs,
        )
