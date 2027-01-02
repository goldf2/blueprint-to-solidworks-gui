"""Unit and integration tests for bp2sw.studio_bridge (zero Qt, loopback-only)."""

from __future__ import annotations

import ast
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest import mock

from PIL import Image

from bp2sw.config import AppConfig
from bp2sw.model_router import AUTO_MODEL_SENTINEL
from bp2sw.schemas import (
    BlueprintSpec,
    CustomScriptResponse,
    DrawingDimensionItem,
    DrawingViewPlan,
    HoleSpec,
    PlateSpec,
    QAIssue,
    QAReport,
)
from bp2sw.sidecar_store import SIDECAR_SCHEMA_VERSION, load_sidecar_json
from bp2sw.studio_bridge import (
    MAX_MEDIA_FILE_BYTES,
    StudioBridgeServer,
    StudioConfig,
    _move_file_atomic,
    build_app_config,
    default_studio_sw_mode,
)
from bp2sw.sw_engine import BuildOutput, CustomScriptExecutionError
from bp2sw.sw_remote import RemoteSWModelingServer
from sw_relay.casdoor_client import RelayUser
from sw_relay.config import RelayServerConfig
from sw_relay.server import RelayHTTPServer

REPO_ROOT = Path(__file__).resolve().parent.parent

EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000026FF"
    "\U00002700-\U000027BF"
    "\U0000FE0F"
    "]"
)

EXPECTED_TASK_DTO_KEYS = frozenset(
    {
        "id",
        "source_path",
        "filename",
        "drawing_number",
        "part_name",
        "material",
        "source_kind",
        "status",
        "freshness",
        "rotation_deg",
        "is_non_part",
        "output_layout",
        "output_dir",
        "sidecar_path",
        "preview_blueprint_path",
        "preview_3d_path",
        "preview_3d_back_path",
        "preview_drw_path",
        "stl_preview_path",
        "pdf_path",
        "part_path",
        "step_path",
        "drawing_path",
        "dwg_path",
        "theoretical_mass_kg",
        "calculated_mass_kg",
        "mass_diff_pct",
        "warnings",
        "spec_json",
        "custom_script",
        "qa_status",
        "qa_score",
        "qa_3d_score",
        "qa_2d_score",
        "qa_summary",
        "qa_issues",
        "notes",
        "updated_at",
    }
)


def _make_plate_spec(dno: str = "P-101", name: str = "底板") -> BlueprintSpec:
    return BlueprintSpec(
        drawing_number=dno,
        part_name=name,
        category="plate_with_holes",
        material="Q235",
        plate=PlateSpec(
            length_mm=100.0,
            width_mm=50.0,
            thickness_mm=10.0,
            holes=[HoleSpec(x_mm=50.0, y_mm=25.0, diameter_mm=10.0, through_all=True)],
        ),
    )


def _make_rect_png(path: Path, size: Tuple[int, int] = (160, 80)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color=(240, 240, 240))
    img.save(path, format="PNG")
    return path


def _make_minimal_pdf(path: Path, marker: bytes = b"ORIG-PDF-SOURCE") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Valid single-page minimal PDF with a recognizable marker comment.
    data = (
        b"%PDF-1.4\n"
        b"% " + marker + b"\n"
        b"1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n"
        b"2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n"
        b"3 0 obj<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 100] >>endobj\n"
        b"xref\n0 4\n0000000000 65535 f \n"
        b"0000000010 00000 n \n0000000070 00000 n \n0000000130 00000 n \n"
        b"trailer<< /Size 4 /Root 1 0 R >>\nstartxref\n200\n%%EOF\n"
    )
    path.write_bytes(data)
    return path


