"""
Antigravity subscription-powered concurrent blueprint recognition backends:

1. AntigravityBridgeManager:
   Zero-install, 100% sanctioned file-bridge + live watcher that pairs this Desktop GUI
   with Antigravity's parallel subagents (using the user's active Antigravity subscription).
   - Exports pending batch manifest + BlueprintSpec JSON schema
   - Generates a 1-click prompt that triggers global skill `bp2sw-concurrent-reader`
   - Live-polls `_antigravity_bridge/results/*.json` & `qa_results/*.json` as subagents finish!

2. AntigravityCLIAgent:
   Calls the official Antigravity CLI (`agy -p ... --json-schema ... --output-format json`)
   concurrently across QThreadPool workers using the user's signed-in Antigravity subscription.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from .config import AVAILABLE_AGY_MODELS, DEFAULT_AGY_MODEL, AppConfig, atomic_write_text
from .model_router import (
    is_auto_model,
    recommended_timeout_s_for_model,
    route_model_for_analyze,
    route_model_for_script,
)
from .image_utils import (
    compose_dual_3d_preview,
    compose_qa_comparison_sheet,
    save_oriented_copy,
    save_part_region_crop,
)
from .defect_patch import build_script_patch_prompt
from .physics_validator import QA_CAD_SIMPLIFICATION_RULE
from .schemas import (
    BlueprintSpec,
    CustomScriptResponse,
    QAReport,
    ScriptPatchResponse,
    TaskRecord,
    TokenUsageStats,
    coerce_non_neg_float,
    coerce_non_neg_int,
)


logger = logging.getLogger(__name__)
_schema_lock = threading.Lock()


def _kill_process_tree(proc: Optional[subprocess.Popen]) -> None:
    """Terminate a subprocess and its entire child process tree cleanly."""
    if proc is None:
        return
    pid = getattr(proc, "pid", None)
    if os.name == "nt" and isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("taskkill /PID %s /T /F skipped: %s", pid, exc)
    try:
        poll_fn = getattr(proc, "poll", None)
        rc = poll_fn() if callable(poll_fn) else None
        if rc is None or not isinstance(rc, int):
            proc.kill()
    except OSError:
        pass

_VALID_AGY_EFFORTS: Tuple[str, ...] = ("none", "low", "medium", "high", "xhigh", "max")
_MODEL_EFFORT_SUFFIX_RE = re.compile(
    r"(?:-(?:none|low|medium|high|xhigh|max)|\((?:none|low|medium|high|xhigh|max)\))\s*$",
    re.IGNORECASE,
)
_AGY_STREAM_STDIN_PROMPT_THRESHOLD: int = 8000
_AGY_MAX_CMDLINE_CHARS: int = 12000


def _should_use_stream_json_stdin(cmd_args_without_prompt: Sequence[str], prompt: str) -> bool:
    """Return True when passing `prompt` via `-p` risks exceeding OS command-line limits."""
    if len(prompt) >= _AGY_STREAM_STDIN_PROMPT_THRESHOLD:
        return True
    try:
        cmdline_len = len(subprocess.list2cmdline(list(cmd_args_without_prompt) + ["-p", prompt]))
    except (TypeError, ValueError):
        return False
    return cmdline_len >= _AGY_MAX_CMDLINE_CHARS


def _is_cmdline_too_long_oserror(exc: OSError) -> bool:
    """Return True when `exc` indicates Windows WinError 206 or POSIX E2BIG."""
    return getattr(exc, "winerror", None) == 206 or getattr(exc, "errno", None) == errno.E2BIG


def _build_stream_json_user_input(prompt: str) -> str:
    """Serialize a prompt as a single-line NDJSON user event for `agy --input-format stream-json`."""
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def _extract_stream_json_envelope(stdout_text: str) -> Optional[dict]:
    """Extract the final result (or error) envelope from `agy --output-format stream-json` NDJSON."""
    last_result: Optional[dict] = None
    last_error: Optional[dict] = None
    for raw_line in (stdout_text or "").split("\n"):
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(ev, dict):
            continue
        event_kind = ev.get("event")
        if event_kind == "result" and isinstance(ev.get("result"), dict):
            last_result = ev["result"]
        elif event_kind == "error":
            last_error = ev
    if last_result is not None:
        return last_result
    if last_error is not None:
        err_val = last_error.get("error") or last_error.get("message")
        if not err_val:
            err_val = json.dumps(last_error, ensure_ascii=False)
        return {"status": "ERROR", "error": err_val}
    return None


def _has_stream_json_event_line(stdout_text: str) -> bool:
    """Return True when any NDJSON line parses as a JSON object carrying an `event` key."""
    for raw_line in (stdout_text or "").split("\n"):
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(ev, dict) and "event" in ev:
            return True
    return False


def _model_has_effort_suffix(model: str) -> bool:
    """Return True when `model` already encodes an effort level suffix."""
    return bool(_MODEL_EFFORT_SUFFIX_RE.search((model or "").strip()))


def _write_schema_if_changed(path: Path, schema_dict: dict) -> None:
    """Atomically write a compact JSON schema file only when content differs from disk."""
    content = json.dumps(schema_dict, ensure_ascii=False, separators=(",", ":"))
    with _schema_lock:
        try:
            if path.exists() and path.read_text(encoding="utf-8") == content:
                return
        except OSError:
            pass
        atomic_write_text(path, content, encoding="utf-8")


_QUOTA_ERROR_MARKERS: Tuple[str, ...] = (
    "individual quota reached",
    "resource_exhausted",
    "quota exceeded",
    "insufficient_quota",
    "rate_limit_exceeded",
    "code 429",
    "rate limit",
    "quota reached",
    "quota exhausted",
    "usage limit",
    "exceeded your current quota",
    "too many requests",
    "配额已达上限",
    "配额不足",
    "额度受限",
    "额度不足",
)


_QUOTA_429_RE = re.compile(
    r"\b(?:(?:http|status|code)\s*[:=/]?\s*429|429\s+too many requests)\b",
    re.IGNORECASE,
)

_TRANSIENT_ERROR_MARKERS: Tuple[str, ...] = (
    "connection reset",
    "connection refused",
    "connection aborted",
    "tls handshake",
    "i/o timeout",
    "broken pipe",
    "fetchuserinfo",
    "temporarily unavailable",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "plan model not specified",
    "返回空结构化响应",
    "agy cli 调用超时",
)

_KNOWN_MODEL_PREFIX_RE = re.compile(
    r"\b(?:gemini|claude)-[a-z0-9][a-z0-9._-]*\b",
    re.IGNORECASE,
)

_TRANSIENT_ERROR_RE = re.compile(
    r"\beof\b"
    r"|\b(?:http|status|code|error)\s*[:=/]?\s*50[234]\b"
    r"|\b50[234]\s+(?:bad gateway|service unavailable|gateway timeout)\b",
    re.IGNORECASE,
)


def is_quota_exhausted_error(err_text: str) -> bool:
    """Return True when an error message indicates API or subscription quota exhaustion."""
    low = (err_text or "").lower()
    return any(marker in low for marker in _QUOTA_ERROR_MARKERS) or bool(_QUOTA_429_RE.search(low))


def is_transient_cli_error(err_text: str, configured_model: str = "") -> bool:
    """Return True for retryable transient network, timeout, cold-start model-cache, or empty-envelope CLI errors."""
    raw = err_text or ""
    if is_quota_exhausted_error(raw) or "任务已被用户取消" in raw:
        return False
    low = raw.lower()
    if any(marker in low for marker in _TRANSIENT_ERROR_MARKERS) or bool(_TRANSIENT_ERROR_RE.search(low)):
        return True
    if "not recognized as a known model" in low:
        cfg_model = (configured_model or "").strip().lower()
        known_models = {
            m.strip().lower()
            for m in AVAILABLE_AGY_MODELS
            if isinstance(m, str) and m.strip()
        }
        if cfg_model:
            if cfg_model in known_models:
                return True
            return bool(_KNOWN_MODEL_PREFIX_RE.fullmatch(cfg_model)) and bool(
                _KNOWN_MODEL_PREFIX_RE.search(low)
            )
        return bool(_KNOWN_MODEL_PREFIX_RE.search(low))
    return False


def inline_json_schema(schema: dict) -> dict:
    """Recursively dereference local $defs/$ref, unwrap nullable anyOf, and strip metadata titles/additionalProperties."""
    root_defs = schema.get("$defs")
    defs: Dict[str, dict] = root_defs if isinstance(root_defs, dict) else {}

    def _resolve_value(key: str, val: object, seen: Set[str]) -> object:
        if key == "properties" and isinstance(val, dict):
            return {pk: _resolve(pv, seen) for pk, pv in val.items()}
        if key in ("default", "enum", "const"):
            return val
        return _resolve(val, seen)

    def _resolve(node: object, seen: Set[str]) -> object:
        if isinstance(node, list):
            return [_resolve(item, seen) for item in node]
        if not isinstance(node, dict):
            return node

        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            def_name = ref[len("#/$defs/"):]
            target = defs.get(def_name)
            if isinstance(target, dict) and def_name not in seen:
                resolved_target = _resolve(target, seen | {def_name})
                merged: dict = dict(resolved_target) if isinstance(resolved_target, dict) else {}
                for k, v in node.items():
                    if k in ("$ref", "$defs", "title", "additionalProperties"):
                        continue
                    if k == "default" and v is None:
                        continue
                    merged[k] = _resolve_value(k, v, seen)
                if "default" in merged and merged["default"] is None:
                    merged.pop("default")
                return merged
            out_ref = {
                k: _resolve_value(k, v, seen)
                for k, v in node.items()
                if k not in ("$defs", "title", "additionalProperties")
            }
            if "default" in out_ref and out_ref["default"] is None:
                out_ref.pop("default")
            return out_ref

        any_of = node.get("anyOf")
        if isinstance(any_of, list) and len(any_of) == 2:
            non_null = [b for b in any_of if not (isinstance(b, dict) and b.get("type") == "null")]
            if len(non_null) == 1:
                base = _resolve(non_null[0], seen)
                merged = dict(base) if isinstance(base, dict) else {}
                for k, v in node.items():
                    if k in ("anyOf", "$defs", "title", "additionalProperties"):
                        continue
                    if k == "default" and v is None:
                        continue
                    if v is not None:
                        merged[k] = _resolve_value(k, v, seen)
                if "default" in merged and merged["default"] is None:
                    merged.pop("default")
                desc = merged.get("description")
                if isinstance(desc, str) and desc.strip():
                    if "do not pass null" not in desc.lower():
                        merged["description"] = f"{desc.rstrip()} (omit if unknown/unused; do not pass null)"
                else:
                    merged["description"] = "Omit if unknown/unused; do not pass null."
                return merged

        out: dict = {}
        for k, v in node.items():
            if k in ("$defs", "title", "additionalProperties"):
                continue
            if k == "default" and v is None:
                continue
            out[k] = _resolve_value(k, v, seen)
        # Gemini / Antigravity CLI tool-schema validator rejects array schemas with prefixItems
        # and no items field (HTTP 400 INVALID_ARGUMENT). Rewrite homogeneous prefixItems -> items.
        prefix_items = out.pop("prefixItems", None)
        if isinstance(prefix_items, list) and prefix_items and "items" not in out:
            unique_items: List[dict] = []
            for pi in prefix_items:
                if isinstance(pi, dict) and pi not in unique_items:
                    unique_items.append(pi)
            if len(unique_items) == 1:
                out["items"] = unique_items[0]
            elif unique_items:
                out["items"] = {"anyOf": unique_items}
        return out

    result = _resolve(schema, set())
    return result if isinstance(result, dict) else {}


def _scan_json_dicts(text: str) -> List[dict]:
    """Extract all balanced top-level JSON objects (dicts) using JSONDecoder.raw_decode."""
    decoder = json.JSONDecoder()
    found: List[dict] = []
    pos = 0
    length = len(text)
    while pos < length:
        idx = text.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            pos = idx + 1
            continue
        if isinstance(obj, dict):
            found.append(obj)
            pos = end
        else:
            pos = idx + 1
    return found


@dataclass
class BridgeSpecResult:
    task_id: str
    drawing_number: str
    spec: BlueprintSpec
    applied_rotation_deg: int
    custom_script: str
    source_file: str


@dataclass
class BridgeQAResult:
    task_id: str
    drawing_number: str
    report: QAReport
    source_file: str


class AntigravityBridgeManager:
    """Manages file-based real-time collaboration between the Desktop GUI and Antigravity subagents."""

    @staticmethod
    def ensure_dirs(output_dir: str) -> Dict[str, Path]:
        root = Path(output_dir) / "_antigravity_bridge"
        dirs = {
            "root": root,
            "results": root / "results",
            "processed": root / "results_processed",
            "failed": root / "results_failed",
            "qa_results": root / "qa_results",
            "qa_processed": root / "qa_results_processed",
            "qa_failed": root / "qa_results_failed",
            "tmp": root / "tmp_oriented",
        }
        for d in dirs.values():
            d.mkdir(parents=True, exist_ok=True)
        return dirs

    @classmethod
    def write_schemas(cls, output_dir: str) -> Tuple[Path, Path]:
        dirs = cls.ensure_dirs(output_dir)
        spec_schema = dirs["root"] / "blueprint_spec_schema.json"
        qa_schema = dirs["root"] / "qa_report_schema.json"
        _write_schema_if_changed(spec_schema, inline_json_schema(BlueprintSpec.model_json_schema()))
        _write_schema_if_changed(qa_schema, inline_json_schema(QAReport.model_json_schema()))
        return spec_schema, qa_schema

    @classmethod
    def export_pending_analyze_batch(
        cls,
        tasks: List[TaskRecord],
        bom_data: Dict[str, Dict],
        output_dir: str,
        max_parallel: int = 4,
    ) -> Tuple[Path, str]:
        """Write pending_batch.json and return (batch_path, copy_ready_antigravity_prompt)."""
        dirs = cls.ensure_dirs(output_dir)
        spec_schema, _ = cls.write_schemas(output_dir)

        items = []
        for t in tasks:
            items.append(
                {
                    "task_id": t.task_id,
                    "drawing_number": t.drawing_number,
                    "part_name": t.part_name,
                    "material": t.material,
                    "bom_qty": t.bom_qty,
                    "bom_weight_kg": t.bom_weight_kg,
                    "image_path": t.image_path,
                    "current_rotation_deg": t.rotation_deg,
                    "output_result_path": str(dirs["results"] / f"{t.task_id}.json"),
                }
            )

        batch_path = dirs["root"] / "pending_batch.json"
        payload = {
            "mode": "analyze_blueprints",
            "schema_path": str(spec_schema),
            "results_dir": str(dirs["results"]),
            "oriented_tmp_dir": str(dirs["tmp"]),
            "recommended_parallel_subagents": max(1, int(max_parallel)),
            "count": len(items),
            "items": items,
        }
        batch_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

        prompt = (
            f"请使用 `bp2sw-concurrent-reader` 技能，读取 `{batch_path}` 中的 {len(items)} 张待识图蓝图，"
            f"开启最多 {max(1, int(max_parallel))} 个并发子代理完成扶正识图与重量验算，"
            f"若遇多零件装配图、布置图、电气/气动原理图或无单件加工尺寸的示意图，请将 `category` 设为 `non_part_drawing` 并填写 `non_part_reason`；"
            f"每完成一张立即按 Schema 写入对应的 `output_result_path`（JSON 文件），桌面 GUI 正在实时监听自动导入。"
        )
        return batch_path, prompt

    @classmethod
    def export_pending_qa_batch(
        cls,
        tasks: List[TaskRecord],
        output_dir: str,
        max_parallel: int = 4,
    ) -> Tuple[Path, str]:
        dirs = cls.ensure_dirs(output_dir)
        _, qa_schema = cls.write_schemas(output_dir)

        items = []
        for t in tasks:
            items.append(
                {
                    "task_id": t.task_id,
                    "drawing_number": t.drawing_number,
                    "part_name": t.part_name,
                    "orig_image_path": t.image_path,
                    "orig_rotation_deg": t.rotation_deg,
                    "generated_drw_png_path": t.preview_drw_path,
                    "output_qa_path": str(dirs["qa_results"] / f"{t.task_id}.json"),
                }
            )

        batch_path = dirs["root"] / "pending_qa_batch.json"
        payload = {
            "mode": "visual_qa",
            "schema_path": str(qa_schema),
            "qa_results_dir": str(dirs["qa_results"]),
            "recommended_parallel_subagents": max(1, int(max_parallel)),
            "count": len(items),
            "items": items,
        }
        batch_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

        prompt = (
            f"请使用 `bp2sw-concurrent-reader` 技能执行视觉 QA：读取 `{batch_path}` 中的 {len(items)} 组原蓝图与工程图，"
            f"开启并发子代理逐张比对并把 QAReport JSON 写入各自的 `output_qa_path`，桌面 GUI 正在实时监听刷新。"
        )
        return batch_path, prompt

    @classmethod
    def poll_results(cls, output_dir: str) -> Tuple[List[BridgeSpecResult], List[BridgeQAResult], List[str]]:
        """Poll `_antigravity_bridge/results` and `qa_results` for newly completed JSON files."""
        dirs = cls.ensure_dirs(output_dir)
        spec_results: List[BridgeSpecResult] = []
        qa_results: List[BridgeQAResult] = []
        errors: List[str] = []

        # 1. Poll blueprint spec results
        for jf in sorted(dirs["results"].glob("*.json")):
            try:
                raw = json.loads(jf.read_text(encoding="utf-8-sig"))
                # Accept either envelope {"task_id": ..., "applied_rotation_deg": ..., "spec": {...}, "custom_script": "..."}
                # OR raw BlueprintSpec directly (with filename stem as task_id)
                if "spec" in raw and isinstance(raw["spec"], dict):
                    task_id = str(raw.get("task_id") or jf.stem)
                    applied_rot = int(raw.get("applied_rotation_deg", 0)) % 360
                    custom_script = str(raw.get("custom_script") or "")
                    spec = BlueprintSpec.model_validate(raw["spec"])
                else:
                    task_id = str(raw.pop("task_id", jf.stem))
                    applied_rot = int(raw.pop("applied_rotation_deg", 0)) % 360
                    custom_script = str(raw.pop("custom_script", ""))
                    spec = BlueprintSpec.model_validate(raw)

                dst = dirs["processed"] / jf.name
                if dst.exists():
                    dst.unlink()
                jf.replace(dst)
                spec_results.append(
                    BridgeSpecResult(
                        task_id=task_id,
                        drawing_number=spec.drawing_number,
                        spec=spec,
                        applied_rotation_deg=applied_rot,
                        custom_script=custom_script,
                        source_file=str(dst),
                    )
                )
            except Exception as e:
                errors.append(f"解析桥接结果 {jf.name} 失败: {e}")
                try:
                    failed_dst = dirs["failed"] / jf.name
                    if failed_dst.exists():
                        failed_dst.unlink()
                    jf.replace(failed_dst)
                except OSError:
                    pass

        # 2. Poll visual QA results
        for jf in sorted(dirs["qa_results"].glob("*.json")):
            try:
                raw = json.loads(jf.read_text(encoding="utf-8-sig"))
                if "report" in raw and isinstance(raw["report"], dict):
                    task_id = str(raw.get("task_id") or jf.stem)
                    dno = str(raw.get("drawing_number") or "")
                    report = QAReport.model_validate(raw["report"])
                else:
                    task_id = str(raw.pop("task_id", jf.stem))
                    dno = str(raw.pop("drawing_number", ""))
                    report = QAReport.model_validate(raw)

                dst = dirs["qa_processed"] / jf.name
                if dst.exists():
                    dst.unlink()
                jf.replace(dst)
                qa_results.append(
                    BridgeQAResult(task_id=task_id, drawing_number=dno, report=report, source_file=str(dst))
                )
            except Exception as e:
                errors.append(f"解析 QA 桥接结果 {jf.name} 失败: {e}")
                try:
                    failed_dst = dirs["qa_failed"] / jf.name
                    if failed_dst.exists():
                        failed_dst.unlink()
                    jf.replace(failed_dst)
                except OSError:
                    pass

        return spec_results, qa_results, errors


_PROXY_ENV_KEYS: Tuple[str, ...] = ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
_ALL_PROXY_ENV_KEYS: Tuple[str, ...] = ("ALL_PROXY", "all_proxy")
_LOOPBACK_NO_PROXY_HOSTS: Tuple[str, ...] = ("localhost", "127.0.0.1")
_LOOPBACK_PROXY_HOSTS: Tuple[str, ...] = ("127.0.0.1", "localhost")


def _first_nonempty_env(env: Dict[str, str], *keys: str) -> str:
    """Return the first stripped non-empty value for keys in env, or empty string."""
    for key in keys:
        val = (env.get(key) or "").strip()
        if val:
            return val
    return ""


def _is_socks5_proxy_url(url: str) -> bool:
    """Return True when url starts with socks5:// or socks5h:// (case-insensitive)."""
    low = (url or "").strip().lower()
    return low.startswith("socks5://") or low.startswith("socks5h://")


