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

import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

from .config import AppConfig, atomic_write_text
from .image_utils import save_oriented_copy
from .schemas import BlueprintSpec, CustomScriptResponse, QAReport, TaskRecord


_schema_lock = threading.Lock()


def _write_schema_if_changed(path: Path, schema_dict: dict) -> None:
    """Atomically write a JSON schema file only when content differs from disk."""
    content = json.dumps(schema_dict, indent=2, ensure_ascii=False)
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
    "code 429",
    "rate limit",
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
    "返回空结构化响应",
    "agy cli 调用超时",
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


def is_transient_cli_error(err_text: str) -> bool:
    """Return True for retryable transient network, timeout, or empty-envelope CLI errors."""
    raw = err_text or ""
    if is_quota_exhausted_error(raw) or "任务已被用户取消" in raw:
        return False
    low = raw.lower()
    return any(marker in low for marker in _TRANSIENT_ERROR_MARKERS) or bool(_TRANSIENT_ERROR_RE.search(low))


def inline_json_schema(schema: dict) -> dict:
    """Recursively dereference local $defs/$ref and unwrap nullable two-branch anyOf."""
    root_defs = schema.get("$defs")
    defs: Dict[str, dict] = root_defs if isinstance(root_defs, dict) else {}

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
                    if k in ("$ref", "$defs"):
                        continue
                    if k == "default" and v is None:
                        continue
                    merged[k] = _resolve(v, seen)
                if "default" in merged and merged["default"] is None:
                    merged.pop("default")
                return merged
            out_ref = {k: _resolve(v, seen) for k, v in node.items() if k != "$defs"}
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
                    if k in ("anyOf", "$defs"):
                        continue
                    if k == "default" and v is None:
                        continue
                    if v is not None:
                        merged[k] = _resolve(v, seen)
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
            if k == "$defs":
                continue
            if k == "default" and v is None:
                continue
            out[k] = _resolve(v, seen)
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


