"""Tests for Phase 1: decoupled sw_server, Remote API v1.1, STL preview, DWG ingest, and sidecar contract."""

from __future__ import annotations

import ast
import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from bp2sw.config import AppConfig
from bp2sw.schemas import BlueprintSpec, HoleSpec, PlateSpec
from bp2sw.sw_engine import BuildOutput, SolidWorksEngine
from bp2sw.sw_remote import RemoteSWClient, RemoteSWModelingServer

REPO_ROOT = Path(__file__).resolve().parent.parent

EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000026FF"
    "\U00002700-\U000027BF"
    "\U0000FE0F"
    "]"
)


def _make_plate_spec(dno: str = "P-001", name: str = "底板") -> BlueprintSpec:
    return BlueprintSpec(
        drawing_number=dno,
        part_name=name,
        category="plate_with_holes",
        material="Q235",
        plate=PlateSpec(
            length_mm=120.0,
            width_mm=80.0,
            thickness_mm=10.0,
            holes=[HoleSpec(x_mm=60.0, y_mm=40.0, diameter_mm=12.0, through_all=True)],
        ),
    )


def _http_raw(
    url: str,
    *,
    method: str = "GET",
    token: str = "",
    body: bytes | None = None,
    content_type: str | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return int(resp.status), json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"error": raw}
        return int(exc.code), payload


