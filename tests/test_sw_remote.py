"""Tests for Phase B3: 4-Stage & Remote SolidWorks Modeling Machine Decoupling."""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from PySide6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox

import bp2sw.config as cfg_mod
import bp2sw.platform_utils as platform_utils
import bp2sw.workers as workers_mod
from bp2sw.config import SW_EXECUTION_MODES, AppConfig
from bp2sw.gui.settings_dialog import SettingsDialog
from bp2sw.gui.sw_server_dialog import (
    SWRemoteServerDialog,
    choose_suggested_lan_ip,
    format_sw_server_cli_command,
    quote_cli_arg,
)
from bp2sw.schemas import (
    BlueprintSpec,
    CustomScriptResponse,
    HoleSpec,
    PlateSpec,
    TaskRecord,
)
from bp2sw.sw_engine import BuildOutput, CustomScriptExecutionError
from bp2sw.sw_remote import (
    RemoteSWClient,
    RemoteSWModelingServer,
    validate_remote_url,
    validate_safe_basename,
)
from bp2sw.workers import SolidWorksQueueWorker


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _make_plate_spec(dno: str = "SW-R-001", name: str = "底板") -> BlueprintSpec:
    return BlueprintSpec(
        drawing_number=dno,
        part_name=name,
        category="plate_with_holes",
        material="Q235",
        plate=PlateSpec(
            length_mm=100.0,
            width_mm=60.0,
            thickness_mm=10.0,
            holes=[HoleSpec(x_mm=50.0, y_mm=30.0, diameter_mm=10.0, through_all=True)],
        ),
    )


def _make_custom_spec(dno: str = "SW-C-001", name: str = "异形支架") -> BlueprintSpec:
    return BlueprintSpec(
        drawing_number=dno,
        part_name=name,
        category="custom_script",
        material="45#",
    )