class AntigravityCLIAgent:
    """Official Antigravity CLI (`agy -p --json-schema --output-format json`) headless runner."""

    _server_lock = threading.Lock()
    _server_warmed = False
    _agents_lock = threading.Lock()
    _agents_cache: Dict[str, List[str]] = {}
    _proc_lock = threading.Lock()
    _active_procs: Set[subprocess.Popen] = set()
    _cancel_event = threading.Event()

    def __init__(self, cfg: AppConfig, ignore_global_cancel: bool = False):
        self.cfg = cfg
        self._ignore_global_cancel = bool(ignore_global_cancel)

    @classmethod
    def reset_cancel(cls):
        cls._cancel_event.clear()

    @classmethod
    def is_cancelled(cls) -> bool:
        return cls._cancel_event.is_set()

    @classmethod
    def cancel_all_running(cls):
        """Terminate all in-flight agy CLI subprocesses cleanly."""
        cls._cancel_event.set()
        with cls._proc_lock:
            for p in list(cls._active_procs):
                try:
                    p.terminate()
                except Exception:
                    pass
            cls._active_procs.clear()

    def ensure_server_started(self, progress_cb: Optional[Callable[[str], None]] = None) -> None:
        """Warm up the shared local agy server once so concurrent workers never race."""
        if AntigravityCLIAgent._server_warmed:
            return
        with AntigravityCLIAgent._server_lock:
            if AntigravityCLIAgent._server_warmed:
                return
            exe = self.resolve_cli()
            if not exe:
                return
            if progress_cb:
                progress_cb("启动本地 Antigravity 服务...")
            try:
                subprocess.run(
                    [exe, "server", "start"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=20,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except Exception:
                pass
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
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if res.returncode != 0:
            return []
        agents = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
        with AntigravityCLIAgent._agents_lock:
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

    def _extract_json_from_cli_stdout(self, stdout_text: str) -> dict:
        text = stdout_text.strip()
        if not text:
            raise RuntimeError("agy CLI 未返回任何输出。")
        obj = self._parse_json_str(text)

        # Unwrap official `agy --output-format json` envelope:
        # {"conversation_id": ..., "status": "SUCCESS", "response": "...", ...}
        if isinstance(obj, dict):
            if obj.get("status") and str(obj.get("status")).upper() not in ("SUCCESS", "OK", "COMPLETED"):
                raise RuntimeError(f"agy 返回状态异常: {obj.get('status')} | {obj.get('error') or obj.get('response')}")
            for key in ("structured_output", "response", "output", "result", "text"):
                if key in obj and obj[key]:
                    inner = obj[key]
                    if isinstance(inner, str) and not inner.strip():
                        continue
                    if isinstance(inner, dict):
                        return inner
                    if isinstance(inner, str):
                        return self._parse_json_str(inner)
            if (
                "status" in obj
                and any(k in obj for k in ("conversation_id", "session_id", "response", "structured_output"))
            ):
                raise RuntimeError("agy CLI 返回空结构化响应（未提交结果，可能因工具权限受限或会话提前中止）")
        return obj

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

    def _run_agy(
        self,
        prompt: str,
        schema_path: Path,
        add_dirs: List[str],
        progress_cb: Optional[Callable[[str], None]] = None,
        agent_name: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> dict:
        if self._is_cancelled(cancel_event):
            raise RuntimeError("任务已被用户取消。")
        exe = self.resolve_cli()
        if not exe:
            raise RuntimeError(self.is_available()[1])

        self.ensure_server_started(progress_cb=progress_cb)
        if self._is_cancelled(cancel_event):
            raise RuntimeError("任务已被用户取消。")

        cmd = [
            exe,
            "-p", prompt,
            "--output-format", "json",
            "--json-schema", str(schema_path),
            "--disable-slash-commands",
        ]
        if self.cfg.agy_model.strip():
            cmd.extend(["--model", self.cfg.agy_model.strip()])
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
                cmd.extend(["--agent", resolved_agent])
                if progress_cb and not used_fallback:
                    progress_cb(f"调用智能体 {resolved_agent} 执行中...")
            elif progress_cb:
                progress_cb(f"未检测到智能体 {cleaned_agent}，回退默认引擎...")
        for d in add_dirs:
            if d and os.path.isdir(d):
                cmd.extend(["--add-dir", d])

        timeout_s = max(180, int(self.cfg.timeout_ms / 1000))
        cwd = add_dirs[0] if add_dirs and os.path.isdir(add_dirs[0]) else None
        max_retries = 2
        backoff_delays: Tuple[float, ...] = (1.5, 3.5)
        timeout_retries = 0
        attempt = 0

        while True:
            try:
                cancelled_after_spawn = False
                with self._proc_lock:
                    if self._is_cancelled(cancel_event):
                        raise RuntimeError("任务已被用户取消。")
                    proc = subprocess.Popen(
                        cmd,
                        cwd=cwd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    if self._is_cancelled(cancel_event):
                        cancelled_after_spawn = True
                        try:
                            proc.terminate()
                        except OSError:
                            pass
                    else:
                        self._active_procs.add(proc)
                if cancelled_after_spawn:
                    try:
                        proc.communicate(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.communicate()
                    except OSError:
                        pass
                    raise RuntimeError("任务已被用户取消。")
                try:
                    stdout_s, stderr_s = proc.communicate(timeout=timeout_s)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    raise RuntimeError(f"agy CLI 调用超时（>{timeout_s}s）")
                finally:
                    with self._proc_lock:
                        self._active_procs.discard(proc)

                if self._is_cancelled(cancel_event):
                    raise RuntimeError("任务已被用户取消。")
                if proc.returncode != 0:
                    raise RuntimeError(f"agy 执行失败 (exit {proc.returncode}): {(stderr_s or stdout_s)[:500]}")
                return self._extract_json_from_cli_stdout(stdout_s)
            except RuntimeError as exc:
                err_text = str(exc)
                if self._is_cancelled(cancel_event) or not is_transient_cli_error(err_text):
                    raise
                if "agy cli 调用超时" in err_text.lower():
                    if timeout_retries >= 1:
                        raise
                    timeout_retries += 1
                if attempt >= max_retries:
                    raise
                attempt += 1
                delay = backoff_delays[min(attempt - 1, len(backoff_delays) - 1)]
                if progress_cb:
                    progress_cb(f"网络/响应异常，自动重试 ({attempt}/{max_retries})...")
                if not self._sleep_interruptible(delay, cancel_event=cancel_event):
                    raise RuntimeError("任务已被用户取消。")

    def analyze_blueprint(
        self,
        image_path: str,
        current_rotation_deg: int = 0,
        bom_hint: Optional[dict] = None,
        auto_retry_upright: bool = True,
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Tuple[BlueprintSpec, int]:
        dirs = AntigravityBridgeManager.ensure_dirs(self.cfg.output_dir)
        spec_schema, _ = AntigravityBridgeManager.write_schemas(self.cfg.output_dir)
        applied_rot = current_rotation_deg % 360

        def _once(rot: int, stage_label: str) -> BlueprintSpec:
            if progress_cb:
                progress_cb(stage_label)
            tmp_png = str(dirs["tmp"] / f"cli_{uuid.uuid4().hex[:8]}.png")
            save_oriented_copy(image_path, tmp_png, rotation_cw_deg=rot, max_side=3200)
            try:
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
                prompt = (
                    f"请读取当前目录中的机械蓝图图片 `{os.path.basename(tmp_png)}`（完整路径 `{tmp_png}`，请用高分辨率仔细读取每个数字和公差）。{hint}\n"
                    f"严格识别标题栏、是否需要顺时针旋转扶正（rotation_needed_deg: 0/90/180/270，标题栏应在右下角）、"
                    f"以及全部精确几何尺寸/公差/粗糙度/技术要求（注意区分折断画法与折弯，V带轮注意区分基准直径dd上的基准宽度bd与槽距e）。\n"
                    f"请通过 finish 工具（或仅输出纯 JSON）严格按 JSON Schema 提交结果，未知或未用到的可选字段请直接省略，勿传 null。不要读取无关技能文档。"
                )
                data = self._run_agy(
                    prompt,
                    spec_schema,
                    [str(dirs["tmp"])],
                    progress_cb=progress_cb,
                    agent_name=self.cfg.agy_agent,
                    cancel_event=cancel_event,
                )
                return BlueprintSpec.model_validate(data)
            finally:
                try:
                    os.remove(tmp_png)
                except OSError:
                    pass

        spec = _once(applied_rot, "AI读取蓝图尺寸中...")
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
        tmp_png = None
        if image_path and os.path.exists(image_path):
            tmp_png = str(dirs["tmp"] / f"cli_scr_{uuid.uuid4().hex[:8]}.png")
            save_oriented_copy(image_path, tmp_png, rotation_cw_deg=rotation_deg, max_side=2400)
            img_note = f"\n参考原蓝图图片：`{tmp_png}`。"
        try:
            err_block = f"\n上次报错需修复：{previous_error}\n上次代码：\n{previous_code}" if previous_error else ""
            dxf_block = (
                f"\n- source_dxf_path (当前已提取原始 DXF 路径: `{source_dxf_path}`)\n"
                "- import_dxf_sketch(doc, source_dxf_path, plane='front', offset_xy_mm=(0,0), bbox_filter_mm=None, layer_include=None, spline_tol_mm=0.12) -> 直接将 DXF/DWG 中的真实样条曲线(SPLINE)/圆弧/圆/多段线 1:1 绘入 SolidWorks 草图并返回草图名！含样条曲线轮廓的零件请务必优先调用 import_dxf_sketch 再 extrude_boss/revolve_boss！"
                if source_dxf_path
                else ""
            )
            vec_block = f"\nCAD 矢量解析摘要：{vector_summary}" if vector_summary.strip() else ""
            prompt = (
                "你是中文 SolidWorks 2025/2026 Python COM (pywin32) 建模专家。请根据以下机械零件规格生成直接可执行的纯 Python 代码（放入 python_code 字段，不含 markdown 围栏）。\n"
                "执行环境已提供变量与辅助函数（禁止重新 import 或新建/保存/关闭 doc）：\n"
                "- sw, doc, sm (=doc.SketchManager, 已设 AddToDB=True), fm (=doc.FeatureManager), math, unwrap\n"
                "- empty: VARIANT(VT_DISPATCH, None)（已提供 VARIANT、make_variant(vt, val) 及 VT_ARRAY/VT_DISPATCH/VT_R8/VT_I4/VT_BSTR/VT_BYREF 常量；严禁 import 或引用 win32com/pythoncom）\n"
                "- select_plane(doc, ['前视基准面']) / ['上视基准面'] / ['右视基准面']\n"
                "- find_last_sketch(doc)\n"
                "- extrude_boss(doc, sk_name, depth_mm, mid_plane=False)\n"
                "- extrude_cut_through_all(doc, sk_name)\n"
                "- extrude_cut_blind(doc, sk_name, depth_mm, flip_dir=False)\n"
                f"- revolve_boss(doc, sk_name, angle_deg=360.0){dxf_block}\n"
                "关键规则：\n"
                "1. 所有草图坐标单位为【米】（mm / 1000.0）！\n"
                "2. 画半圆弧槽或圆弧请优先使用 sm.Create3PointArc(x1, y1, 0, x2, y2, 0, xm, ym, 0)（起点、终点、弧上中点），绝对不要反转方向！\n"
                "3. 旋转体轮廓必须在前视基准面 (XY) 绕水平 X 轴旋转（sm.CreateCenterLine(-0.01, 0, 0, L+0.01, 0, 0)），所有点严格在 Y>=0 一侧且首尾闭合；倒角可直接画在旋转轮廓的斜边上，最稳妥不易选边失败！\n"
                "4. 轮毂径向孔/顶丝孔：可在上视基准面 (XZ，草图 x 对应模型 X，草图 y 对应 -Z) 或前视基准面画圆后单向/双向切除；注意若只需要打穿轮毂一侧壁，可用 extrude_cut_blind 从轴心向上切穿外圆，或从外圆向内切。\n"
                "5. 所有 0 参 COM 方法禁止加括号（如 doc.EditRebuild3() 会报错），一律用 unwrap(doc.EditRebuild3)。\n"
                "6. 严禁调用任何终端命令（run_command）或读写文件工具！如需参考图纸仅可调用 read_file 读取上述 PNG 一次，随后立即调用 finish 工具提交 explanation 与 python_code（source_dxf_path 仅用于在生成代码中传给 import_dxf_sketch，切勿在终端里查看或解析 DXF）。\n"
                f"{img_note}{vec_block}\n规格 JSON：\n{spec.model_dump_json(indent=2)}{err_block}"
            )
            data = self._run_agy(
                prompt,
                script_schema,
                add_dirs,
                progress_cb=progress_cb,
                agent_name=self.cfg.agy_script_agent,
                cancel_event=cancel_event,
            )
            return CustomScriptResponse.model_validate(data)
        finally:
            if tmp_png:
                try:
                    os.remove(tmp_png)
                except OSError:
                    pass

    def qa_compare_drawing(
        self,
        orig_image_path: str,
        orig_rotation_deg: int,
        generated_drw_png_path: str,
        spec: Optional[BlueprintSpec] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> QAReport:
        if progress_cb:
            progress_cb("AI视觉对比质检中...")
        dirs = AntigravityBridgeManager.ensure_dirs(self.cfg.output_dir)
        _, qa_schema = AntigravityBridgeManager.write_schemas(self.cfg.output_dir)
        tmp_orig = str(dirs["tmp"] / f"qa_orig_{uuid.uuid4().hex[:8]}.png")
        save_oriented_copy(orig_image_path, tmp_orig, rotation_cw_deg=orig_rotation_deg, max_side=2400)
        try:
            ctx = f"参考零件：{spec.drawing_number} {spec.part_name} ({spec.material})" if spec else ""
            prompt = (
                f"请对比原蓝图 `{tmp_orig}` 与 SolidWorks 生成工程图 `{generated_drw_png_path}`。{ctx}\n"
                f"逐项核对几何形状、孔数/孔位、带槽/键槽、关键尺寸公差、标题栏与文字遮挡，请通过 finish 工具（或仅输出纯 JSON）严格按 JSON Schema 提交结果，不要读取无关技能文档。"
            )
            data = self._run_agy(
                prompt,
                qa_schema,
                [str(dirs["tmp"]), str(Path(generated_drw_png_path).parent)],
                progress_cb=progress_cb,
                agent_name=self.cfg.agy_qa_agent,
                cancel_event=cancel_event,
            )
            return QAReport.model_validate(data)
        finally:
            try:
                os.remove(tmp_orig)
            except OSError:
                pass