class _FakeSTLEngine:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.connected = False

    def connect(self) -> tuple[bool, str]:
        self.connected = True
        return True, "FakeSW connected"

    def shutdown(self) -> None:
        self.connected = False

    def build_part_and_drawing(
        self,
        spec: BlueprintSpec,
        custom_script: str = "",
        source_dxf_path: str = "",
        log_cb=None,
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
        part_p.write_bytes(b"SLDPRT-DATA")
        prev_3d = prev_dir / f"{base}_3d.png"
        prev_3d.write_bytes(b"\x89PNG-3D")
        stl_p = ""
        if self.cfg.export_stl_preview:
            stl_file = prev_dir / f"{base}_preview.stl"
            stl_file.write_bytes(b"solid test\nendsolid test\n")
            stl_p = str(stl_file)
        if log_cb:
            log_cb("stl build complete")
        return BuildOutput(
            part_path=str(part_p),
            drawing_path="",
            pdf_path="",
            preview_3d_path=str(prev_3d),
            preview_drw_path="",
            stl_preview_path=stl_p,
            calculated_mass_kg=1.25,
            features=["Boss1"],
            log_lines=["ok"],
        )


class TestStandaloneSWServer(unittest.TestCase):
    def test_sw_server_zero_qt_zero_mfg_quote_imports(self) -> None:
        code = (
            "import sys, sw_server; "
            "assert sw_server.SERVER_PROTOCOL_VERSION == '1.1'; "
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

    def test_sw_server_cli_help(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "sw_server", "--help"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("--host", proc.stdout)
        self.assertIn("--port", proc.stdout)
        self.assertIn("--headless", proc.stdout)
        self.assertIn("--parallel", proc.stdout)

    def test_abstract_relay_transport_contract(self) -> None:
        from sw_server import AbstractRelayTransport

        with self.assertRaises(TypeError):
            AbstractRelayTransport()  # type: ignore[abstract]

        for method_name in ("connect", "poll_next_job", "report_progress", "upload_result", "close"):
            self.assertTrue(callable(getattr(AbstractRelayTransport, method_name, None)))

    def test_sw_server_spec_excludes_qt_and_mfg_quote(self) -> None:
        spec_path = REPO_ROOT / "sw_server" / "packaging" / "sw_server.spec"
        self.assertTrue(spec_path.is_file())
        source = spec_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(spec_path))
        excludes: list[str] = []
        exe_name = ""
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == "excludes" and isinstance(node.value, ast.List):
                        excludes = [
                            el.value
                            for el in node.value.elts
                            if isinstance(el, ast.Constant) and isinstance(el.value, str)
                        ]
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "EXE":
                for kw in node.keywords:
                    if kw.arg == "name" and isinstance(kw.value, ast.Constant):
                        exe_name = str(kw.value.value)
        for required in ("PySide6", "shiboken6", "mfg_quote", "tkinter"):
            self.assertIn(required, excludes)
        self.assertEqual(exe_name, "SWModelingServer")

    def test_start_server_ps1_crlf_and_zero_emoji_and_readme_zero_emoji(self) -> None:
        ps1_path = REPO_ROOT / "sw_server" / "scripts" / "start_server.ps1"
        readme_path = REPO_ROOT / "sw_server" / "README.md"
        self.assertTrue(ps1_path.is_file())
        self.assertTrue(readme_path.is_file())

        raw_ps1 = ps1_path.read_bytes()
        self.assertNotIn(b"\n", raw_ps1.replace(b"\r\n", b""), "start_server.ps1 must be pure CRLF")
        self.assertIn(b"\r\n", raw_ps1)
        ps1_text = raw_ps1.decode("utf-8")
        self.assertIn("SWModelingServer.exe", ps1_text)
        self.assertIn("-m", ps1_text)
        self.assertIn("sw_server", ps1_text)
        self.assertIn("New-NetFirewallRule", ps1_text)
        self.assertIsNone(EMOJI_RE.search(ps1_text))

        readme_text = readme_path.read_text(encoding="utf-8")
        self.assertIsNone(EMOJI_RE.search(readme_text))


class TestRemoteAPIv11(unittest.TestCase):
    def test_health_v11_capabilities_and_legacy_fields(self) -> None:
        srv = RemoteSWModelingServer(
            host="127.0.0.1",
            port=0,
            token="tok-v11",
            headless=True,
            parallel=1,
            engine_factory=_FakeSTLEngine,
        )
        host, port, token = srv.start_in_background()
        try:
            health = srv.health_payload()
            for legacy_key in (
                "ok",
                "app_version",
                "sw_connected",
                "sw_message",
                "busy",
                "parallel",
                "running_job_id",
                "queued_jobs",
                "queued_count",
                "running_jobs",
                "running_count",
                "completed_jobs",
                "completed_count",
                "failed_jobs",
                "failed_count",
                "hostname",
            ):
                self.assertIn(legacy_key, health)
            self.assertEqual(health["protocol_version"], "1.1")
            self.assertEqual(health["server_mode"], "standalone")
            caps = health["capabilities"]
            self.assertTrue(caps["stl_preview"])
            self.assertEqual(caps["parallel_max"], 4)
            self.assertTrue(caps["relay_ready"])
            self.assertIsInstance(caps["dwg_ingest"], bool)

            code, data = _http_raw(f"http://{host}:{port}/api/v1/health", token=token)
            self.assertEqual(code, 200)
            self.assertEqual(data["protocol_version"], "1.1")
        finally:
            srv.stop()

    def test_list_jobs_auth_and_safe_summary(self) -> None:
        srv = RemoteSWModelingServer(
            host="127.0.0.1",
            port=0,
            token="secret-list-tok",
            headless=True,
            parallel=1,
            engine_factory=_FakeSTLEngine,
        )
        host, port, token = srv.start_in_background()
        try:
            code_unauth, _ = _http_raw(f"http://{host}:{port}/api/v1/jobs")
            self.assertEqual(code_unauth, 401)

            spec = _make_plate_spec("J-101", "支架")
            job_id = srv.submit_job({"spec": spec.model_dump(mode="json")})

            cfg = AppConfig(sw_remote_url=f"http://{host}:{port}", sw_remote_token=token)
            client = RemoteSWClient(cfg)
            jobs = client.list_jobs()
            self.assertEqual(len(jobs), 1)
            entry = jobs[0]
            self.assertEqual(entry["job_id"], job_id)
            self.assertEqual(entry["drawing_number"], "J-101")
            self.assertEqual(entry["part_name"], "支架")
            self.assertIn("status", entry)
            self.assertIn("log_count", entry)
            self.assertIn("error", entry)
            self.assertIn("error_type", entry)
            serialized = json.dumps(entry, ensure_ascii=False)
            self.assertNotIn("secret-list-tok", serialized)
            self.assertNotIn("temp_dir", entry)
            self.assertNotIn("bp2sw_rjob_", serialized)
        finally:
            srv.stop()

    def test_ingest_dwg_auth_validation_501_and_200_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dwg_src = tmp_path / "P-001.dwg"
            dwg_src.write_bytes(b"AC1032-FAKE-DWG")

            # Server without converter -> 501
            with patch("bp2sw.cad_ingest.find_accoreconsole", return_value=None):
                srv_no_acad = RemoteSWModelingServer(
                    host="127.0.0.1",
                    port=0,
                    token="dwg-tok",
                    headless=True,
                )
                host, port, token = srv_no_acad.start_in_background()
                try:
                    self.assertFalse(srv_no_acad.health_payload()["capabilities"]["dwg_ingest"])
                    url = f"http://{host}:{port}/api/v1/ingest/dwg"
                    body = json.dumps(
                        {
                            "filename": "P-001.dwg",
                            "content_b64": base64.b64encode(b"AC1032").decode("ascii"),
                        }
                    ).encode("utf-8")

                    c_unauth, _ = _http_raw(url, method="POST", body=body, content_type="application/json")
                    self.assertEqual(c_unauth, 401)

                    bad_ext = json.dumps(
                        {"filename": "P-001.dxf", "content_b64": base64.b64encode(b"x").decode("ascii")}
                    ).encode("utf-8")
                    c_ext, _ = _http_raw(url, method="POST", token=token, body=bad_ext, content_type="application/json")
                    self.assertEqual(c_ext, 400)

                    bad_path = json.dumps(
                        {"filename": "../P-001.dwg", "content_b64": base64.b64encode(b"x").decode("ascii")}
                    ).encode("utf-8")
                    c_trav, _ = _http_raw(url, method="POST", token=token, body=bad_path, content_type="application/json")
                    self.assertEqual(c_trav, 400)

                    bad_b64 = json.dumps({"filename": "P-001.dwg", "content_b64": "!!!not-b64!!!"}).encode("utf-8")
                    c_b64, _ = _http_raw(url, method="POST", token=token, body=bad_b64, content_type="application/json")
                    self.assertEqual(c_b64, 400)

                    c_501, p_501 = _http_raw(url, method="POST", token=token, body=body, content_type="application/json")
                    self.assertEqual(c_501, 501)
                    self.assertEqual(p_501.get("code"), "DWG_CONVERTER_UNAVAILABLE")
                finally:
                    srv_no_acad.stop()

            # Server with mocked dwg_ingester -> 200 & client atomic write
            def _fake_ingester(src_dwg: Path, work_dir: Path) -> SimpleNamespace:
                self.assertEqual(src_dwg.name, "P-001.dwg")
                dxf_out = work_dir / "P-001_converted.dxf"
                png_out = work_dir / "P-001_render.png"
                dxf_out.write_bytes(b"0\nSECTION\n2\nHEADER\n0\nEOF\n")
                png_out.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
                return SimpleNamespace(
                    dxf_path=str(dxf_out),
                    render_png_path=str(png_out),
                    has_splines=True,
                    spline_count=3,
                    vector_summary="3 splines",
                    title_block_attrs={"图号": "P-001"},
                )

            srv_ok = RemoteSWModelingServer(
                host="127.0.0.1",
                port=0,
                token="dwg-tok-2",
                headless=True,
                dwg_ingester=_fake_ingester,
            )
            host, port, token = srv_ok.start_in_background()
            try:
                self.assertTrue(srv_ok.health_payload()["capabilities"]["dwg_ingest"])
                cfg = AppConfig(sw_remote_url=f"http://{host}:{port}", sw_remote_token=token)
                client = RemoteSWClient(cfg)
                cache_dir = tmp_path / "cache"
                res = client.ingest_dwg(dwg_src, cache_dir)
                self.assertEqual(res.source_kind, "dwg")
                self.assertTrue(res.has_splines)
                self.assertEqual(res.spline_count, 3)
                self.assertEqual(res.vector_summary, "3 splines")
                self.assertEqual(res.title_block_attrs, {"图号": "P-001"})
                self.assertTrue(Path(res.dxf_path).is_file())
                self.assertEqual(Path(res.dxf_path).parent.resolve(), cache_dir.resolve())
                self.assertTrue(Path(res.render_png_path).is_file())
                self.assertEqual(Path(res.render_png_path).parent.resolve(), cache_dir.resolve())
            finally:
                srv_ok.stop()

    def test_stl_preview_remote_roundtrip_and_non_fatal_engine_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            srv = RemoteSWModelingServer(
                host="127.0.0.1",
                port=0,
                token="stl-tok",
                headless=True,
                engine_factory=_FakeSTLEngine,
            )
            host, port, token = srv.start_in_background()
            try:
                cfg = AppConfig(
                    output_dir=str(tmp_path / "out"),
                    sw_remote_url=f"http://{host}:{port}",
                    sw_remote_token=token,
                    export_sldprt=True,
                    export_slddrw=False,
                    export_pdf=False,
                    export_stl_preview=True,
                )
                client = RemoteSWClient(cfg, poll_interval=0.02)
                out = client.build_part_and_drawing(cfg, _make_plate_spec("STL-01", "盖板"))
                self.assertTrue(out.stl_preview_path)
                self.assertTrue(Path(out.stl_preview_path).is_file())
                self.assertTrue(out.stl_preview_path.endswith("_preview.stl"))
                self.assertIn(b"solid test", Path(out.stl_preview_path).read_bytes())
            finally:
                srv.stop()

            # Verify non-fatal STL export failure inside SolidWorksEngine
            eng_cfg = AppConfig(
                output_dir=str(tmp_path / "eng_out"),
                export_sldprt=True,
                export_slddrw=False,
                export_pdf=False,
                export_step=False,
                export_stl_preview=True,
                sw_headless_mode=True,
                sw_export_previews_in_headless=False,
            )
            eng = SolidWorksEngine(eng_cfg, manage_com=False)
            fake_doc = MagicMock()
            fake_doc.GetTitle.return_value = "Part1"
            fake_doc.FirstFeature = None
            fake_doc.GetPartBox.return_value = (0, 0, 0, 0.1, 0.06, 0.01)
            fake_mp = MagicMock()
            fake_mp.Mass = 2.0
            fake_doc.Extension.CreateMassProperty2 = fake_mp
            fake_sw = MagicMock()
            fake_sw.NewDocument.return_value = fake_doc
            eng.sw = fake_sw

            def _fake_save(doc, path, logs=None, **kwargs):
                if str(path).lower().endswith(".stl"):
                    raise RuntimeError("STL translator missing")
                Path(path).parent.mkdir(parents=True, exist_ok=True)
                Path(path).write_bytes(b"SLDPRT")
                return True

            with (
                patch.object(eng, "_resolve_template", return_value="fake.prtdot"),
                patch.object(eng, "_build_plate"),
                patch.object(eng, "_apply_material"),
                patch.object(eng, "_resolve_model_view_names", return_value={"iso": "*Isometric"}),
                patch.object(eng, "_hide_reference_planes"),
                patch.object(eng, "_hide_sketches"),
                patch.object(eng, "_count_unconsumed_sketches", return_value=0),
                patch.object(eng, "_export_preview_png", return_value=""),
                patch.object(eng, "_save_doc_silent", side_effect=_fake_save),
                patch.object(eng, "_safe_close_doc"),
                patch("bp2sw.sw_engine.win32com", SimpleNamespace(client=SimpleNamespace(VARIANT=lambda *a: None))),
                patch("bp2sw.sw_engine.pythoncom", SimpleNamespace(VT_BYREF=1, VT_I4=2)),
            ):
                eng_out = eng.build_part_and_drawing(_make_plate_spec("STL-02", "块"))
            self.assertEqual(eng_out.stl_preview_path, "")
            self.assertTrue(Path(eng_out.part_path).is_file())
            self.assertTrue(any("STL" in ln for ln in eng_out.log_lines))


class TestSidecarAndIngestor(unittest.TestCase):
    def test_per_file_folder_layout_and_collision_guards(self) -> None:
        from bp2sw.sidecar import (
            SIDECAR_SUFFIX,
            SidecarArtifacts,
            SidecarDocument,
            SidecarModelingInfo,
            SidecarQAInfo,
            SidecarSourceInfo,
            compute_file_sha256,
            find_sidecar_for_source,
            read_sidecar,
            resolve_output_layout_paths,
            write_sidecar_atomic,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dwg_src = root / "P-001.dwg"
            pdf_src = root / "P-001.pdf"
            dwg_src.write_bytes(b"DWG-1")
            pdf_src.write_bytes(b"PDF-1")

            t_dwg = resolve_output_layout_paths(dwg_src, "per_file_folder")
            self.assertEqual(t_dwg.out_dir, root / "P-001")
            self.assertEqual(t_dwg.sidecar_path, root / "P-001" / f"P-001{SIDECAR_SUFFIX}")
            self.assertEqual(t_dwg.preview_dir, root / "P-001" / ".preview")

            doc_dwg = SidecarDocument(
                output_layout="per_file_folder",
                source=SidecarSourceInfo(
                    filename="P-001.dwg",
                    rel_path_from_sidecar="../P-001.dwg",
                    sha256=compute_file_sha256(dwg_src),
                ),
                modeling=SidecarModelingInfo(
                    status="completed",
                    calculated_mass_kg=3.45,
                    artifacts=SidecarArtifacts(part="P-001.SLDPRT", pdf="P-001.pdf"),
                ),
                qa=SidecarQAInfo(status="pass", score=92),
            )
            write_sidecar_atomic(t_dwg.sidecar_path, doc_dwg)
            self.assertEqual(find_sidecar_for_source(dwg_src), t_dwg.sidecar_path)
            loaded = read_sidecar(t_dwg.sidecar_path)
            self.assertEqual(loaded.source.filename, "P-001.dwg")
            self.assertEqual(loaded.modeling.calculated_mass_kg, 3.45)

            # Same-stem PDF collides with existing P-001/ owned by P-001.dwg -> P-001_pdf/
            t_pdf = resolve_output_layout_paths(pdf_src, "per_file_folder")
            self.assertEqual(t_pdf.out_dir, root / "P-001_pdf")

            # Extensionless file -> never collides with itself
            extless = root / "README"
            extless.write_bytes(b"NOEXT")
            t_extless = resolve_output_layout_paths(extless, "per_file_folder")
            self.assertNotEqual(t_extless.out_dir, extless)
            self.assertEqual(t_extless.out_dir, root / "README_file")

            # Unrelated non-empty folder -> fallback
            other_src = root / "A-100.dxf"
            other_src.write_bytes(b"DXF")
            unrelated_dir = root / "A-100"
            unrelated_dir.mkdir()
            (unrelated_dir / "keep.txt").write_text("unrelated", encoding="utf-8")
            t_other = resolve_output_layout_paths(other_src, "per_file_folder")
            self.assertEqual(t_other.out_dir, root / "A-100_dxf")

    def test_flat_alongside_anti_overwrite_and_preview_collision_safety(self) -> None:
        from bp2sw.sidecar import resolve_output_layout_paths

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdf_src = root / "P-001.pdf"
            dwg_src = root / "P-001.dwg"
            pdf_src.write_bytes(b"ORIG-PDF")
            dwg_src.write_bytes(b"ORIG-DWG")

            t_pdf = resolve_output_layout_paths(pdf_src, "flat_alongside")
            t_dwg = resolve_output_layout_paths(dwg_src, "flat_alongside")

            self.assertEqual(t_pdf.out_dir, root)
            self.assertEqual(t_pdf.pdf_path.name, "P-001_SW.pdf")
            self.assertEqual(t_dwg.dwg_path.name, "P-001_SW.dwg")
            self.assertNotEqual(t_pdf.stl_preview_path.name, t_dwg.stl_preview_path.name)
            self.assertEqual(t_pdf.preview_dir, root / ".preview")
            self.assertIn("P-001.pdf", t_pdf.preview_3d_path.name)
            self.assertIn("P-001.dwg", t_dwg.preview_3d_path.name)

    def test_verify_sidecar_freshness_and_traversal_guard(self) -> None:
        from bp2sw.sidecar import (
            SidecarArtifacts,
            SidecarDocument,
            SidecarModelingInfo,
            SidecarQAInfo,
            SidecarSourceInfo,
            compute_file_sha256,
            verify_sidecar_freshness,
            write_sidecar_atomic,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "P-001.dxf"
            src.write_bytes(b"V1")
            sc_path = root / "P-001" / "P-001.bp2sw.json"
            doc = SidecarDocument(
                output_layout="per_file_folder",
                source=SidecarSourceInfo(
                    filename="P-001.dxf",
                    rel_path_from_sidecar="../P-001.dxf",
                    sha256=compute_file_sha256(src),
                ),
                modeling=SidecarModelingInfo(status="completed", artifacts=SidecarArtifacts()),
                qa=SidecarQAInfo(),
            )
            write_sidecar_atomic(sc_path, doc)
            self.assertEqual(verify_sidecar_freshness(sc_path), "fresh")

            src.write_bytes(b"V2-MODIFIED")
            self.assertEqual(verify_sidecar_freshness(sc_path), "stale_source_modified")

            src.unlink()
            self.assertEqual(verify_sidecar_freshness(sc_path), "missing_source")

            # Traversal attack rejected
            bad_doc = doc.model_copy(
                update={
                    "source": doc.source.model_copy(update={"rel_path_from_sidecar": "../../outside.dxf"})
                }
            )
            write_sidecar_atomic(sc_path, bad_doc)
            with self.assertRaises(ValueError):
                verify_sidecar_freshness(sc_path)

            # flat_alongside forbids even single parent hop
            flat_doc = doc.model_copy(
                update={
                    "output_layout": "flat_alongside",
                    "source": doc.source.model_copy(update={"rel_path_from_sidecar": "../P-001.dxf"}),
                }
            )
            write_sidecar_atomic(sc_path, flat_doc)
            with self.assertRaises(ValueError):
                verify_sidecar_freshness(sc_path)

    def test_scan_blueprints_skips_generated_deliverables(self) -> None:
        from bp2sw.sidecar import (
            SidecarArtifacts,
            SidecarDocument,
            SidecarModelingInfo,
            SidecarQAInfo,
            SidecarSourceInfo,
            compute_file_sha256,
            resolve_output_layout_paths,
            scan_blueprints_with_sidecars,
            write_sidecar_atomic,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "P-001.dxf"
            src.write_bytes(b"SRC-DXF")
            t = resolve_output_layout_paths(src, "per_file_folder")
            t.out_dir.mkdir(parents=True)
            t.preview_dir.mkdir(parents=True)
            t.pdf_path.write_bytes(b"GEN-PDF")
            t.dwg_path.write_bytes(b"GEN-DWG")
            t.upright_image_path.write_bytes(b"PNG")
            doc = SidecarDocument(
                output_layout="per_file_folder",
                source=SidecarSourceInfo(
                    filename="P-001.dxf",
                    rel_path_from_sidecar="../P-001.dxf",
                    sha256=compute_file_sha256(src),
                ),
                modeling=SidecarModelingInfo(
                    status="completed",
                    artifacts=SidecarArtifacts(
                        pdf="P-001.pdf",
                        dwg="P-001.dwg",
                        upright_image=".preview/P-001_upright.png",
                    ),
                ),
                qa=SidecarQAInfo(),
            )
            write_sidecar_atomic(t.sidecar_path, doc)

            # Also add a flat_alongside source with _SW.pdf anti-overwrite output
            src2 = root / "P-002.pdf"
            src2.write_bytes(b"ORIG-PDF")
            t2 = resolve_output_layout_paths(src2, "flat_alongside")
            t2.pdf_path.write_bytes(b"GEN-SW-PDF")

            entries = scan_blueprints_with_sidecars(root, recursive=True)
            found_names = [e.source_path.name for e in entries]
            self.assertEqual(found_names, ["P-001.dxf", "P-002.pdf"])
            self.assertEqual(entries[0].freshness, "fresh")
            self.assertEqual(entries[0].sidecar_path, t.sidecar_path)

    def test_mfg_quote_ingestor_loads_sidecars_decoupled(self) -> None:
        code = (
            "import sys; from mfg_quote import ingestor; "
            "bad = [m for m in sys.modules if m.startswith('bp2sw')]; "
            "assert not bad, f'mfg_quote imported bp2sw: {bad}'"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)

        from bp2sw.sidecar import (
            SidecarArtifacts,
            SidecarDocument,
            SidecarModelingInfo,
            SidecarQAInfo,
            SidecarSourceInfo,
            compute_file_sha256,
            write_sidecar_atomic,
        )
        from mfg_quote.ingestor import load_parts_from_sidecar_dir

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. per_file_folder valid part with SW 3D mass > 0 overriding spec weight
            src1 = root / "P-100.dxf"
            src1.write_bytes(b"SRC1")
            sc1_dir = root / "P-100"
            (sc1_dir / ".preview").mkdir(parents=True)
            img1 = sc1_dir / ".preview" / "P-100_upright.png"
            img1.write_bytes(b"PNG1")
            write_sidecar_atomic(
                sc1_dir / "P-100.bp2sw.json",
                SidecarDocument(
                    output_layout="per_file_folder",
                    source=SidecarSourceInfo(
                        filename="P-100.dxf",
                        rel_path_from_sidecar="../P-100.dxf",
                        sha256=compute_file_sha256(src1),
                    ),
                    spec={
                        "drawing_number": "P-100",
                        "part_name": "安装板",
                        "category": "plate_with_holes",
                        "material": "Q235",
                        "blueprint_weight_kg": 9.9,
                        "plate": {"length_mm": 200, "width_mm": 100, "thickness_mm": 10, "holes": []},
                    },
                    modeling=SidecarModelingInfo(
                        status="completed",
                        calculated_mass_kg=1.57,
                        artifacts=SidecarArtifacts(part="P-100.SLDPRT", upright_image=".preview/P-100_upright.png"),
                    ),
                    qa=SidecarQAInfo(status="pass", score=95),
                ),
            )

            # 2. flat_alongside stale source + fallback to spec weight + traversal attempt in image
            src2 = root / "P-200.png"
            src2.write_bytes(b"ORIGINAL")
            stale_hash = hashlib.sha256(b"OLD-BYTES").hexdigest()
            write_sidecar_atomic(
                root / "P-200.png.bp2sw.json",
                SidecarDocument(
                    output_layout="flat_alongside",
                    source=SidecarSourceInfo(
                        filename="P-200.png",
                        rel_path_from_sidecar="P-200.png",
                        sha256=stale_hash,
                    ),
                    spec={
                        "drawing_number": "P-200",
                        "part_name": "垫片",
                        "category": "plate_with_holes",
                        "material": "45#",
                        "blueprint_weight_kg": 0.42,
                        "plate": {"length_mm": 50, "width_mm": 50, "thickness_mm": 5, "holes": []},
                    },
                    modeling=SidecarModelingInfo(
                        status="pending",
                        calculated_mass_kg=0.0,
                        artifacts=SidecarArtifacts(upright_image="../../etc/passwd"),
                    ),
                    qa=SidecarQAInfo(),
                ),
            )

            # 3. non-part skipped
            src3 = root / "BOM.pdf"
            src3.write_bytes(b"BOM")
            write_sidecar_atomic(
                root / "BOM.pdf.bp2sw.json",
                SidecarDocument(
                    output_layout="flat_alongside",
                    source=SidecarSourceInfo(
                        filename="BOM.pdf",
                        rel_path_from_sidecar="BOM.pdf",
                        sha256=compute_file_sha256(src3),
                        is_non_part=True,
                    ),
                    modeling=SidecarModelingInfo(artifacts=SidecarArtifacts()),
                    qa=SidecarQAInfo(),
                ),
            )

            # 4. traversal in both source and upright_image blocked completely
            write_sidecar_atomic(
                root / "P-300.png.bp2sw.json",
                SidecarDocument(
                    output_layout="flat_alongside",
                    source=SidecarSourceInfo(
                        filename="P-300.png",
                        rel_path_from_sidecar="../../outside.png",
                        sha256=stale_hash,
                    ),
                    spec={
                        "drawing_number": "P-300",
                        "part_name": "越界测试",
                        "category": "plate_with_holes",
                        "material": "Q235",
                        "plate": {"length_mm": 10, "width_mm": 10, "thickness_mm": 2, "holes": []},
                    },
                    modeling=SidecarModelingInfo(
                        artifacts=SidecarArtifacts(upright_image="../../etc/passwd"),
                    ),
                    qa=SidecarQAInfo(),
                ),
            )

            parts = load_parts_from_sidecar_dir(root)
            self.assertEqual([p.drawing_no for p in parts], ["P-100", "P-200", "P-300"])

            p1 = parts[0]
            self.assertEqual(p1.verified_weight_kg, 1.57)
            self.assertEqual(p1.weight_source, "SW 3D实测质量")
            self.assertEqual(p1.part_type, "plate")
            self.assertTrue(p1.has_3d_model)
            self.assertEqual(Path(p1.upright_image).resolve(), img1.resolve())

            p2 = parts[1]
            self.assertEqual(p2.verified_weight_kg, 0.42)
            self.assertEqual(p2.weight_source, "图纸标题栏单重")
            self.assertNotIn("etc/passwd", str(p2.upright_image or ""))
            self.assertIn("越界", p2.verification_notes)
            self.assertIn("修改", p2.verification_notes)

            p3 = parts[2]
            self.assertIsNone(p3.upright_image)
            self.assertIsNone(p3.blueprint_path)
            self.assertIn("越界", p3.verification_notes)

    def test_scan_blueprints_blocks_top_level_escape_and_symlinked_sidecar(self) -> None:
        from bp2sw.sidecar import (
            SidecarArtifacts,
            SidecarDocument,
            SidecarModelingInfo,
            SidecarQAInfo,
            SidecarSourceInfo,
            compute_file_sha256,
            scan_blueprints_with_sidecars,
            write_sidecar_atomic,
        )

        with tempfile.TemporaryDirectory() as tmp:
            outer = Path(tmp)
            secret = outer / "secret.dxf"
            secret.write_bytes(b"SECRET")
            root = outer / "workspace"
            root.mkdir()
            valid = root / "P-OK.dxf"
            valid.write_bytes(b"VALID")

            # (a) Top-level sidecar attempting per_file_folder ../secret.dxf escape
            evil_sc = root / "evil.bp2sw.json"
            write_sidecar_atomic(
                evil_sc,
                SidecarDocument(
                    output_layout="per_file_folder",
                    source=SidecarSourceInfo(
                        filename="secret.dxf",
                        rel_path_from_sidecar="../secret.dxf",
                        sha256=compute_file_sha256(secret),
                    ),
                    modeling=SidecarModelingInfo(
                        artifacts=SidecarArtifacts(pdf="P-OK.dxf"),
                    ),
                    qa=SidecarQAInfo(),
                ),
            )

            # (b) Symlinked sidecar pointing outside root
            outside_sc = outer / "outside.bp2sw.json"
            write_sidecar_atomic(
                outside_sc,
                SidecarDocument(
                    output_layout="flat_alongside",
                    source=SidecarSourceInfo(
                        filename="P-OK.dxf",
                        rel_path_from_sidecar="P-OK.dxf",
                        sha256=compute_file_sha256(valid),
                    ),
                    modeling=SidecarModelingInfo(
                        artifacts=SidecarArtifacts(pdf="P-OK.dxf"),
                    ),
                    qa=SidecarQAInfo(),
                ),
            )
            sym_sc = root / "linked.bp2sw.json"
            sym_sc.symlink_to(outside_sc)

            with patch("bp2sw.sidecar.compute_file_sha256", wraps=compute_file_sha256) as spy_hash:
                entries = scan_blueprints_with_sidecars(root, recursive=True)

            self.assertEqual([e.source_path.name for e in entries], ["P-OK.dxf"])
            self.assertIsNone(entries[0].sidecar_path)
            hashed_paths = [Path(call.args[0]).resolve() for call in spy_hash.call_args_list]
            self.assertNotIn(secret.resolve(), hashed_paths)

    def test_ingestor_blocks_symlinked_sidecar_and_handles_malformed_fields(self) -> None:
        from bp2sw.sidecar import (
            SidecarArtifacts,
            SidecarDocument,
            SidecarModelingInfo,
            SidecarQAInfo,
            SidecarSourceInfo,
            compute_file_sha256,
            write_sidecar_atomic,
        )
        from mfg_quote.ingestor import load_parts_from_sidecar_dir

        with tempfile.TemporaryDirectory() as tmp:
            outer = Path(tmp)
            root = outer / "workspace"
            root.mkdir()

            # External sidecar symlinked into root
            outside_sc = outer / "secret.bp2sw.json"
            outside_sc.write_text(
                json.dumps(
                    {
                        "schema_version": "bp2sw.sidecar.v1",
                        "output_layout": "flat_alongside",
                        "source": {
                            "filename": "SECRET.dxf",
                            "rel_path_from_sidecar": "SECRET.dxf",
                            "sha256": "0" * 64,
                        },
                        "spec": {
                            "drawing_number": "SECRET-01",
                            "part_name": "泄露件",
                            "category": "plate_with_holes",
                            "material": "Q235",
                            "plate": {"length_mm": 10, "width_mm": 10, "thickness_mm": 2, "holes": []},
                        },
                    }
                ),
                encoding="utf-8",
            )
            (root / "secret.bp2sw.json").symlink_to(outside_sc)

            # Malformed title_block_attrs ("oops") and technical_notes ("abc")
            src_bad = root / "BAD-01.dxf"
            src_bad.write_bytes(b"BAD")
            (root / "bad.bp2sw.json").write_text(
                json.dumps(
                    {
                        "schema_version": "bp2sw.sidecar.v1",
                        "output_layout": "flat_alongside",
                        "source": {
                            "filename": "BAD-01.dxf",
                            "rel_path_from_sidecar": "BAD-01.dxf",
                            "sha256": compute_file_sha256(src_bad),
                            "title_block_attrs": "oops",
                        },
                        "spec": {
                            "part_name": "异常字段件",
                            "category": "plate_with_holes",
                            "material": "Q235",
                            "technical_notes": "abc",
                            "plate": {"length_mm": 20, "width_mm": 20, "thickness_mm": 3, "holes": []},
                        },
                    }
                ),
                encoding="utf-8",
            )

            # Valid sibling
            src_ok = root / "OK-01.dxf"
            src_ok.write_bytes(b"OK")
            write_sidecar_atomic(
                root / "OK-01.bp2sw.json",
                SidecarDocument(
                    output_layout="flat_alongside",
                    source=SidecarSourceInfo(
                        filename="OK-01.dxf",
                        rel_path_from_sidecar="OK-01.dxf",
                        sha256=compute_file_sha256(src_ok),
                    ),
                    spec={
                        "drawing_number": "OK-01",
                        "part_name": "正常件",
                        "category": "plate_with_holes",
                        "material": "Q235",
                        "technical_notes": ["去毛刺"],
                        "plate": {"length_mm": 30, "width_mm": 20, "thickness_mm": 4, "holes": []},
                    },
                    modeling=SidecarModelingInfo(artifacts=SidecarArtifacts()),
                    qa=SidecarQAInfo(),
                ),
            )

            for rec in (False, True):
                parts = load_parts_from_sidecar_dir(root, recursive=rec)
                by_dno = {p.drawing_no: p for p in parts}
                self.assertNotIn("SECRET-01", by_dno)
                self.assertIn("OK-01", by_dno)
                self.assertIn("BAD-01", by_dno)
                self.assertEqual(by_dno["BAD-01"].tech_notes, [])
                self.assertEqual(by_dno["OK-01"].tech_notes, ["去毛刺"])

    def test_ingest_dwg_rejects_bad_dxf_ext_symlink_target_and_oversized_before_read(self) -> None:
        from bp2sw.sw_remote import MAX_REQUEST_BYTES

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dwg_src = tmp_path / "P-001.dwg"
            dwg_src.write_bytes(b"AC1032-FAKE")

            # 1. Oversized file rejected via stat().st_size BEFORE calling read_bytes()
            cfg_dummy = AppConfig(sw_remote_url="http://127.0.0.1:1", sw_remote_token="tok")
            client_dummy = RemoteSWClient(cfg_dummy)
            fake_stat = SimpleNamespace(st_size=MAX_REQUEST_BYTES)
            with (
                patch.object(Path, "is_file", return_value=True),
                patch.object(Path, "stat", return_value=fake_stat),
                patch.object(Path, "read_bytes", side_effect=AssertionError("read_bytes must not be called")),
            ):
                with self.assertRaises(ValueError):
                    client_dummy.ingest_dwg(dwg_src, tmp_path / "cache_big")

            # 2. Server rejects non-.dxf dxf_name with HTTP 400
            def _bad_ext_ingester(src_dwg: Path, work_dir: Path) -> SimpleNamespace:
                evil_out = work_dir / "payload.bat"
                evil_out.write_bytes(b"@echo evil")
                return SimpleNamespace(dxf_path=str(evil_out), render_png_path="")

            srv_bad = RemoteSWModelingServer(
                host="127.0.0.1",
                port=0,
                token="bad-ext-tok",
                headless=True,
                dwg_ingester=_bad_ext_ingester,
            )
            host, port, token = srv_bad.start_in_background()
            try:
                url = f"http://{host}:{port}/api/v1/ingest/dwg"
                body = json.dumps(
                    {
                        "filename": "P-001.dwg",
                        "content_b64": base64.b64encode(b"AC1032").decode("ascii"),
                    }
                ).encode("utf-8")
                code, _ = _http_raw(url, method="POST", token=token, body=body, content_type="application/json")
                self.assertEqual(code, 400)
            finally:
                srv_bad.stop()

            # 3. Client rejects non-.dxf dxf_name and symlink destination in cache_dir
            cache_dir = tmp_path / "cache_sym"
            cache_dir.mkdir()
            victim = tmp_path / "victim.dxf"
            victim.write_bytes(b"KEEP-ME")
            (cache_dir / "out.dxf").symlink_to(victim)

            with patch.object(
                client_dummy,
                "_request_json",
                return_value=(
                    200,
                    {
                        "ok": True,
                        "dxf_name": "evil.exe",
                        "dxf_b64": base64.b64encode(b"MZ").decode("ascii"),
                        "render_png_b64": "",
                    },
                ),
            ):
                with self.assertRaises(ValueError):
                    client_dummy.ingest_dwg(dwg_src, cache_dir)

            with patch.object(
                client_dummy,
                "_request_json",
                return_value=(
                    200,
                    {
                        "ok": True,
                        "dxf_name": "out.dxf",
                        "dxf_b64": base64.b64encode(b"OVERWRITE").decode("ascii"),
                        "render_png_b64": "",
                    },
                ),
            ):
                with self.assertRaises(ValueError):
                    client_dummy.ingest_dwg(dwg_src, cache_dir)
            self.assertEqual(victim.read_bytes(), b"KEEP-ME")


if __name__ == "__main__":
    unittest.main()