def _swap_loopback_http_to_socks5(url: str) -> Optional[str]:
    """Rewrite http://127.0.0.1:<port> or http://localhost:<port> to socks5://..., else None."""
    cleaned = (url or "").strip()
    if not cleaned:
        return None
    try:
        parsed = urllib.parse.urlsplit(cleaned)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_PROXY_HOSTS or port is None or port <= 0:
        return None
    return urllib.parse.urlunsplit(("socks5", parsed.netloc, parsed.path, parsed.query, parsed.fragment))


def _normalize_proxy_url(raw: object) -> str:
    """Return a stripped proxy URL with http:// prepended when no scheme is present."""
    if not isinstance(raw, str):
        return ""
    val = raw.strip()
    if not val:
        return ""
    if "://" not in val:
        return f"http://{val}"
    return val


def _extract_http_proxies(raw_proxies: object) -> Tuple[str, str]:
    """Extract normalized (http_proxy, https_proxy) URLs from a proxy mapping."""
    if not isinstance(raw_proxies, dict):
        return "", ""
    lowered = {k.lower(): v for k, v in raw_proxies.items() if isinstance(k, str)}
    return (
        _normalize_proxy_url(lowered.get("http")),
        _normalize_proxy_url(lowered.get("https")),
    )


def _detect_system_proxies(env: Dict[str, str]) -> Tuple[str, str]:
    """Resolve (http_proxy, https_proxy) via urllib, falling back past *_proxy short-circuit."""
    try:
        system_proxies = urllib.request.getproxies()
    except Exception:
        system_proxies = {}
    http_proxy, https_proxy = _extract_http_proxies(system_proxies)
    if (
        not http_proxy
        and not https_proxy
        and isinstance(system_proxies, dict)
        and bool(system_proxies)
        and any(
            len(k) > 5 and k[-6] == "_" and k[-5:].lower() == "proxy" and bool(v)
            for k, v in env.items()
        )
    ):
        os_getter = getattr(urllib.request, "getproxies_registry", None) or getattr(
            urllib.request, "getproxies_macosx_sysconf", None
        )
        if callable(os_getter):
            try:
                os_proxies = os_getter()
            except Exception:
                os_proxies = {}
            http_proxy, https_proxy = _extract_http_proxies(os_proxies)
    return http_proxy, https_proxy