def _http_json(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    token: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    raw_body: Optional[bytes] = None,
    timeout: float = 10.0,
) -> Tuple[int, Dict[str, Any]]:
    headers: Dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    body_bytes: Optional[bytes] = raw_body
    if payload is not None:
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(
        f"{base_url}{path}",
        data=body_bytes,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
        except ValueError:
            data = {"error": raw}
        return int(exc.code), data


class _FakeSWEngine:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg

    def connect(self) -> Tuple[bool, str]:
        return True, "FakeSW ready"

    def shutdown(self) -> None:
        return None

    def build_part_and_drawing(
        self,
        spec: BlueprintSpec,
        custom_script: str = "",
        source_dxf_path: str = "",
        log_cb: Optional[Callable[[str], None]] = None,
        output_subdir: str = "",
        preview_tag: str = "",
    ) -> BuildOutput:
        out_root = Path(self.cfg.output_dir)
        parts_dir = self.cfg.resolve_parts_dir()
        drws_dir = self.cfg.resolve_drawings_dir()
        prev_dir = out_root / "_previews"
        for d in (out_root, parts_dir, drws_dir, prev_dir):
            d.mkdir(parents=True, exist_ok=True)
        base = f"{spec.drawing_number}_{spec.part_name}"
        part_p = parts_dir / f"{base}.SLDPRT"
        step_p = parts_dir / f"{base}.STEP"
        drw_p = drws_dir / f"{base}.SLDDRW"
        pdf_p = drws_dir / f"{base}.pdf"
        prev_3d = prev_dir / f"{base}_3d.png"
        prev_drw = prev_dir / f"{base}_drw.png"
        stl_p = prev_dir / f"{base}_preview.stl"

        part_p.write_bytes(b"SLDPRT-FAKE")
        step_p.write_bytes(b"STEP-FAKE")
        drw_p.write_bytes(b"SLDDRW-FAKE")
        pdf_p.write_bytes(b"%PDF-1.4\n% GENERATED-SW-PDF\n")
        _make_rect_png(prev_3d, (64, 64))
        _make_rect_png(prev_drw, (64, 64))
        if self.cfg.export_stl_preview:
            stl_p.write_bytes(b"solid fake\nendsolid fake\n")
        if log_cb:
            log_cb("fake solidworks build ok")
        return BuildOutput(
            part_path=str(part_p),
            step_path=str(step_p),
            drawing_path=str(drw_p),
            pdf_path=str(pdf_p),
            preview_3d_path=str(prev_3d),
            preview_drw_path=str(prev_drw),
            stl_preview_path=str(stl_p) if self.cfg.export_stl_preview else "",
            calculated_mass_kg=0.39,
            features=["BasePlate", "CutHole1"],
            log_lines=["fake ok"],
        )


class _FakeAgent:
    def __init__(
        self,
        spec: Optional[BlueprintSpec] = None,
        qa_report: Optional[QAReport] = None,
        delay_sec: float = 0.0,
        log_steps: Tuple[str, ...] = ("step 1", "step 2"),
    ) -> None:
        self._spec = spec or _make_plate_spec()
        self._qa_report = qa_report or QAReport(
            passed=True,
            score=92,
            geometry_3d_score=95,
            drawing_2d_score=89,
            orig_dim_count=5,
            gen_dim_count=5,
            summary="几何与标注均符合图纸要求",
            issues=[
                QAIssue(
                    severity="info",
                    description="轻微字体间距差异",
                    suggested_fix="无须调整",
                    category="drawing_2d",
                )
            ],
        )
        self._delay_sec = delay_sec
        self._log_steps = log_steps

    def analyze_blueprint(
        self,
        image_path: str,
        current_rotation_deg: int = 0,
        bom_hint: Optional[dict] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        repair_feedback: str = "",
        previous_spec: Optional[BlueprintSpec] = None,
    ) -> Tuple[BlueprintSpec, int]:
        for step in self._log_steps:
            if progress_cb:
                progress_cb(step)
            if self._delay_sec > 0:
                if cancel_event is not None and cancel_event.wait(timeout=self._delay_sec):
                    raise RuntimeError("cancelled")
                elif cancel_event is None:
                    time.sleep(self._delay_sec)
        return self._spec, current_rotation_deg

    def qa_compare_drawing(
        self,
        orig_image_path: str,
        orig_rotation_deg: int,
        generated_drw_png_path: str,
        spec: Optional[BlueprintSpec] = None,
        progress_cb: Optional[Callable[[str], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        generated_3d_png_path: str = "",
        generated_3d_back_png_path: str = "",
    ) -> QAReport:
        if progress_cb:
            progress_cb("qa comparing...")
        return self._qa_report


class TestStudioBridge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bp2sw_studio_test_")
        self.root = Path(self._tmp.name)
        self.cfg_path = self.root / "studio_config.json"
        self.fake_agent = _FakeAgent()
        self.bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.cfg_path,
            log_dir=self.root / "logs",
            agent_factory=lambda _cfg: self.fake_agent,
        )
        host, port, token = self.bridge.start_in_background()
        self.base_url = f"http://{host}:{port}"
        self.token = token
        self.sw_server: Optional[RemoteSWModelingServer] = None

    def tearDown(self) -> None:
        if self.sw_server is not None:
            self.sw_server.stop()
        self.bridge.stop()
        self._tmp.cleanup()

    def _start_sw_server(self, token: str = "sw-secret-token") -> str:
        self.sw_server = RemoteSWModelingServer(
            host="127.0.0.1",
            port=0,
            token=token,
            headless=True,
            engine_factory=lambda cfg: _FakeSWEngine(cfg),
        )
        host, port, _tok = self.sw_server.start_in_background()
        return f"http://{host}:{port}"

    def _wait_job(self, job_id: str, timeout: float = 10.0) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            code, data = _http_json(self.base_url, f"/local/jobs/{job_id}", token=self.token)
            self.assertEqual(code, 200, msg=data)
            last = data
            if data["status"] in ("completed", "failed", "cancelled"):
                return data
            time.sleep(0.05)
        self.fail(f"Job {job_id} did not terminate within {timeout}s: {last}")

    def test_zero_qt_zero_mfg_quote_imports(self) -> None:
        code = (
            "import sys, bp2sw.studio_bridge; "
            "bad = [m for m in sys.modules if m.startswith(('PySide6', 'shiboken6', 'mfg_quote'))]; "
            "assert not bad, f'Forbidden imports loaded: {bad}'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)

    def test_non_loopback_host_rejected(self) -> None:
        with self.assertRaises(ValueError):
            StudioBridgeServer(host="0.0.0.0", config_path=self.cfg_path)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "bp2sw.studio_bridge",
                "--host",
                "0.0.0.0",
                "--config",
                str(self.cfg_path),
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("loopback", proc.stderr.lower())

    def test_auth_required_on_all_endpoints(self) -> None:
        for method, path, payload in (
            ("GET", "/local/health", None),
            ("GET", "/local/config", None),
            ("POST", "/local/config", {"output_layout": "sidecar"}),
            ("POST", "/local/workspace/scan", {"paths": []}),
        ):
            code_missing, _ = _http_json(self.base_url, path, method=method, token=None, payload=payload)
            self.assertEqual(code_missing, 401, msg=f"{method} {path} without token")
            code_wrong, _ = _http_json(self.base_url, path, method=method, token="wrong-token", payload=payload)
            self.assertEqual(code_wrong, 401, msg=f"{method} {path} with wrong token")

    def test_health_and_config_roundtrip_0600(self) -> None:
        code, health = _http_json(self.base_url, "/local/health", token=self.token)
        self.assertEqual(code, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(health["active_jobs"], 0)
        for key in ("app_version", "python_version", "agy_cli_path", "codex_cli_path"):
            self.assertIn(key, health)

        code, cfg = _http_json(self.base_url, "/local/config", token=self.token)
        self.assertEqual(code, 200)
        self.assertEqual(cfg["output_layout"], "sidecar")

        code, updated = _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={
                "output_layout": "centralized",
                "sw_remote_timeout_sec": 99999,
                "gemini_api_key": "gk-test-key",
                "export_dwg": True,
                "auto_qa_after_sw": True,
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(updated["output_layout"], "centralized")
        self.assertEqual(updated["sw_remote_timeout_sec"], 3600)
        self.assertEqual(updated["gemini_api_key"], "gk-test-key")
        self.assertTrue(updated["export_dwg"])
        self.assertTrue(updated["auto_qa_after_sw"])

        # Legacy alias "per_file_folder" silently normalizes to "sidecar"
        code, aliased = _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={"output_layout": "per_file_folder"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(aliased["output_layout"], "sidecar")

        if os.name == "posix":
            mode = stat.S_IMODE(self.cfg_path.stat().st_mode)
            self.assertEqual(mode, 0o600, msg=f"Expected 0600, got {oct(mode)}")

        # Clamp low timeout and allow empty sw_remote_url
        code, low_cfg = _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={"sw_remote_timeout_sec": 5, "sw_remote_url": ""},
        )
        self.assertEqual(code, 200)
        self.assertEqual(low_cfg["sw_remote_timeout_sec"], 30)
        self.assertEqual(low_cfg["sw_remote_url"], "")

        # Reject invalid output_layout
        code, err = _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={"output_layout": "invalid_layout"},
        )
        self.assertEqual(code, 400)
        self.assertIn("output_layout", err["error"])

    def _assert_remote_health_dto(self, health: Dict[str, Any]) -> None:
        expected_keys = {
            "ok",
            "app_version",
            "protocol_version",
            "server_mode",
            "sw_connected",
            "sw_message",
            "busy",
            "parallel",
            "queued_jobs",
            "running_jobs",
            "hostname",
            "capabilities",
        }
        self.assertEqual(set(health.keys()), expected_keys)
        self.assertIs(type(health["ok"]), bool)
        self.assertTrue(health["ok"])
        self.assertIs(type(health["app_version"]), str)
        self.assertIs(type(health["protocol_version"]), str)
        self.assertTrue(health["protocol_version"])
        self.assertIs(type(health["server_mode"]), str)
        self.assertEqual(health["server_mode"], "standalone")
        self.assertIs(type(health["sw_connected"]), bool)
        self.assertIs(type(health["sw_message"]), str)
        self.assertIs(type(health["busy"]), bool)
        self.assertIs(type(health["parallel"]), bool)
        self.assertIs(type(health["queued_jobs"]), int)
        self.assertIs(type(health["running_jobs"]), int)
        self.assertIs(type(health["hostname"]), str)
        caps = health["capabilities"]
        self.assertIsInstance(caps, dict)
        self.assertEqual(
            set(caps.keys()),
            {"stl_preview", "dwg_ingest", "parallel_max", "relay_ready"},
        )
        self.assertIs(type(caps["stl_preview"]), bool)
        self.assertIs(type(caps["dwg_ingest"]), bool)
        self.assertIs(type(caps["parallel_max"]), int)
        self.assertIs(type(caps["relay_ready"]), bool)

    def test_remote_pair_json_uri_and_test(self) -> None:
        sw_url = self._start_sw_server(token="pair-tok-123")

        # Pair via JSON payload
        pair_json = json.dumps({"url": sw_url, "token": "pair-tok-123"})
        code, resp = _http_json(
            self.base_url,
            "/local/remote/pair",
            method="POST",
            token=self.token,
            payload={"pairing": pair_json},
        )
        self.assertEqual(code, 200, msg=resp)
        self.assertTrue(resp["ok"])
        self.assertEqual(resp["url"], sw_url)
        self.assertIsInstance(resp["latency_ms"], (int, float))
        self.assertIsInstance(resp["health"], dict)
        self._assert_remote_health_dto(resp["health"])
        self.assertEqual(resp["error"], "")
        self.assertFalse(resp["health"]["parallel"])

        # Pair via bp2sw://remote?url=...&token=... URI
        uri = f"bp2sw://remote?url={urllib.parse.quote(sw_url, safe='')}&token=pair-tok-123"
        code, resp_uri = _http_json(
            self.base_url,
            "/local/remote/pair",
            method="POST",
            token=self.token,
            payload={"pairing": uri},
        )
        self.assertEqual(code, 200, msg=resp_uri)
        self.assertTrue(resp_uri["ok"])
        self._assert_remote_health_dto(resp_uri["health"])

        # Failed pair MUST NOT overwrite previously saved working credentials.
        bad_pair_json = json.dumps({"url": sw_url, "token": "wrong-pair-tok"})
        code, resp_bad_pair = _http_json(
            self.base_url,
            "/local/remote/pair",
            method="POST",
            token=self.token,
            payload={"pairing": bad_pair_json},
        )
        self.assertEqual(code, 200, msg=resp_bad_pair)
        self.assertFalse(resp_bad_pair["ok"])
        self.assertIsNone(resp_bad_pair["health"])
        self.assertTrue(resp_bad_pair["error"])
        _, cfg_after_fail = _http_json(self.base_url, "/local/config", token=self.token)
        self.assertEqual(cfg_after_fail["sw_remote_url"], sw_url)
        self.assertEqual(cfg_after_fail["sw_remote_token"], "pair-tok-123")

        # Test falling back to saved config
        code, test_ok = _http_json(
            self.base_url,
            "/local/remote/test",
            method="POST",
            token=self.token,
            payload={},
        )
        self.assertEqual(code, 200, msg=test_ok)
        self.assertTrue(test_ok["ok"])
        self._assert_remote_health_dto(test_ok["health"])

        # Test with explicit wrong token fails probe cleanly
        code, test_bad = _http_json(
            self.base_url,
            "/local/remote/test",
            method="POST",
            token=self.token,
            payload={"url": sw_url, "token": "bad-token"},
        )
        self.assertEqual(code, 200, msg=test_bad)
        self.assertFalse(test_bad["ok"])
        self.assertIsNone(test_bad["health"])
        self.assertTrue(test_bad["error"])

    def test_scan_folder_and_single_file_dto_contract(self) -> None:
        ws = self.root / "blueprints"
        img1 = _make_rect_png(ws / "part_a.png")
        _make_rect_png(ws / "sub" / "part_b.png")

        code, resp_dir = _http_json(
            self.base_url,
            "/local/workspace/scan",
            method="POST",
            token=self.token,
            payload={"paths": [str(ws)], "recursive": True},
        )
        self.assertEqual(code, 200, msg=resp_dir)
        self.assertEqual(len(resp_dir["tasks"]), 2)
        for task in resp_dir["tasks"]:
            self.assertEqual(set(task.keys()), EXPECTED_TASK_DTO_KEYS)
            self.assertEqual(task["status"], "待识图")
            self.assertEqual(task["freshness"], "none")

        code, resp_single = _http_json(
            self.base_url,
            "/local/workspace/scan",
            method="POST",
            token=self.token,
            payload={"paths": [str(img1)], "recursive": False},
        )
        self.assertEqual(code, 200, msg=resp_single)
        self.assertEqual(len(resp_single["tasks"]), 1)
        self.assertEqual(resp_single["tasks"][0]["filename"], "part_a.png")
        self.assertEqual(set(resp_single["tasks"][0].keys()), EXPECTED_TASK_DTO_KEYS)

    def test_rotate_creates_preview_png_and_updates_sidecar(self) -> None:
        src = _make_rect_png(self.root / "ws" / "plate.png", size=(160, 80))

        code, resp = _http_json(
            self.base_url,
            "/local/tasks/rotate",
            method="POST",
            token=self.token,
            payload={"source_path": str(src), "delta_deg": 90},
        )
        self.assertEqual(code, 200, msg=resp)
        self.assertTrue(resp["ok"])
        task = resp["task"]
        self.assertEqual(task["rotation_deg"], 90)
        preview_path = Path(task["preview_blueprint_path"])
        self.assertTrue(preview_path.is_file())
        self.assertIn(".preview", preview_path.parts)
        with Image.open(preview_path) as rotated_img:
            self.assertEqual(rotated_img.size, (80, 160))

        sc = load_sidecar_json(src)
        assert sc is not None
        self.assertEqual(sc["schema_version"], SIDECAR_SCHEMA_VERSION)
        self.assertEqual(sc["rotation_deg"], 90)
        self.assertTrue(sc["artifacts"]["preview_upright"].startswith(".preview/"))

        code_bad, _ = _http_json(
            self.base_url,
            "/local/tasks/rotate",
            method="POST",
            token=self.token,
            payload={"source_path": str(src), "delta_deg": 45},
        )
        self.assertEqual(code_bad, 400)

    def test_update_spec_validation_and_mass_calculation(self) -> None:
        src = _make_rect_png(self.root / "ws" / "bracket.png")
        spec = _make_plate_spec("BR-01", "安装板")

        code, resp = _http_json(
            self.base_url,
            "/local/tasks/spec",
            method="POST",
            token=self.token,
            payload={
                "source_path": str(src),
                "spec_json": spec.model_dump_json(),
                "custom_script": "# test script",
                "notes": "检查孔距",
            },
        )
        self.assertEqual(code, 200, msg=resp)
        self.assertTrue(resp["ok"])
        self.assertGreater(resp["theoretical_mass_kg"], 0.3)
        self.assertEqual(resp["task"]["drawing_number"], "BR-01")
        self.assertEqual(resp["task"]["custom_script"], "# test script")
        self.assertEqual(resp["task"]["notes"], "检查孔距")
        self.assertEqual(resp["task"]["status"], "已识图")

        code_bad, err = _http_json(
            self.base_url,
            "/local/tasks/spec",
            method="POST",
            token=self.token,
            payload={"source_path": str(src), "spec_json": "{not valid json"},
        )
        self.assertEqual(code_bad, 400)
        self.assertIn("spec_json", err["error"])

    def test_e2e_analyze_build_qa_sidecar(self) -> None:
        sw_url = self._start_sw_server(token="e2e-tok")
        _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={
                "sw_execution_mode": "remote",
                "sw_remote_url": sw_url,
                "sw_remote_token": "e2e-tok",
                "output_layout": "sidecar",
                "export_sldprt": True,
                "export_step": True,
                "export_slddrw": True,
                "export_pdf": True,
                "auto_qa_after_sw": False,
            },
        )
        src = _make_rect_png(self.root / "job_per" / "plate1.png")

        # 1. Analyze
        code, sub = _http_json(
            self.base_url,
            "/local/tasks/analyze",
            method="POST",
            token=self.token,
            payload={"source_path": str(src)},
        )
        self.assertEqual(code, 202, msg=sub)
        an_res = self._wait_job(sub["job_id"])
        self.assertEqual(an_res["status"], "completed", msg=an_res)
        self.assertEqual(an_res["task"]["status"], "已识图")
        self.assertEqual(an_res["task"]["drawing_number"], "P-101")
        self.assertTrue(Path(an_res["task"]["sidecar_path"]).is_file())

        # 2. Build against real loopback RemoteSWModelingServer
        code, bsub = _http_json(
            self.base_url,
            "/local/tasks/build",
            method="POST",
            token=self.token,
            payload={"source_path": str(src), "repair_mode": "rebuild_3d"},
        )
        self.assertEqual(code, 202, msg=bsub)
        b_res = self._wait_job(bsub["job_id"])
        self.assertEqual(b_res["status"], "completed", msg=b_res)
        btask = b_res["task"]
        self.assertEqual(btask["status"], "已完成")
        self.assertEqual(btask["output_layout"], "sidecar")
        for key in (
            "part_path",
            "step_path",
            "drawing_path",
            "pdf_path",
            "preview_3d_path",
            "preview_drw_path",
            "stl_preview_path",
        ):
            self.assertTrue(Path(btask[key]).is_file(), msg=f"Missing {key}: {btask[key]}")
        self.assertIn(".preview", Path(btask["stl_preview_path"]).parts)

        sc = load_sidecar_json(src)
        assert sc is not None
        self.assertEqual(sc["schema_version"], SIDECAR_SCHEMA_VERSION)
        self.assertEqual(sc["calculated_mass_kg"], 0.39)
        self.assertEqual(sc["artifacts"]["sldprt"], "plate1.SLDPRT")
        self.assertTrue(sc["artifacts"]["preview_stl"].startswith(".preview/"))

        # 3. QA
        code, qsub = _http_json(
            self.base_url,
            "/local/tasks/qa",
            method="POST",
            token=self.token,
            payload={"source_path": str(src)},
        )
        self.assertEqual(code, 202, msg=qsub)
        q_res = self._wait_job(qsub["job_id"])
        self.assertEqual(q_res["status"], "completed", msg=q_res)
        qtask = q_res["task"]
        self.assertEqual(qtask["status"], "质检通过")
        self.assertEqual(qtask["qa_score"], 92)
        self.assertEqual(qtask["qa_3d_score"], 95)
        self.assertEqual(qtask["qa_2d_score"], 89)
        self.assertEqual(len(qtask["qa_issues"]), 1)

    def test_centralized_layout_and_pdf_source_preserved(self) -> None:
        sw_url = self._start_sw_server(token="cent-tok")
        central_dir = self.root / "central_out"
        _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={
                "sw_execution_mode": "remote",
                "sw_remote_url": sw_url,
                "sw_remote_token": "cent-tok",
                "output_layout": "centralized",
                "export_sldprt": True,
                "export_step": True,
                "export_slddrw": True,
                "export_pdf": True,
                "auto_qa_after_sw": True,
            },
        )
        src_pdf = _make_minimal_pdf(self.root / "cent_ws" / "drawing1.pdf", marker=b"ORIG-SOURCE-BYTES")
        orig_bytes = src_pdf.read_bytes()

        with mock.patch("bp2sw.studio_bridge._default_centralized_output_dir", return_value=central_dir):
            _http_json(
                self.base_url,
                "/local/tasks/spec",
                method="POST",
                token=self.token,
                payload={
                    "source_path": str(src_pdf),
                    "spec_json": _make_plate_spec("FL-01", "平板").model_dump_json(),
                },
            )

            code, bsub = _http_json(
                self.base_url,
                "/local/tasks/build",
                method="POST",
                token=self.token,
                payload={"source_path": str(src_pdf)},
            )
            self.assertEqual(code, 202, msg=bsub)
            b_res = self._wait_job(bsub["job_id"])
            self.assertEqual(b_res["status"], "completed", msg=b_res)
            btask = b_res["task"]

            # Original PDF source MUST be untouched; generated PDF lands in centralized dir.
            self.assertEqual(src_pdf.read_bytes(), orig_bytes)
            gen_pdf = Path(btask["pdf_path"])
            self.assertTrue(gen_pdf.resolve().is_relative_to(central_dir.resolve()))
            self.assertIn(b"GENERATED-SW-PDF", gen_pdf.read_bytes())
            self.assertIn(".preview", Path(btask["stl_preview_path"]).parts)
            sc = load_sidecar_json(src_pdf)
            assert sc is not None
            self.assertEqual(sc["schema_version"], SIDECAR_SCHEMA_VERSION)
            self.assertEqual(sc["artifacts"]["sldprt"], "")
            self.assertTrue(sc["centralized_artifacts"]["pdf"].endswith("drawing1.pdf"))

            # Regression test (#1): fresh bridge doing single-file scan MUST whitelist centralized root for /local/file
            fresh_bridge = StudioBridgeServer(
                host="127.0.0.1",
                port=0,
                config_path=self.root / "fresh_cent_cfg.json",
                agent_factory=lambda _cfg: self.fake_agent,
            )
            fhost, fport, ftok = fresh_bridge.start_in_background()
            fbase = f"http://{fhost}:{fport}"
            try:
                scode, sresp = _http_json(
                    fbase,
                    "/local/workspace/scan",
                    method="POST",
                    token=ftok,
                    payload={"paths": [str(src_pdf)], "recursive": False},
                )
                self.assertEqual(scode, 200, msg=sresp)
                self.assertEqual(len(sresp["tasks"]), 1)
                scanned_pdf = sresp["tasks"][0]["pdf_path"]
                self.assertEqual(Path(scanned_pdf).resolve(), gen_pdf.resolve())

                media_req = urllib.request.Request(
                    f"{fbase}/local/file?" + urllib.parse.urlencode({"path": scanned_pdf}),
                    headers={"Authorization": f"Bearer {ftok}"},
                )
                with urllib.request.urlopen(media_req, timeout=10.0) as media_resp:
                    self.assertEqual(int(media_resp.status), 200)
                    self.assertIn(b"GENERATED-SW-PDF", media_resp.read())
            finally:
                fresh_bridge.stop()

    def test_centralized_build_rejects_symlinked_output_root_and_subdir(self) -> None:
        sw_url = self._start_sw_server(token="cent-sym-tok")
        real_target = self.root / "symlink_target"
        real_target.mkdir()
        sym_central = self.root / "sym_central_out"
        sym_central.symlink_to(real_target, target_is_directory=True)

        _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={
                "sw_execution_mode": "remote",
                "sw_remote_url": sw_url,
                "sw_remote_token": "cent-sym-tok",
                "output_layout": "centralized",
                "export_sldprt": True,
                "export_pdf": True,
                "auto_qa_after_sw": False,
            },
        )
        src_pdf = _make_minimal_pdf(self.root / "cent_sym_ws" / "part_sym.pdf")

        # Case 1: central_root itself is a symlink -> must fail closed without writing to real_target
        with mock.patch("bp2sw.studio_bridge._default_centralized_output_dir", return_value=sym_central):
            _http_json(
                self.base_url,
                "/local/tasks/spec",
                method="POST",
                token=self.token,
                payload={
                    "source_path": str(src_pdf),
                    "spec_json": _make_plate_spec("SYM-01", "板").model_dump_json(),
                },
            )
            code, bsub = _http_json(
                self.base_url,
                "/local/tasks/build",
                method="POST",
                token=self.token,
                payload={"source_path": str(src_pdf)},
            )
            self.assertEqual(code, 202, msg=bsub)
            b_res = self._wait_job(bsub["job_id"])
            self.assertEqual(b_res["status"], "failed", msg=b_res)
            self.assertIn("符号链接", b_res["error"])
            self.assertEqual(list(real_target.rglob("*")), [])

        # Case 2: parts subdir inside central_root is a symlink -> must fail closed without writing to target
        real_cent = self.root / "real_central_out"
        real_cent.mkdir()
        (real_cent / "parts").symlink_to(real_target, target_is_directory=True)
        with mock.patch("bp2sw.studio_bridge._default_centralized_output_dir", return_value=real_cent):
            code2, bsub2 = _http_json(
                self.base_url,
                "/local/tasks/build",
                method="POST",
                token=self.token,
                payload={"source_path": str(src_pdf)},
            )
            self.assertEqual(code2, 202, msg=bsub2)
            b_res2 = self._wait_job(bsub2["job_id"])
            self.assertEqual(b_res2["status"], "failed", msg=b_res2)
            self.assertIn("符号链接", b_res2["error"])
            self.assertEqual(list(real_target.rglob("*")), [])

    def test_job_polling_log_offset_and_cancel(self) -> None:
        self.fake_agent = _FakeAgent(delay_sec=0.3, log_steps=("a", "b", "c", "d", "e"))
        src = _make_rect_png(self.root / "cancel_ws" / "slow.png")
        code, sub = _http_json(
            self.base_url,
            "/local/tasks/analyze",
            method="POST",
            token=self.token,
            payload={"source_path": str(src)},
        )
        self.assertEqual(code, 202)
        job_id = sub["job_id"]

        # Wait briefly so at least one log line arrives
        time.sleep(0.1)
        code, snap1 = _http_json(
            self.base_url,
            f"/local/jobs/{job_id}?log_offset=0",
            token=self.token,
        )
        self.assertEqual(code, 200)
        off1 = snap1["next_log_offset"]
        self.assertGreaterEqual(off1, 1)

        code, cancel_resp = _http_json(
            self.base_url,
            f"/local/jobs/{job_id}/cancel",
            method="POST",
            token=self.token,
            payload={},
        )
        self.assertEqual(code, 200)
        self.assertEqual(cancel_resp["status"], "cancelled")

        final = self._wait_job(job_id)
        self.assertEqual(final["status"], "cancelled")

        code, snap_tail = _http_json(
            self.base_url,
            f"/local/jobs/{job_id}?log_offset={off1}",
            token=self.token,
        )
        self.assertEqual(code, 200)
        self.assertEqual(snap_tail["job_id"], job_id)

    def test_cli_ready_handshake_and_exit_on_stdin_eof(self) -> None:
        cfg_file = self.root / "cli_studio_cfg.json"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "bp2sw.studio_bridge",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--config",
                str(cfg_file),
                "--exit-on-stdin-eof",
            ],
            cwd=str(REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            assert proc.stdout is not None
            ready_line = proc.stdout.readline().strip()
            self.assertTrue(ready_line.startswith("READY "), msg=f"Bad ready line: {ready_line!r}")
            info = json.loads(ready_line[len("READY ") :])
            self.assertIsInstance(info["port"], int)
            self.assertGreater(info["port"], 0)
            self.assertIsInstance(info["token"], str)
            self.assertGreaterEqual(len(info["token"]), 32)
            self.assertEqual(info["pid"], proc.pid)

            code, health = _http_json(
                f"http://127.0.0.1:{info['port']}",
                "/local/health",
                token=info["token"],
            )
            self.assertEqual(code, 200)
            self.assertTrue(health["ok"])

            # Closing stdin must trigger clean exit (preventing orphan processes).
            assert proc.stdin is not None
            proc.stdin.close()
            exit_code = proc.wait(timeout=5.0)
            self.assertEqual(exit_code, 0, msg=proc.stderr.read() if proc.stderr else "")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()

    def test_zero_emojis_in_bridge_and_tests(self) -> None:
        for rel in (
            "bp2sw/studio_bridge.py",
            "tests/test_studio_bridge.py",
            "packaging/studio_bridge.spec",
        ):
            file_path = REPO_ROOT / rel
            if not file_path.is_file():
                self.fail(f"Missing expected file: {rel}")
            content = file_path.read_text(encoding="utf-8")
            match = EMOJI_RE.search(content)
            if match is not None:
                self.fail(f"Found emoji {match.group(0)!r} in {rel}")

    def test_sw_execution_mode_defaults_validation_and_persistence(self) -> None:
        with mock.patch.object(sys, "platform", "win32"):
            self.assertEqual(default_studio_sw_mode(), "local")
            win_cfg = StudioConfig()
            self.assertEqual(win_cfg.sw_execution_mode, "local")
            self.assertTrue(win_cfg.sw_headless_mode)
            self.assertFalse(win_cfg.sw_close_on_exit)

        with mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(default_studio_sw_mode(), "remote")
            mac_cfg = StudioConfig()
            self.assertEqual(mac_cfg.sw_execution_mode, "remote")

        code, health = _http_json(self.base_url, "/local/health", token=self.token)
        self.assertEqual(code, 200)
        self.assertEqual(health["platform"], sys.platform)
        self.assertEqual(health["local_sw_supported"], sys.platform == "win32")

        code, updated = _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={
                "sw_execution_mode": "local",
                "sw_headless_mode": False,
                "sw_close_on_exit": True,
            },
        )
        self.assertEqual(code, 200, msg=updated)
        self.assertEqual(updated["sw_execution_mode"], "local")
        self.assertFalse(updated["sw_headless_mode"])
        self.assertTrue(updated["sw_close_on_exit"])

        reloaded = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(reloaded["sw_execution_mode"], "local")
        self.assertFalse(reloaded["sw_headless_mode"])
        self.assertTrue(reloaded["sw_close_on_exit"])

        app_cfg = build_app_config(
            StudioConfig(
                sw_execution_mode="local",
                sw_headless_mode=False,
                sw_close_on_exit=True,
            ),
            output_dir=self.root / "out",
        )
        self.assertEqual(app_cfg.sw_execution_mode, "local")
        self.assertFalse(app_cfg.sw_headless_mode)
        self.assertTrue(app_cfg.sw_close_on_exit)

        for bad_payload in (
            {"sw_execution_mode": "hybrid"},
            {"sw_execution_mode": ""},
            {"sw_headless_mode": "false"},
            {"sw_headless_mode": 0},
            {"sw_close_on_exit": "true"},
            {"sw_close_on_exit": 1},
        ):
            code_bad, err = _http_json(
                self.base_url,
                "/local/config",
                method="POST",
                token=self.token,
                payload=bad_payload,
            )
            self.assertEqual(code_bad, 400, msg=f"Expected 400 for {bad_payload}: {err}")

    def test_local_sw_test_unsupported_on_non_windows(self) -> None:
        code_unauth, _ = _http_json(
            self.base_url,
            "/local/sw/local-test",
            method="POST",
            token=None,
            payload={},
        )
        self.assertEqual(code_unauth, 401)

        with mock.patch.object(sys, "platform", "darwin"):
            code, resp = _http_json(
                self.base_url,
                "/local/sw/local-test",
                method="POST",
                token=self.token,
                payload={},
            )
        self.assertEqual(code, 200, msg=resp)
        self.assertFalse(resp["ok"])
        self.assertFalse(resp["supported"])
        self.assertEqual(resp["version"], "")
        self.assertIn("Windows", resp["message"])

    def test_local_sw_test_with_injected_engine_and_sta_cleanup(self) -> None:
        events: List[str] = []

        class _ClosableEngine:
            def __init__(self, cfg: AppConfig) -> None:
                self.cfg = cfg
                self.connected_version = ""

            def connect(self) -> Tuple[bool, str]:
                events.append("connect_ok")
                self.connected_version = "SOLIDWORKS 2025"
                return True, "connected"

            def close(self, close_owned_sw: bool = False) -> None:
                events.append(f"close:{close_owned_sw}")
                self.connected_version = ""

        class _FailingShutdownEngine:
            def __init__(self, cfg: AppConfig) -> None:
                self.cfg = cfg
                self.connected_version = ""

            def connect(self) -> Tuple[bool, str]:
                events.append("connect_fail")
                return False, "SW not running"

            def shutdown(self) -> None:
                events.append("shutdown")

        fake_pythoncom = types.SimpleNamespace(
            CoInitialize=lambda: events.append("co_init"),
            CoUninitialize=lambda: events.append("co_uninit"),
        )

        engine_mode = {"fail": False}

        def _factory(cfg: AppConfig) -> Any:
            return _FailingShutdownEngine(cfg) if engine_mode["fail"] else _ClosableEngine(cfg)

        local_bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "local_sw_cfg.json",
            agent_factory=lambda _cfg: self.fake_agent,
            local_sw_engine_factory=_factory,
        )
        host, port, tok = local_bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            _, health = _http_json(base, "/local/health", token=tok)
            self.assertTrue(health["local_sw_supported"])

            _http_json(
                base,
                "/local/config",
                method="POST",
                token=tok,
                payload={"sw_close_on_exit": True},
            )
            with mock.patch.dict(sys.modules, {"pythoncom": fake_pythoncom}):
                code, ok_resp = _http_json(
                    base,
                    "/local/sw/local-test",
                    method="POST",
                    token=tok,
                    payload={},
                )
                self.assertEqual(code, 200, msg=ok_resp)
                self.assertTrue(ok_resp["ok"])
                self.assertTrue(ok_resp["supported"])
                self.assertEqual(ok_resp["version"], "SOLIDWORKS 2025")
                self.assertEqual(ok_resp["message"], "connected")
                self.assertEqual(events, ["co_init", "connect_ok", "close:True", "co_uninit"])

                events.clear()
                engine_mode["fail"] = True
                code, fail_resp = _http_json(
                    base,
                    "/local/sw/local-test",
                    method="POST",
                    token=tok,
                    payload={},
                )
                self.assertEqual(code, 200, msg=fail_resp)
                self.assertFalse(fail_resp["ok"])
                self.assertTrue(fail_resp["supported"])
                self.assertEqual(fail_resp["version"], "")
                self.assertEqual(fail_resp["message"], "SW not running")
                self.assertEqual(events, ["co_init", "connect_fail", "shutdown", "co_uninit"])
        finally:
            local_bridge.stop()

    def test_local_sw_build_rejects_on_non_windows_without_factory(self) -> None:
        src = _make_rect_png(self.root / "local_reject" / "plate.png")
        _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={"sw_execution_mode": "local"},
        )
        _http_json(
            self.base_url,
            "/local/tasks/spec",
            method="POST",
            token=self.token,
            payload={
                "source_path": str(src),
                "spec_json": _make_plate_spec("LR-01", "板").model_dump_json(),
            },
        )
        with mock.patch.object(sys, "platform", "darwin"):
            code, sub = _http_json(
                self.base_url,
                "/local/tasks/build",
                method="POST",
                token=self.token,
                payload={"source_path": str(src), "repair_mode": "rebuild_3d"},
            )
            self.assertEqual(code, 202, msg=sub)
            res = self._wait_job(sub["job_id"])
        self.assertEqual(res["status"], "failed")
        self.assertIn("非 Windows", res["error"])

    def test_local_sw_e2e_rebuild_3d_reannotate_2d_and_lock_serialization(self) -> None:
        lock = threading.Lock()
        state = {"active": 0, "max_active": 0, "reannotate_calls": 0}
        reannotate_args: List[Dict[str, Any]] = []

        class _SerializedLocalEngine(_FakeSWEngine):
            def build_part_and_drawing(
                self,
                spec: BlueprintSpec,
                custom_script: str = "",
                source_dxf_path: str = "",
                log_cb: Optional[Callable[[str], None]] = None,
                output_subdir: str = "",
                preview_tag: str = "",
            ) -> BuildOutput:
                with lock:
                    state["active"] += 1
                    state["max_active"] = max(state["max_active"], state["active"])
                try:
                    time.sleep(0.15)
                    return super().build_part_and_drawing(
                        spec,
                        custom_script=custom_script,
                        source_dxf_path=source_dxf_path,
                        log_cb=log_cb,
                        output_subdir=output_subdir,
                        preview_tag=preview_tag,
                    )
                finally:
                    with lock:
                        state["active"] -= 1

            def rebuild_drawing_only(
                self,
                part_path: str | Path,
                spec: BlueprintSpec,
                out_drw: str | Path,
                out_pdf: str | Path,
                out_dwg: str | Path,
                prev_drw: str | Path,
                progress_cb: Optional[Callable[[str], None]] = None,
            ) -> BuildOutput:
                with lock:
                    state["reannotate_calls"] += 1
                reannotate_args.append(
                    {
                        "part_path": str(part_path),
                        "out_drw": str(out_drw),
                        "out_pdf": str(out_pdf),
                        "out_dwg": str(out_dwg),
                        "prev_drw": str(prev_drw),
                    }
                )
                if out_drw:
                    Path(out_drw).parent.mkdir(parents=True, exist_ok=True)
                    Path(out_drw).write_bytes(b"SLDDRW-REANNOTATED")
                if out_pdf:
                    Path(out_pdf).parent.mkdir(parents=True, exist_ok=True)
                    Path(out_pdf).write_bytes(b"%PDF-1.4\n% REANNOTATED-PDF\n")
                if out_dwg:
                    Path(out_dwg).parent.mkdir(parents=True, exist_ok=True)
                    Path(out_dwg).write_bytes(b"DWG-REANNOTATED")
                if prev_drw:
                    _make_rect_png(Path(prev_drw), (64, 64))
                if progress_cb:
                    progress_cb("reannotate ok")
                return BuildOutput(
                    part_path=str(part_path),
                    drawing_path=str(out_drw),
                    pdf_path=str(out_pdf),
                    dwg_path=str(out_dwg),
                    preview_3d_path="",
                    preview_drw_path=str(prev_drw),
                    drawing_only=True,
                    calculated_mass_kg=0.39,
                    features=["DrawingUpdated"],
                    log_lines=["reannotate ok"],
                )

        local_bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "local_e2e_cfg.json",
            agent_factory=lambda _cfg: self.fake_agent,
            local_sw_engine_factory=lambda cfg: _SerializedLocalEngine(cfg),
        )
        host, port, tok = local_bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            _http_json(
                base,
                "/local/config",
                method="POST",
                token=tok,
                payload={
                    "sw_execution_mode": "local",
                    "output_layout": "sidecar",
                    "export_sldprt": True,
                    "export_step": True,
                    "export_slddrw": True,
                    "export_pdf": True,
                    "export_dwg": False,
                },
            )
            src1 = _make_rect_png(self.root / "local_ws" / "part1.png")
            src2 = _make_rect_png(self.root / "local_ws" / "part2.png")
            for idx, src in enumerate((src1, src2), start=1):
                _http_json(
                    base,
                    "/local/tasks/spec",
                    method="POST",
                    token=tok,
                    payload={
                        "source_path": str(src),
                        "spec_json": _make_plate_spec(f"LC-{idx}", f"零件{idx}").model_dump_json(),
                    },
                )

            _, sub1 = _http_json(
                base,
                "/local/tasks/build",
                method="POST",
                token=tok,
                payload={"source_path": str(src1), "repair_mode": "rebuild_3d"},
            )
            _, sub2 = _http_json(
                base,
                "/local/tasks/build",
                method="POST",
                token=tok,
                payload={"source_path": str(src2), "repair_mode": "rebuild_3d"},
            )

            deadline = time.monotonic() + 10.0
            results: Dict[str, Dict[str, Any]] = {}
            while len(results) < 2 and time.monotonic() < deadline:
                for jid in (sub1["job_id"], sub2["job_id"]):
                    if jid in results:
                        continue
                    _, snap = _http_json(base, f"/local/jobs/{jid}", token=tok)
                    if snap["status"] in ("completed", "failed", "cancelled"):
                        results[jid] = snap
                time.sleep(0.05)

            self.assertEqual(len(results), 2)
            self.assertEqual(state["max_active"], 1, msg="Local SW STA lock did not serialize builds")
            r1 = results[sub1["job_id"]]
            self.assertEqual(r1["status"], "completed", msg=r1)
            t1 = r1["task"]
            for key in ("part_path", "step_path", "drawing_path", "pdf_path", "stl_preview_path"):
                self.assertTrue(Path(t1[key]).is_file(), msg=f"Missing {key}: {t1[key]}")
            sc1 = load_sidecar_json(src1)
            assert sc1 is not None
            self.assertEqual(sc1["schema_version"], SIDECAR_SCHEMA_VERSION)
            self.assertEqual(sc1["sw_status"], "已完成")
            self.assertEqual(sc1["artifacts"]["sldprt"], "part1.SLDPRT")
            self.assertTrue(sc1["artifacts"]["preview_stl"].startswith(".preview/"))

            # Reannotate 2D uses existing part and respects export flags (export_dwg=False).
            _, rsub = _http_json(
                base,
                "/local/tasks/build",
                method="POST",
                token=tok,
                payload={"source_path": str(src1), "repair_mode": "reannotate_2d"},
            )
            deadline = time.monotonic() + 10.0
            re_res: Dict[str, Any] = {}
            while time.monotonic() < deadline:
                _, snap = _http_json(base, f"/local/jobs/{rsub['job_id']}", token=tok)
                if snap["status"] in ("completed", "failed", "cancelled"):
                    re_res = snap
                    break
                time.sleep(0.05)
            self.assertEqual(re_res["status"], "completed", msg=re_res)
            self.assertEqual(state["reannotate_calls"], 1)
            self.assertEqual(reannotate_args[0]["out_dwg"], "")
            self.assertTrue(reannotate_args[0]["out_drw"].endswith(".SLDDRW"))
            self.assertTrue(reannotate_args[0]["out_pdf"].endswith(".pdf"))
            self.assertIn(b"REANNOTATED-PDF", Path(re_res["task"]["pdf_path"]).read_bytes())
            self.assertEqual(Path(re_res["task"]["part_path"]).read_bytes(), b"SLDPRT-FAKE")
            self.assertTrue((load_sidecar_json(src1) or {}).get("drawing_only"))
        finally:
            local_bridge.stop()

    def test_dwg_ingest_local_mode_skips_remote_client(self) -> None:
        dwg_path = self.root / "dwg_ws" / "sample.dwg"
        dwg_path.parent.mkdir(parents=True, exist_ok=True)
        dwg_path.write_bytes(b"AC1032FAKE")
        rendered = _make_rect_png(self.root / "dwg_ws" / "rendered.png")

        client_calls: List[str] = []

        class _MockSWClient:
            def __init__(self, _cfg: AppConfig) -> None:
                pass

            def ingest_dwg(self, _src: Path, _cache: Path) -> Any:
                client_calls.append("remote_dwg")
                return types.SimpleNamespace(
                    render_png_path=str(rendered),
                    source_kind="dwg",
                    dxf_path="",
                    vector_summary="",
                    title_block_attrs={},
                )

        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "dwg_cfg.json",
            agent_factory=lambda _cfg: self.fake_agent,
            sw_client_factory=lambda cfg: _MockSWClient(cfg),
        )
        local_cfg = StudioConfig(
            sw_execution_mode="local",
            sw_remote_url="http://127.0.0.1:9999",
        )
        fake_ing = types.SimpleNamespace(render_png_path=str(rendered))
        with mock.patch("bp2sw.studio_bridge.ingest_source_file", return_value=fake_ing) as m_ingest:
            out_local = bridge._ingest_for_analysis(
                dwg_path, self.root / "tmp_l", local_cfg, lambda _m: None
            )
        self.assertIs(out_local, fake_ing)
        self.assertEqual(client_calls, [])
        m_ingest.assert_called_once()

        remote_cfg = StudioConfig(
            sw_execution_mode="remote",
            sw_remote_url="http://127.0.0.1:9999",
        )
        out_remote = bridge._ingest_for_analysis(
            dwg_path, self.root / "tmp_r", remote_cfg, lambda _m: None
        )
        self.assertEqual(client_calls, ["remote_dwg"])
        self.assertEqual(out_remote.render_png_path, str(rendered))

    def test_local_file_endpoint_security_and_content_types(self) -> None:
        ws = self.root / "media_ws"
        png_file = _make_rect_png(ws / "part.png", size=(32, 24))
        pdf_file = _make_minimal_pdf(ws / "part.pdf", marker=b"SERVED-PDF")
        stl_file = ws / "part" / ".preview" / "part_preview.stl"
        stl_file.parent.mkdir(parents=True, exist_ok=True)
        stl_bytes = b"solid tri\nendsolid tri\n"
        stl_file.write_bytes(stl_bytes)
        py_file = ws / "evil.py"
        py_file.write_text("print('hi')\n", encoding="utf-8")

        outside_png = _make_rect_png(self.root / "outside_secret.png", size=(16, 16))
        link_file = ws / "link_to_outside.png"
        link_file.symlink_to(outside_png)
        outside_dir = self.root / "outside_dir"
        outside_dir_png = _make_rect_png(outside_dir / "hidden.png", size=(16, 16))
        link_dir = ws / "link_dir"
        link_dir.symlink_to(outside_dir, target_is_directory=True)

        def _fetch(
            raw_path: Optional[str],
            *,
            token: Optional[str] = self.token,
        ) -> Tuple[int, Dict[str, str], bytes]:
            query = ""
            if raw_path is not None:
                query = "?" + urllib.parse.urlencode({"path": raw_path})
            headers: Dict[str, str] = {}
            if token is not None:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(f"{self.base_url}/local/file{query}", headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=10.0) as resp:
                    hdrs = {k.lower(): v for k, v in resp.headers.items()}
                    return int(resp.status), hdrs, resp.read()
            except urllib.error.HTTPError as exc:
                hdrs = {k.lower(): v for k, v in exc.headers.items()}
                return int(exc.code), hdrs, exc.read()

        # Scan registers ws; update_task_spec registers part's out_dir (covering .preview/*.stl).
        code, scan_resp = _http_json(
            self.base_url,
            "/local/workspace/scan",
            method="POST",
            token=self.token,
            payload={"paths": [str(ws)], "recursive": True},
        )
        self.assertEqual(code, 200, msg=scan_resp)
        code, spec_resp = _http_json(
            self.base_url,
            "/local/tasks/spec",
            method="POST",
            token=self.token,
            payload={
                "source_path": str(png_file),
                "spec_json": _make_plate_spec("MF-01", "介质板").model_dump_json(),
            },
        )
        self.assertEqual(code, 200, msg=spec_resp)

        # 401 unauth
        st, _, _ = _fetch(str(png_file), token=None)
        self.assertEqual(st, 401)
        st, _, _ = _fetch(str(png_file), token="wrong-tok")
        self.assertEqual(st, 401)

        # 400 invalid / missing / relative / control chars
        st, _, _ = _fetch(None)
        self.assertEqual(st, 400)
        st, _, _ = _fetch("")
        self.assertEqual(st, 400)
        st, _, _ = _fetch("relative/part.png")
        self.assertEqual(st, 400)
        st, _, _ = _fetch(str(png_file) + "\x00.png")
        self.assertEqual(st, 400)

        # 403 outside allowed roots
        st, _, _ = _fetch(str(outside_png))
        self.assertEqual(st, 403)

        # 403 disallowed ext
        st, _, _ = _fetch(str(py_file))
        self.assertEqual(st, 403)

        # 403 symlink file and symlink parent dir
        st, _, _ = _fetch(str(link_file))
        self.assertEqual(st, 403)
        st, _, _ = _fetch(str(link_dir / outside_dir_png.name))
        self.assertEqual(st, 403)

        # 404 missing file inside allowed root
        st, _, _ = _fetch(str(ws / "does_not_exist.png"))
        self.assertEqual(st, 404)

        # 413 oversized (mocked stat)
        real_stat = Path.stat
        png_targets = {str(png_file), str(png_file.resolve())}

        def _fake_stat(self_path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
            st_res = real_stat(self_path, *args, **kwargs)
            if os.fspath(self_path) in png_targets and kwargs.get("follow_symlinks", True):
                vals = list(st_res)
                vals[stat.ST_SIZE] = MAX_MEDIA_FILE_BYTES + 1
                return os.stat_result(vals)
            return st_res

        with mock.patch.object(Path, "stat", _fake_stat):
            st, _, _ = _fetch(str(png_file))
        self.assertEqual(st, 413)

        # 200 valid PNG, STL, PDF with accurate headers
        for target_p, expected_ct, expected_bytes in (
            (png_file, "image/png", png_file.read_bytes()),
            (stl_file, "model/stl", stl_bytes),
            (pdf_file, "application/pdf", pdf_file.read_bytes()),
        ):
            st, hdrs, body = _fetch(str(target_p))
            self.assertEqual(st, 200, msg=f"Failed serving {target_p}: {body[:200]!r}")
            self.assertEqual(hdrs.get("content-type"), expected_ct)
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(body, expected_bytes)

    def test_move_file_atomic_fsyncs_writable_fd_for_readonly_source(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "readonly.bin"
            dst = Path(td) / "copied.bin"
            payload = b"atomic-readonly-payload"
            src.write_bytes(payload)
            os.chmod(src, 0o444)

            real_open = open
            real_fsync = os.fsync
            fd_modes: Dict[int, str] = {}
            fsync_modes: List[str] = []

            def _tracking_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
                fh = real_open(file, mode, *args, **kwargs)
                fd_modes[fh.fileno()] = mode
                return fh

            def _tracking_fsync(fd: int) -> None:
                fsync_modes.append(fd_modes.get(fd, ""))
                real_fsync(fd)

            try:
                with (
                    mock.patch("bp2sw.studio_bridge.open", side_effect=_tracking_open, create=True),
                    mock.patch("bp2sw.studio_bridge.os.fsync", side_effect=_tracking_fsync),
                ):
                    result = _move_file_atomic(src, dst)
                self.assertEqual(result, dst)
                self.assertEqual(dst.read_bytes(), payload)
                self.assertEqual(len(fsync_modes), 1)
                self.assertTrue(
                    any(ch in fsync_modes[0] for ch in ("w", "a", "+")),
                    msg=f"os.fsync called on non-writable mode: {fsync_modes!r}",
                )
            finally:
                for p in (src, dst):
                    if p.exists():
                        os.chmod(p, 0o644)

    def test_local_file_passes_o_binary_when_present(self) -> None:
        ws = self.root / "binary_flag_ws"
        png_file = _make_rect_png(ws / "part.png", size=(16, 16))
        code, scan_resp = _http_json(
            self.base_url,
            "/local/workspace/scan",
            method="POST",
            token=self.token,
            payload={"paths": [str(ws)], "recursive": True},
        )
        self.assertEqual(code, 200, msg=scan_resp)

        had_o_binary = hasattr(os, "O_BINARY")
        if had_o_binary:
            o_binary_flag = int(getattr(os, "O_BINARY"))
        else:
            used_bits = 0
            for attr in dir(os):
                if attr.startswith("O_"):
                    val = getattr(os, attr)
                    if isinstance(val, int) and val > 0:
                        used_bits |= val
            o_binary_flag = 1 << 28
            while used_bits & o_binary_flag:
                o_binary_flag <<= 1

        recorded_flags: List[int] = []
        real_os_open = os.open

        def _tracking_os_open(path_arg: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if os.fspath(path_arg) in {str(png_file), str(png_file.resolve())}:
                recorded_flags.append(flags)
            clean_flags = flags if had_o_binary else (flags & ~o_binary_flag)
            return real_os_open(path_arg, clean_flags, *args, **kwargs)

        query = urllib.parse.urlencode({"path": str(png_file)})
        req = urllib.request.Request(
            f"{self.base_url}/local/file?{query}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with (
            mock.patch.object(os, "O_BINARY", o_binary_flag, create=True),
            mock.patch("bp2sw.studio_bridge.os.open", side_effect=_tracking_os_open),
        ):
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                self.assertEqual(int(resp.status), 200)
                self.assertEqual(resp.read(), png_file.read_bytes())

        self.assertEqual(len(recorded_flags), 1)
        self.assertTrue(
            bool(recorded_flags[0] & o_binary_flag),
            msg=f"Expected O_BINARY bit {hex(o_binary_flag)} in {hex(recorded_flags[0])}",
        )

    def test_studio_bridge_spec_ast_excludes_and_hiddenimports(self) -> None:
        spec_path = REPO_ROOT / "packaging" / "studio_bridge.spec"
        self.assertTrue(spec_path.is_file(), msg=f"Missing {spec_path}")
        source = spec_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(spec_path))

        excludes_found: List[str] = []
        hiddenimports_found: List[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == "excludes":
                        if isinstance(node.value, (ast.List, ast.Tuple)):
                            excludes_found.extend(
                                elt.value
                                for elt in node.value.elts
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                            )
                    if isinstance(tgt, ast.Name) and tgt.id == "hiddenimports":
                        if isinstance(node.value, (ast.List, ast.Tuple)):
                            hiddenimports_found.extend(
                                elt.value
                                for elt in node.value.elts
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                            )

        for req_excl in ("PySide6", "shiboken6", "mfg_quote", "tkinter", "PyQt5", "PyQt6"):
            self.assertIn(req_excl, excludes_found, msg=f"Missing exclude: {req_excl}")

        bp2sw_imports = [m for m in hiddenimports_found if m.startswith("bp2sw.")]
        self.assertIn("bp2sw.studio_bridge", bp2sw_imports)
        for mod_name in bp2sw_imports:
            rel_parts = mod_name.split(".")
            mod_file = REPO_ROOT.joinpath(*rel_parts).with_suffix(".py")
            pkg_init = REPO_ROOT.joinpath(*rel_parts) / "__init__.py"
            self.assertTrue(
                mod_file.is_file() or pkg_init.is_file(),
                msg=f"Hiddenimport module does not exist: {mod_name}",
            )

        self.assertIn('name="bp2sw-studio-bridge"', source)
        self.assertIn("console=True", source)
        self.assertIn("exclude_binaries=True", source)

    def test_cli_help_exits_zero_without_ready(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "bp2sw.studio_bridge", "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertNotIn("READY ", proc.stdout)

        cp1252_proc = subprocess.run(
            [sys.executable, "-m", "bp2sw.studio_bridge", "--help"],
            cwd=str(REPO_ROOT),
            env={**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        self.assertEqual(cp1252_proc.returncode, 0, msg=cp1252_proc.stderr + cp1252_proc.stdout)
        self.assertNotIn("READY ", cp1252_proc.stdout)

    def _start_relay_server(
        self,
        *,
        user: Optional[RelayUser] = None,
    ) -> Tuple[RelayHTTPServer, str]:
        relay_user = user or RelayUser(
            user_id="oak/alice",
            owner="oak",
            name="alice",
            display_name="Alice Engineer",
            email="alice@example.com",
        )
        relay_cfg = RelayServerConfig(
            host="127.0.0.1",
            port=0,
            public_origin="http://127.0.0.1",
            data_dir=self.root / f"relay_data_{time.monotonic_ns()}",
            casdoor_endpoint="https://casdoor.example.com",
            casdoor_client_id="cid-test",
            casdoor_client_secret="csec-test",
            casdoor_org="oak",
            casdoor_app="sw-studio",
            node_offline_sec=30.0,
            poll_timeout_sec=2.0,
            allow_dev_login=False,
        )
        relay = RelayHTTPServer(
            relay_cfg,
            casdoor_exchange_fn=lambda _cfg, _code: relay_user,
        )
        host, port = relay.start_in_background()
        return relay, f"http://{host}:{port}"

    def _complete_cloud_login(
        self,
        base_url: str,
        token: str,
        relay_url: str,
        *,
        device_name: str = "test-device",
        platform_name: str = "darwin",
        role: str = "client",
    ) -> Dict[str, Any]:
        code, start_data = _http_json(
            base_url,
            "/local/cloud/login/start",
            method="POST",
            token=token,
            payload={
                "relay_url": relay_url,
                "device_name": device_name,
                "platform": platform_name,
                "role": role,
            },
        )
        self.assertEqual(code, 200, msg=start_data)
        self.assertEqual(start_data["relay_url"], relay_url)
        auth_url = str(start_data["auth_url"])
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query)
        state = str((qs.get("state") or [""])[0])
        self.assertTrue(state, msg=f"Missing state in auth_url: {auth_url}")

        cb_url = f"{relay_url}/auth/casdoor/callback?code=fake-code&state={urllib.parse.quote(state, safe='')}"
        with urllib.request.urlopen(cb_url, timeout=10.0) as cb_resp:
            self.assertEqual(int(cb_resp.status), 200)

        code, poll_data = _http_json(
            base_url,
            "/local/cloud/login/poll",
            method="POST",
            token=token,
            payload={
                "login_id": start_data["login_id"],
                "poll_secret": start_data["poll_secret"],
                "relay_url": relay_url,
            },
        )
        self.assertEqual(code, 200, msg=poll_data)
        return poll_data

    def test_cloud_auth_login_poll_auto_mode_and_logout(self) -> None:
        relay, relay_url = self._start_relay_server()
        try:
            with mock.patch.object(sys, "platform", "darwin"):
                poll_data = self._complete_cloud_login(
                    self.base_url,
                    self.token,
                    relay_url,
                    device_name="MacBook-Pro",
                    platform_name="darwin",
                )
            self.assertEqual(poll_data["status"], "completed")
            self.assertEqual(poll_data["user"]["user_id"], "oak/alice")
            self.assertEqual(poll_data["user"]["display_name"], "Alice Engineer")
            self.assertEqual(poll_data["user"]["email"], "alice@example.com")
            self.assertEqual(poll_data["config"]["sw_execution_mode"], "cloud")
            saved_token = str(poll_data["config"]["cloud_access_token"])
            self.assertTrue(saved_token.startswith("swr_"))

            # GET /local/cloud/status must NEVER leak cloud_access_token.
            code, status_data = _http_json(
                self.base_url, "/local/cloud/status", token=self.token
            )
            self.assertEqual(code, 200, msg=status_data)
            self.assertTrue(status_data["logged_in"])
            self.assertEqual(status_data["relay_url"], relay_url)
            self.assertEqual(status_data["user"]["user_id"], "oak/alice")
            raw_status = json.dumps(status_data, ensure_ascii=False)
            self.assertNotIn("cloud_access_token", raw_status)
            self.assertNotIn(saved_token, raw_status)

            # Logout clears cloud credentials and selected node.
            code, out_data = _http_json(
                self.base_url,
                "/local/cloud/logout",
                method="POST",
                token=self.token,
                payload={},
            )
            self.assertEqual(code, 200, msg=out_data)
            self.assertTrue(out_data["ok"])
            self.assertFalse(out_data["status"]["logged_in"])
            self.assertIsNone(out_data["status"]["user"])
            self.assertEqual(out_data["config"]["cloud_access_token"], "")
            self.assertEqual(out_data["config"]["cloud_user_id"], "")
            self.assertEqual(out_data["config"]["cloud_node_id"], "")
            self.assertFalse(out_data["config"]["cloud_share_local_sw"])

            code, nodes_data = _http_json(
                self.base_url, "/local/cloud/nodes", token=self.token
            )
            self.assertEqual(code, 200, msg=nodes_data)
            self.assertFalse(nodes_data["ok"])
            self.assertEqual(nodes_data["nodes"], [])
            self.assertEqual(nodes_data["selected_node_id"], "")
            self.assertIn("尚未登录", nodes_data["error"])
        finally:
            relay.stop()

    def test_cloud_config_validation_and_secret_hygiene(self) -> None:
        # Valid empty defaults allowed
        code, cfg = _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={
                "cloud_relay_url": "",
                "cloud_node_id": "",
                "cloud_local_node_id": "",
            },
        )
        self.assertEqual(code, 200, msg=cfg)
        self.assertEqual(cfg["cloud_relay_url"], "")
        self.assertEqual(cfg["cloud_node_id"], "")
        self.assertEqual(cfg["cloud_local_node_id"], "")

        # Invalid cloud_node_id / cloud_local_node_id rejected
        for field_name in ("cloud_node_id", "cloud_local_node_id"):
            for bad_val in ("ab", "bad/node", "bad node", "x" * 65, "../etc"):
                code, err = _http_json(
                    self.base_url,
                    "/local/config",
                    method="POST",
                    token=self.token,
                    payload={field_name: bad_val},
                )
                self.assertEqual(code, 400, msg=f"{field_name}={bad_val!r}: {err}")
                self.assertIn(field_name, err["error"])

        # Invalid cloud_relay_url rejected
        for bad_url in ("ftp://relay.example.com", "http://bad host", "not-a-url"):
            code, err = _http_json(
                self.base_url,
                "/local/config",
                method="POST",
                token=self.token,
                payload={"cloud_relay_url": bad_url},
            )
            self.assertEqual(code, 400, msg=f"cloud_relay_url={bad_url!r}: {err}")

        # Secret token must never appear in /local/cloud/status
        secret_tok = "swr_super_secret_token_value_123456"
        _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={"cloud_access_token": secret_tok, "cloud_user_id": "oak/bob"},
        )
        code, st = _http_json(self.base_url, "/local/cloud/status", token=self.token)
        self.assertEqual(code, 200)
        self.assertTrue(st["logged_in"])
        self.assertNotIn(secret_tok, json.dumps(st))

    def test_cloud_cross_os_e2e_share_discover_select_and_build(self) -> None:
        relay, relay_url = self._start_relay_server()
        win_bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "win_studio_config.json",
            agent_factory=lambda _cfg: self.fake_agent,
            local_sw_engine_factory=lambda cfg: _FakeSWEngine(cfg),
        )
        mac_bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "mac_studio_config.json",
            agent_factory=lambda _cfg: self.fake_agent,
        )
        w_host, w_port, w_tok = win_bridge.start_in_background()
        m_host, m_port, m_tok = mac_bridge.start_in_background()
        win_url = f"http://{w_host}:{w_port}"
        mac_url = f"http://{m_host}:{m_port}"
        try:
            # 1. Both Windows & Mac authenticate as the same Casdoor user.
            w_poll = self._complete_cloud_login(
                win_url, w_tok, relay_url, device_name="WIN-SW", platform_name="win32", role="node"
            )
            self.assertEqual(w_poll["status"], "completed")
            with mock.patch.object(sys, "platform", "darwin"):
                m_poll = self._complete_cloud_login(
                    mac_url, m_tok, relay_url, device_name="MAC-STUDIO", platform_name="darwin", role="client"
                )
            self.assertEqual(m_poll["status"], "completed")
            self.assertEqual(m_poll["config"]["sw_execution_mode"], "cloud")

            # 2. Windows enables local SW sharing.
            code, share_resp = _http_json(
                win_url,
                "/local/cloud/share",
                method="POST",
                token=w_tok,
                payload={"enabled": True, "display_name": "WIN-CAD-01"},
            )
            self.assertEqual(code, 200, msg=share_resp)
            self.assertTrue(share_resp["ok"])
            self.assertTrue(share_resp["status"]["share_local_sw"])
            win_node_id = str(share_resp["config"]["cloud_local_node_id"])
            self.assertRegex(win_node_id, r"^[A-Za-z0-9._-]{4,64}$")

            # Wait for OutboundRelayWorker to register and become connected.
            deadline = time.monotonic() + 10.0
            connected = False
            while time.monotonic() < deadline:
                _, w_st = _http_json(win_url, "/local/cloud/status", token=w_tok)
                if w_st["share_status"]["connected"]:
                    connected = True
                    break
                time.sleep(0.05)
            self.assertTrue(connected, msg="Windows share worker did not connect to relay")

            # 3. Mac discovers Windows node via /local/cloud/nodes.
            code, nodes_resp = _http_json(mac_url, "/local/cloud/nodes", token=m_tok)
            self.assertEqual(code, 200, msg=nodes_resp)
            self.assertTrue(nodes_resp["ok"])
            self.assertEqual(len(nodes_resp["nodes"]), 1)
            self.assertEqual(nodes_resp["nodes"][0]["node_id"], win_node_id)
            self.assertEqual(nodes_resp["nodes"][0]["display_name"], "WIN-CAD-01")
            self.assertTrue(nodes_resp["nodes"][0]["online"])
            self.assertEqual(nodes_resp["selected_node_id"], win_node_id)

            # 4. Mac explicitly selects the node and verifies relay health probe.
            code, sel_resp = _http_json(
                mac_url,
                "/local/cloud/nodes/select",
                method="POST",
                token=m_tok,
                payload={"node_id": win_node_id},
            )
            self.assertEqual(code, 200, msg=sel_resp)
            self.assertTrue(sel_resp["ok"], msg=sel_resp)
            self.assertTrue(sel_resp["probe"]["ok"])
            self.assertEqual(sel_resp["probe"]["health"]["server_mode"], "relay")
            self.assertEqual(sel_resp["config"]["sw_execution_mode"], "cloud")
            self.assertEqual(sel_resp["config"]["cloud_node_id"], win_node_id)

            # /local/remote/test with empty body resolves cloud target automatically.
            code, test_resp = _http_json(
                mac_url,
                "/local/remote/test",
                method="POST",
                token=m_tok,
                payload={},
            )
            self.assertEqual(code, 200, msg=test_resp)
            self.assertTrue(test_resp["ok"], msg=test_resp)

            # 5. Mac submits build job -> Relay -> Windows mock SW -> zip back -> Mac sidecar.
            src_png = _make_rect_png(self.root / "mac_ws" / "cloud_plate.png")
            code, spec_resp = _http_json(
                mac_url,
                "/local/tasks/spec",
                method="POST",
                token=m_tok,
                payload={
                    "source_path": str(src_png),
                    "spec_json": _make_plate_spec("CLD-01", "云端底板").model_dump_json(),
                },
            )
            self.assertEqual(code, 200, msg=spec_resp)

            code, bsub = _http_json(
                mac_url,
                "/local/tasks/build",
                method="POST",
                token=m_tok,
                payload={"source_path": str(src_png), "repair_mode": "rebuild_3d"},
            )
            self.assertEqual(code, 202, msg=bsub)

            deadline = time.monotonic() + 15.0
            b_res: Dict[str, Any] = {}
            while time.monotonic() < deadline:
                _, snap = _http_json(mac_url, f"/local/jobs/{bsub['job_id']}", token=m_tok)
                if snap["status"] in ("completed", "failed", "cancelled"):
                    b_res = snap
                    break
                time.sleep(0.05)
            self.assertEqual(b_res.get("status"), "completed", msg=b_res)
            btask = b_res["task"]
            for key in ("part_path", "step_path", "drawing_path", "pdf_path", "stl_preview_path"):
                self.assertTrue(Path(btask[key]).is_file(), msg=f"Missing {key}: {btask[key]}")
            sc = load_sidecar_json(src_png)
            assert sc is not None
            self.assertEqual(sc["schema_version"], SIDECAR_SCHEMA_VERSION)
            self.assertEqual(sc["sw_status"], "已完成")
            self.assertEqual(sc["calculated_mass_kg"], 0.39)

            # Verify Windows worker recorded completed job.
            code, w_st_after = _http_json(win_url, "/local/cloud/status", token=w_tok)
            self.assertEqual(code, 200)
            self.assertGreaterEqual(w_st_after["share_status"]["completed_jobs"], 1)

            # 6. Windows logout stops share worker and marks node offline.
            code, w_logout = _http_json(
                win_url, "/local/cloud/logout", method="POST", token=w_tok, payload={}
            )
            self.assertEqual(code, 200, msg=w_logout)
            self.assertFalse(w_logout["status"]["share_status"]["running"])
            self.assertFalse(w_logout["status"]["share_status"]["connected"])

            code, mac_nodes_after = _http_json(mac_url, "/local/cloud/nodes", token=m_tok)
            self.assertEqual(code, 200, msg=mac_nodes_after)
            self.assertTrue(mac_nodes_after["ok"])
            self.assertFalse(mac_nodes_after["nodes"][0]["online"])
        finally:
            mac_bridge.stop()
            win_bridge.stop()
            relay.stop()

    def test_cloud_share_worker_autostart_and_non_windows_rejection(self) -> None:
        # Non-Windows without local_sw_engine_factory rejects enabling share.
        relay, relay_url = self._start_relay_server()
        try:
            with mock.patch.object(sys, "platform", "darwin"):
                self._complete_cloud_login(
                    self.base_url, self.token, relay_url, device_name="Mac", platform_name="darwin"
                )
                code, err = _http_json(
                    self.base_url,
                    "/local/cloud/share",
                    method="POST",
                    token=self.token,
                    payload={"enabled": True},
                )
                self.assertEqual(code, 400, msg=err)
                self.assertIn("非 Windows", err["error"])

            # Pre-populated config with share enabled auto-starts worker on boot.
            auto_cfg_path = self.root / "autostart_cfg.json"
            win_login = self._complete_cloud_login(
                self.base_url, self.token, relay_url, device_name="WinAuto", platform_name="win32", role="node"
            )
            auto_cfg_path.write_text(
                json.dumps(
                    {
                        "cloud_relay_url": relay_url,
                        "cloud_access_token": win_login["config"]["cloud_access_token"],
                        "cloud_user_id": win_login["user"]["user_id"],
                        "cloud_share_local_sw": True,
                        "cloud_local_node_id": "win-auto-node1",
                    }
                ),
                encoding="utf-8",
            )
            auto_bridge = StudioBridgeServer(
                host="127.0.0.1",
                port=0,
                config_path=auto_cfg_path,
                local_sw_engine_factory=lambda cfg: _FakeSWEngine(cfg),
            )
            a_host, a_port, a_tok = auto_bridge.start_in_background()
            try:
                deadline = time.monotonic() + 10.0
                connected = False
                while time.monotonic() < deadline:
                    _, st = _http_json(f"http://{a_host}:{a_port}", "/local/cloud/status", token=a_tok)
                    if st["share_status"]["connected"]:
                        connected = True
                        break
                    time.sleep(0.05)
                self.assertTrue(connected, msg="Share worker failed to auto-start on boot")
            finally:
                auto_bridge.stop()
        finally:
            relay.stop()

    def test_cloud_packaging_specs_include_relay_worker(self) -> None:
        for rel_spec, must_have_name in (
            ("packaging/studio_bridge.spec", 'name="bp2sw-studio-bridge"'),
            ("sw_server/packaging/sw_server.spec", 'name="SWModelingServer"'),
        ):
            spec_path = REPO_ROOT / rel_spec
            source = spec_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(spec_path))
            hidden: List[str] = []
            excludes: List[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign):
                    for tgt in node.targets:
                        if isinstance(tgt, ast.Name) and isinstance(node.value, (ast.List, ast.Tuple)):
                            vals = [
                                elt.value
                                for elt in node.value.elts
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                            ]
                            if tgt.id == "hiddenimports":
                                hidden.extend(vals)
                            elif tgt.id == "excludes":
                                excludes.extend(vals)
            self.assertIn("sw_server.relay_worker", hidden, msg=rel_spec)
            self.assertIn("sw_server.relay_interface", hidden, msg=rel_spec)
            self.assertIn("mfg_quote", excludes, msg=rel_spec)
            self.assertIn(must_have_name, source)
            self.assertIn('exe_kwargs["icon"]', source)

    def _make_custom_spec(self, dno: str = "13B4S-20001A", name: str = "异形支架") -> BlueprintSpec:
        return BlueprintSpec(
            drawing_number=dno,
            part_name=name,
            category="custom_script",
            material="Q235",
            custom_geometry_summary="异形带筋支架",
        )

    def _seed_custom_sidecar(
        self,
        src: Path,
        *,
        custom_script: str = "",
        rotation_deg: int = 0,
        vector_summary: str = "",
        artifacts: Optional[Dict[str, str]] = None,
    ) -> None:
        from bp2sw.sidecar_store import ensure_companion_dirs, resolve_companion_layout, save_sidecar_dict_atomic

        layout = resolve_companion_layout(src)
        ok, err = ensure_companion_dirs(layout)
        self.assertTrue(ok, msg=err)
        spec = self._make_custom_spec()
        payload: Dict[str, Any] = {
            "schema_version": SIDECAR_SCHEMA_VERSION,
            "source_filename": src.name,
            "source_sha256": "",
            "rotation_deg": rotation_deg,
            "drawing_number": spec.drawing_number,
            "part_name": spec.part_name,
            "material": spec.material,
            "analyze_status": "已完成",
            "sw_status": "",
            "qa_status": "",
            "spec": spec.model_dump(mode="json"),
            "custom_script": custom_script,
            "vector_summary": vector_summary,
            "artifacts": dict(artifacts or {}),
        }
        ok_save, err_save = save_sidecar_dict_atomic(layout, payload)
        self.assertTrue(ok_save, msg=err_save)

    def test_build_app_config_routes_script_and_qa_models(self) -> None:
        expected_qa_default = str(AppConfig.__dataclass_fields__["qa_model"].default)
        self.assertNotEqual(expected_qa_default, AUTO_MODEL_SENTINEL)

        for raw_model in ("", "auto"):
            app_cfg = build_app_config(
                StudioConfig(model=raw_model),
                output_dir=self.root / "out_auto",
            )
            self.assertEqual(app_cfg.agy_model, AUTO_MODEL_SENTINEL)
            self.assertEqual(app_cfg.agy_script_model, AUTO_MODEL_SENTINEL)
            self.assertEqual(app_cfg.openai_model, AUTO_MODEL_SENTINEL)
            self.assertEqual(app_cfg.openai_script_model, AUTO_MODEL_SENTINEL)
            self.assertEqual(app_cfg.codex_model, AUTO_MODEL_SENTINEL)
            self.assertEqual(app_cfg.codex_script_model, AUTO_MODEL_SENTINEL)
            self.assertEqual(app_cfg.gemini_model, AUTO_MODEL_SENTINEL)
            self.assertEqual(app_cfg.qa_model, expected_qa_default)

        explicit_cfg = build_app_config(
            StudioConfig(model="gemini-4-neon"),
            output_dir=self.root / "out_explicit",
        )
        self.assertEqual(explicit_cfg.agy_model, "gemini-4-neon")
        self.assertEqual(explicit_cfg.agy_script_model, "gemini-4-neon")
        self.assertEqual(explicit_cfg.openai_model, "gemini-4-neon")
        self.assertEqual(explicit_cfg.openai_script_model, "gemini-4-neon")
        self.assertEqual(explicit_cfg.codex_model, "gemini-4-neon")
        self.assertEqual(explicit_cfg.codex_script_model, "gemini-4-neon")
        self.assertEqual(explicit_cfg.gemini_model, "gemini-4-neon")
        self.assertEqual(explicit_cfg.qa_model, "gemini-4-neon")

    def test_build_rejects_non_bool_regenerate_script(self) -> None:
        src = _make_rect_png(self.root / "part.png")
        self._seed_custom_sidecar(src, custom_script="x = 1")
        for bad_val in ("true", "false", 1, 0, None, []):
            code, err = _http_json(
                self.base_url,
                "/local/tasks/build",
                method="POST",
                token=self.token,
                payload={"source_path": str(src), "regenerate_script": bad_val},
            )
            self.assertEqual(code, 400, msg=f"Expected 400 for {bad_val!r}: {err}")

    def test_build_custom_script_auto_generates_persists_and_regenerates(self) -> None:
        src = _make_rect_png(self.root / "custom_part.png")
        self._seed_custom_sidecar(
            src,
            custom_script="",
            rotation_deg=90,
            vector_summary="entities=120",
        )
        gen_calls: List[Dict[str, Any]] = []
        sw_scripts: List[str] = []

        class _ScriptAgent:
            def generate_custom_sw_script(
                self,
                spec: BlueprintSpec,
                *,
                image_path: str = "",
                rotation_deg: int = 0,
                source_dxf_path: str = "",
                vector_summary: str = "",
                previous_error: str = "",
                previous_code: str = "",
                progress_cb: Optional[Callable[[str], None]] = None,
                cancel_event: Optional[threading.Event] = None,
            ) -> CustomScriptResponse:
                gen_calls.append(
                    {
                        "spec_cat": spec.category,
                        "image_path": image_path,
                        "rotation_deg": rotation_deg,
                        "source_dxf_path": source_dxf_path,
                        "vector_summary": vector_summary,
                        "previous_error": previous_error,
                        "previous_code": previous_code,
                        "has_progress_cb": callable(progress_cb),
                        "has_cancel_event": isinstance(cancel_event, threading.Event),
                    }
                )
                n = len(gen_calls)
                return CustomScriptResponse(
                    explanation=f"gen {n}",
                    python_code=f"generated_step = {n}",
                    drawing_annotations=[
                        DrawingDimensionItem(
                            label="100",
                            view="front",
                            dim_type="linear",
                            value_mm=100.0,
                        )
                    ],
                    drawing_views=DrawingViewPlan(
                        need_top_view=True,
                        need_side_view=True,
                        need_section_aa=False,
                    ),
                )

        class _RecordingEngine(_FakeSWEngine):
            def build_part_and_drawing(
                self,
                spec: BlueprintSpec,
                custom_script: str = "",
                source_dxf_path: str = "",
                log_cb: Optional[Callable[[str], None]] = None,
                output_subdir: str = "",
                preview_tag: str = "",
            ) -> BuildOutput:
                sw_scripts.append(custom_script)
                return super().build_part_and_drawing(
                    spec,
                    custom_script=custom_script,
                    source_dxf_path=source_dxf_path,
                    log_cb=log_cb,
                    output_subdir=output_subdir,
                    preview_tag=preview_tag,
                )

        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "cs_cfg.json",
            log_dir=self.root / "cs_logs",
            agent_factory=lambda _cfg: _ScriptAgent(),
            local_sw_engine_factory=lambda cfg: _RecordingEngine(cfg),
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            code, _ = _http_json(
                base,
                "/local/config",
                method="POST",
                token=tok,
                payload={"sw_execution_mode": "local"},
            )
            self.assertEqual(code, 200)

            code, sub = _http_json(
                base,
                "/local/tasks/build",
                method="POST",
                token=tok,
                payload={"source_path": str(src)},
            )
            self.assertEqual(code, 202, msg=sub)
            job = self._wait_job_on(base, tok, sub["job_id"])
            self.assertEqual(job["status"], "completed", msg=job)
            self.assertEqual(len(gen_calls), 1)
            self.assertEqual(gen_calls[0]["image_path"], str(src.resolve()))
            self.assertEqual(gen_calls[0]["rotation_deg"], 90)
            self.assertEqual(gen_calls[0]["vector_summary"], "entities=120")
            self.assertTrue(gen_calls[0]["has_progress_cb"])
            self.assertTrue(gen_calls[0]["has_cancel_event"])
            self.assertEqual(sw_scripts, ["generated_step = 1"])

            saved = load_sidecar_json(src)
            assert saved is not None
            self.assertEqual(saved["custom_script"], "generated_step = 1")
            self.assertEqual(len(saved["spec"]["drawing_annotations"]), 1)
            self.assertTrue(saved["spec"]["drawing_views"]["need_side_view"])

            # regenerate_script=True forces regeneration even when script exists.
            code2, sub2 = _http_json(
                base,
                "/local/tasks/build",
                method="POST",
                token=tok,
                payload={"source_path": str(src), "regenerate_script": True},
            )
            self.assertEqual(code2, 202, msg=sub2)
            job2 = self._wait_job_on(base, tok, sub2["job_id"])
            self.assertEqual(job2["status"], "completed", msg=job2)
            self.assertEqual(len(gen_calls), 2)
            self.assertEqual(sw_scripts[-1], "generated_step = 2")
            saved2 = load_sidecar_json(src)
            assert saved2 is not None
            self.assertEqual(saved2["custom_script"], "generated_step = 2")
        finally:
            bridge.stop()

    def _wait_job_on(self, base_url: str, token: str, job_id: str, timeout: float = 10.0) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            code, data = _http_json(base_url, f"/local/jobs/{job_id}", token=token)
            self.assertEqual(code, 200, msg=data)
            last = data
            if data["status"] in ("completed", "failed", "cancelled"):
                return data
            time.sleep(0.05)
        self.fail(f"Job {job_id} did not terminate within {timeout}s: {last}")

    def test_build_custom_script_pdf_renders_upright_preview(self) -> None:
        from bp2sw.sidecar_store import resolve_companion_layout

        src = _make_minimal_pdf(self.root / "vector_custom.pdf")
        self._seed_custom_sidecar(src, custom_script="", rotation_deg=90)
        captured_img: List[Tuple[str, int]] = []

        class _ScriptAgent:
            def generate_custom_sw_script(
                self,
                spec: BlueprintSpec,
                *,
                image_path: str = "",
                rotation_deg: int = 0,
                **kwargs: Any,
            ) -> CustomScriptResponse:
                captured_img.append((image_path, rotation_deg))
                return CustomScriptResponse(explanation="ok", python_code="pdf_script = 1")

        fake_render = _make_rect_png(self.root / "fake_pdf_render.png", (120, 60))
        fake_ing = types.SimpleNamespace(
            render_png_path=str(fake_render),
            dxf_path="",
            vector_summary="pdf vec=42",
        )
        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "pdf_cfg.json",
            log_dir=self.root / "pdf_logs",
            agent_factory=lambda _cfg: _ScriptAgent(),
            local_sw_engine_factory=lambda cfg: _FakeSWEngine(cfg),
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            _http_json(
                base,
                "/local/config",
                method="POST",
                token=tok,
                payload={"sw_execution_mode": "local"},
            )
            with mock.patch.object(bridge, "_ingest_for_analysis", return_value=fake_ing):
                code, sub = _http_json(
                    base,
                    "/local/tasks/build",
                    method="POST",
                    token=tok,
                    payload={"source_path": str(src)},
                )
                self.assertEqual(code, 202, msg=sub)
                job = self._wait_job_on(base, tok, sub["job_id"])
            self.assertEqual(job["status"], "completed", msg=job)
            layout = resolve_companion_layout(src)
            self.assertTrue(layout.preview_upright_png.is_file())
            self.assertEqual(len(captured_img), 1)
            self.assertEqual(Path(captured_img[0][0]).resolve(), layout.preview_upright_png.resolve())
            self.assertEqual(captured_img[0][1], 0)
            saved = load_sidecar_json(src)
            assert saved is not None
            self.assertTrue(saved["artifacts"].get("preview_upright"))
            self.assertEqual(saved.get("vector_summary"), "pdf vec=42")
        finally:
            bridge.stop()

    def test_build_custom_script_empty_generation_fails(self) -> None:
        src = _make_rect_png(self.root / "empty_gen.png")
        self._seed_custom_sidecar(src, custom_script="")

        class _EmptyAgent:
            def generate_custom_sw_script(self, spec: BlueprintSpec, **kwargs: Any) -> CustomScriptResponse:
                return CustomScriptResponse(explanation="empty", python_code="   ")

        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "emp_cfg.json",
            log_dir=self.root / "emp_logs",
            agent_factory=lambda _cfg: _EmptyAgent(),
            local_sw_engine_factory=lambda cfg: _FakeSWEngine(cfg),
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            _http_json(
                base,
                "/local/config",
                method="POST",
                token=tok,
                payload={"sw_execution_mode": "local"},
            )
            code, sub = _http_json(
                base,
                "/local/tasks/build",
                method="POST",
                token=tok,
                payload={"source_path": str(src)},
            )
            self.assertEqual(code, 202, msg=sub)
            job = self._wait_job_on(base, tok, sub["job_id"])
            self.assertEqual(job["status"], "failed", msg=job)
            self.assertIn("未能生成有效的 SolidWorks 建模脚本", job["error"])
        finally:
            bridge.stop()

    def test_build_reannotate_2d_skips_script_gen_and_retry(self) -> None:
        from bp2sw.sidecar_store import resolve_companion_layout

        src = _make_rect_png(self.root / "reann_custom.png")
        layout = resolve_companion_layout(src)
        rel_part = os.path.relpath(str(layout.sldprt_path), str(layout.companion_dir)).replace("\\", "/")
        self._seed_custom_sidecar(src, custom_script="", artifacts={"sldprt": rel_part})
        layout.sldprt_path.parent.mkdir(parents=True, exist_ok=True)
        layout.sldprt_path.write_bytes(b"SLDPRT-EXIST")

        gen_calls: List[int] = []
        reann_calls: List[int] = []

        class _NoGenAgent:
            def generate_custom_sw_script(self, spec: BlueprintSpec, **kwargs: Any) -> CustomScriptResponse:
                gen_calls.append(1)
                return CustomScriptResponse(explanation="should not run", python_code="bad = 1")

        class _FailReannEngine(_FakeSWEngine):
            def rebuild_drawing_only(self, *args: Any, **kwargs: Any) -> BuildOutput:
                reann_calls.append(1)
                raise CustomScriptExecutionError("boom in reannotate")

        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "reann_cfg.json",
            log_dir=self.root / "reann_logs",
            agent_factory=lambda _cfg: _NoGenAgent(),
            local_sw_engine_factory=lambda cfg: _FailReannEngine(cfg),
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            _http_json(
                base,
                "/local/config",
                method="POST",
                token=tok,
                payload={"sw_execution_mode": "local"},
            )
            code, sub = _http_json(
                base,
                "/local/tasks/build",
                method="POST",
                token=tok,
                payload={"source_path": str(src), "repair_mode": "reannotate_2d"},
            )
            self.assertEqual(code, 202, msg=sub)
            job = self._wait_job_on(base, tok, sub["job_id"])
            self.assertEqual(job["status"], "failed", msg=job)
            self.assertEqual(gen_calls, [])
            self.assertEqual(reann_calls, [1])
        finally:
            bridge.stop()

    def test_build_custom_script_auto_repair_on_exec_error_local_and_remote(self) -> None:
        # Local CustomScriptExecutionError retry.
        src_local = _make_rect_png(self.root / "repair_local.png")
        self._seed_custom_sidecar(src_local, custom_script="v = 1 # broken")
        repair_calls: List[Tuple[str, str]] = []
        sw_attempts: List[str] = []

        class _RepairAgent:
            def generate_custom_sw_script(
                self,
                spec: BlueprintSpec,
                *,
                previous_error: str = "",
                previous_code: str = "",
                **kwargs: Any,
            ) -> CustomScriptResponse:
                repair_calls.append((previous_error, previous_code))
                return CustomScriptResponse(explanation="fixed", python_code="v = 2 # fixed")

        class _FlakyEngine(_FakeSWEngine):
            def build_part_and_drawing(
                self,
                spec: BlueprintSpec,
                custom_script: str = "",
                **kwargs: Any,
            ) -> BuildOutput:
                sw_attempts.append(custom_script)
                if len(sw_attempts) == 1:
                    raise CustomScriptExecutionError("Zero mass error")
                return super().build_part_and_drawing(spec, custom_script=custom_script)

        bridge_local = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "rl_cfg.json",
            log_dir=self.root / "rl_logs",
            agent_factory=lambda _cfg: _RepairAgent(),
            local_sw_engine_factory=lambda cfg: _FlakyEngine(cfg),
        )
        hl, pl, tl = bridge_local.start_in_background()
        bl = f"http://{hl}:{pl}"
        try:
            _http_json(bl, "/local/config", method="POST", token=tl, payload={"sw_execution_mode": "local"})
            code, sub = _http_json(
                bl, "/local/tasks/build", method="POST", token=tl, payload={"source_path": str(src_local)}
            )
            self.assertEqual(code, 202, msg=sub)
            job = self._wait_job_on(bl, tl, sub["job_id"])
            self.assertEqual(job["status"], "completed", msg=job)
            self.assertEqual(sw_attempts, ["v = 1 # broken", "v = 2 # fixed"])
            self.assertEqual(len(repair_calls), 1)
            self.assertIn("Zero mass error", repair_calls[0][0])
            self.assertEqual(repair_calls[0][1], "v = 1 # broken")
            saved = load_sidecar_json(src_local)
            assert saved is not None
            self.assertEqual(saved["custom_script"], "v = 2 # fixed")
        finally:
            bridge_local.stop()

        # Remote string-matched script execution error retry.
        src_rem = _make_rect_png(self.root / "repair_remote.png")
        self._seed_custom_sidecar(src_rem, custom_script="r = 1 # broken")
        rem_repairs: List[str] = []
        rem_attempts: List[str] = []

        class _RemoteRepairAgent:
            def generate_custom_sw_script(
                self, spec: BlueprintSpec, *, previous_error: str = "", **kwargs: Any
            ) -> CustomScriptResponse:
                rem_repairs.append(previous_error)
                return CustomScriptResponse(explanation="fixed", python_code="r = 2 # fixed")

        class _FakeRemoteClient:
            def build_part_and_drawing(
                self,
                app_cfg: AppConfig,
                spec: BlueprintSpec,
                *,
                custom_script: str = "",
                **kwargs: Any,
            ) -> BuildOutput:
                rem_attempts.append(custom_script)
                if len(rem_attempts) == 1:
                    raise RuntimeError("远程自定义脚本执行失败: NameError")
                return _FakeSWEngine(app_cfg).build_part_and_drawing(spec, custom_script=custom_script)

        bridge_rem = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "rr_cfg.json",
            log_dir=self.root / "rr_logs",
            agent_factory=lambda _cfg: _RemoteRepairAgent(),
            sw_client_factory=lambda _cfg: _FakeRemoteClient(),
        )
        hr, pr, tr = bridge_rem.start_in_background()
        br = f"http://{hr}:{pr}"
        try:
            code, upd = _http_json(
                br,
                "/local/config",
                method="POST",
                token=tr,
                payload={
                    "sw_execution_mode": "remote",
                    "sw_remote_url": "http://127.0.0.1:9999",
                    "sw_remote_token": "tok-123456",
                },
            )
            self.assertEqual(code, 200, msg=upd)
            code, sub = _http_json(
                br, "/local/tasks/build", method="POST", token=tr, payload={"source_path": str(src_rem)}
            )
            self.assertEqual(code, 202, msg=sub)
            job = self._wait_job_on(br, tr, sub["job_id"])
            self.assertEqual(job["status"], "completed", msg=job)
            self.assertEqual(rem_attempts, ["r = 1 # broken", "r = 2 # fixed"])
            self.assertEqual(len(rem_repairs), 1)
            self.assertIn("自定义脚本", rem_repairs[0])
        finally:
            bridge_rem.stop()

    def test_build_custom_script_silent_feature_failure_repair_and_fallbacks(self) -> None:
        # Case A: silent failure triggers repair and retry succeeds cleanly.
        src_a = _make_rect_png(self.root / "silent_ok.png")
        self._seed_custom_sidecar(src_a, custom_script="s = 1")
        attempts_a: List[str] = []

        class _SilentThenOkEngine(_FakeSWEngine):
            def build_part_and_drawing(
                self, spec: BlueprintSpec, custom_script: str = "", **kwargs: Any
            ) -> BuildOutput:
                attempts_a.append(custom_script)
                out = super().build_part_and_drawing(spec, custom_script=custom_script)
                if len(attempts_a) == 1:
                    out.failed_cut_count = 2
                    out.failed_feature_details = ["Cut-Extrude1 returned None"]
                return out

        class _SilentRepairAgent:
            def generate_custom_sw_script(
                self, spec: BlueprintSpec, *, previous_error: str = "", previous_code: str = "", **kwargs: Any
            ) -> CustomScriptResponse:
                self.last_err = previous_error
                return CustomScriptResponse(explanation="fixed silent", python_code="s = 2")

        agent_a = _SilentRepairAgent()
        bridge_a = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "sa_cfg.json",
            log_dir=self.root / "sa_logs",
            agent_factory=lambda _cfg: agent_a,
            local_sw_engine_factory=lambda cfg: _SilentThenOkEngine(cfg),
        )
        ha, pa, ta = bridge_a.start_in_background()
        ba = f"http://{ha}:{pa}"
        try:
            _http_json(ba, "/local/config", method="POST", token=ta, payload={"sw_execution_mode": "local"})
            _, sub = _http_json(
                ba, "/local/tasks/build", method="POST", token=ta, payload={"source_path": str(src_a)}
            )
            job = self._wait_job_on(ba, ta, sub["job_id"])
            self.assertEqual(job["status"], "completed", msg=job)
            self.assertEqual(attempts_a, ["s = 1", "s = 2"])
            self.assertIn("Cut-Extrude1 returned None", agent_a.last_err)
            saved = load_sidecar_json(src_a)
            assert saved is not None
            self.assertEqual(saved["custom_script"], "s = 2")
            self.assertEqual(saved["failed_cut_count"], 0)
        finally:
            bridge_a.stop()

        # Case B: repair raises non-cancel exception -> keep built result with warning.
        src_b = _make_rect_png(self.root / "silent_exc.png")
        self._seed_custom_sidecar(src_b, custom_script="b = 1")

        class _AlwaysSilentBossEngine(_FakeSWEngine):
            def build_part_and_drawing(
                self, spec: BlueprintSpec, custom_script: str = "", **kwargs: Any
            ) -> BuildOutput:
                out = super().build_part_and_drawing(spec, custom_script=custom_script)
                out.failed_boss_count = 1
                return out

        class _BoomRepairAgent:
            def generate_custom_sw_script(self, spec: BlueprintSpec, **kwargs: Any) -> CustomScriptResponse:
                raise RuntimeError("repair service down")

        bridge_b = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "sb_cfg.json",
            log_dir=self.root / "sb_logs",
            agent_factory=lambda _cfg: _BoomRepairAgent(),
            local_sw_engine_factory=lambda cfg: _AlwaysSilentBossEngine(cfg),
        )
        hb, pb, tb = bridge_b.start_in_background()
        bb = f"http://{hb}:{pb}"
        try:
            _http_json(bb, "/local/config", method="POST", token=tb, payload={"sw_execution_mode": "local"})
            _, sub = _http_json(
                bb, "/local/tasks/build", method="POST", token=tb, payload={"source_path": str(src_b)}
            )
            job = self._wait_job_on(bb, tb, sub["job_id"])
            self.assertEqual(job["status"], "completed", msg=job)
            self.assertTrue(any("已保留当前建模结果" in line for line in job["logs"]), msg=job["logs"])
            saved = load_sidecar_json(src_b)
            assert saved is not None
            self.assertEqual(saved["failed_boss_count"], 1)
            self.assertEqual(saved["custom_script"], "b = 1")
        finally:
            bridge_b.stop()

        # Case C: repair returns empty python_code -> keep built result with warning.
        src_c = _make_rect_png(self.root / "silent_empty.png")
        self._seed_custom_sidecar(src_c, custom_script="c = 1")

        class _EmptyRepairAgent:
            def generate_custom_sw_script(self, spec: BlueprintSpec, **kwargs: Any) -> CustomScriptResponse:
                return CustomScriptResponse(explanation="empty", python_code="")

        bridge_c = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "sc_cfg.json",
            log_dir=self.root / "sc_logs",
            agent_factory=lambda _cfg: _EmptyRepairAgent(),
            local_sw_engine_factory=lambda cfg: _AlwaysSilentBossEngine(cfg),
        )
        hc, pc, tc = bridge_c.start_in_background()
        bc = f"http://{hc}:{pc}"
        try:
            _http_json(bc, "/local/config", method="POST", token=tc, payload={"sw_execution_mode": "local"})
            _, sub = _http_json(
                bc, "/local/tasks/build", method="POST", token=tc, payload={"source_path": str(src_c)}
            )
            job = self._wait_job_on(bc, tc, sub["job_id"])
            self.assertEqual(job["status"], "completed", msg=job)
            self.assertTrue(any("返回空脚本" in line for line in job["logs"]), msg=job["logs"])
        finally:
            bridge_c.stop()

    def test_rotating_bridge_log_file_redacts_secrets_and_closes_cleanly(self) -> None:
        log_tmp = tempfile.TemporaryDirectory(prefix="bp2sw_log_test_")
        log_dir = Path(log_tmp.name)
        secrets_map = {
            "sw_remote_token": "sw-top-secret-111111",
            "cloud_access_token": "cloud-top-secret-222222",
            "gemini_api_key": "gem-top-secret-333333",
            "openai_api_key": "oa-top-secret-444444",
        }
        src = _make_rect_png(self.root / "log_test.png")
        secret_agent = _FakeAgent(
            log_steps=(
                "saw " + " ".join(secrets_map.values()),
            )
        )
        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "log_cfg.json",
            log_dir=log_dir,
            agent_factory=lambda _cfg: secret_agent,
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            code, health = _http_json(base, "/local/health", token=tok)
            self.assertEqual(code, 200, msg=health)
            self.assertEqual(health["log_dir"], str(log_dir))
            expected_log = log_dir / "studio_bridge.log"
            self.assertEqual(health["log_file_path"], str(expected_log))
            self.assertTrue(expected_log.is_file())

            code, upd = _http_json(
                base, "/local/config", method="POST", token=tok, payload=secrets_map
            )
            self.assertEqual(code, 200, msg=upd)

            code, sub = _http_json(
                base, "/local/tasks/analyze", method="POST", token=tok, payload={"source_path": str(src)}
            )
            self.assertEqual(code, 202, msg=sub)
            job = self._wait_job_on(base, tok, sub["job_id"])
            self.assertEqual(job["status"], "completed", msg=job)
        finally:
            bridge.stop()

        log_text = (log_dir / "studio_bridge.log").read_text(encoding="utf-8")
        self.assertIn(f"[{sub['job_id'][:8]}][analyze][log_test.png]", log_text)
        self.assertIn("[completed]", log_text)
        self.assertIn("started", log_text)
        self.assertIn("stopped", log_text)
        for raw_secret in secrets_map.values():
            self.assertNotIn(raw_secret, log_text)
        self.assertIn("***", log_text)
        # Must succeed cleanly on Windows without PermissionError.
        log_tmp.cleanup()

    def test_rotating_bridge_log_dir_oserror_degrades_gracefully(self) -> None:
        bad_log_path = self.root / "log_file_blocker"
        bad_log_path.write_text("not a directory", encoding="utf-8")
        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "degrade_cfg.json",
            log_dir=bad_log_path,
        )
        host, port, tok = bridge.start_in_background()
        try:
            code, health = _http_json(f"http://{host}:{port}", "/local/health", token=tok)
            self.assertEqual(code, 200, msg=health)
            self.assertEqual(health["log_dir"], str(bad_log_path))
            self.assertEqual(health["log_file_path"], "")
        finally:
            bridge.stop()