class _FakeRemoteEngine:
    """Thread-safe fake SolidWorks engine writing real artifact files inside cfg.output_dir."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        fail_first_script: bool = False,
        block_event: threading.Event | None = None,
        entered_event: threading.Event | None = None,
    ) -> None:
        self.cfg = cfg
        self.connected = False
        self.connect_calls = 0
        self.build_calls = 0
        self.reannotate_calls = 0
        self.fail_first_script = fail_first_script
        self.block_event = block_event
        self.entered_event = entered_event
        self.last_script = ""

    def connect(self):
        self.connect_calls += 1
        self.connected = True
        return True, "FakeSW 2026 connected"

    def shutdown(self):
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
        self.build_calls += 1
        self.last_script = custom_script
        if log_cb:
            log_cb(f"building {spec.drawing_number}")
        if self.entered_event is not None:
            self.entered_event.set()
        if self.block_event is not None:
            self.block_event.wait(timeout=5.0)
            if log_cb:
                log_cb("after wait")
        if self.fail_first_script and self.build_calls == 1:
            raise CustomScriptExecutionError("simulated custom script failure")
        if source_dxf_path and not os.path.isfile(source_dxf_path):
            raise RuntimeError("missing uploaded source DXF")

        out_root = Path(self.cfg.output_dir)
        parts_dir = self.cfg.resolve_parts_dir()
        drws_dir = self.cfg.resolve_drawings_dir()
        prev_dir = out_root / "_previews"
        for d in (parts_dir, drws_dir, prev_dir):
            d.mkdir(parents=True, exist_ok=True)

        stem = f"{spec.drawing_number}_{spec.part_name}"
        prt = parts_dir / f"{stem}.SLDPRT"
        stp = parts_dir / f"{stem}.STEP"
        drw = drws_dir / f"{stem}.SLDDRW"
        pdf = drws_dir / f"{stem}.pdf"
        p3d = prev_dir / f"{stem}_3d.png"
        pdrw = prev_dir / f"{stem}_drw.png"

        prt.write_bytes(b"SLDPRT_DATA")
        step_str = ""
        if self.cfg.export_step:
            stp.write_bytes(b"STEP_DATA")
            step_str = str(stp)
        drw.write_bytes(b"SLDDRW_DATA")
        pdf.write_bytes(b"%PDF-1.4")
        p3d.write_bytes(b"PNG3D")
        pdrw.write_bytes(b"PNGDRW")

        if log_cb:
            log_cb("build finished")

        return BuildOutput(
            part_path=str(prt),
            step_path=step_str,
            drawing_path=str(drw),
            pdf_path=str(pdf),
            dwg_path="",
            preview_3d_path=str(p3d),
            preview_3d_back_path="",
            preview_drw_path=str(pdrw),
            calculated_mass_kg=1.25,
            features=["Boss-Extrude1(Extrusion)"],
            log_lines=["building", "build finished"],
            failed_cut_count=0,
            unconsumed_sketch_count=0,
        )

    def rebuild_drawing_only(
        self,
        part_path: str,
        spec: BlueprintSpec,
        out_drw: str,
        out_pdf: str,
        out_dwg: str,
        prev_drw: str,
        progress_cb=None,
    ) -> BuildOutput:
        self.reannotate_calls += 1
        if not os.path.isfile(part_path):
            raise FileNotFoundError(part_path)
        if progress_cb:
            progress_cb("reannotate drawing")
        Path(out_drw).write_bytes(b"RE_SLDDRW")
        Path(out_pdf).write_bytes(b"RE_PDF")
        Path(prev_drw).write_bytes(b"RE_PNG")
        return BuildOutput(
            part_path=part_path,
            drawing_path=out_drw,
            pdf_path=out_pdf,
            dwg_path="",
            preview_3d_path="",
            preview_3d_back_path="",
            preview_drw_path=prev_drw,
            calculated_mass_kg=0.0,
            features=[],
            log_lines=["reannotate drawing"],
            drawing_only=True,
        )


class TestAppConfigRemoteFields(unittest.TestCase):
    def test_defaults_validation_clamp_and_roundtrip(self):
        self.assertEqual(set(SW_EXECUTION_MODES.keys()), {"local", "remote", "disabled"})
        cfg = AppConfig()
        self.assertEqual(cfg.sw_execution_mode, platform_utils.default_sw_execution_mode(""))
        self.assertFalse(cfg.sw_connect_on_startup)
        self.assertEqual(cfg.sw_remote_url, "")
        self.assertEqual(cfg.sw_remote_token, "")
        self.assertEqual(cfg.sw_remote_timeout_sec, 600)

        cfg_norm = AppConfig(
            sw_execution_mode="invalid_mode",
            sw_remote_url="http://192.168.1.50:8765///",
            sw_remote_token="  abc123  ",
            sw_remote_timeout_sec=5,
        )
        self.assertEqual(
            cfg_norm.sw_execution_mode,
            platform_utils.default_sw_execution_mode("http://192.168.1.50:8765"),
        )
        self.assertEqual(cfg_norm.sw_remote_url, "http://192.168.1.50:8765")
        self.assertEqual(cfg_norm.sw_remote_token, "abc123")
        self.assertEqual(cfg_norm.sw_remote_timeout_sec, 30)

        # Explicit cross-platform default / invalid-mode fallback verification
        with patch.object(platform_utils.sys, "platform", "win32"):
            self.assertEqual(AppConfig().sw_execution_mode, "local")
            self.assertEqual(
                AppConfig(
                    sw_execution_mode="invalid_mode",
                    sw_remote_url="http://192.168.1.50:8765",
                ).sw_execution_mode,
                "local",
            )
        with patch.object(platform_utils.sys, "platform", "darwin"):
            self.assertEqual(AppConfig().sw_execution_mode, "disabled")
            self.assertEqual(
                AppConfig(sw_execution_mode="invalid_mode", sw_remote_url="").sw_execution_mode,
                "disabled",
            )
            self.assertEqual(
                AppConfig(
                    sw_execution_mode="invalid_mode",
                    sw_remote_url="http://192.168.1.50:8765",
                ).sw_execution_mode,
                "remote",
            )

        self.assertEqual(AppConfig(sw_remote_timeout_sec=99999).sw_remote_timeout_sec, 3600)
        self.assertEqual(AppConfig(sw_remote_timeout_sec=True).sw_remote_timeout_sec, 600)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            AppConfig(sw_remote_url="file:///etc/passwd").resolve_sw_remote_url()
        with self.assertRaises(ValueError):
            AppConfig(sw_remote_url="ftp://192.168.1.2:21").resolve_sw_remote_url()

        with tempfile.TemporaryDirectory() as td:
            fake_cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", fake_cfg_path):
                src = AppConfig(
                    sw_execution_mode="remote",
                    sw_connect_on_startup=True,
                    sw_remote_url="http://127.0.0.1:9999/",
                    sw_remote_token="tok_xyz",
                    sw_remote_timeout_sec=420,
                )
                src.save_preserving_shell_session()
                loaded = AppConfig.load()
                self.assertEqual(loaded.sw_execution_mode, "remote")
                self.assertTrue(loaded.sw_connect_on_startup)
                self.assertEqual(loaded.sw_remote_url, "http://127.0.0.1:9999")
                self.assertEqual(loaded.sw_remote_token, "tok_xyz")
                self.assertEqual(loaded.sw_remote_timeout_sec, 420)


class TestWorkerZeroSWAndLazyConnect(unittest.TestCase):
    def setUp(self):
        self.app = _get_qapp()

    def test_local_lazy_connect_zero_calls_on_startup_then_connects_on_build(self):
        connect_calls = 0
        build_calls = 0
        conn_events = []
        finished = []

        class LazyEngine:
            def __init__(self, cfg):
                self.cfg = cfg

            def connect(self):
                nonlocal connect_calls
                connect_calls += 1
                return True, "SolidWorks 2026 mock"

            def build_part_and_drawing(self, spec, custom_script="", source_dxf_path="", log_cb=None):
                nonlocal build_calls
                build_calls += 1
                return BuildOutput(
                    part_path="p.SLDPRT",
                    drawing_path="d.SLDDRW",
                    pdf_path="d.pdf",
                    preview_3d_path="",
                    preview_drw_path="",
                    calculated_mass_kg=1.0,
                    features=[],
                    log_lines=[],
                )

            def shutdown(self):
                pass

        worker = SolidWorksQueueWorker(AppConfig(sw_execution_mode="local", sw_connect_on_startup=False))
        worker.sw_connection_changed.connect(lambda ok, msg: conn_events.append((ok, msg)))
        worker.task_finished.connect(lambda tid, out, sc: finished.append(tid))

        with patch.object(workers_mod, "SolidWorksEngine", LazyEngine):
            worker.start()
            try:
                deadline = time.monotonic() + 2.0
                while not conn_events and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.01)
                self.assertEqual(connect_calls, 0)
                self.assertFalse(conn_events[0][0])
                self.assertIn("按需连接", conn_events[0][1])

                task = TaskRecord(
                    task_id="lazy1",
                    source_path="a.png",
                    image_path="a.png",
                    drawing_number="SW-L-001",
                    part_name="底板",
                    spec_json=_make_plate_spec("SW-L-001").model_dump_json(),
                )
                worker.enqueue_build(task)
                deadline = time.monotonic() + 3.0
                while not finished and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.01)
            finally:
                worker.shutdown()
                worker.deleteLater()

        self.assertEqual(connect_calls, 1)
        self.assertEqual(build_calls, 1)
        self.assertEqual(finished, ["lazy1"])

    def test_disabled_mode_never_connects_even_on_check_or_build(self):
        connect_calls = 0
        failed = []
        conn_events = []

        class NeverConnectEngine:
            def __init__(self, cfg):
                self.cfg = cfg

            def connect(self):
                nonlocal connect_calls
                connect_calls += 1
                return True, "should never happen"

            def shutdown(self):
                pass

        worker = SolidWorksQueueWorker(AppConfig(sw_execution_mode="disabled", sw_connect_on_startup=True))
        worker.sw_connection_changed.connect(lambda ok, msg: conn_events.append((ok, msg)))
        worker.task_failed.connect(lambda tid, err: failed.append((tid, err)))

        with patch.object(workers_mod, "SolidWorksEngine", NeverConnectEngine):
            worker.start()
            try:
                worker.enqueue_check_connection()
                task = TaskRecord(
                    task_id="dis1",
                    source_path="a.png",
                    image_path="a.png",
                    drawing_number="SW-D-001",
                    part_name="底板",
                    spec_json=_make_plate_spec("SW-D-001").model_dump_json(),
                )
                worker.enqueue_build(task)
                deadline = time.monotonic() + 3.0
                while not failed and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.01)
            finally:
                worker.shutdown()
                worker.deleteLater()

        self.assertEqual(connect_calls, 0)
        self.assertTrue(conn_events)
        self.assertIn("免 SW", conn_events[0][1])
        self.assertEqual(len(failed), 1)
        self.assertIn("仅识图与工艺模式", failed[0][1])


class TestRemoteSWServerAndClient(unittest.TestCase):
    def setUp(self):
        self.app = _get_qapp()

    def test_url_and_basename_security_validation(self):
        for bad_url in (
            "file:///C:/Windows/win.ini",
            "ftp://192.168.1.10:21",
            "javascript:alert(1)",
            "http://",
            "http://127.0.0.1:99999",
            "http://127.0.0.1:8765/bad path",
        ):
            with self.assertRaises(ValueError, msg=bad_url):
                validate_remote_url(bad_url)

        self.assertEqual(validate_remote_url("http://127.0.0.1:8765/"), "http://127.0.0.1:8765")

        for bad_name in ("", ".", "..", "../evil.txt", "a/b.txt", "a\\b.txt", "C:evil.txt", "a\x00b"):
            with self.assertRaises(ValueError, msg=bad_name):
                validate_safe_basename(bad_name)

        self.assertEqual(validate_safe_basename("part_01.SLDPRT"), "part_01.SLDPRT")

    def test_non_loopback_auto_token_and_snapshot_redaction(self):
        srv = RemoteSWModelingServer(host="0.0.0.0", port=0, token="")
        self.assertTrue(len(srv.token) >= 16)
        snap = srv.status_snapshot()
        self.assertTrue(snap["token_required"])
        self.assertNotIn(srv.token, json.dumps(snap))

    def test_auth_health_end_to_end_build_reannotate_and_cleanup(self):
        created_engines = []

        def _factory(cfg: AppConfig):
            eng = _FakeRemoteEngine(cfg)
            created_engines.append(eng)
            return eng

        token = "secret_test_token_123"
        srv = RemoteSWModelingServer(host="127.0.0.1", port=0, token=token, engine_factory=_factory)
        host, port, _tok = srv.start_in_background()
        base_url = f"http://{host}:{port}"
        try:
            # 1) Auth enforcement: missing & wrong token -> 401
            for hdrs in ({}, {"Authorization": "Bearer wrong_token"}):
                req = urllib.request.Request(f"{base_url}/api/v1/health", headers=hdrs)
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 401)
                ctx.exception.close()

            # 2) Valid token health probe
            with tempfile.TemporaryDirectory() as td:
                cfg = AppConfig(
                    sw_execution_mode="remote",
                    sw_remote_url=base_url,
                    sw_remote_token=token,
                    sw_remote_timeout_sec=60,
                    output_dir=td,
                    export_sldprt=True,
                    export_step=True,
                    export_slddrw=True,
                    export_pdf=True,
                )
                client = RemoteSWClient(cfg, poll_interval=0.05)
                ok, msg = client.check_health()
                self.assertTrue(ok, msg)
                self.assertIn("远程 SW 建模机", msg)

                # 3) End-to-end build with DXF upload & live log polling
                dxf_src = Path(td) / "source.dxf"
                dxf_src.write_text("0\nEOF\n", encoding="utf-8")
                logs = []
                out = client.build_part_and_drawing(
                    cfg,
                    _make_plate_spec("SW-R-100", "安装板"),
                    source_dxf_path=str(dxf_src),
                    log_cb=logs.append,
                    preview_tag="taskabc",
                )
                self.assertTrue(any("[远程SW]" in ln and "building SW-R-100" in ln for ln in logs))
                self.assertTrue(Path(out.part_path).is_file())
                self.assertTrue(Path(out.step_path).is_file())
                self.assertTrue(Path(out.drawing_path).is_file())
                self.assertTrue(Path(out.pdf_path).is_file())
                self.assertTrue(Path(out.preview_3d_path).is_file())
                self.assertTrue(Path(out.preview_drw_path).is_file())
                self.assertIn("01_零件_Parts", out.part_path)
                self.assertIn("03_工程图_Drawings", out.drawing_path)
                self.assertIn("_previews", out.preview_3d_path)
                self.assertAlmostEqual(out.calculated_mass_kg, 1.25)

                # Remote job cleaned up by DELETE
                self.assertEqual(len(srv._jobs), 0)

                # 4) reannotate_2d over HTTP
                out_re = client.build_part_and_drawing(
                    cfg,
                    _make_plate_spec("SW-R-100", "安装板"),
                    repair_mode="reannotate_2d",
                    existing_part_path=out.part_path,
                    preview_tag="taskabc",
                )
                self.assertTrue(out_re.drawing_only)
                self.assertEqual(out_re.part_path, out.part_path)
                self.assertEqual(Path(out_re.drawing_path).read_bytes(), b"RE_SLDDRW")
                self.assertEqual(created_engines[0].reannotate_calls, 1)
        finally:
            srv.stop()

    def test_custom_script_error_triggers_local_ai_repair_over_http(self):
        created_engines = []

        def _factory(cfg: AppConfig):
            eng = _FakeRemoteEngine(cfg, fail_first_script=True)
            created_engines.append(eng)
            return eng

        token = "repair_tok"
        srv = RemoteSWModelingServer(host="127.0.0.1", port=0, token=token, engine_factory=_factory)
        host, port, _ = srv.start_in_background()
        base_url = f"http://{host}:{port}"
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = AppConfig(
                    sw_execution_mode="remote",
                    sw_remote_url=base_url,
                    sw_remote_token=token,
                    sw_remote_timeout_sec=60,
                    output_dir=td,
                    auto_repair_script_retries=1,
                    ai_engine="openai_api",
                    openai_api_key="sk-fake",
                )
                fake_agent = MagicMock()
                fake_agent.generate_custom_sw_script.return_value = CustomScriptResponse(
                    python_code="def build(doc): pass # fixed",
                    explanation="fixed script after simulated failure",
                )
                finished = []
                failed = []
                worker = SolidWorksQueueWorker(cfg)
                worker.task_finished.connect(lambda tid, out, sc: finished.append((tid, out, sc)))
                worker.task_failed.connect(lambda tid, err: failed.append((tid, err)))

                with patch.object(workers_mod, "_make_agent", return_value=fake_agent), \
                     patch.object(workers_mod, "_can_use_ai_script", return_value=True):
                    worker.start()
                    try:
                        task = TaskRecord(
                            task_id="rep1",
                            source_path="c.png",
                            image_path="c.png",
                            drawing_number="SW-C-001",
                            part_name="异形支架",
                            spec_json=_make_custom_spec().model_dump_json(),
                            custom_script="def build(doc): raise RuntimeError('bad')",
                        )
                        worker.enqueue_build(task)
                        deadline = time.monotonic() + 5.0
                        while not (finished or failed) and time.monotonic() < deadline:
                            self.app.processEvents()
                            time.sleep(0.02)
                    finally:
                        worker.shutdown()
                        worker.deleteLater()

                self.assertEqual(failed, [])
                self.assertEqual(len(finished), 1)
                self.assertEqual(fake_agent.generate_custom_sw_script.call_count, 1)
                self.assertIn("# fixed", finished[0][2])
                self.assertEqual(created_engines[0].build_calls, 2)
        finally:
            srv.stop()

    def test_cooperative_cancel_via_cancel_event(self):
        entered = threading.Event()
        release = threading.Event()

        def _factory(cfg: AppConfig):
            return _FakeRemoteEngine(cfg, block_event=release, entered_event=entered)

        srv = RemoteSWModelingServer(host="127.0.0.1", port=0, token="cancel_tok", engine_factory=_factory)
        host, port, _ = srv.start_in_background()
        base_url = f"http://{host}:{port}"
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = AppConfig(
                    sw_execution_mode="remote",
                    sw_remote_url=base_url,
                    sw_remote_token="cancel_tok",
                    output_dir=td,
                )
                client = RemoteSWClient(cfg, poll_interval=0.05)
                cancel_ev = threading.Event()
                err_holder = []

                def _run():
                    try:
                        client.build_part_and_drawing(
                            cfg,
                            _make_plate_spec("SW-X-001"),
                            cancel_event=cancel_ev,
                        )
                    except Exception as exc:
                        err_holder.append(exc)

                th = threading.Thread(target=_run)
                th.start()
                self.assertTrue(entered.wait(timeout=3.0))
                cancel_ev.set()
                release.set()
                th.join(timeout=4.0)
                self.assertFalse(th.is_alive())
                self.assertEqual(len(err_holder), 1)
                self.assertIn("取消", str(err_holder[0]))
        finally:
            release.set()
            srv.stop()

    def test_zip_slip_rejected_by_client_extractor(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(sw_execution_mode="remote", sw_remote_url="http://127.0.0.1:8765", output_dir=td)
            client = RemoteSWClient(cfg)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("../escape.txt", b"boom")
                zf.writestr("manifest.json", json.dumps({"part": "../escape.txt"}))
            with self.assertRaises(ValueError):
                client._extract_artifacts_zip(
                    buf.getvalue(),
                    cfg,
                    _make_plate_spec(),
                    output_subdir="",
                    preview_tag="",
                    repair_mode="rebuild_3d",
                    existing_part_path="",
                )


class TestRemoteDialogsOffscreen(unittest.TestCase):
    def setUp(self):
        self.app = _get_qapp()

    def test_settings_dialog_tab3_mode_toggle_and_url_validation(self):
        with tempfile.TemporaryDirectory() as td:
            fake_cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", fake_cfg_path):
                cfg = AppConfig(sw_execution_mode="local", output_dir=td)
                dlg = SettingsDialog(cfg)
                self.assertEqual(dlg.tabs.tabText(2), "SolidWorks 建模机与输出")
                self.assertFalse(dlg.grp_sw_remote.isVisibleTo(dlg))

                r_idx = dlg.cb_sw_execution_mode.findData("remote")
                dlg.cb_sw_execution_mode.setCurrentIndex(r_idx)
                self.assertTrue(not dlg.grp_sw_remote.isHidden())

                dlg.ed_sw_remote_url.setText("file:///etc/passwd")
                with patch.object(QMessageBox, "warning") as mock_warn:
                    dlg._on_accept()
                    mock_warn.assert_called_once()
                self.assertEqual(cfg.sw_execution_mode, "local")

                dlg.ed_sw_remote_url.setText("http://192.168.1.88:8765/")
                dlg.ed_sw_remote_token.setText("tok_ui")
                dlg.sp_sw_remote_timeout.setValue(300)
                dlg.chk_sw_connect_on_startup.setChecked(True)
                dlg._on_accept()
                self.assertEqual(cfg.sw_execution_mode, "remote")
                self.assertEqual(cfg.sw_remote_url, "http://192.168.1.88:8765")
                self.assertEqual(cfg.sw_remote_token, "tok_ui")
                self.assertEqual(cfg.sw_remote_timeout_sec, 300)
                self.assertTrue(cfg.sw_connect_on_startup)
                dlg.deleteLater()

    def test_sw_remote_server_dialog_constructs_and_starts_stops(self):
        holder = {"srv": None}
        dlg = SWRemoteServerDialog(
            server_getter=lambda: holder["srv"],
            server_setter=lambda s: holder.__setitem__("srv", s),
            default_headless=True,
            default_parallel=1,
        )
        try:
            idx_loop = dlg.cb_host.findData("127.0.0.1")
            dlg.cb_host.setCurrentIndex(idx_loop)
            self.assertEqual(dlg.btn_toggle_server.text(), "启动服务")
            self.assertIn("http://", dlg.ed_url.text())
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_sw_remote_server_dialog_stops_timer_on_reject_and_accept(self):
        holder = {"srv": None}
        for action_name in ("reject", "accept"):
            dlg = SWRemoteServerDialog(
                server_getter=lambda: holder["srv"],
                server_setter=lambda s: holder.__setitem__("srv", s),
            )
            self.assertTrue(dlg._timer.isActive())
            getattr(dlg, action_name)()
            self.assertFalse(dlg._timer.isActive(), f"_timer stayed active after {action_name}()")
            dlg.deleteLater()

    def test_settings_dialog_test_sw_remote_is_async_and_restores_button(self):
        probe_entered = threading.Event()
        probe_release = threading.Event()
        probe_threads = []

        def _fake_check_health(self, timeout=8.0):
            probe_threads.append(threading.current_thread())
            probe_entered.set()
            probe_release.wait(timeout=3.0)
            return True, "ok async"

        dlg = SettingsDialog(AppConfig(sw_execution_mode="remote", sw_remote_url="http://127.0.0.1:8765"))
        try:
            with patch.object(RemoteSWClient, "check_health", _fake_check_health), \
                 patch.object(QMessageBox, "information") as mock_info:
                dlg._test_sw_remote()
                # GUI thread returns immediately while background thread runs check_health.
                self.assertTrue(probe_entered.wait(timeout=2.0))
                self.assertFalse(dlg.btn_test_sw_remote.isEnabled())
                self.assertEqual(dlg.btn_test_sw_remote.text(), "正在测试...")
                self.assertNotEqual(probe_threads[0], threading.main_thread())
                probe_release.set()
                deadline = time.monotonic() + 3.0
                while not dlg.btn_test_sw_remote.isEnabled() and time.monotonic() < deadline:
                    self.app.processEvents()
                    time.sleep(0.01)
                self.assertTrue(dlg.btn_test_sw_remote.isEnabled())
                self.assertEqual(dlg.btn_test_sw_remote.text(), "测试远程建模机连通")
                mock_info.assert_called_once()
        finally:
            probe_release.set()
            dlg.reject()
            dlg.deleteLater()

    def test_aux_worker_exits_and_refuses_builds_after_mode_switch_away_from_local(self):
        aux_connected = threading.Event()
        aux_builds = []

        class _AuxTrackingEngine:
            def __init__(self, cfg):
                self.cfg = cfg
                self.connected_pid = 2001

            def connect(self, **kwargs):
                aux_connected.set()
                return True, "aux connected"

            def build_part_and_drawing(self, spec, **kwargs):
                aux_builds.append(spec.drawing_number)
                return BuildOutput(
                    part_path="p.SLDPRT",
                    drawing_path="d.SLDDRW",
                    pdf_path="d.pdf",
                    preview_3d_path="",
                    preview_drw_path="",
                    calculated_mass_kg=1.0,
                    features=[],
                    log_lines=[],
                )

            def shutdown(self, **kwargs):
                pass

        worker = SolidWorksQueueWorker(
            AppConfig(sw_execution_mode="local", sw_parallel_workers=2, sw_connect_on_startup=False)
        )
        with patch.object(workers_mod, "SolidWorksEngine", _AuxTrackingEngine):
            with worker._cond:
                worker._primary_connected = True
                worker._claimed_sw_pids[0] = 1001
            th = threading.Thread(target=worker._run_aux_worker, args=(1,), daemon=True)
            worker._aux_threads[1] = th
            th.start()
            try:
                self.assertTrue(aux_connected.wait(timeout=3.0))
                # Switch mode to disabled: aux worker must wake, exit, and NOT pop/build locally.
                worker.update_config(
                    AppConfig(sw_execution_mode="disabled", sw_parallel_workers=2, sw_connect_on_startup=False)
                )
                task = TaskRecord(
                    task_id="aux_block_1",
                    source_path="a.png",
                    image_path="a.png",
                    drawing_number="AUX-BLK",
                    part_name="底板",
                    spec_json=_make_plate_spec("AUX-BLK").model_dump_json(),
                )
                worker.enqueue_build(task)
                th.join(timeout=3.0)
                self.assertFalse(th.is_alive(), "aux local worker stayed alive after switching to disabled")
                self.assertEqual(aux_builds, [])
                self.assertFalse(worker._primary_connected)
                self.assertIsNone(worker._pop_next_build_only(1, timeout=0.05))
            finally:
                worker.shutdown()
                worker.deleteLater()

        # Also verify _pop_next_build_only refuses builds in remote mode.
        worker_rem = SolidWorksQueueWorker(
            AppConfig(sw_execution_mode="remote", sw_parallel_workers=2, sw_remote_url="http://127.0.0.1:8765")
        )
        try:
            task_rem = TaskRecord(
                task_id="aux_rem_1",
                source_path="a.png",
                image_path="a.png",
                drawing_number="AUX-REM",
                part_name="底板",
                spec_json=_make_plate_spec("AUX-REM").model_dump_json(),
            )
            worker_rem.enqueue_build(task_rem)
            with worker_rem._cond:
                self.assertFalse(worker_rem._aux_allowed_locked(1))
            self.assertIsNone(worker_rem._pop_next_build_only(1, timeout=0.05))
        finally:
            worker_rem.deleteLater()

    def test_shell_sync_shared_sw_config_updates_sibling_tabs(self):
        from bp2sw.gui.multi_project_window import MultiProjectShellWindow

        with tempfile.TemporaryDirectory() as td:
            fake_cfg_path = Path(td) / "cfg.json"
            with patch.object(cfg_mod, "CONFIG_PATH", fake_cfg_path), \
                 patch.object(workers_mod, "SolidWorksEngine") as mock_eng_cls:
                mock_eng_cls.return_value.connect.return_value = (False, "no sw")
                mock_eng_cls.return_value.shutdown.return_value = None
                shell = MultiProjectShellWindow(
                    skip_startup_restore=True,
                    skip_auto_update_check=True,
                )
                try:
                    tab_a = shell.active_window()
                    tab_b = shell.open_project_tab(package_path=None, skip_startup_restore=True, persist_session=False)
                    self.assertIsNotNone(tab_a)
                    assert tab_a is not None
                    tab_b.cfg.sw_headless_mode = True

                    new_cfg = AppConfig(
                        sw_execution_mode="disabled",
                        sw_headless_mode=False,
                        sw_remote_url="http://192.168.1.77:8765",
                        sw_remote_token="tok_sync",
                        sw_remote_timeout_sec=450,
                        sw_parallel_workers=3,
                    )
                    shell.sync_shared_sw_config(new_cfg, exclude_project_id=tab_a.project_id)

                    self.assertEqual(tab_b.cfg.sw_execution_mode, "disabled")
                    self.assertEqual(tab_b.cfg.sw_remote_url, "http://192.168.1.77:8765")
                    self.assertEqual(tab_b.cfg.sw_remote_token, "tok_sync")
                    self.assertEqual(tab_b.cfg.sw_remote_timeout_sec, 450)
                    self.assertEqual(tab_b.cfg.sw_parallel_workers, 3)
                    self.assertEqual(tab_b.btn_sw_status.text(), "仅识图与工艺 (免SW)")
                    self.assertNotIn("[无头]", tab_b.btn_sw_status.text())
                finally:
                    shell.close()
                    shell.deleteLater()
                    self.app.processEvents()


class TestRound4ServerAndSettingsPolish(unittest.TestCase):
    def setUp(self):
        self.app = _get_qapp()

    def test_choose_suggested_lan_ip_filters_tun_loopback_apipa_and_prefers_rfc1918(self):
        # Clash/Mihomo fake-ip (198.18.0.0/15), loopback, APIPA, multicast, reserved, unspecified, invalid
        self.assertEqual(
            choose_suggested_lan_ip(
                [
                    "198.18.0.1",
                    "198.19.255.254",
                    "127.0.0.1",
                    "169.254.10.20",
                    "224.0.0.1",
                    "240.0.0.1",
                    "0.0.0.0",
                    "not-an-ip",
                    "fe80::1",
                    "192.168.1.42",
                ]
            ),
            "192.168.1.42",
        )
        # Prefer RFC 1918 private LAN over public unicast IP
        self.assertEqual(
            choose_suggested_lan_ip(["8.8.8.8", "198.18.0.1", "10.0.0.5"]),
            "10.0.0.5",
        )
        self.assertEqual(
            choose_suggested_lan_ip(["1.1.1.1", "172.16.8.9"]),
            "172.16.8.9",
        )
        # Fall back to non-filtered routable IP if no RFC 1918 exists
        self.assertEqual(
            choose_suggested_lan_ip(["198.18.0.1", "1.1.1.1"]),
            "1.1.1.1",
        )
        # Fall back cleanly to 127.0.0.1 when only filtered/invalid addresses exist
        self.assertEqual(
            choose_suggested_lan_ip(["198.18.0.1", "169.254.1.2", "127.0.1.1", "0.0.0.0", "224.0.0.5", "bad"]),
            "127.0.0.1",
        )
        self.assertEqual(choose_suggested_lan_ip([]), "127.0.0.1")

    def test_quote_cli_arg_and_format_command(self):
        # URL-safe token stays unquoted
        self.assertEqual(quote_cli_arg("abc_123-XYZ", platform="win32"), "abc_123-XYZ")
        self.assertEqual(quote_cli_arg("abc_123-XYZ", platform="linux"), "abc_123-XYZ")

        # Unsafe token with spaces, quotes, and shell metacharacters
        evil = "my tok'en\"$(calc)&1;echo%PATH%!"
        win_q = quote_cli_arg(evil, platform="win32")
        self.assertEqual(win_q, "'my tok''en\"$(calc)&1;echo%PATH%!'")

        posix_q = quote_cli_arg(evil, platform="linux")
        self.assertTrue(posix_q.startswith("'") and posix_q.endswith("'"))
        self.assertNotIn(" $(calc)", posix_q)

        # Control chars rejected
        for bad in ("tok\nline2", "tok\rline2", "tok\x00nul"):
            with self.assertRaises(ValueError):
                quote_cli_arg(bad, platform="win32")

        cmd_win = format_sw_server_cli_command(
            executable=r"C:\Program Files\Python\python.exe",
            host="0.0.0.0",
            port=8765,
            headless=True,
            parallel=2,
            token=evil,
            platform="win32",
        )
        self.assertTrue(cmd_win.startswith("& 'C:\\Program Files\\Python\\python.exe' main.py --sw-server"))
        self.assertIn(f"--token {win_q}", cmd_win)
        self.assertIn("--headless", cmd_win)
        self.assertIn("--parallel 2", cmd_win)

        cmd_posix = format_sw_server_cli_command(
            executable="/usr/bin/python3",
            host="0.0.0.0",
            port=8765,
            headless=False,
            parallel=1,
            token=evil,
            platform="linux",
        )
        self.assertIn(f"--token {posix_q}", cmd_posix)
        self.assertNotIn("--headless", cmd_posix)
        self.assertNotIn("--parallel", cmd_posix)

    def test_sw_server_dialog_button_styles_localization_and_cli_copy(self):
        holder: dict = {"srv": None}
        dlg = SWRemoteServerDialog(
            server_getter=lambda: holder["srv"],
            server_setter=lambda s: holder.__setitem__("srv", s),
            default_headless=True,
            default_parallel=1,
        )
        try:
            # Close button localized
            btn_box = dlg.findChild(QDialogButtonBox)
            self.assertIsNotNone(btn_box)
            assert btn_box is not None
            close_btn = btn_box.button(QDialogButtonBox.StandardButton.Close)
            self.assertIsNotNone(close_btn)
            assert close_btn is not None
            self.assertEqual(close_btn.text(), "关闭")

            # Stopped state -> primaryBtn
            self.assertEqual(dlg.btn_toggle_server.objectName(), "primaryBtn")
            self.assertEqual(dlg.btn_toggle_server.text(), "启动服务")

            # Simulated running state -> dangerBtn
            fake_srv = MagicMock()
            fake_srv.is_running = True
            fake_srv.token = "tok_running"
            fake_srv.status_snapshot.return_value = {
                "host": "127.0.0.1",
                "port": 8765,
                "token_required": True,
                "sw_message": "ready",
                "queued_jobs": 0,
                "running_jobs": 0,
                "completed_jobs": 0,
                "failed_jobs": 0,
            }
            holder["srv"] = fake_srv
            dlg._refresh_status()
            self.assertEqual(dlg.btn_toggle_server.objectName(), "dangerBtn")
            self.assertEqual(dlg.btn_toggle_server.text(), "停止服务")

            # Stop again -> back to primaryBtn
            holder["srv"] = None
            dlg._refresh_status()
            self.assertEqual(dlg.btn_toggle_server.objectName(), "primaryBtn")
            self.assertEqual(dlg.btn_toggle_server.text(), "启动服务")

            # CLI copy quotes token safely
            dlg.ed_token.setText("tok with space & $(id)")
            copied = []
            with patch.object(dlg, "_copy_text", side_effect=lambda txt, lbl: copied.append((txt, lbl))):
                dlg._copy_cli_command()
            self.assertEqual(len(copied), 1)
            expected_q = quote_cli_arg("tok with space & $(id)")
            self.assertIn(f"--token {expected_q}", copied[0][0])

            # Suggested URL filters 198.18.0.1 in favor of real LAN IP
            idx_all = dlg.cb_host.findData("0.0.0.0")
            dlg.cb_host.setCurrentIndex(idx_all)
            with patch(
                "bp2sw.gui.sw_server_dialog._detect_suggested_lan_ip",
                return_value="192.168.10.25",
            ):
                self.assertEqual(dlg._effective_display_url(), "http://192.168.10.25:8765")
        finally:
            dlg.close()
            dlg.deleteLater()

    def test_settings_dialog_localization_and_tab_sw_no_horizontal_overflow(self):
        dlg = SettingsDialog(AppConfig(sw_execution_mode="local"))
        try:
            btn_box = dlg.findChild(QDialogButtonBox)
            self.assertIsNotNone(btn_box)
            assert btn_box is not None
            ok_btn = btn_box.button(QDialogButtonBox.StandardButton.Ok)
            cancel_btn = btn_box.button(QDialogButtonBox.StandardButton.Cancel)
            self.assertIsNotNone(ok_btn)
            self.assertIsNotNone(cancel_btn)
            assert ok_btn is not None and cancel_btn is not None
            self.assertEqual(ok_btn.text(), "确定")
            self.assertEqual(cancel_btn.text(), "取消")

            dlg.resize(680, 540)
            dlg.tabs.setCurrentIndex(2)
            dlg.show()
            self.app.processEvents()
            scroll = dlg.tabs.widget(2)
            self.assertEqual(scroll.horizontalScrollBar().maximum(), 0)
            self.assertLessEqual(dlg.chk_sw_headless.sizeHint().width(), scroll.viewport().width())
        finally:
            dlg.reject()
            dlg.deleteLater()

    def test_settings_dialog_detach_probe_no_double_delete_later(self):
        import bp2sw.gui.settings_dialog as sd_mod

        src = Path(sd_mod.__file__).read_text(encoding="utf-8")
        self.assertNotIn("_RETIRED_PROBE_THREADS.discard(_t), _t.deleteLater()", src)
        self.assertIn("_RETIRED_PROBE_THREADS.discard(_t)", src)


class TestPhase3PairingTelemetryAndParallelPool(unittest.TestCase):
    def setUp(self):
        self.app = _get_qapp()

    def test_encode_and_parse_pairing_payload(self):
        from bp2sw.sw_remote import encode_pairing_payload, parse_pairing_payload

        encoded = encode_pairing_payload("http://192.168.1.50:8765/", "tok_abc-123")
        data = json.loads(encoded)
        self.assertEqual(data, {"url": "http://192.168.1.50:8765", "token": "tok_abc-123"})

        # Round-trip JSON (compact and pretty-printed)
        self.assertEqual(parse_pairing_payload(encoded), ("http://192.168.1.50:8765", "tok_abc-123"))
        pretty = json.dumps({"url": "https://sw.tail.ts.net:8765/", "token": "xyz"}, indent=2)
        self.assertEqual(parse_pairing_payload(pretty), ("https://sw.tail.ts.net:8765", "xyz"))

        # URI format
        uri = "bp2sw://remote?url=http%3A%2F%2F192.168.2.10%3A8765%2F&token=my_tok_99"
        self.assertEqual(parse_pairing_payload(uri), ("http://192.168.2.10:8765", "my_tok_99"))
        uri_no_tok = "bp2sw://remote?url=http%3A%2F%2F127.0.0.1%3A8765"
        self.assertEqual(parse_pairing_payload(uri_no_tok), ("http://127.0.0.1:8765", ""))

        # Control/newline injection rejected in encode
        for bad_tok in ("tok\nline2", "tok\rline2", "tok\x00nul", "tok\x1fctl", "tok\x7fdel"):
            with self.assertRaises(ValueError, msg=repr(bad_tok)):
                encode_pairing_payload("http://192.168.1.50:8765", bad_tok)
        for bad_url in ("file:///etc/passwd", "http://127.0.0.1:8765\n", "http://127.0.0.1:8765\x7f"):
            with self.assertRaises(ValueError, msg=repr(bad_url)):
                encode_pairing_payload(bad_url, "ok")

        # Malformed / wrong type / injected payloads rejected in parse
        for bad_raw in (
            "",
            "   ",
            "[]",
            '"just a string"',
            '{"token": "no_url"}',
            '{"url": 123, "token": "abc"}',
            '{"url": "http://127.0.0.1:8765", "token": 123}',
            '{"url": "http://127.0.0.1:8765", "token": null}',
            '{"url": "http://127.0.0.1:8765", "token": "a\\nb"}',
            '{"url": "http://127.0.0.1:8765\\r", "token": "ok"}',
            "bp2sw://other?url=http://127.0.0.1:8765",
            "bp2sw://remote/extra?url=http://127.0.0.1:8765",
            "bp2sw://remote?token=only",
            "bp2sw://remote?url=http://127.0.0.1:8765&url=http://evil.com:8765",
            "bp2sw://remote?url=http://127.0.0.1:8765&token=a&token=b",
            "bp2sw://remote?url=http://127.0.0.1:8765&token=a%0Ab",
            "bp2sw://remote?url=http://127.0.0.1:8765\ntoken=x",
            "http://127.0.0.1:8765",
        ):
            with self.assertRaises(ValueError, msg=repr(bad_raw)):
                parse_pairing_payload(bad_raw)

    def test_check_health_detailed_returns_telemetry_and_latency(self):
        srv = RemoteSWModelingServer(
            host="127.0.0.1",
            port=0,
            token="tel_tok",
            parallel=2,
            engine_factory=lambda cfg: _FakeRemoteEngine(cfg),
        )
        host, port, _ = srv.start_in_background()
        base_url = f"http://{host}:{port}"
        try:
            cfg = AppConfig(sw_execution_mode="remote", sw_remote_url=base_url, sw_remote_token="tel_tok")
            client = RemoteSWClient(cfg)
            ok, msg, tel = client.check_health_detailed(timeout=5.0)
            self.assertTrue(ok, msg)
            self.assertIn("远程 SW 建模机:", msg)
            for key in (
                "hostname",
                "app_version",
                "sw_connected",
                "sw_message",
                "queued_count",
                "running_count",
                "parallel",
                "completed_count",
                "failed_count",
                "latency_ms",
            ):
                self.assertIn(key, tel)
            self.assertEqual(tel["parallel"], 2)
            self.assertEqual(tel["running_count"], 0)
            self.assertGreaterEqual(tel["latency_ms"], 0.0)

            ok2, msg2 = client.check_health(timeout=5.0)
            self.assertEqual(ok2, ok)
            self.assertEqual(msg2, msg)
        finally:
            srv.stop()

    def test_parallel_sta_worker_pool_runs_two_jobs_concurrently(self):
        barrier = threading.Barrier(2, timeout=4.0)
        in_flight_lock = threading.Lock()
        in_flight = {"cur": 0, "max": 0}
        created_cfgs = []

        class _ParallelFakeEngine(_FakeRemoteEngine):
            def build_part_and_drawing(self, spec, **kwargs):
                with in_flight_lock:
                    in_flight["cur"] += 1
                    in_flight["max"] = max(in_flight["max"], in_flight["cur"])
                try:
                    barrier.wait()
                    return super().build_part_and_drawing(spec, **kwargs)
                finally:
                    with in_flight_lock:
                        in_flight["cur"] -= 1

        def _factory(cfg: AppConfig):
            created_cfgs.append(cfg)
            return _ParallelFakeEngine(cfg)

        srv = RemoteSWModelingServer(
            host="127.0.0.1",
            port=0,
            token="par_tok",
            parallel=2,
            engine_factory=_factory,
        )
        host, port, _ = srv.start_in_background()
        base_url = f"http://{host}:{port}"
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = AppConfig(
                    sw_execution_mode="remote",
                    sw_remote_url=base_url,
                    sw_remote_token="par_tok",
                    output_dir=td,
                )
                errors: list[Exception] = []
                results: list[BuildOutput] = []

                def _run_job(idx: int) -> None:
                    try:
                        c = RemoteSWClient(cfg, poll_interval=0.03)
                        out = c.build_part_and_drawing(cfg, _make_plate_spec(f"PAR-{idx}"))
                        results.append(out)
                    except Exception as exc:
                        errors.append(exc)

                t1 = threading.Thread(target=_run_job, args=(1,))
                t2 = threading.Thread(target=_run_job, args=(2,))
                t1.start()
                t2.start()

                # Poll snapshot briefly to observe parallel=2 metadata
                snap = srv.status_snapshot()
                self.assertEqual(snap["parallel"], 2)
                self.assertIn("running_count", snap)
                self.assertIn("running_job_id", snap)

                t1.join(timeout=6.0)
                t2.join(timeout=6.0)
                self.assertFalse(t1.is_alive())
                self.assertFalse(t2.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(len(results), 2)
                self.assertEqual(in_flight["max"], 2)
                self.assertEqual(len(created_cfgs), 2)
                health = srv.health_payload()
                self.assertEqual(health["parallel"], 2)
                self.assertEqual(health["running_count"], 0)
                self.assertEqual(health["completed_count"], 2)
        finally:
            srv.stop()

    def test_sw_remote_dialog_dual_tab_pairing_and_non_windows_guards(self):
        from PySide6.QtGui import QStandardItemModel

        from bp2sw.sw_remote import encode_pairing_payload

        holder: dict = {"srv": None}
        applied: list[dict] = []
        base_cfg = AppConfig(
            sw_execution_mode="disabled",
            sw_remote_url="",
            sw_remote_token="",
            sw_remote_timeout_sec=600,
        )

        # Non-Windows: default Tab 0, 'local' disabled, server start button disabled
        dlg_mac = SWRemoteServerDialog(
            server_getter=lambda: holder["srv"],
            server_setter=lambda s: holder.__setitem__("srv", s),
            config_getter=lambda: base_cfg,
            config_applier=lambda upd: applied.append(upd),
            platform="darwin",
        )
        try:
            self.assertEqual(dlg_mac.windowTitle(), "远程 SolidWorks 建模中心")
            self.assertEqual(dlg_mac.mode_tabs.currentIndex(), 0)
            model = dlg_mac.cb_client_mode.model()
            assert isinstance(model, QStandardItemModel)
            local_idx = dlg_mac.cb_client_mode.findData("local")
            self.assertGreaterEqual(local_idx, 0)
            local_item = model.item(local_idx)
            self.assertIsNotNone(local_item)
            assert local_item is not None
            self.assertFalse(local_item.isEnabled())
            self.assertFalse(dlg_mac.btn_toggle_server.isEnabled())

            # Paste pairing payload from clipboard
            pairing_json = encode_pairing_payload("http://192.168.8.88:8765", "mac_pair_tok")
            cb = QApplication.clipboard()
            assert cb is not None
            cb.setText(pairing_json)
            dlg_mac._paste_pairing_config()
            self.assertEqual(dlg_mac.ed_client_url.text(), "http://192.168.8.88:8765")
            self.assertEqual(dlg_mac.ed_client_token.text(), "mac_pair_tok")
            self.assertEqual(dlg_mac.cb_client_mode.currentData(), "remote")

            # Apply client config invokes config_applier
            dlg_mac.sp_client_timeout.setValue(420)
            dlg_mac._apply_client_config()
            self.assertEqual(len(applied), 1)
            self.assertEqual(
                applied[0],
                {
                    "sw_execution_mode": "remote",
                    "sw_remote_url": "http://192.168.8.88:8765",
                    "sw_remote_token": "mac_pair_tok",
                    "sw_remote_timeout_sec": 420,
                },
            )
        finally:
            dlg_mac.close()
            dlg_mac.deleteLater()

        # Windows with local mode: default Tab 1, btn_copy_pairing copies valid JSON payload
        win_cfg = AppConfig(sw_execution_mode="local")
        dlg_win = SWRemoteServerDialog(
            server_getter=lambda: holder["srv"],
            server_setter=lambda s: holder.__setitem__("srv", s),
            config_getter=lambda: win_cfg,
            config_applier=lambda upd: applied.append(upd),
            platform="win32",
        )
        try:
            self.assertEqual(dlg_win.mode_tabs.currentIndex(), 1)
            self.assertTrue(dlg_win.btn_toggle_server.isEnabled())
            dlg_win.cb_host.setCurrentIndex(dlg_win.cb_host.findData("127.0.0.1"))
            dlg_win.sp_port.setValue(8765)
            dlg_win.ed_token.setText("win_pair_tok")
            copied: list[tuple[str, str]] = []
            with patch.object(dlg_win, "_copy_text", side_effect=lambda t, l: copied.append((t, l))):
                dlg_win._copy_pairing_config()
            self.assertEqual(len(copied), 1)
            parsed = json.loads(copied[0][0])
            self.assertEqual(parsed, {"url": "http://127.0.0.1:8765", "token": "win_pair_tok"})
        finally:
            dlg_win.close()
            dlg_win.deleteLater()

    def test_closing_dialog_during_active_probe_detaches_and_retires_qthread(self):
        import bp2sw.gui.sw_server_dialog as ssd_mod

        entered = threading.Event()
        release = threading.Event()

        def _slow_health(self, timeout=8.0):
            entered.set()
            release.wait(timeout=4.0)
            return False, "timeout", {"latency_ms": 50.0}

        holder: dict = {"srv": None}
        cfg = AppConfig(sw_execution_mode="remote", sw_remote_url="http://127.0.0.1:8765")
        dlg = SWRemoteServerDialog(
            server_getter=lambda: holder["srv"],
            server_setter=lambda s: holder.__setitem__("srv", s),
            config_getter=lambda: cfg,
            platform="darwin",
        )
        with patch.object(RemoteSWClient, "check_health_detailed", _slow_health):
            dlg._test_client_connection()
            self.assertTrue(entered.wait(timeout=2.0))
            probe_th = dlg._probe_thread
            self.assertIsNotNone(probe_th)
            assert probe_th is not None
            self.assertIs(probe_th.parent(), dlg)

            # Close and schedule destruction while probe thread is still blocked
            dlg.reject()
            dlg.deleteLater()
            self.app.processEvents()

            self.assertIsNone(probe_th.parent())
            self.assertIn(probe_th, ssd_mod._RETIRED_CLIENT_PROBE_THREADS)

            release.set()
            deadline = time.monotonic() + 3.0
            while probe_th in ssd_mod._RETIRED_CLIENT_PROBE_THREADS and time.monotonic() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
            self.assertNotIn(probe_th, ssd_mod._RETIRED_CLIENT_PROBE_THREADS)

    def test_parallel_real_engine_clamps_when_not_headless_and_sets_spawn_dedicated(self):
        with self.assertLogs("bp2sw.sw_remote", level="WARNING") as cm:
            srv_interactive = RemoteSWModelingServer(
                host="127.0.0.1",
                port=0,
                headless=False,
                parallel=3,
            )
        self.assertEqual(srv_interactive.parallel, 1)
        self.assertTrue(any("clamping parallel to 1" in line for line in cm.output))

        # Headless parallel=2 must pass sw_launch_policy='spawn_dedicated' into SolidWorksEngine
        seen_cfgs: list[AppConfig] = []

        class _MockRealEngine:
            def __init__(self, cfg: AppConfig, manage_com: bool = True) -> None:
                seen_cfgs.append(dataclasses.replace(cfg))
                self.cfg = cfg
                self.connected_pid = 1000 + len(seen_cfgs)

            def connect(self, avoid_pids=None):
                return True, "ok"

            def shutdown(self, close_owned_sw=None):
                pass

        import dataclasses
        import bp2sw.sw_engine as sw_eng_mod

        with patch.object(sw_eng_mod, "SolidWorksEngine", _MockRealEngine):
            srv_hl = RemoteSWModelingServer(
                host="127.0.0.1",
                port=0,
                headless=True,
                parallel=2,
            )
            self.assertEqual(srv_hl.parallel, 2)
            srv_hl.start_in_background()
            try:
                deadline = time.monotonic() + 3.0
                while len(seen_cfgs) < 2 and time.monotonic() < deadline:
                    time.sleep(0.02)
            finally:
                srv_hl.stop()

        self.assertEqual(len(seen_cfgs), 2)
        for cfg in seen_cfgs:
            self.assertEqual(cfg.sw_launch_policy, "spawn_dedicated")
            self.assertTrue(cfg.sw_headless_mode)

    def test_parallel_pool_passes_avoid_pids_and_rejects_pid_collision(self):
        barrier = threading.Barrier(2, timeout=4.0)
        seen_avoid: list[set[int]] = []
        shutdown_calls: list[object] = []
        lock = threading.Lock()

        class _CollidingEngine(_FakeRemoteEngine):
            def __init__(self, cfg: AppConfig) -> None:
                super().__init__(cfg)
                self.connected_pid: int = 4242

            def connect(self, avoid_pids=None):
                with lock:
                    seen_avoid.append(set(avoid_pids) if avoid_pids is not None else set())
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
                return True, "attached to 4242"

            def shutdown(self, close_owned_sw=None):
                with lock:
                    shutdown_calls.append(close_owned_sw)
                super().shutdown()

        srv = RemoteSWModelingServer(
            host="127.0.0.1",
            port=0,
            token="pid_tok",
            headless=True,
            parallel=2,
            engine_factory=lambda cfg: _CollidingEngine(cfg),
        )
        host, port, _ = srv.start_in_background()
        base_url = f"http://{host}:{port}"
        try:
            with tempfile.TemporaryDirectory() as td:
                cfg = AppConfig(
                    sw_execution_mode="remote",
                    sw_remote_url=base_url,
                    sw_remote_token="pid_tok",
                    output_dir=td,
                )
                outcomes: list[tuple[bool, str]] = []
                out_lock = threading.Lock()

                def _run(idx: int) -> None:
                    try:
                        c = RemoteSWClient(cfg, poll_interval=0.03)
                        c.build_part_and_drawing(cfg, _make_plate_spec(f"COLL-{idx}"))
                        with out_lock:
                            outcomes.append((True, "ok"))
                    except Exception as exc:
                        with out_lock:
                            outcomes.append((False, str(exc)))

                t1 = threading.Thread(target=_run, args=(1,))
                t2 = threading.Thread(target=_run, args=(2,))
                t1.start()
                t2.start()
                t1.join(timeout=6.0)
                t2.join(timeout=6.0)

                self.assertEqual(len(seen_avoid), 2)
                ok_cnt = sum(1 for ok, _ in outcomes if ok)
                fail_msgs = [msg for ok, msg in outcomes if not ok]
                self.assertEqual(ok_cnt, 1, f"Expected exactly 1 success, got {outcomes}")
                self.assertEqual(len(fail_msgs), 1)
                self.assertIn("PID=4242", fail_msgs[0])
                # Collision shutdown must release COM without killing the sibling SW process.
                self.assertIn(False, shutdown_calls)
        finally:
            srv.stop()


if __name__ == "__main__":
    unittest.main()