class AntigravityCLIAgent:
    """Official Antigravity CLI (`agy -p --json-schema --output-format json`) headless runner."""

    _server_lock = threading.Lock()
    _server_warmed = False
    _agents_lock = threading.Lock()
    _agents_cache: Dict[str, List[str]] = {}
    _proc_lock = threading.Lock()
    _active_procs: Set[subprocess.Popen] = set()
    _procs_by_cancel_id: Dict[int, Tuple[weakref.ref[threading.Event], Set[subprocess.Popen]]] = {}
    _cancel_event = threading.Event()
    _spawn_gate_lock = threading.Lock()
    _last_spawn_monotonic: float = 0.0
    _spawn_stagger_s: float = 2.5

    def __init__(self, cfg: AppConfig, ignore_global_cancel: bool = False):
        self.cfg = cfg
        self._ignore_global_cancel = bool(ignore_global_cancel)
        self._usage_lock = threading.Lock()
        self._accumulated_usage = TokenUsageStats()

    @property
    def last_usage(self) -> TokenUsageStats:
        with self._usage_lock:
            return self._accumulated_usage.model_copy()

    def consume_usage(self) -> TokenUsageStats:
        with self._usage_lock:
            snap = self._accumulated_usage.model_copy()
            self._accumulated_usage = TokenUsageStats()
            return snap

    def _record_usage(self, call_usage: Optional[TokenUsageStats]) -> None:
        if call_usage is None or not call_usage.has_usage():
            return
        with self._usage_lock:
            self._accumulated_usage = self._accumulated_usage.merged(call_usage)

    @classmethod
    def reset_cancel(cls):
        cls._cancel_event.clear()

    @classmethod
    def is_cancelled(cls) -> bool:
        return cls._cancel_event.is_set()

    @classmethod
    def _register_proc_locked(
        cls,
        proc: subprocess.Popen,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        cls._active_procs.add(proc)
        if cancel_event is not None:
            dead_keys = [k for k, (ref, procs) in cls._procs_by_cancel_id.items() if ref() is None or not procs]
            for dk in dead_keys:
                cls._procs_by_cancel_id.pop(dk, None)
            ev_id = id(cancel_event)
            bucket = cls._procs_by_cancel_id.get(ev_id)
            if bucket is None or bucket[0]() is not cancel_event:
                cls._procs_by_cancel_id[ev_id] = (weakref.ref(cancel_event), {proc})
            else:
                bucket[1].add(proc)

    @classmethod
    def _unregister_proc_locked(
        cls,
        proc: subprocess.Popen,
        cancel_event: Optional[threading.Event] = None,
    ) -> None:
        cls._active_procs.discard(proc)
        if cancel_event is not None:
            ev_id = id(cancel_event)
            bucket = cls._procs_by_cancel_id.get(ev_id)
            if bucket is not None:
                ev_obj = bucket[0]()
                if ev_obj is cancel_event:
                    bucket[1].discard(proc)
                    if not bucket[1]:
                        cls._procs_by_cancel_id.pop(ev_id, None)
                elif ev_obj is None:
                    cls._procs_by_cancel_id.pop(ev_id, None)
        else:
            empty_keys: List[int] = []
            for k, (ref, procs) in cls._procs_by_cancel_id.items():
                procs.discard(proc)
                if ref() is None or not procs:
                    empty_keys.append(k)
            for ek in empty_keys:
                cls._procs_by_cancel_id.pop(ek, None)

    @classmethod
    def _terminate_procs(cls, procs: List[subprocess.Popen], *, blocking: bool) -> None:
        if not procs:
            return
        if len(procs) == 1 and blocking:
            _kill_process_tree(procs[0])
            return

        def _kill_one(proc: subprocess.Popen) -> None:
            try:
                _kill_process_tree(proc)
            except Exception as exc:
                logger.debug("Background agy process termination skipped: %s", exc)

        threads: List[threading.Thread] = []
        for p in procs:
            th = threading.Thread(
                target=_kill_one,
                args=(p,),
                name="KillAgyProc",
                daemon=True,
            )
            th.start()
            threads.append(th)
        if blocking:
            for th in threads:
                th.join(timeout=6.0)

    @classmethod
    def cancel_for_event(cls, cancel_event: Optional[threading.Event], blocking: bool = False) -> None:
        """Terminate only in-flight agy CLI subprocesses registered for the exact `cancel_event`."""
        if cancel_event is None:
            return
        cancel_event.set()
        with cls._proc_lock:
            ev_id = id(cancel_event)
            bucket = cls._procs_by_cancel_id.get(ev_id)
            procs: List[subprocess.Popen] = []
            if bucket is not None:
                if bucket[0]() is cancel_event:
                    cls._procs_by_cancel_id.pop(ev_id, None)
                    procs = list(bucket[1])
                    for p in procs:
                        cls._active_procs.discard(p)
                elif bucket[0]() is None:
                    cls._procs_by_cancel_id.pop(ev_id, None)
        cls._terminate_procs(procs, blocking=blocking)

    @classmethod
    def cancel_all_running(cls, blocking: bool = True) -> None:
        """Terminate all in-flight agy CLI subprocesses and their child trees cleanly.

        When `blocking=False`, process-tree termination executes concurrently on daemon
        threads so callers on the GUI main thread return immediately.
        """
        cls._cancel_event.set()
        with cls._proc_lock:
            procs = list(cls._active_procs)
            cls._active_procs.clear()
            cls._procs_by_cancel_id.clear()
        cls._terminate_procs(procs, blocking=blocking)

    def _build_agy_env(self, *, prefer_socks5_loopback: bool = False) -> Dict[str, str]:
        """Build subprocess env for agy.exe with resolved proxy vars and loopback NO_PROXY."""
        env = os.environ.copy()
        cfg_proxy = _normalize_proxy_url(self.cfg.http_proxy)
        if cfg_proxy:
            for key in _PROXY_ENV_KEYS:
                env[key] = cfg_proxy
        elif not any((env.get(key) or "").strip() for key in _PROXY_ENV_KEYS):
            http_proxy, https_proxy = _detect_system_proxies(env)
            if http_proxy:
                env["HTTP_PROXY"] = http_proxy
                env["http_proxy"] = http_proxy
            if https_proxy:
                env["HTTPS_PROXY"] = https_proxy
                env["https_proxy"] = https_proxy

        if prefer_socks5_loopback:
            https_val = _first_nonempty_env(env, "HTTPS_PROXY", "https_proxy")
            http_val = _first_nonempty_env(env, "HTTP_PROXY", "http_proxy")
            swapped_https = _swap_loopback_http_to_socks5(https_val)
            swapped_http = _swap_loopback_http_to_socks5(http_val)

            if swapped_https and (swapped_http or not http_val):
                if swapped_http and swapped_http != swapped_https:
                    env["HTTPS_PROXY"] = swapped_https
                    env["https_proxy"] = swapped_https
                    env["HTTP_PROXY"] = swapped_http
                    env["http_proxy"] = swapped_http
                else:
                    for key in _PROXY_ENV_KEYS:
                        env[key] = swapped_https
            elif swapped_http and not https_val:
                for key in _PROXY_ENV_KEYS:
                    env[key] = swapped_http
            else:
                if swapped_https:
                    env["HTTPS_PROXY"] = swapped_https
                    env["https_proxy"] = swapped_https
                if swapped_http:
                    env["HTTP_PROXY"] = swapped_http
                    env["http_proxy"] = swapped_http

        socks_proxy = next(
            (
                (env.get(key) or "").strip()
                for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
                if _is_socks5_proxy_url(env.get(key) or "")
            ),
            "",
        )
        if socks_proxy:
            for key in _ALL_PROXY_ENV_KEYS:
                env[key] = socks_proxy

        if any((env.get(key) or "").strip() for key in _PROXY_ENV_KEYS):
            entries: List[str] = []
            seen: Set[str] = set()
            for raw_no_proxy in (env.get("NO_PROXY") or "", env.get("no_proxy") or ""):
                for part in raw_no_proxy.split(","):
                    cleaned = part.strip()
                    if not cleaned:
                        continue
                    folded = cleaned.lower()
                    if folded not in seen:
                        seen.add(folded)
                        entries.append(cleaned)
            for host in _LOOPBACK_NO_PROXY_HOSTS:
                if host not in seen:
                    seen.add(host)
                    entries.append(host)
            merged_no_proxy = ",".join(entries)
            env["NO_PROXY"] = merged_no_proxy
            env["no_proxy"] = merged_no_proxy

        return env

    def ensure_server_started(self, progress_cb: Optional[Callable[[str], None]] = None) -> None:
        """No-op warmup hook retained for compatibility; `agy -p` runs standalone without `agy server`."""
        _ = progress_cb
        if AntigravityCLIAgent._server_warmed:
            return
        with AntigravityCLIAgent._server_lock:
            if AntigravityCLIAgent._server_warmed:
                return
            AntigravityCLIAgent._server_warmed = True

    def resolve_cli(self) -> Optional[str]:
        cand = (self.cfg.agy_cli_path or "agy").strip()
        if os.path.isfile(cand):
            return cand
        found = shutil.which(cand)
        if found:
            return found
        # Standard Windows user install location from antigravity.google/cli/install.ps1
        default_win = Path.home() / "AppData" / "Local" / "agy" / "bin" / "agy.exe"
        if default_win.is_file():
            return str(default_win)
        return None

    def is_available(self) -> Tuple[bool, str]:
        exe = self.resolve_cli()
        if exe:
            return True, exe
        return False, "未在本机 PATH 找到 `agy` CLI。请使用【Antigravity 订阅并发协作】模式，或先安装 Antigravity CLI 并登录订阅账号。"

    def list_available_agents(self, force_refresh: bool = False) -> List[str]:
        """Return installed agent names from `agy agent`, cached per resolved executable on success."""
        exe = self.resolve_cli()
        if not exe:
            return []
        with AntigravityCLIAgent._agents_lock:
            if not force_refresh and exe in AntigravityCLIAgent._agents_cache:
                return list(AntigravityCLIAgent._agents_cache[exe])
            try:
                res = subprocess.run(
                    [exe, "agent"],
                    env=self._build_agy_env(),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except (OSError, subprocess.TimeoutExpired):
                return []
            if res.returncode != 0:
                return []
            agents = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
            AntigravityCLIAgent._agents_cache[exe] = list(agents)
            return agents

    def _resolve_agent_name(self, configured_name: str) -> Optional[str]:
        cleaned = (configured_name or "").strip()
        if not cleaned:
            return None
        if cleaned in self.list_available_agents():
            return cleaned
        return None

    def _parse_json_str(self, s: str) -> dict:
        s = s.strip()
        # 1. Try direct JSON parse FIRST so an outer envelope like
        #    {"status":"SUCCESS","response":"```json\n{...}\n```"}
        #    is decoded cleanly before inspecting any inner markdown fences!
        if s.startswith("{"):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        # 2. Scan markdown fenced JSON blocks using balanced raw_decode()
        fenced_dicts: List[dict] = []
        for fence in re.finditer(r"```(?:json)?\s*([\s\S]*?)\s*```", s, flags=re.IGNORECASE):
            fenced_dicts.extend(_scan_json_dicts(fence.group(1)))
        if fenced_dicts:
            return fenced_dicts[-1]
        # 3. Balanced object scanner: return the last valid top-level dict
        #    (handles concatenated JSON objects instead of failing with Extra data)
        dicts = _scan_json_dicts(s)
        if dicts:
            return dicts[-1]
        raise RuntimeError(f"无法解析 JSON 内容：{s[:400]}")

    def _extract_agy_usage(
        self,
        obj: object,
        *,
        fallback_duration_sec: float = 0.0,
        model_name: Optional[str] = None,
    ) -> TokenUsageStats:
        model_used = (
            model_name.strip()
            if isinstance(model_name, str) and model_name.strip()
            else self.cfg.resolve_agy_model(for_script=False)
        )
        safe_fallback_dur = coerce_non_neg_float(fallback_duration_sec)
        env_dur = coerce_non_neg_float(obj.get("duration_seconds")) if isinstance(obj, dict) else 0.0
        duration_sec = round(env_dur if env_dur > 0 else safe_fallback_dur, 3)
        raw_usage = obj.get("usage") if isinstance(obj, dict) else None
        if isinstance(raw_usage, dict):
            return TokenUsageStats(
                input_tokens=coerce_non_neg_int(raw_usage.get("input_tokens")),
                output_tokens=coerce_non_neg_int(raw_usage.get("output_tokens")),
                thinking_tokens=coerce_non_neg_int(raw_usage.get("thinking_tokens")),
                cache_read_tokens=coerce_non_neg_int(raw_usage.get("cache_read_tokens")),
                total_tokens=coerce_non_neg_int(raw_usage.get("total_tokens")),
                call_count=1,
                duration_sec=duration_sec,
                model_used=model_used,
            )
        return TokenUsageStats(
            call_count=1,
            duration_sec=duration_sec,
            model_used=model_used,
        )

    def _try_record_usage_from_stdout(
        self,
        stdout_text: str,
        *,
        fallback_duration_sec: float = 0.0,
        model_name: Optional[str] = None,
        stream_json: bool = False,
    ) -> None:
        text = (stdout_text or "").strip()
        if not text:
            return
        obj: Optional[dict] = None
        if stream_json or '"event"' in text:
            obj = _extract_stream_json_envelope(text)
            if obj is None and stream_json and _has_stream_json_event_line(text):
                return
        if obj is None:
            try:
                obj = self._parse_json_str(text)
            except RuntimeError:
                return
        if isinstance(obj, dict) and (isinstance(obj.get("usage"), dict) or obj.get("duration_seconds")):
            self._record_usage(
                self._extract_agy_usage(
                    obj,
                    fallback_duration_sec=fallback_duration_sec,
                    model_name=model_name,
                )
            )

    def _extract_json_and_usage_from_cli_stdout(
        self,
        stdout_text: str,
        *,
        fallback_duration_sec: float = 0.0,
        model_name: Optional[str] = None,
        record_on_error: bool = False,
        stream_json: bool = False,
    ) -> Tuple[dict, TokenUsageStats]:
        text = stdout_text.strip()
        if not text:
            raise RuntimeError("agy CLI 未返回任何输出。")
        obj: Optional[dict] = None
        if stream_json or '"event"' in text:
            obj = _extract_stream_json_envelope(text)
            if obj is None and stream_json and _has_stream_json_event_line(text):
                raise RuntimeError("agy CLI stream-json 未返回最终 result 事件")
        if obj is None:
            obj = self._parse_json_str(text)
        call_usage = self._extract_agy_usage(
            obj,
            fallback_duration_sec=fallback_duration_sec,
            model_name=model_name,
        )

        # Unwrap official `agy --output-format json` envelope:
        # {"conversation_id": ..., "status": "SUCCESS", "response": "...",
        #  "duration_seconds": float, "num_turns": int,
        #  "usage": {"input_tokens": int, "output_tokens": int,
        #            "thinking_tokens": int, "cache_read_tokens": int, "total_tokens": int}}
        if isinstance(obj, dict):
            if obj.get("status") and str(obj.get("status")).upper() not in ("SUCCESS", "OK", "COMPLETED"):
                if record_on_error:
                    self._record_usage(call_usage)
                raise RuntimeError(f"agy 返回状态异常: {obj.get('status')} | {obj.get('error') or obj.get('response')}")
            for key in ("structured_output", "response", "output", "result", "text"):
                if key in obj and obj[key]:
                    inner = obj[key]
                    if isinstance(inner, str) and not inner.strip():
                        continue
                    if isinstance(inner, dict):
                        return inner, call_usage
                    if isinstance(inner, str):
                        try:
                            return self._parse_json_str(inner), call_usage
                        except RuntimeError:
                            if record_on_error:
                                self._record_usage(call_usage)
                            raise
            if (
                "status" in obj
                and any(k in obj for k in ("conversation_id", "session_id", "response", "structured_output"))
            ):
                if record_on_error:
                    self._record_usage(call_usage)
                raise RuntimeError("agy CLI 返回空结构化响应（未提交结果，可能因工具权限受限或会话提前中止）")
        return obj, call_usage

    def _extract_json_from_cli_stdout(self, stdout_text: str) -> dict:
        return self._extract_json_and_usage_from_cli_stdout(stdout_text)[0]

    def _is_cancelled(self, cancel_event: Optional[threading.Event] = None) -> bool:
        return (not self._ignore_global_cancel and self._cancel_event.is_set()) or (
            cancel_event is not None and cancel_event.is_set()
        )

    def _sleep_interruptible(
        self,
        seconds: float,
        cancel_event: Optional[threading.Event] = None,
    ) -> bool:
        remaining = max(0.0, float(seconds))
        while remaining > 0.0:
            if self._is_cancelled(cancel_event):
                return False
            step = min(0.1, remaining)
            time.sleep(step)
            remaining -= step
        return not self._is_cancelled(cancel_event)

    def _wait_for_spawn_slot(self, cancel_event: Optional[threading.Event] = None) -> None:
        """Pace concurrent agy.exe launches so parallel workers do not burst-saturate local proxies."""
        if self._is_cancelled(cancel_event):
            raise RuntimeError("任务已被用户取消。")
        stagger = max(0.0, float(self._spawn_stagger_s))
        if stagger <= 0.0:
            return
        with AntigravityCLIAgent._spawn_gate_lock:
            if self._is_cancelled(cancel_event):
                raise RuntimeError("任务已被用户取消。")
            now = time.monotonic()
            prev_slot = AntigravityCLIAgent._last_spawn_monotonic
            if prev_slot > 0.0:
                reserved_slot = max(now, prev_slot + stagger)
            else:
                reserved_slot = now
            wait_s = max(0.0, reserved_slot - now)
            AntigravityCLIAgent._last_spawn_monotonic = reserved_slot
        if wait_s > 0.0 and not self._sleep_interruptible(wait_s, cancel_event=cancel_event):
            with AntigravityCLIAgent._spawn_gate_lock:
                if AntigravityCLIAgent._last_spawn_monotonic == reserved_slot:
                    AntigravityCLIAgent._last_spawn_monotonic = prev_slot
            raise RuntimeError("任务已被用户取消。")

    def _communicate_agy_proc(
        self,
        proc: subprocess.Popen,
        *,
        stdin_payload: Optional[str],
        timeout_s: float,
        cancel_event: Optional[threading.Event],
        use_stream_stdin: bool,
    ) -> Tuple[str, str, float, bool]:
        """Run `proc.communicate` with cancellation and stream-stdin write-deadline watchdog."""
        stop_watch = threading.Event()
        timed_out = threading.Event()
        watch_thread: Optional[threading.Thread] = None
        deadline = time.monotonic() + max(0.0, float(timeout_s))

        if cancel_event is not None or use_stream_stdin:
            def _watch_cancel() -> None:
                while not stop_watch.wait(0.05):
                    if cancel_event is not None and cancel_event.is_set():
                        _kill_process_tree(proc)
                        return
                    if use_stream_stdin and time.monotonic() >= deadline:
                        poll_fn = getattr(proc, "poll", None)
                        if callable(poll_fn) and isinstance(poll_fn(), int):
                            return
                        timed_out.set()
                        _kill_process_tree(proc)
                        return

            watch_thread = threading.Thread(
                target=_watch_cancel,
                name="AgyCancelWatch",
                daemon=True,
            )
            watch_thread.start()

        def _reap_and_close_pipes() -> None:
            _kill_process_tree(proc)
            try:
                proc.wait(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                pass
            for stream in (getattr(proc, "stdin", None), getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                if stream is not None:
                    try:
                        stream.close()
                    except (OSError, ValueError):
                        pass

        t0 = time.monotonic()
        try:
            if use_stream_stdin:
                stdout_s, stderr_s = proc.communicate(input=stdin_payload, timeout=timeout_s)
            else:
                stdout_s, stderr_s = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
            try:
                proc.communicate(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                pass
            raise RuntimeError(f"agy CLI 调用超时（>{timeout_s}s）")
        except OSError:
            if self._is_cancelled(cancel_event):
                _reap_and_close_pipes()
                raise RuntimeError("任务已被用户取消。")
            if timed_out.is_set():
                _reap_and_close_pipes()
                raise RuntimeError(f"agy CLI 调用超时（>{timeout_s}s）")
            raise
        finally:
            stop_watch.set()
            if watch_thread is not None:
                watch_thread.join(timeout=0.5)

        return stdout_s, stderr_s, time.monotonic() - t0, timed_out.is_set()

    def _run_agy(
        self,
        prompt: str,
        schema_path: Path,
        add_dirs: List[str],
        progress_cb: Optional[Callable[[str], None]] = None,
        agent_name: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
        model_override: Optional[str] = None,
        timeout_floor_s: int = 0,
    ) -> dict:
        if self._is_cancelled(cancel_event):
            raise RuntimeError("任务已被用户取消。")
        exe = self.resolve_cli()
        if not exe:
            raise RuntimeError(self.is_available()[1])

        self.ensure_server_started(progress_cb=progress_cb)
        if self._is_cancelled(cancel_event):
            raise RuntimeError("任务已被用户取消。")

        common_flags: List[str] = [
            "--json-schema", str(schema_path),
            "--disable-slash-commands",
        ]
        if isinstance(model_override, str) and model_override.strip():
            effective_model = model_override.strip()
        else:
            effective_model = self.cfg.resolve_agy_model(for_script=False)
        if is_auto_model(effective_model):
            effective_model = DEFAULT_AGY_MODEL
        if effective_model:
            common_flags.extend(["--model", effective_model])
        effort = (self.cfg.agy_effort or "").strip().lower()
        if effort in _VALID_AGY_EFFORTS and not _model_has_effort_suffix(effective_model):
            common_flags.extend(["--effort", effort])
        if agent_name and agent_name.strip():
            cleaned_agent = agent_name.strip()
            resolved_agent = self._resolve_agent_name(cleaned_agent)
            if self._is_cancelled(cancel_event):
                raise RuntimeError("任务已被用户取消。")
            used_fallback = False
            if (
                not resolved_agent
                and cleaned_agent == self.cfg.agy_script_agent.strip()
                and self.cfg.agy_agent.strip()
            ):
                fallback_agent = self._resolve_agent_name(self.cfg.agy_agent)
                if self._is_cancelled(cancel_event):
                    raise RuntimeError("任务已被用户取消。")
                if fallback_agent:
                    resolved_agent = fallback_agent
                    used_fallback = True
                    if progress_cb:
                        progress_cb(f"未检测到脚本智能体 {cleaned_agent}，回退只读智能体 {resolved_agent}...")
            if resolved_agent:
                common_flags.extend(["--agent", resolved_agent])
                if progress_cb and not used_fallback:
                    progress_cb(f"调用智能体 {resolved_agent} 执行中...")
            elif progress_cb:
                progress_cb(f"未检测到智能体 {cleaned_agent}，回退默认引擎...")
        for d in add_dirs:
            if d and os.path.isdir(d):
                common_flags.extend(["--add-dir", d])

        use_stream_stdin = _should_use_stream_json_stdin(
            [exe, "--output-format", "json", *common_flags],
            prompt,
        )

        timeout_s = max(
            240,
            int(self.cfg.timeout_ms / 1000),
            recommended_timeout_s_for_model(effective_model, self.cfg.timeout_ms),
            int(timeout_floor_s or 0),
        )
        cwd = add_dirs[0] if add_dirs and os.path.isdir(add_dirs[0]) else None
        max_retries = 2
        backoff_delays: Tuple[float, ...] = (1.5, 3.5)
        timeout_retries = 0
        attempt = 0
        skip_spawn_slot = False

        initial_agy_env = self._build_agy_env()
        agy_env = initial_agy_env
        while True:
            try:
                if skip_spawn_slot:
                    skip_spawn_slot = False
                    if self._is_cancelled(cancel_event):
                        raise RuntimeError("任务已被用户取消。")
                else:
                    self._wait_for_spawn_slot(cancel_event=cancel_event)

                if use_stream_stdin:
                    cmd = [
                        exe,
                        "--input-format", "stream-json",
                        "--output-format", "stream-json",
                        *common_flags,
                    ]
                    stdin_payload: Optional[str] = _build_stream_json_user_input(prompt)
                else:
                    cmd = [
                        exe,
                        "-p", prompt,
                        "--output-format", "json",
                        *common_flags,
                    ]
                    stdin_payload = None

                cancelled_after_spawn = False
                cmdline_fallback = False
                with self._proc_lock:
                    if self._is_cancelled(cancel_event):
                        raise RuntimeError("任务已被用户取消。")
                    try:
                        proc = subprocess.Popen(
                            cmd,
                            cwd=cwd,
                            env=agy_env,
                            stdin=subprocess.PIPE if use_stream_stdin else None,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        )
                    except OSError as os_exc:
                        if (not use_stream_stdin) and _is_cmdline_too_long_oserror(os_exc):
                            use_stream_stdin = True
                            cmdline_fallback = True
                            skip_spawn_slot = True
                            logger.info(
                                "Prompt command line too long (%s); switching to agy stream-json stdin.",
                                os_exc,
                            )
                        else:
                            raise
                    if not cmdline_fallback:
                        if self._is_cancelled(cancel_event):
                            cancelled_after_spawn = True
                        else:
                            self._register_proc_locked(proc, cancel_event)
                if cmdline_fallback:
                    if progress_cb:
                        progress_cb("提示词较长，自动切换 stdin 流式模式执行...")
                    continue
                if cancelled_after_spawn:
                    _kill_process_tree(proc)
                    try:
                        proc.communicate(timeout=2)
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                    raise RuntimeError("任务已被用户取消。")
                try:
                    stdout_s, stderr_s, elapsed_s, timed_out_flag = self._communicate_agy_proc(
                        proc,
                        stdin_payload=stdin_payload,
                        timeout_s=timeout_s,
                        cancel_event=cancel_event,
                        use_stream_stdin=use_stream_stdin,
                    )
                finally:
                    with self._proc_lock:
                        self._unregister_proc_locked(proc, cancel_event)
                model_label = effective_model or "antigravity_cli"
                if self._is_cancelled(cancel_event):
                    self._try_record_usage_from_stdout(
                        stdout_s,
                        fallback_duration_sec=elapsed_s,
                        model_name=model_label,
                        stream_json=use_stream_stdin,
                    )
                    raise RuntimeError("任务已被用户取消。")
                if timed_out_flag:
                    raise RuntimeError(f"agy CLI 调用超时（>{timeout_s}s）")
                if proc.returncode != 0:
                    self._try_record_usage_from_stdout(
                        stdout_s,
                        fallback_duration_sec=elapsed_s,
                        model_name=model_label,
                        stream_json=use_stream_stdin,
                    )
                    raise RuntimeError(f"agy 执行失败 (exit {proc.returncode}): {(stderr_s or stdout_s)[:500]}")
                payload, call_usage = self._extract_json_and_usage_from_cli_stdout(
                    stdout_s,
                    fallback_duration_sec=elapsed_s,
                    model_name=model_label,
                    record_on_error=True,
                    stream_json=use_stream_stdin,
                )
                self._record_usage(call_usage)
                return payload
            except RuntimeError as exc:
                err_text = str(exc)
                if self._is_cancelled(cancel_event) or not is_transient_cli_error(
                    err_text, configured_model=effective_model
                ):
                    raise
                if "agy cli 调用超时" in err_text.lower():
                    if timeout_retries >= 1:
                        raise
                    timeout_retries += 1
                if attempt >= max_retries:
                    raise
                attempt += 1
                delay = backoff_delays[min(attempt - 1, len(backoff_delays) - 1)]
                retry_env = self._build_agy_env(prefer_socks5_loopback=True)
                switched_to_socks5 = any(
                    _swap_loopback_http_to_socks5(initial_agy_env.get(k) or "") is not None
                    and _is_socks5_proxy_url(retry_env.get(k) or "")
                    for k in _PROXY_ENV_KEYS
                )
                agy_env = retry_env
                if progress_cb:
                    if switched_to_socks5:
                        progress_cb(
                            f"网络/响应异常，切换本地 SOCKS5 代理自动重试 ({attempt}/{max_retries})..."
                        )
                    else:
                        progress_cb(f"网络/响应异常，自动重试 ({attempt}/{max_retries})...")
                if not self._sleep_interruptible(delay, cancel_event=cancel_event):
                    raise RuntimeError("任务已被用户取消。")

    @staticmethod
    def _prepare_tmp_part_crop(
        image_path: Optional[str],
        tmp_crop_path: str,
        rot: int,
        precomputed_crop_path: str = "",
        max_side: int = 2800,
    ) -> Optional[str]:
        """Create a temporary zoomed part-entity crop PNG inside dirs['tmp'], returning path or None."""
        if precomputed_crop_path and os.path.isfile(precomputed_crop_path):
            try:
                save_oriented_copy(precomputed_crop_path, tmp_crop_path, rotation_cw_deg=rot, max_side=max_side)
                if os.path.isfile(tmp_crop_path):
                    return tmp_crop_path
            except Exception as exc:
                logger.debug("Precomputed part crop copy skipped (%s): %s", precomputed_crop_path, exc)
        if image_path and os.path.isfile(image_path):
            try:
                saved = save_part_region_crop(image_path, tmp_crop_path, rotation_cw_deg=rot, max_side=max_side)
                if saved and os.path.isfile(saved):
                    return saved
            except Exception as exc:
                logger.debug("Auto part-region crop skipped (%s): %s", image_path, exc)
        return None

    def analyze_blueprint(
        self,
        image_path: str,
        current_rotation_deg: int = 0,
        bom_hint: Optional[dict] = None,
        auto_retry_upright: bool = True,
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        repair_feedback: str = "",
        previous_spec: Optional[BlueprintSpec] = None,
    ) -> Tuple[BlueprintSpec, int]:
        dirs = AntigravityBridgeManager.ensure_dirs(self.cfg.output_dir)
        spec_schema, _ = AntigravityBridgeManager.write_schemas(self.cfg.output_dir)
        applied_rot = current_rotation_deg % 360
        precomputed_crop = str((bom_hint or {}).get("part_crop_path") or "")
        cleaned_feedback = (repair_feedback or "").strip()

        raw_analyze_model = self.cfg.resolve_agy_model(for_script=False)
        analyze_model_override: Optional[str] = None
        analyze_timeout_floor_s = 0
        if is_auto_model(raw_analyze_model):
            decision = route_model_for_analyze(
                "antigravity_cli",
                self.cfg.timeout_ms,
                image_path=image_path,
                bom_hint=bom_hint,
                vector_summary=str((bom_hint or {}).get("vector_summary") or ""),
                repair_feedback=cleaned_feedback,
                previous_spec=previous_spec,
            )
            analyze_model_override = decision.model
            analyze_timeout_floor_s = decision.timeout_floor_s
            if progress_cb:
                progress_cb(decision.summary_line())

        def _once(rot: int, stage_label: str) -> BlueprintSpec:
            if progress_cb:
                progress_cb(stage_label)
            uid = uuid.uuid4().hex[:8]
            tmp_png = str(dirs["tmp"] / f"cli_{uid}.png")
            tmp_crop_cand = str(dirs["tmp"] / f"cli_{uid}_partcrop.png")
            tmp_crop: Optional[str] = None
            try:
                tmp_crop = self._prepare_tmp_part_crop(
                    image_path,
                    tmp_crop_cand,
                    rot=rot,
                    precomputed_crop_path=precomputed_crop,
                    max_side=2400,
                )
                save_oriented_copy(
                    image_path,
                    tmp_png,
                    rotation_cw_deg=rot,
                    max_side=1600 if tmp_crop else 3200,
                )
                hint = ""
                if bom_hint:
                    hint = (
                        f"BOM/CAD参考：图号={bom_hint.get('drawing_number','')}, 名称={bom_hint.get('part_name','')}, "
                        f"材料={bom_hint.get('material','')}, 净重={bom_hint.get('weight_kg','')}kg。"
                    )
                    if bom_hint.get("vector_summary"):
                        hint += f"\nCAD矢量解析摘要（来自原始 DWG/DXF/PDF/DWF）：{bom_hint['vector_summary']}"
                    if bom_hint.get("dxf_path"):
                        hint += "\n注意：本图纸来自含矢量轮廓/样条曲线的 DWG/DXF 文件，如含复杂样条轮廓请选 category='custom_script'，后续建模脚本可直接调用 import_dxf_sketch 1:1 导入真实样条草图！"
                if tmp_crop:
                    img_desc = (
                        f"请同时读取当前目录中的两张机械蓝图图片：\n"
                        f"1) 完整图纸 `{os.path.basename(tmp_png)}`（完整路径 `{tmp_png}`）：用于读取标题栏、通用公差、工艺/技术要求及图纸方向；\n"
                        f"2) 去图框放大零件主体图 `{os.path.basename(tmp_crop)}`（完整路径 `{tmp_crop}`）：已自动裁去图框与标题栏，请高分辨率精准核对每个尺寸、公差、孔槽细节。\n"
                        f"请在第一轮并行调用 read_file 同时读取上述两张图片，切勿分多轮串行读取，读完后立即调用 finish 提交结果。"
                    )
                else:
                    img_desc = f"请读取当前目录中的机械蓝图图片 `{os.path.basename(tmp_png)}`（完整路径 `{tmp_png}`，请用高分辨率仔细读取每个数字和公差）。"

                repair_block = ""
                if cleaned_feedback:
                    prev_json_block = (
                        f"\n【上一次识图规格 JSON】：\n{previous_spec.model_dump_json(indent=2)}\n"
                        if previous_spec is not None
                        else ""
                    )
                    repair_block = (
                        "\n\n【自检/视觉QA缺陷回灌 — 请逐像素重读修正】"
                        f"{prev_json_block}"
                        f"\n【物理自检/视觉QA偏差清单】：\n{cleaned_feedback}\n"
                        "请重新逐像素核对去图框放大零件主体图上的每一个尺寸、公差、孔位/孔数、沟槽、台阶与轮廓特征，"
                        "输出修正后的完整 BlueprintSpec JSON。"
                        "若视觉 QA 指出的关键几何特征无法由 5 种参数化模板准确表达，请将 `category` 切换为 `custom_script`，"
                        "并在 `custom_geometry_summary` 中详尽列出全部几何坐标与特征步骤。"
                    )

                prompt = (
                    f"{img_desc}{hint}\n"
                    f"严格识别标题栏、是否需要顺时针旋转扶正（rotation_needed_deg: 0/90/180/270；横版图纸标题栏应在右下角；注意：竖版 A4 若文字已正向可读且底边为通栏标题栏，则已正向填 0，切勿误旋转 90°！）、"
                    f"以及全部精确几何尺寸/公差/粗糙度/技术要求（注意区分折断画法与折弯，V带轮注意区分基准直径dd上的基准宽度bd与槽距e）。\n"
                    f"粗糙度规范：旧版 JIS/台湾三角粗糙度 `▽`/`▽▽`/`▽▽▽`/`▽▽▽▽` 必须换算为 GB/T `Ra12.5`/`Ra6.3`/`Ra1.6`/`Ra0.8` 写入 `default_roughness` 与 `technical_notes`，严禁输出原始 `▽` 或 `△` 字符。\n"
                    f"文字规范：若原图零件名称、材料或技术要求含繁体中文，请统一转写为简体中文输出。\n"
                    f"参数化模板优先：含扳手扁方(`wrench_flats`)、端面孔/PCD螺孔(`end_bolt_holes`)、径向孔(`radial_holes`)的轴请优先选 `shaft_or_bolt`；"
                    f"套筒/法兰请使用 `bushing_or_flange` 并按图填写 `chamfer_mm`、`bore_fillet_mm`、`step_fillet_mm`，避免不必要地回退到 `custom_script`。\n"
                    f"完整 2D 标注与视图规划：请同步填写 `drawing_annotations`（完整覆盖原蓝图每一项尺寸、孔径/孔数、螺纹、PCD、倒角、圆角、公差与粗糙度，数量匹配原蓝图）"
                    f"与 `drawing_views`（`need_top_view`、`need_side_view`、`need_section_aa`、`section_axis`、`section_offset_mm`）。\n"
                    f"可选填写 `machining_features` 对象（如 `blank_type`、`gear_teeth`、`gear_module`、`hole_count`、`tapped_count`、`keyway`、`oil_groove`），在同一次识图中记录典型机加工特征。\n"
                    f"若为多零件装配图、布置图、电气/气动原理图或无单件制造尺寸的示意图，请设 `category=\"non_part_drawing\"` 并填写简明 `non_part_reason`（勿强行套用零件模板）。\n"
                    f"请通过 finish 工具（或仅输出纯 JSON）严格按 JSON Schema 提交结果，未知或未用到的可选字段请直接省略，勿传 null。不要读取无关技能文档。"
                    f"{repair_block}"
                )
                run_agy_kwargs: Dict[str, object] = {
                    "progress_cb": progress_cb,
                    "agent_name": self.cfg.agy_agent,
                    "cancel_event": cancel_event,
                }
                if analyze_model_override is not None:
                    run_agy_kwargs["model_override"] = analyze_model_override
                if analyze_timeout_floor_s > 0:
                    run_agy_kwargs["timeout_floor_s"] = analyze_timeout_floor_s
                data = self._run_agy(
                    prompt,
                    spec_schema,
                    [str(dirs["tmp"])],
                    **run_agy_kwargs,  # type: ignore[arg-type]
                )
                return BlueprintSpec.model_validate(data)
            finally:
                for tmp_f in dict.fromkeys(p for p in (tmp_png, tmp_crop, tmp_crop_cand) if p):
                    try:
                        os.remove(tmp_f)
                    except OSError:
                        pass

        first_stage = "AI根据自检/QA反馈重读修正蓝图尺寸中..." if cleaned_feedback else "AI读取蓝图尺寸中..."
        spec = _once(applied_rot, first_stage)
        if auto_retry_upright and spec.rotation_needed_deg in (90, 180, 270):
            if self._is_cancelled(cancel_event):
                raise RuntimeError("任务已被用户取消。")
            rot_delta = spec.rotation_needed_deg
            applied_rot = (applied_rot + rot_delta) % 360
            spec = _once(applied_rot, f"自动扶正{rot_delta}°后二次精读...")
            spec.rotation_needed_deg = 0
        return spec, applied_rot

    def generate_custom_sw_script(
        self,
        spec: BlueprintSpec,
        image_path: Optional[str] = None,
        rotation_deg: int = 0,
        previous_error: str = "",
        previous_code: str = "",
        source_dxf_path: str = "",
        vector_summary: str = "",
        part_crop_path: str = "",
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> CustomScriptResponse:
        if progress_cb:
            progress_cb("生成异形件SW脚本中..." if not previous_error else "自动修复SW脚本中...")
        dirs = AntigravityBridgeManager.ensure_dirs(self.cfg.output_dir)
        script_schema = dirs["root"] / "custom_script_schema.json"
        _write_schema_if_changed(script_schema, inline_json_schema(CustomScriptResponse.model_json_schema()))
        add_dirs = [str(dirs["tmp"])]
        img_note = ""
        tmp_png: Optional[str] = None
        tmp_crop: Optional[str] = None
        uid = uuid.uuid4().hex[:8]
        tmp_crop_cand = str(dirs["tmp"] / f"cli_scr_{uid}_partcrop.png")
        try:
            tmp_crop = self._prepare_tmp_part_crop(
                image_path,
                tmp_crop_cand,
                rot=rotation_deg,
                precomputed_crop_path=part_crop_path,
                max_side=2400,
            )
            if image_path and os.path.exists(image_path):
                tmp_png = str(dirs["tmp"] / f"cli_scr_{uid}.png")
                save_oriented_copy(
                    image_path,
                    tmp_png,
                    rotation_cw_deg=rotation_deg,
                    max_side=1600 if tmp_crop else 2400,
                )
                img_note = f"\n参考原蓝图图片：`{tmp_png}`。"
            if tmp_crop:
                img_note += f"\n参考去图框放大零件主体图：`{tmp_crop}`（更清晰地显示几何与尺寸细节）。"
            if tmp_png and tmp_crop:
                img_note += "\n请在第一轮并行调用 read_file 同时读取上述两张图片，切勿分多轮串行读取，读完后立即调用 finish 提交结果。"
            if previous_error:
                if (previous_code or "").strip():
                    err_block = f"\n上次报错需修复：{previous_error}\n上次代码：\n{previous_code}"
                else:
                    err_block = f"\n视觉QA复核修正要求：{previous_error}"
            else:
                err_block = ""
            dxf_block = (
                f"\n- source_dxf_path (当前已提取原始 DXF 路径: `{source_dxf_path}`)\n"
                "- import_dxf_sketch(doc, source_dxf_path, plane='front', offset_xy_mm=(0,0), bbox_filter_mm=None, layer_include=None, spline_tol_mm=0.12) -> 直接将 DXF/DWG 中的真实样条曲线(SPLINE)/圆弧/圆/多段线 1:1 绘入 SolidWorks 草图并返回草图名！含样条曲线轮廓的零件请务必优先调用 import_dxf_sketch 再 extrude_boss/revolve_boss！"
                if source_dxf_path
                else ""
            )
            vec_block = f"\nCAD 矢量解析摘要：{vector_summary}" if vector_summary.strip() else ""
            prompt = (
                "你是中文 SolidWorks 2016–2026 Python COM (pywin32) 建模专家。请根据以下机械零件规格生成直接可执行的纯 Python 代码（放入 python_code 字段，不含 markdown 围栏）。\n"
                "跨版本兼容要求：避免使用仅 SW 2020+/2021+ 可用的 API（如 CreateMassProperty2、SaveAs3、SetDisplayMode4、FeatureCut4、HoleWizard6），优先使用已提供的辅助函数或 SW 2016+ 通用 API（如 FeatureExtrusion2、FeatureCut3、FeatureRevolve2、InsertRefPlane）。\n"
                "执行环境已提供变量与辅助函数（禁止重新 import 或新建/保存/关闭 doc）：\n"
                "- sw, doc, sm (=doc.SketchManager, 已设 AddToDB=True), fm (=doc.FeatureManager), math, unwrap\n"
                "- empty: VARIANT(VT_DISPATCH, None)（已提供 VARIANT、make_variant(vt, val) 及 VT_ARRAY/VT_DISPATCH/VT_R8/VT_I4/VT_BSTR/VT_BYREF 常量；严禁 import 或引用 win32com/pythoncom）\n"
                "- select_plane(doc, ['前视基准面']) / ['上视基准面'] / ['右视基准面']\n"
                "- find_last_sketch(doc)\n"
                "- extrude_boss(doc, sk_name, depth_mm, mid_plane=False)（沿 +Normal 拉伸）\n"
                "- extrude_cut_through_all(doc, sk_name)（双向完全贯穿切除，通孔/通窗优先使用）\n"
                "- extrude_cut_blind(doc, sk_name, depth_mm, flip_dir=False, allow_auto_flip=True)（SolidWorks 盲孔切除默认沿 -Normal；未切入时会自动翻转方向重试）\n"
                f"- revolve_boss(doc, sk_name, angle_deg=360.0){dxf_block}\n"
                "关键规则：\n"
                "1. 所有草图坐标单位为【米】（mm / 1000.0）！\n"
                "2. 方向陷阱：`extrude_boss(..., mid_plane=False)` 沿 `+Normal` 拉伸，而 SolidWorks 盲孔切除（`FeatureCut3`）默认沿 `-Normal`（反方向）！通孔/通窗/贯穿开口请优先使用 `extrude_cut_through_all`；盲孔/盲槽请使用 `extrude_cut_blind`（已内置 `allow_auto_flip=True` 自动翻转重试）。\n"
                "3. 画半圆弧槽或圆弧请优先使用 sm.Create3PointArc(x1, y1, 0, x2, y2, 0, xm, ym, 0)（起点、终点、弧上中点），绝对不要反转方向！\n"
                "4. 旋转体轮廓必须在前视基准面 (XY) 绕水平 X 轴旋转（sm.CreateCenterLine(-0.01, 0, 0, L+0.01, 0, 0)），所有点严格在 Y>=0 一侧且首尾闭合；倒角可直接画在旋转轮廓的斜边上，最稳妥不易选边失败！\n"
                "5. 轮毂径向孔/顶丝孔：可在上视基准面 (XZ，草图 x 对应模型 X，草图 y 对应 -Z) 或前视基准面画圆后单向/双向切除；注意若只需要打穿轮毂一侧壁，可用 extrude_cut_blind 从轴心向上切穿外圆，或从外圆向内切。\n"
                "6. 基准面坐标系与禁止 SelectByRay：严禁调用 `SelectByRay` 选任意实体面直接草绘孔或凸台（反向实体面局部坐标轴与标准基准面相反，极易把孔画到实体外空气中导致悬空）；统一在三大标准基准面或用 `fm.InsertRefPlane(8 / 264, dist_m, 0, 0, 0, 0)` 偏置标准基准面上草绘。三大标准基准面草图局部 `(u, v)` 与模型 `(X, Y, Z)` 精确对照：\n"
                "   - `前视基准面` (XY): `u = +X, v = +Y, +Normal = +Z`\n"
                "   - `上视基准面` (XZ): `u = +X, v = -Z, +Normal = +Y`（注意局部 `v` 轴指向模型 `-Z`！）\n"
                "   - `右视基准面` (YZ): `u = -Z, v = +Y, +Normal = +X`（注意局部 `u` 轴指向模型 `-Z`！）\n"
                "7. 钣金/薄板接缝防零厚度：相邻折板/补强板与主壳交接处请重叠 `0.1~0.5mm` 或保证实体面重合，避免仅边线接触触发零厚度拉伸失败。\n"
                "8. 所有 0 参 COM 方法禁止加括号（如 doc.EditRebuild3() 会报错），一律用 unwrap(doc.EditRebuild3)。\n"
                "9. 请同步在提交 JSON 中填写 `drawing_annotations`（完整覆盖原蓝图每一项尺寸、孔径/孔数、螺纹、倒角、圆角、PCD、公差，匹配原图标注总数）与 `drawing_views`（推荐是否需要俯视图、侧视图、A-A 剖视图及剖切方向/偏移）。\n"
                "10. 严禁调用任何终端命令（run_command）或读写文件工具！如需参考图纸仅可在第一轮调用 read_file 读取上述 PNG（若同时提供了完整图与放大图请在第一轮并行同时读取），随后立即调用 finish 工具提交 explanation、python_code、drawing_annotations 与 drawing_views（source_dxf_path 仅用于在生成代码中传给 import_dxf_sketch，切勿在终端里查看或解析 DXF）。\n"
                f"{img_note}{vec_block}\n规格 JSON：\n{spec.model_dump_json(indent=2)}{err_block}"
            )
            raw_script_model = self.cfg.resolve_agy_model(for_script=True)
            script_model_override: str = raw_script_model
            script_timeout_floor_s = 0
            if is_auto_model(raw_script_model):
                decision = route_model_for_script(
                    "antigravity_cli",
                    self.cfg.timeout_ms,
                    spec=spec,
                    vector_summary=vector_summary,
                    previous_error=previous_error,
                    previous_code=previous_code,
                    image_path=image_path or "",
                )
                script_model_override = decision.model
                script_timeout_floor_s = decision.timeout_floor_s
                if progress_cb:
                    progress_cb(decision.summary_line())
            script_run_kwargs: Dict[str, object] = {
                "progress_cb": progress_cb,
                "agent_name": self.cfg.agy_script_agent,
                "cancel_event": cancel_event,
                "model_override": script_model_override,
            }
            if script_timeout_floor_s > 0:
                script_run_kwargs["timeout_floor_s"] = script_timeout_floor_s
            data = self._run_agy(
                prompt,
                script_schema,
                add_dirs,
                **script_run_kwargs,  # type: ignore[arg-type]
            )
            return CustomScriptResponse.model_validate(data)
        finally:
            for tmp_f in dict.fromkeys(p for p in (tmp_png, tmp_crop, tmp_crop_cand) if p):
                try:
                    os.remove(tmp_f)
                except OSError:
                    pass

    def patch_custom_sw_script(
        self,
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
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> ScriptPatchResponse:
        if progress_cb:
            progress_cb("生成局部增量补丁脚本中...")
        dirs = AntigravityBridgeManager.ensure_dirs(self.cfg.output_dir)
        patch_schema = dirs["root"] / "script_patch_schema.json"
        _write_schema_if_changed(
            patch_schema, inline_json_schema(ScriptPatchResponse.model_json_schema())
        )
        add_dirs: List[str] = [str(dirs["tmp"])]
        seen_dirs: Set[str] = {os.path.normcase(os.path.abspath(str(dirs["tmp"])))}
        img_paths_for_prompt: List[str] = []
        used_labels: List[str] = []
        has_overview = False

        if overview_image_path and os.path.isfile(overview_image_path):
            img_paths_for_prompt.append(overview_image_path)
            has_overview = True
            ov_dir = str(Path(overview_image_path).parent)
            norm_ov = os.path.normcase(os.path.abspath(ov_dir))
            if norm_ov not in seen_dirs and os.path.isdir(ov_dir):
                seen_dirs.add(norm_ov)
                add_dirs.append(ov_dir)

        for idx, cp in enumerate(crop_image_paths):
            if cp and os.path.isfile(cp):
                img_paths_for_prompt.append(cp)
                used_labels.append(crop_labels[idx] if idx < len(crop_labels) else f"局部图#{idx + 1}")
                cdir = str(Path(cp).parent)
                norm_cd = os.path.normcase(os.path.abspath(cdir))
                if norm_cd not in seen_dirs and os.path.isdir(cdir):
                    seen_dirs.add(norm_cd)
                    add_dirs.append(cdir)

        img_read_lines = "\n".join(f"- `{p}`" for p in img_paths_for_prompt)
        read_instr = (
            "请在第一轮并行调用 `read_file`（`MediaResolution: high`）同时读取以下所有图片，"
            "并在第二轮立即调用 `finish` 提交符合 `ScriptPatchResponse` Schema 的补丁 JSON，严禁分多轮串行读取或调用终端命令：\n"
            f"{img_read_lines}\n\n"
            if img_paths_for_prompt
            else "请直接调用 `finish` 提交符合 `ScriptPatchResponse` Schema 的补丁 JSON，严禁调用终端命令：\n\n"
        )
        prompt = read_instr + build_script_patch_prompt(
            spec=spec,
            base_script=base_script,
            defect_instructions=defect_instructions,
            has_overview=has_overview,
            crop_labels=used_labels,
            source_dxf_path=source_dxf_path,
            vector_summary=vector_summary,
            previous_patch_error=previous_patch_error,
        )

        raw_script_model = self.cfg.resolve_agy_model(for_script=True)
        script_model_override: str = raw_script_model
        script_timeout_floor_s = 0
        if is_auto_model(raw_script_model):
            decision = route_model_for_script(
                "antigravity_cli",
                self.cfg.timeout_ms,
                spec=spec,
                vector_summary=vector_summary,
                previous_error=previous_patch_error or defect_instructions,
                previous_code=base_script,
                image_path=overview_image_path or "",
            )
            script_model_override = decision.model
            script_timeout_floor_s = decision.timeout_floor_s
            if progress_cb:
                progress_cb(decision.summary_line())

        script_run_kwargs: Dict[str, object] = {
            "progress_cb": progress_cb,
            "agent_name": self.cfg.agy_script_agent,
            "cancel_event": cancel_event,
            "model_override": script_model_override,
        }
        if script_timeout_floor_s > 0:
            script_run_kwargs["timeout_floor_s"] = script_timeout_floor_s
        data = self._run_agy(
            prompt,
            patch_schema,
            add_dirs,
            **script_run_kwargs,  # type: ignore[arg-type]
        )
        return ScriptPatchResponse.model_validate(data)

    def qa_compare_drawing(
        self,
        orig_image_path: str,
        orig_rotation_deg: int,
        generated_drw_png_path: str,
        spec: Optional[BlueprintSpec] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        generated_3d_png_path: str = "",
        part_crop_path: str = "",
        generated_3d_back_png_path: str = "",
        qa_context: str = "",
    ) -> QAReport:
        if progress_cb:
            progress_cb("AI视觉对比质检中...")
        has_drw = bool(generated_drw_png_path and os.path.isfile(generated_drw_png_path))
        has_3d = bool(generated_3d_png_path and os.path.isfile(generated_3d_png_path))
        norm_drw = os.path.normcase(os.path.abspath(generated_drw_png_path)) if has_drw else ""
        if has_drw and has_3d and os.path.normcase(os.path.abspath(generated_3d_png_path)) == norm_drw:
            has_3d = False
        has_3d_back = bool(generated_3d_back_png_path and os.path.isfile(generated_3d_back_png_path))
        if has_3d_back:
            norm_back = os.path.normcase(os.path.abspath(generated_3d_back_png_path))
            if (has_drw and norm_back == norm_drw) or (
                has_3d and norm_back == os.path.normcase(os.path.abspath(generated_3d_png_path))
            ):
                has_3d_back = False
        if not has_drw and not has_3d and not has_3d_back:
            raise FileNotFoundError("视觉 QA 缺少可用的 SolidWorks 生成预览图（工程图与 3D 预览均不存在）。")

        dirs = AntigravityBridgeManager.ensure_dirs(self.cfg.output_dir)
        _, qa_schema = AntigravityBridgeManager.write_schemas(self.cfg.output_dir)
        uid = uuid.uuid4().hex[:8]
        tmp_sheet = str(dirs["tmp"] / f"qa_sheet_{uid}.png")
        tmp_orig = str(dirs["tmp"] / f"qa_orig_{uid}.png")
        tmp_dual_3d = str(dirs["tmp"] / f"qa_dual3d_{uid}.png")
        tmp_crop_cand = str(dirs["tmp"] / f"qa_orig_{uid}_partcrop.png")
        tmp_crop_created: Optional[str] = None
        crop_ref: Optional[str] = None
        dual_ref: Optional[str] = None
        ctx = f"\n参考零件：{spec.drawing_number} {spec.part_name} ({spec.material})" if spec else ""
        qa_ctx_block = f"\n{qa_context.strip()}" if (qa_context or "").strip() else ""
        qa_angle_rule = (
            "务必同时检查正面与背面两个 3D 视角（如提供）后再判定任何孔、止口、台阶或凹槽是否缺失；"
            "请在高分辨率原图上直接核对尺寸数字，避免因缩放误读。"
            f"\n{QA_CAD_SIMPLIFICATION_RULE}"
        )
        try:
            # Prefer separate high-resolution images; fall back to composite sheet only if multi-image fails
            multi_ready = False
            try:
                save_oriented_copy(orig_image_path, tmp_orig, rotation_cw_deg=orig_rotation_deg, max_side=2400)
                if part_crop_path and os.path.isfile(part_crop_path):
                    if (orig_rotation_deg % 360) == 0:
                        crop_ref = part_crop_path
                    else:
                        tmp_crop_created = self._prepare_tmp_part_crop(
                            orig_image_path,
                            tmp_crop_cand,
                            rot=orig_rotation_deg,
                            precomputed_crop_path=part_crop_path,
                            max_side=2400,
                        )
                        crop_ref = tmp_crop_created
                else:
                    tmp_crop_created = self._prepare_tmp_part_crop(
                        orig_image_path,
                        tmp_crop_cand,
                        rot=orig_rotation_deg,
                        precomputed_crop_path="",
                        max_side=2400,
                    )
                    crop_ref = tmp_crop_created

                if has_3d and has_3d_back:
                    try:
                        compose_dual_3d_preview(
                            generated_3d_png_path,
                            generated_3d_back_png_path,
                            tmp_dual_3d,
                        )
                        if os.path.isfile(tmp_dual_3d) and os.path.getsize(tmp_dual_3d) > 0:
                            dual_ref = tmp_dual_3d
                    except Exception as exc:
                        logger.debug("compose_dual_3d_preview failed in agy agent: %s", exc)
                        try:
                            os.remove(tmp_dual_3d)
                        except OSError:
                            pass
                        dual_ref = None
                multi_ready = os.path.isfile(tmp_orig) and os.path.getsize(tmp_orig) > 0
            except Exception as exc:
                logger.debug(
                    "Multi-image QA preparation failed, falling back to composite sheet: %s",
                    exc,
                )
                try:
                    os.remove(tmp_orig)
                except OSError:
                    pass
                multi_ready = False

            if multi_ready:
                img_items: List[str] = [f"1) 原始完整蓝图：`{tmp_orig}`（用于核对总貌、标题栏与技术要求）"]
                idx = 2
                if crop_ref:
                    img_items.append(
                        f"{idx}) 原始去图框放大零件主体图：`{crop_ref}`（用于高分辨率核对原图几何细节、孔槽与尺寸公差）"
                    )
                    idx += 1
                if has_drw:
                    img_items.append(f"{idx}) SolidWorks 生成的新国标 2D 工程图：`{generated_drw_png_path}`")
                    idx += 1
                if dual_ref:
                    img_items.append(
                        f"{idx}) SolidWorks 双角度 3D 实体预览图（左：主视角 | 右：背面视角）：`{dual_ref}`"
                    )
                    idx += 1
                else:
                    if has_3d:
                        img_items.append(
                            f"{idx}) SolidWorks 生成的 3D 实体主视角预览图：`{generated_3d_png_path}`"
                        )
                        idx += 1
                    if has_3d_back:
                        img_items.append(
                            f"{idx}) SolidWorks 生成的 3D 实体背面视角预览图：`{generated_3d_back_png_path}`"
                        )
                        idx += 1

                prompt = (
                    "请并行调用 `read_file` 读取以下高分辨率独立图片，同时审查 3D 实体几何造型与 2D 国标工程图精度：\n"
                    + "\n".join(img_items)
                    + f"{ctx}\n{qa_angle_rule}\n"
                    "逐项核对几何形状、孔数/孔位、带槽/键槽、台阶/倒角、关键尺寸公差、标题栏与文字遮挡；"
                    "请分别填写 `geometry_3d_score`（0-100，仅评 3D 几何造型还原度）、`drawing_2d_score`（0-100，仅评 2D 视图/标注完整度/公差/标题栏）、"
                    "`orig_dim_count`（原蓝图标注总数估算，含尺寸/孔标/粗糙度/倒角）与 `gen_dim_count`（SW 工程图已标出标注总数，重点清点漏标）；"
                    "若存在偏差请逐条写入 `issues`（注明 `severity`、`category` [`geometry_3d`/`drawing_2d`/`title_block`] 与可执行 `suggested_fix`），"
                    "对于每条 `critical`/`warning` 缺陷请同时填写 `defect_type`（`missing_feature`/`wrong_dimension`/`missing_annotation`/`layout_overlap`）、"
                    "`bbox_orig`（严格基于图片1【扶正后完整原始蓝图】的 `[y1, x1, y2, x2]` 0-1000 归一化坐标，切勿使用裁剪放大图坐标）"
                    "及 `bbox_gen`（SW 生成工程图中可见时的 `[y1, x1, y2, x2]` 0-1000 归一化坐标），"
                    "请通过 finish 工具（或仅输出纯 JSON）严格按 JSON Schema 提交结果，不要读取无关技能文档。"
                    + qa_ctx_block
                )

                add_dirs = []
                seen_dirs: Set[str] = set()
                for cand_dir in (
                    str(dirs["tmp"]),
                    str(Path(crop_ref).parent) if crop_ref else "",
                    str(Path(generated_drw_png_path).parent) if has_drw else "",
                    str(Path(generated_3d_png_path).parent) if (has_3d and not dual_ref) else "",
                    str(Path(generated_3d_back_png_path).parent) if (has_3d_back and not dual_ref) else "",
                ):
                    if cand_dir and os.path.isdir(cand_dir):
                        norm_d = os.path.normcase(os.path.abspath(cand_dir))
                        if norm_d not in seen_dirs:
                            seen_dirs.add(norm_d)
                            add_dirs.append(cand_dir)
            else:
                compose_qa_comparison_sheet(
                    orig_image_path=orig_image_path,
                    orig_rotation_deg=orig_rotation_deg,
                    generated_drw_png_path=generated_drw_png_path if has_drw else "",
                    dst_path=tmp_sheet,
                    part_crop_path=part_crop_path,
                    generated_3d_png_path=generated_3d_png_path if has_3d else "",
                    generated_3d_back_png_path=generated_3d_back_png_path if has_3d_back else "",
                )
                panel_descs: List[str] = [
                    "- `1. Original Full Blueprint`：原始完整蓝图（核对总貌、标题栏与技术要求）",
                    "- `2. Original Part-Entity Zoom`（如有）：原始去图框放大零件主体图（高分辨率核对原图几何细节、孔槽与尺寸公差）",
                ]
                if has_drw:
                    panel_descs.append("- `3. SolidWorks Generated GB Drawing`：SolidWorks 生成的新国标 2D 工程图")
                if has_3d and has_3d_back:
                    panel_descs.append("- `4. SolidWorks 3D Dual-Angle (Front | Back)`：SolidWorks 双角度 3D 预览（左主视 | 右背面）")
                elif has_3d or has_3d_back:
                    panel_descs.append("- `4. SolidWorks 3D Model Preview`：SolidWorks 生成的 3D 实体等轴测预览图")

                prompt = (
                    f"请仅调用一次 `read_file` 读取单张多宫格视觉对比拼图 `{os.path.basename(tmp_sheet)}`（完整路径 `{tmp_sheet}`），"
                    "各面板顶部深色标题栏说明如下：\n"
                    + "\n".join(panel_descs)
                    + f"{ctx}\n{qa_angle_rule}\n"
                    "逐项核对 3D 实体几何造型与 2D 国标工程图的几何形状、孔数/孔位、带槽/键槽、台阶/倒角、关键尺寸公差、标题栏与文字遮挡；"
                    "请分别填写 `geometry_3d_score`（0-100，仅评 3D 几何造型还原度）、`drawing_2d_score`（0-100，仅评 2D 视图/标注完整度/公差/标题栏）、"
                    "`orig_dim_count`（原蓝图标注总数估算，含尺寸/孔标/粗糙度/倒角）与 `gen_dim_count`（SW 工程图已标出标注总数，重点清点漏标）；"
                    "若存在偏差请逐条写入 `issues`（注明 `severity`、`category` [`geometry_3d`/`drawing_2d`/`title_block`] 与可执行 `suggested_fix`），"
                    "对于每条 `critical`/`warning` 缺陷请同时填写 `defect_type`（`missing_feature`/`wrong_dimension`/`missing_annotation`/`layout_overlap`）；"
                    "由于当前为多宫格拼接图回退模式（整图坐标不对应单一扶正原图/工程图坐标系），请将 `bbox_orig` 与 `bbox_gen` 留空（`null`），切勿填写面板局部坐标，"
                    "读取该单图后立即通过 `finish` 工具（或仅输出纯 JSON）严格按 JSON Schema 提交 QAReport，不要读取无关技能文档。"
                    + qa_ctx_block
                )
                add_dirs = [str(dirs["tmp"])]

            data = self._run_agy(
                prompt,
                qa_schema,
                add_dirs,
                progress_cb=progress_cb,
                agent_name=self.cfg.agy_qa_agent,
                cancel_event=cancel_event,
            )
            return QAReport.model_validate(data)
        finally:
            for tmp_f in dict.fromkeys(
                p for p in (tmp_sheet, tmp_orig, tmp_dual_3d, tmp_crop_created, tmp_crop_cand) if p
            ):
                try:
                    os.remove(tmp_f)
                except OSError:
                    pass