EXPECTED_QUEUE_ITEM_KEYS = frozenset(
    {
        "job_id",
        "kind",
        "task_id",
        "source_path",
        "filename",
        "part_name",
        "drawing_number",
        "status",
        "priority",
        "complexity_score",
        "model_label",
        "enqueued_at",
    }
)


def _make_minimal_dxf(path: Path) -> Path:
    import ezdxf

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_line((0, 0), (100, 0))
    msp.add_line((100, 0), (100, 50))
    msp.add_line((100, 50), (0, 50))
    msp.add_line((0, 50), (0, 0))
    msp.add_circle((50, 25), radius=10)
    doc.saveas(str(path))
    return path


def _make_renderable_pdf(path: Path) -> Path:
    import pymupdf

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    page = doc.new_page(width=200, height=120)
    page.draw_rect(pymupdf.Rect(20, 20, 180, 100), color=(0, 0, 0), width=2)
    doc.save(str(path))
    doc.close()
    return path


class TestStudioBridgeIncrementB(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bp2sw_incb_")
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _wait_job_on(self, base: str, tok: str, job_id: str, timeout: float = 15.0) -> Dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: Dict[str, Any] = {}
        while time.monotonic() < deadline:
            code, data = _http_json(base, f"/local/jobs/{job_id}", token=tok)
            self.assertEqual(code, 200, msg=data)
            last = data
            if data["status"] in ("completed", "failed", "cancelled"):
                return data
            time.sleep(0.05)
        self.fail(f"Job {job_id} did not terminate within {timeout}s: {last}")

    def test_health_exposes_log_paths_immediately_on_start(self) -> None:
        log_dir = self.root / "imm_logs"
        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "imm_cfg.json",
            log_dir=log_dir,
        )
        host, port, tok = bridge.start_in_background()
        try:
            code, health = _http_json(f"http://{host}:{port}", "/local/health", token=tok)
            self.assertEqual(code, 200, msg=health)
            self.assertEqual(health["log_dir"], str(log_dir))
            expected_log = log_dir / "studio_bridge.log"
            self.assertEqual(health["log_file_path"], str(expected_log))
            self.assertTrue(expected_log.is_file())
        finally:
            bridge.stop()

    def test_preview_non_raster_dxf_pdf_cache_and_raster_paths(self) -> None:
        from bp2sw.sidecar_store import (
            ensure_companion_dirs,
            resolve_companion_layout,
            save_sidecar_dict_atomic,
        )

        dxf_src = _make_minimal_dxf(self.root / "prev_ws" / "plate.dxf")
        pdf_src = _make_renderable_pdf(self.root / "prev_ws" / "bracket.pdf")
        png_src = _make_rect_png(self.root / "prev_ws" / "photo.png", size=(120, 60))

        # Seed DXF sidecar with completed statuses and spec to confirm preview does not mutate them.
        spec = _make_plate_spec("DXF-01", "DXF板")
        dxf_layout = resolve_companion_layout(dxf_src)
        ensure_companion_dirs(dxf_layout)
        seeded_payload = {
            "schema_version": SIDECAR_SCHEMA_VERSION,
            "source_filename": dxf_src.name,
            "source_sha256": "",
            "file_size": 0,
            "mtime_ns": 0,
            "rotation_deg": 0,
            "analyze_status": "已完成",
            "sw_status": "已完成",
            "qa_status": "质检通过",
            "spec": spec.model_dump(mode="json"),
            "artifacts": {},
            "qa": {"status": "质检通过", "score": 95},
        }
        ok, err = save_sidecar_dict_atomic(dxf_layout, seeded_payload)
        self.assertTrue(ok, msg=err)

        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "prev_cfg.json",
            log_dir=self.root / "prev_logs",
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            # 1. DXF non-raster render preserves statuses & spec and fills missing sha256.
            code, resp1 = _http_json(
                base,
                "/local/tasks/preview",
                method="POST",
                token=tok,
                payload={"source_path": str(dxf_src)},
                timeout=60.0,
            )
            self.assertEqual(code, 200, msg=resp1)
            self.assertTrue(resp1["ok"])
            prev_png = Path(resp1["preview_path"])
            self.assertTrue(prev_png.is_file())
            with Image.open(prev_png) as img:
                self.assertGreater(img.size[0], 0)
                self.assertGreater(img.size[1], 0)

            sc_after = load_sidecar_json(dxf_src)
            assert sc_after is not None
            self.assertEqual(sc_after["analyze_status"], "已完成")
            self.assertEqual(sc_after["sw_status"], "已完成")
            self.assertEqual(sc_after["qa_status"], "质检通过")
            self.assertEqual(sc_after["spec"]["drawing_number"], "DXF-01")
            self.assertTrue(bool(sc_after["source_sha256"]))
            self.assertTrue(sc_after["artifacts"]["preview_upright"].startswith(".preview/"))

            # 2. Second call hits cache without re-running ingest_source_file.
            with mock.patch("bp2sw.studio_bridge.ingest_source_file", side_effect=AssertionError("should use cache")):
                code2, resp2 = _http_json(
                    base, "/local/tasks/preview", method="POST", token=tok, payload={"source_path": str(dxf_src)}
                )
            self.assertEqual(code2, 200, msg=resp2)
            self.assertEqual(Path(resp2["preview_path"]).resolve(), prev_png.resolve())

            # 3. PDF render with no prior sidecar creates preview and leaves statuses empty.
            code_pdf, resp_pdf = _http_json(
                base, "/local/tasks/preview", method="POST", token=tok, payload={"source_path": str(pdf_src)}
            )
            self.assertEqual(code_pdf, 200, msg=resp_pdf)
            self.assertTrue(Path(resp_pdf["preview_path"]).is_file())
            pdf_sc = load_sidecar_json(pdf_src)
            assert pdf_sc is not None
            self.assertEqual(pdf_sc["analyze_status"], "")
            self.assertEqual(pdf_sc["sw_status"], "")
            self.assertEqual(pdf_sc["qa_status"], "")
            self.assertIsNone(pdf_sc["spec"])

            # 4. Raster 0-deg fast path returns original source without writing sidecar.
            code_r0, resp_r0 = _http_json(
                base, "/local/tasks/preview", method="POST", token=tok, payload={"source_path": str(png_src)}
            )
            self.assertEqual(code_r0, 200, msg=resp_r0)
            self.assertEqual(Path(resp_r0["preview_path"]).resolve(), png_src.resolve())
            self.assertIsNone(load_sidecar_json(png_src))

            # 5. Raster rotated preview creates rotated PNG in .preview/.
            code_rot, _ = _http_json(
                base,
                "/local/tasks/rotate",
                method="POST",
                token=tok,
                payload={"source_path": str(png_src), "delta_deg": 90},
            )
            self.assertEqual(code_rot, 200)
            rot_layout = resolve_companion_layout(png_src)
            rot_layout.preview_upright_png.unlink()
            code_r90, resp_r90 = _http_json(
                base, "/local/tasks/preview", method="POST", token=tok, payload={"source_path": str(png_src)}
            )
            self.assertEqual(code_r90, 200, msg=resp_r90)
            with Image.open(resp_r90["preview_path"]) as r_img:
                self.assertEqual(r_img.size, (60, 120))
        finally:
            bridge.stop()

    def test_config_output_dir_workers_and_workspace_persistence(self) -> None:
        cfg_file = self.root / "legacy_cfg.json"
        # Legacy config lacking Increment B fields must load cleanly with defaults.
        cfg_file.write_text(json.dumps({"output_layout": "sidecar"}), encoding="utf-8")
        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=cfg_file,
            log_dir=self.root / "cfg_logs",
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            code, cfg = _http_json(base, "/local/config", token=tok)
            self.assertEqual(code, 200, msg=cfg)
            self.assertEqual(cfg["output_dir"], "")
            self.assertEqual(cfg["max_ai_workers"], 3)
            self.assertEqual(cfg["recent_input_dirs"], [])
            self.assertEqual(cfg["last_workspace_paths"], [])

            # Clamping and deduplication + caps.
            recent_raw = [f"  /dir/{i}  " for i in range(15)] + ["/dir/0", ""]
            ws_raw = [f"/ws/{i}.png" for i in range(210)] + ["/ws/1.png", "   "]
            code, upd = _http_json(
                base,
                "/local/config",
                method="POST",
                token=tok,
                payload={
                    "output_dir": str(self.root / "custom_out"),
                    "max_ai_workers": 99,
                    "recent_input_dirs": recent_raw,
                    "last_workspace_paths": ws_raw,
                },
            )
            self.assertEqual(code, 200, msg=upd)
            self.assertEqual(upd["max_ai_workers"], 6)
            self.assertEqual(len(upd["recent_input_dirs"]), 10)
            self.assertEqual(upd["recent_input_dirs"][0], "/dir/0")
            self.assertEqual(len(upd["last_workspace_paths"]), 200)
            self.assertEqual(upd["last_workspace_paths"][0], "/ws/0.png")

            code_low, upd_low = _http_json(
                base, "/local/config", method="POST", token=tok, payload={"max_ai_workers": 0}
            )
            self.assertEqual(code_low, 200)
            self.assertEqual(upd_low["max_ai_workers"], 1)

            # Reject bool/non-int/control chars.
            for bad_payload in (
                {"max_ai_workers": True},
                {"max_ai_workers": "3"},
                {"output_dir": "bad\npath"},
                {"recent_input_dirs": "not-a-list"},
                {"recent_input_dirs": [123]},
                {"recent_input_dirs": ["bad\x00dir"]},
                {"last_workspace_paths": ["ok", "bad\tpath"]},
            ):
                bcode, _ = _http_json(base, "/local/config", method="POST", token=tok, payload=bad_payload)
                self.assertEqual(bcode, 400, msg=f"Expected 400 for {bad_payload}")
        finally:
            bridge.stop()

    def test_custom_output_dir_centralized_build_symlink_and_fallback(self) -> None:
        custom_out = self.root / "my_custom_output"
        default_out = self.root / "my_default_output"
        real_target = self.root / "sym_target"
        real_target.mkdir()
        sym_out = self.root / "sym_custom_out"

        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "cout_cfg.json",
            log_dir=self.root / "cout_logs",
            local_sw_engine_factory=lambda cfg: _FakeSWEngine(cfg),
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            src = _make_rect_png(self.root / "cout_ws" / "custom_part.png")
            _http_json(
                base,
                "/local/config",
                method="POST",
                token=tok,
                payload={
                    "sw_execution_mode": "local",
                    "output_layout": "centralized",
                    "output_dir": str(custom_out),
                    "export_sldprt": True,
                    "export_pdf": True,
                },
            )
            _http_json(
                base,
                "/local/tasks/spec",
                method="POST",
                token=tok,
                payload={"source_path": str(src), "spec_json": _make_plate_spec("CO-1", "板").model_dump_json()},
            )

            with mock.patch("bp2sw.studio_bridge._default_centralized_output_dir", return_value=default_out):
                code, sub = _http_json(
                    base, "/local/tasks/build", method="POST", token=tok, payload={"source_path": str(src)}
                )
                self.assertEqual(code, 202, msg=sub)
                job = self._wait_job_on(base, tok, sub["job_id"])
                self.assertEqual(job["status"], "completed", msg=job)
                part_p = Path(job["task"]["part_path"])
                self.assertTrue(part_p.resolve().is_relative_to(custom_out.resolve()))
                self.assertFalse(default_out.exists())

                # Fallback lookup: remove file from custom_out, place under default_out.
                pdf_p = Path(job["task"]["pdf_path"])
                rel_pdf = os.path.relpath(str(pdf_p.resolve()), str(custom_out.resolve()))
                fallback_pdf = default_out / rel_pdf
                fallback_pdf.parent.mkdir(parents=True, exist_ok=True)
                fallback_pdf.write_bytes(pdf_p.read_bytes())
                pdf_p.unlink()

                scode, sresp = _http_json(
                    base, "/local/workspace/scan", method="POST", token=tok, payload={"paths": [str(src)]}
                )
                self.assertEqual(scode, 200, msg=sresp)
                self.assertEqual(Path(sresp["tasks"][0]["pdf_path"]).resolve(), fallback_pdf.resolve())

            # Reject symlinked custom output_dir and symlinked ancestor traversal.
            has_real_symlink = False
            try:
                sym_out.symlink_to(real_target, target_is_directory=True)
                has_real_symlink = True
            except OSError:
                has_real_symlink = False

            if has_real_symlink:
                for bad_out in (sym_out, sym_out / "nested_dir"):
                    _http_json(
                        base, "/local/config", method="POST", token=tok, payload={"output_dir": str(bad_out)}
                    )
                    code_s, sub_s = _http_json(
                        base, "/local/tasks/build", method="POST", token=tok, payload={"source_path": str(src)}
                    )
                    self.assertEqual(code_s, 202, msg=sub_s)
                    job_s = self._wait_job_on(base, tok, sub_s["job_id"])
                    self.assertEqual(job_s["status"], "failed", msg=job_s)
                    self.assertIn("符号链接", job_s["error"])
                self.assertEqual(list(real_target.rglob("*")), [])
            else:
                # Exercise real _has_unsafe_symlink + submit_build_job rejection path when OS denies symlink creation.
                orig_is_symlink = Path.is_symlink

                def _fake_is_symlink(p: Path) -> bool:
                    if os.path.normcase(str(p)) == os.path.normcase(str(sym_out)):
                        return True
                    return orig_is_symlink(p)

                with mock.patch.object(Path, "is_symlink", _fake_is_symlink):
                    for bad_out in (sym_out, sym_out / "nested_dir"):
                        _http_json(
                            base, "/local/config", method="POST", token=tok, payload={"output_dir": str(bad_out)}
                        )
                        code_s, sub_s = _http_json(
                            base, "/local/tasks/build", method="POST", token=tok, payload={"source_path": str(src)}
                        )
                        self.assertEqual(code_s, 202, msg=sub_s)
                        job_s = self._wait_job_on(base, tok, sub_s["job_id"])
                        self.assertEqual(job_s["status"], "failed", msg=job_s)
                        self.assertIn("符号链接", job_s["error"])
                self.assertFalse(sym_out.exists())
        finally:
            bridge.stop()

    def test_queue_lifecycle_pause_reorder_sort_remove_clear_and_400s(self) -> None:
        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "q_cfg.json",
            log_dir=self.root / "q_logs",
            agent_factory=lambda _cfg: _FakeAgent(),
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            # Auth required on new endpoints.
            for method, path, body in (
                ("GET", "/local/queue", None),
                ("POST", "/local/queue/pause", {}),
                ("POST", "/local/queue/resume", {}),
                ("POST", "/local/tasks/preview", {"source_path": "x"}),
                ("POST", "/local/tasks/batch", {"source_paths": [], "action": "analyze"}),
            ):
                c_unauth, _ = _http_json(base, path, method=method, token=None, payload=body)
                self.assertEqual(c_unauth, 401, msg=f"{method} {path}")

            # Pause queue first.
            code, q = _http_json(base, "/local/queue/pause", method="POST", token=tok, payload={})
            self.assertEqual(code, 200, msg=q)
            self.assertTrue(q["paused"])

            f_simple = _make_rect_png(self.root / "q_ws" / "c_垫片.png")
            f_heavy = _make_rect_png(self.root / "q_ws" / "a_床身_A0.png")
            f_mid = _make_rect_png(self.root / "q_ws" / "b_支架.png")

            jids: List[str] = []
            for p in (f_simple, f_heavy, f_mid):
                c, sub = _http_json(
                    base, "/local/tasks/analyze", method="POST", token=tok, payload={"source_path": str(p)}
                )
                self.assertEqual(c, 202, msg=sub)
                jids.append(sub["job_id"])

            # Duplicate enqueue must return 409 without orphaning.
            c_dup, _ = _http_json(
                base, "/local/tasks/analyze", method="POST", token=tok, payload={"source_path": str(f_simple)}
            )
            self.assertEqual(c_dup, 409)

            code, q = _http_json(base, "/local/queue", token=tok)
            self.assertEqual(code, 200, msg=q)
            self.assertTrue(q["paused"])
            self.assertEqual(q["counts"], {"running": 0, "pending": 3})
            for item in q["items"]:
                self.assertEqual(set(item.keys()), EXPECTED_QUEUE_ITEM_KEYS)
                self.assertEqual(item["status"], "queued")
                self.assertEqual(item["kind"], "analyze")

            # Sort by complexity_desc -> heavy first.
            _, q_desc = _http_json(
                base, "/local/queue/sort", method="POST", token=tok, payload={"mode": "complexity_desc"}
            )
            self.assertEqual(q_desc["items"][0]["filename"], "a_床身_A0.png")
            self.assertEqual(q_desc["items"][-1]["filename"], "c_垫片.png")

            # Sort by complexity_asc -> simple first.
            _, q_asc = _http_json(
                base, "/local/queue/sort", method="POST", token=tok, payload={"mode": "complexity_asc"}
            )
            self.assertEqual(q_asc["items"][0]["filename"], "c_垫片.png")

            # Sort by filename -> a, b, c.
            _, q_fn = _http_json(
                base, "/local/queue/sort", method="POST", token=tok, payload={"mode": "filename"}
            )
            self.assertEqual(
                [i["filename"] for i in q_fn["items"]],
                ["a_床身_A0.png", "b_支架.png", "c_垫片.png"],
            )

            # Move b_支架 up by -1 -> first.
            _, q_mv = _http_json(
                base,
                "/local/queue/move",
                method="POST",
                token=tok,
                payload={"job_id": jids[2], "delta": -1},
            )
            self.assertEqual(q_mv["items"][0]["filename"], "b_支架.png")

            # Promote c_垫片 -> first.
            _, q_pr = _http_json(
                base,
                "/local/queue/promote",
                method="POST",
                token=tok,
                payload={"job_id": jids[0]},
            )
            self.assertEqual(q_pr["items"][0]["filename"], "c_垫片.png")

            # Remove b_支架 -> cancelled.
            _, q_rm = _http_json(
                base, "/local/queue/remove", method="POST", token=tok, payload={"job_id": jids[2]}
            )
            self.assertEqual(q_rm["counts"]["pending"], 2)
            self.assertEqual(self._wait_job_on(base, tok, jids[2])["status"], "cancelled")

            # Cancel queued job via /local/jobs/<id>/cancel.
            c_can, r_can = _http_json(
                base, f"/local/jobs/{jids[0]}/cancel", method="POST", token=tok, payload={}
            )
            self.assertEqual(c_can, 200, msg=r_can)
            self.assertEqual(r_can["status"], "cancelled")
            _, q_after_can = _http_json(base, "/local/queue", token=tok)
            self.assertEqual(q_after_can["counts"]["pending"], 1)

            # Invalid parameters return 400.
            for path, bad in (
                ("/local/queue/sort", {"mode": "bogus"}),
                ("/local/queue/move", {"job_id": jids[1], "delta": 2}),
                ("/local/queue/move", {"job_id": jids[1], "delta": True}),
                ("/local/queue/promote", {}),
                ("/local/queue/promote", {"kind": "bogus", "task_id": "abc"}),
                ("/local/queue/clear", {"kind": "invalid"}),
            ):
                bc, _ = _http_json(base, path, method="POST", token=tok, payload=bad)
                self.assertEqual(bc, 400, msg=f"Expected 400 for {path} {bad}")

            # Resume -> remaining job finishes.
            _, q_res = _http_json(base, "/local/queue/resume", method="POST", token=tok, payload={})
            self.assertFalse(q_res["paused"])
            self.assertEqual(self._wait_job_on(base, tok, jids[1])["status"], "completed")

            # Clear filtered by kind & global.
            _http_json(base, "/local/queue/pause", method="POST", token=tok, payload={})
            _http_json(
                base, "/local/tasks/analyze", method="POST", token=tok, payload={"source_path": str(f_simple)}
            )
            _, q_clr_build = _http_json(
                base, "/local/queue/clear", method="POST", token=tok, payload={"kind": "build"}
            )
            self.assertEqual(q_clr_build["counts"]["pending"], 1)
            _, q_clr_all = _http_json(
                base, "/local/queue/clear", method="POST", token=tok, payload={}
            )
            self.assertEqual(q_clr_all["counts"]["pending"], 0)
        finally:
            bridge.stop()

    def test_batch_endpoint_actions_pipeline_and_skips(self) -> None:
        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "b_cfg.json",
            log_dir=self.root / "b_logs",
            agent_factory=lambda _cfg: _FakeAgent(),
            local_sw_engine_factory=lambda cfg: _FakeSWEngine(cfg),
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            _http_json(base, "/local/config", method="POST", token=tok, payload={"sw_execution_mode": "local"})
            p_new = _make_rect_png(self.root / "b_ws" / "new_part.png")
            p_ready = _make_rect_png(self.root / "b_ws" / "ready_part.png")
            p_non = _make_rect_png(self.root / "b_ws" / "non_part.png")
            p_txt = self.root / "b_ws" / "notes.txt"
            p_txt.write_text("not a drawing", encoding="utf-8")
            p_missing = self.root / "b_ws" / "missing.png"

            _http_json(
                base,
                "/local/tasks/spec",
                method="POST",
                token=tok,
                payload={
                    "source_path": str(p_ready),
                    "spec_json": _make_plate_spec("RD-01", "就绪件").model_dump_json(),
                },
            )
            non_spec = BlueprintSpec(
                drawing_number="NP-01",
                part_name="非零件说明",
                category="non_part_drawing",
                material="N/A",
            )
            _http_json(
                base,
                "/local/tasks/spec",
                method="POST",
                token=tok,
                payload={"source_path": str(p_non), "spec_json": non_spec.model_dump_json()},
            )

            # Invalid batch args -> 400.
            for bad in (
                {"source_paths": "not-list", "action": "analyze"},
                {"source_paths": [], "action": "invalid"},
                {"source_paths": [], "action": "build", "repair_mode": "invalid"},
            ):
                c_bad, _ = _http_json(base, "/local/tasks/batch", method="POST", token=tok, payload=bad)
                self.assertEqual(c_bad, 400, msg=str(bad))

            # Analyze batch with duplicate + missing + unsupported.
            code, res_an = _http_json(
                base,
                "/local/tasks/batch",
                method="POST",
                token=tok,
                payload={
                    "source_paths": [str(p_new), str(p_new), str(p_missing), str(p_txt)],
                    "action": "analyze",
                },
            )
            self.assertEqual(code, 202, msg=res_an)
            self.assertEqual(len(res_an["jobs"]), 1)
            self.assertEqual(len(res_an["skipped"]), 2)
            self.assertEqual(self._wait_job_on(base, tok, res_an["jobs"][0]["job_id"])["status"], "completed")

            # Build batch skips unanalyzed and non-part.
            p_un = _make_rect_png(self.root / "b_ws" / "unanalyzed.png")
            code, res_b = _http_json(
                base,
                "/local/tasks/batch",
                method="POST",
                token=tok,
                payload={"source_paths": [str(p_un), str(p_non), str(p_ready)], "action": "build"},
            )
            self.assertEqual(code, 202, msg=res_b)
            self.assertEqual(len(res_b["jobs"]), 1)
            self.assertEqual(res_b["jobs"][0]["kind"], "build")
            self.assertEqual(len(res_b["skipped"]), 2)
            self.assertEqual(self._wait_job_on(base, tok, res_b["jobs"][0]["job_id"])["status"], "completed")

            # QA batch skips unbuilt, runs ready.
            code, res_q = _http_json(
                base,
                "/local/tasks/batch",
                method="POST",
                token=tok,
                payload={"source_paths": [str(p_un), str(p_ready)], "action": "qa"},
            )
            self.assertEqual(code, 202, msg=res_q)
            self.assertEqual(len(res_q["jobs"]), 1)
            self.assertEqual(res_q["jobs"][0]["kind"], "qa")
            self.assertEqual(len(res_q["skipped"]), 1)
            self.assertEqual(self._wait_job_on(base, tok, res_q["jobs"][0]["job_id"])["status"], "completed")

            # Pipeline batch: p_pipe_new runs analyze -> auto-enqueues build; p_ready skips analyze -> build; p_non skipped.
            p_pipe_new = _make_rect_png(self.root / "b_ws" / "pipe_new.png")
            code, res_p = _http_json(
                base,
                "/local/tasks/batch",
                method="POST",
                token=tok,
                payload={"source_paths": [str(p_pipe_new), str(p_ready), str(p_non)], "action": "pipeline"},
            )
            self.assertEqual(code, 202, msg=res_p)
            kinds_by_name = {Path(j["source_path"]).name: j["kind"] for j in res_p["jobs"]}
            self.assertEqual(kinds_by_name["pipe_new.png"], "analyze")
            self.assertEqual(kinds_by_name["ready_part.png"], "build")
            self.assertEqual(len(res_p["skipped"]), 1)

            for j in res_p["jobs"]:
                self.assertEqual(self._wait_job_on(base, tok, j["job_id"])["status"], "completed")

            # Wait briefly for the auto-chained build job on pipe_new.png to finish.
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                sc = load_sidecar_json(p_pipe_new)
                if sc and sc.get("sw_status") == "已完成":
                    break
                time.sleep(0.05)
            sc_pipe = load_sidecar_json(p_pipe_new)
            assert sc_pipe is not None
            self.assertEqual(sc_pipe["sw_status"], "已完成")
        finally:
            bridge.stop()

    def test_preview_task_concurrent_spec_and_rotate_no_lost_update(self) -> None:
        from bp2sw.cad_ingest import IngestResult
        from bp2sw.sidecar_store import (
            ensure_companion_dirs,
            resolve_companion_layout,
            save_sidecar_dict_atomic,
        )

        # Part A: concurrent update_task_spec during slow preview render must not be clobbered.
        dxf_a = _make_minimal_dxf(self.root / "race_ws" / "part_a.dxf")
        layout_a = resolve_companion_layout(dxf_a)
        ensure_companion_dirs(layout_a)
        ok, err = save_sidecar_dict_atomic(
            layout_a,
            {
                "schema_version": SIDECAR_SCHEMA_VERSION,
                "source_filename": dxf_a.name,
                "source_sha256": "orig-sha",
                "file_size": 0,
                "mtime_ns": 0,
                "rotation_deg": 0,
                "analyze_status": "",
                "sw_status": "已完成",
                "qa_status": "质检通过",
                "spec": None,
                "artifacts": {"sldprt": "part_a.SLDPRT"},
            },
        )
        self.assertTrue(ok, msg=err)

        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "race_cfg.json",
            log_dir=self.root / "race_logs",
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            entered = threading.Event()
            release = threading.Event()
            fake_render = _make_rect_png(self.root / "race_render.png", size=(120, 60))

            def _slow_ingest(src_p: str, out_dir: str) -> IngestResult:
                entered.set()
                release.wait(timeout=5.0)
                return IngestResult(
                    source_path=src_p,
                    source_kind="dxf",
                    render_png_path=str(fake_render),
                )

            preview_result: Dict[str, Any] = {}
            preview_exc: List[BaseException] = []

            def _run_preview() -> None:
                try:
                    c, data = _http_json(
                        base, "/local/tasks/preview", method="POST", token=tok, payload={"source_path": str(dxf_a)}
                    )
                    preview_result["code"] = c
                    preview_result["data"] = data
                except BaseException as exc:  # pragma: no cover
                    preview_exc.append(exc)

            with mock.patch("bp2sw.studio_bridge.ingest_source_file", side_effect=_slow_ingest):
                th = threading.Thread(target=_run_preview, daemon=True)
                th.start()
                self.assertTrue(entered.wait(timeout=5.0))
                spec = _make_plate_spec("RACE-1", "竞态件")
                c_spec, r_spec = _http_json(
                    base,
                    "/local/tasks/spec",
                    method="POST",
                    token=tok,
                    payload={
                        "source_path": str(dxf_a),
                        "spec_json": spec.model_dump_json(),
                        "custom_script": "# concurrent script",
                        "notes": "concurrent note",
                    },
                )
                self.assertEqual(c_spec, 200, msg=r_spec)
                release.set()
                th.join(timeout=5.0)

            self.assertEqual(preview_exc, [])
            self.assertEqual(preview_result.get("code"), 200, msg=preview_result)
            saved_a = load_sidecar_json(dxf_a)
            assert saved_a is not None
            self.assertEqual(saved_a["spec"]["drawing_number"], "RACE-1")
            self.assertEqual(saved_a["analyze_status"], "已完成")
            self.assertEqual(saved_a["sw_status"], "已完成")
            self.assertEqual(saved_a["qa_status"], "质检通过")
            self.assertEqual(saved_a["custom_script"], "# concurrent script")
            self.assertEqual(saved_a["notes"], "concurrent note")
            self.assertEqual(saved_a["artifacts"]["sldprt"], "part_a.SLDPRT")
            self.assertTrue(saved_a["artifacts"]["preview_upright"].startswith(".preview/"))

            # Part B: rotation changed on disk while preview render was in flight -> discard stale tmp_png.
            dxf_b = _make_minimal_dxf(self.root / "race_ws" / "part_b.dxf")
            layout_b = resolve_companion_layout(dxf_b)
            ensure_companion_dirs(layout_b)
            save_sidecar_dict_atomic(
                layout_b,
                {
                    "schema_version": SIDECAR_SCHEMA_VERSION,
                    "source_filename": dxf_b.name,
                    "rotation_deg": 0,
                    "artifacts": {},
                },
            )
            entered_b = threading.Event()
            release_b = threading.Event()

            def _slow_ingest_b(src_p: str, out_dir: str) -> IngestResult:
                entered_b.set()
                release_b.wait(timeout=5.0)
                return IngestResult(
                    source_path=src_p,
                    source_kind="dxf",
                    render_png_path=str(fake_render),
                )

            res_b: Dict[str, Any] = {}

            def _run_preview_b() -> None:
                c, data = _http_json(
                    base, "/local/tasks/preview", method="POST", token=tok, payload={"source_path": str(dxf_b)}
                )
                res_b["code"] = c
                res_b["data"] = data

            with mock.patch("bp2sw.studio_bridge.ingest_source_file", side_effect=_slow_ingest_b):
                th_b = threading.Thread(target=_run_preview_b, daemon=True)
                th_b.start()
                self.assertTrue(entered_b.wait(timeout=5.0))
                save_sidecar_dict_atomic(
                    layout_b,
                    {
                        "schema_version": SIDECAR_SCHEMA_VERSION,
                        "source_filename": dxf_b.name,
                        "rotation_deg": 90,
                        "artifacts": {},
                    },
                )
                release_b.set()
                th_b.join(timeout=5.0)

            self.assertEqual(res_b.get("code"), 200, msg=res_b)
            self.assertFalse(layout_b.preview_upright_png.exists())
            saved_b = load_sidecar_json(dxf_b)
            assert saved_b is not None
            self.assertEqual(saved_b["rotation_deg"], 90)
            self.assertEqual(saved_b["artifacts"].get("preview_upright", ""), "")

            # Part C: rotate_task shares the per-source preview lock.
            png_c = _make_rect_png(self.root / "race_ws" / "part_c.png", size=(80, 40))
            lock_c = bridge._get_preview_lock(os.path.normcase(str(png_c.resolve())))
            lock_c.acquire()
            rot_done = threading.Event()
            rot_res: Dict[str, Any] = {}

            def _run_rot() -> None:
                c, data = _http_json(
                    base,
                    "/local/tasks/rotate",
                    method="POST",
                    token=tok,
                    payload={"source_path": str(png_c), "delta_deg": 90},
                )
                rot_res["code"] = c
                rot_res["data"] = data
                rot_done.set()

            th_c = threading.Thread(target=_run_rot, daemon=True)
            th_c.start()
            try:
                self.assertFalse(rot_done.wait(timeout=0.25))
            finally:
                lock_c.release()
            self.assertTrue(rot_done.wait(timeout=5.0))
            self.assertEqual(rot_res.get("code"), 200, msg=rot_res)
        finally:
            bridge.stop()

    def test_preview_task_rejects_symlinked_source_and_blocks_root_poisoning(self) -> None:
        outside_dir = self.root / "outside_secret_dir"
        outside_png = _make_rect_png(outside_dir / "secret.png", size=(40, 40))
        ws_dir = self.root / "preview_sym_ws"
        ws_dir.mkdir()
        link_path = ws_dir / "link_to_secret.png"

        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "psym_cfg.json",
            log_dir=self.root / "psym_logs",
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            has_real_symlink = False
            try:
                link_path.symlink_to(outside_png)
                has_real_symlink = True
            except OSError:
                has_real_symlink = False

            if has_real_symlink:
                code, _ = _http_json(
                    base, "/local/tasks/preview", method="POST", token=tok, payload={"source_path": str(link_path)}
                )
            else:
                orig_is_symlink = Path.is_symlink

                def _fake_is_symlink(p: Path) -> bool:
                    if os.path.normcase(str(p)) == os.path.normcase(str(link_path)):
                        return True
                    return orig_is_symlink(p)

                with mock.patch.object(Path, "is_symlink", _fake_is_symlink):
                    code, _ = _http_json(
                        base, "/local/tasks/preview", method="POST", token=tok, payload={"source_path": str(link_path)}
                    )

            self.assertEqual(code, 403)
            self.assertNotIn(outside_dir.resolve(), bridge._allowed_roots)
            media_req = urllib.request.Request(
                f"{base}/local/file?" + urllib.parse.urlencode({"path": str(outside_png)}),
                headers={"Authorization": f"Bearer {tok}"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(media_req, timeout=5.0)
            self.assertEqual(ctx.exception.code, 403)
            ctx.exception.close()
        finally:
            bridge.stop()

    def test_has_unsafe_symlink_rejects_windows_junction(self) -> None:
        from bp2sw.studio_bridge import _has_unsafe_symlink

        target_dir = self.root / "junc_target"
        target_dir.mkdir()
        junc_dir = self.root / "junc_link"

        # Always verify mocked os.path.isjunction behavior across all platforms.
        def _fake_isjunction(p: Any) -> bool:
            return os.path.normcase(str(p)) == os.path.normcase(str(junc_dir))

        with mock.patch.object(os.path, "isjunction", _fake_isjunction, create=True):
            self.assertTrue(_has_unsafe_symlink(junc_dir))
            self.assertTrue(_has_unsafe_symlink(junc_dir / "nested" / "out"))
            self.assertFalse(_has_unsafe_symlink(target_dir))

        # On Windows, also exercise a real NTFS directory junction created via mklink /J.
        if sys.platform == "win32" and callable(getattr(os.path, "isjunction", None)):
            proc = subprocess.run(
                ["cmd", "/c", "mklink", "/J", str(junc_dir), str(target_dir)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode == 0 and junc_dir.exists():
                try:
                    self.assertTrue(_has_unsafe_symlink(junc_dir))
                    self.assertTrue(_has_unsafe_symlink(junc_dir / "sub"))
                finally:
                    try:
                        os.rmdir(str(junc_dir))
                    except OSError:
                        pass

    def test_register_and_start_job_returns_503_when_dispatcher_stopping(self) -> None:
        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=self.root / "stop503_cfg.json",
            log_dir=self.root / "stop503_logs",
            agent_factory=lambda _cfg: _FakeAgent(),
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            src = _make_rect_png(self.root / "stop_ws" / "late.png")
            with bridge._queue_cond:
                bridge._dispatcher_stop = True
            code, resp = _http_json(
                base, "/local/tasks/analyze", method="POST", token=tok, payload={"source_path": str(src)}
            )
            self.assertEqual(code, 503, msg=resp)
            self.assertEqual(len(bridge._jobs), 0)
            self.assertEqual(bridge._ai_queue.counts(), (0, 0))
            self.assertEqual(bridge._sw_queue.counts(), (0, 0))
        finally:
            bridge.stop()

    def test_per_stage_script_and_qa_model_routing_and_persistence(self) -> None:
        from bp2sw.studio_bridge import load_studio_config, save_studio_config_atomic

        expected_qa_default = str(AppConfig.__dataclass_fields__["qa_model"].default)
        self.assertNotEqual(expected_qa_default, AUTO_MODEL_SENTINEL)

        # Backwards-compat: old JSON without script_model / qa_model loads defaults.
        cfg_file = self.root / "stage_models_cfg.json"
        cfg_file.write_text(json.dumps({"model": "auto"}), encoding="utf-8")
        loaded_old = load_studio_config(cfg_file)
        self.assertEqual(loaded_old.script_model, "")
        self.assertEqual(loaded_old.qa_model, "")

        # Direct save/load persistence with normalization.
        saved_cfg = loaded_old.apply_updates(
            {
                "script_model": "auto (自动挡 · 按图纸复杂度分级)",
                "qa_model": "gemini-4-carbon",
            }
        )
        self.assertEqual(saved_cfg.script_model, AUTO_MODEL_SENTINEL)
        self.assertEqual(saved_cfg.qa_model, "gemini-4-carbon")
        save_studio_config_atomic(cfg_file, saved_cfg)
        reloaded = load_studio_config(cfg_file)
        self.assertEqual(reloaded.script_model, AUTO_MODEL_SENTINEL)
        self.assertEqual(reloaded.qa_model, "gemini-4-carbon")

        # HTTP persistence + auto guard + control-char rejection.
        bridge = StudioBridgeServer(
            host="127.0.0.1",
            port=0,
            config_path=cfg_file,
            log_dir=self.root / "stage_logs",
        )
        host, port, tok = bridge.start_in_background()
        base = f"http://{host}:{port}"
        try:
            code, upd = _http_json(
                base,
                "/local/config",
                method="POST",
                token=tok,
                payload={
                    "model": "auto",
                    "script_model": "gpt-5.3-codex",
                    "qa_model": "auto",
                },
            )
            self.assertEqual(code, 200, msg=upd)
            self.assertEqual(upd["script_model"], "gpt-5.3-codex")
            self.assertEqual(upd["qa_model"], "")

            for bad_payload in (
                {"script_model": "bad\nmodel"},
                {"qa_model": "bad\x00model"},
                {"script_model": 123},
                {"qa_model": True},
            ):
                bcode, _ = _http_json(
                    base, "/local/config", method="POST", token=tok, payload=bad_payload
                )
                self.assertEqual(bcode, 400, msg=f"Expected 400 for {bad_payload}")
        finally:
            bridge.stop()

        # build_app_config wiring for empty, explicit, and raw "auto" qa_model bypass.
        app_empty = build_app_config(
            StudioConfig(model="auto", script_model="", qa_model=""),
            output_dir=self.root / "out_empty",
        )
        self.assertEqual(app_empty.agy_script_model, AUTO_MODEL_SENTINEL)
        self.assertEqual(app_empty.openai_script_model, AUTO_MODEL_SENTINEL)
        self.assertEqual(app_empty.codex_script_model, AUTO_MODEL_SENTINEL)
        self.assertEqual(app_empty.qa_model, expected_qa_default)
        self.assertEqual(app_empty.openai_qa_model, expected_qa_default)
        self.assertEqual(app_empty.codex_qa_model, expected_qa_default)

        app_explicit = build_app_config(
            StudioConfig(
                model="auto",
                script_model="gpt-5.3-codex",
                qa_model="gemini-4-carbon",
            ),
            output_dir=self.root / "out_exp",
        )
        self.assertEqual(app_explicit.agy_model, AUTO_MODEL_SENTINEL)
        self.assertEqual(app_explicit.agy_script_model, "gpt-5.3-codex")
        self.assertEqual(app_explicit.openai_script_model, "gpt-5.3-codex")
        self.assertEqual(app_explicit.codex_script_model, "gpt-5.3-codex")
        self.assertEqual(app_explicit.qa_model, "gemini-4-carbon")
        self.assertEqual(app_explicit.openai_qa_model, "gemini-4-carbon")
        self.assertEqual(app_explicit.codex_qa_model, "gemini-4-carbon")

        # Direct StudioConfig construction bypassing apply_updates still never emits "auto" for QA.
        app_raw_auto_qa = build_app_config(
            StudioConfig(model="auto", script_model="auto", qa_model="auto"),
            output_dir=self.root / "out_raw_auto",
        )
        self.assertEqual(app_raw_auto_qa.qa_model, expected_qa_default)
        self.assertEqual(app_raw_auto_qa.openai_qa_model, expected_qa_default)
        self.assertEqual(app_raw_auto_qa.codex_qa_model, expected_qa_default)
        self.assertNotEqual(app_raw_auto_qa.qa_model, AUTO_MODEL_SENTINEL)

        # When cfg.model is explicit and qa_model is "auto", fall back to cfg.model (non-auto).
        app_model_fallback = build_app_config(
            StudioConfig(model="gemini-4-neon", script_model="", qa_model="AUTO"),
            output_dir=self.root / "out_fallback",
        )
        self.assertEqual(app_model_fallback.agy_script_model, "gemini-4-neon")
        self.assertEqual(app_model_fallback.qa_model, "gemini-4-neon")
        self.assertEqual(app_model_fallback.openai_qa_model, "gemini-4-neon")
        self.assertEqual(app_model_fallback.codex_qa_model, "gemini-4-neon")


if __name__ == "__main__":
    unittest.main()
