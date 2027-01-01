"""Unit and integration tests for bp2sw.studio_bridge (zero Qt, loopback-only)."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from PIL import Image

from bp2sw.config import AppConfig
from bp2sw.schemas import BlueprintSpec, HoleSpec, PlateSpec, QAIssue, QAReport
from bp2sw.sidecar import read_sidecar
from bp2sw.studio_bridge import StudioBridgeServer
from bp2sw.sw_engine import BuildOutput
from bp2sw.sw_remote import RemoteSWModelingServer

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
            timeout=10,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("loopback", proc.stderr.lower())

    def test_auth_required_on_all_endpoints(self) -> None:
        for method, path, payload in (
            ("GET", "/local/health", None),
            ("GET", "/local/config", None),
            ("POST", "/local/config", {"output_layout": "per_file_folder"}),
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
        self.assertEqual(cfg["output_layout"], "per_file_folder")

        code, updated = _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={
                "output_layout": "flat_alongside",
                "sw_remote_timeout_sec": 99999,
                "gemini_api_key": "gk-test-key",
                "export_dwg": True,
                "auto_qa_after_sw": True,
            },
        )
        self.assertEqual(code, 200)
        self.assertEqual(updated["output_layout"], "flat_alongside")
        self.assertEqual(updated["sw_remote_timeout_sec"], 3600)
        self.assertEqual(updated["gemini_api_key"], "gk-test-key")
        self.assertTrue(updated["export_dwg"])
        self.assertTrue(updated["auto_qa_after_sw"])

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

        sc = read_sidecar(Path(task["sidecar_path"]))
        self.assertEqual(sc.source.rotation_deg, 90)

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

    def test_e2e_analyze_build_qa_per_file_folder(self) -> None:
        sw_url = self._start_sw_server(token="e2e-tok")
        _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={
                "sw_remote_url": sw_url,
                "sw_remote_token": "e2e-tok",
                "output_layout": "per_file_folder",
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
        self.assertEqual(btask["output_layout"], "per_file_folder")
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

        sc = read_sidecar(Path(btask["sidecar_path"]))
        self.assertEqual(sc.modeling.calculated_mass_kg, 0.39)
        self.assertTrue(sc.modeling.artifacts.stl_preview.startswith(".preview/"))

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

    def test_flat_alongside_pdf_anti_overwrite_sw_guard(self) -> None:
        sw_url = self._start_sw_server(token="flat-tok")
        _http_json(
            self.base_url,
            "/local/config",
            method="POST",
            token=self.token,
            payload={
                "sw_remote_url": sw_url,
                "sw_remote_token": "flat-tok",
                "output_layout": "flat_alongside",
                "export_sldprt": True,
                "export_step": True,
                "export_slddrw": True,
                "export_pdf": True,
                "auto_qa_after_sw": True,
            },
        )
        src_pdf = _make_minimal_pdf(self.root / "flat_ws" / "drawing1.pdf", marker=b"ORIG-SOURCE-BYTES")
        orig_bytes = src_pdf.read_bytes()

        # Pre-seed spec directly (skips PDF rasterizer dependency for analyze).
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

        # Build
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

        # Original PDF source MUST be untouched; generated PDF uses _SW suffix.
        self.assertEqual(src_pdf.read_bytes(), orig_bytes)
        gen_pdf = Path(btask["pdf_path"])
        self.assertEqual(gen_pdf.name, "drawing1_SW.pdf")
        self.assertIn(b"GENERATED-SW-PDF", gen_pdf.read_bytes())
        self.assertIn(".preview", Path(btask["stl_preview_path"]).parts)
        self.assertTrue(Path(btask["sidecar_path"]).name.endswith(".bp2sw.json"))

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
        for rel in ("bp2sw/studio_bridge.py", "tests/test_studio_bridge.py"):
            content = (REPO_ROOT / rel).read_text(encoding="utf-8")
            match = EMOJI_RE.search(content)
            if match is not None:
                self.fail(f"Found emoji {match.group(0)!r} in {rel}")


if __name__ == "__main__":
    unittest.main()
