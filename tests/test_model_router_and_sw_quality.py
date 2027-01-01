"""Unit tests for v1.3.3-rc.4 Auto Mode model router and SolidWorks quality/self-repair upgrades."""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from bp2sw.antigravity_agent import AntigravityCLIAgent
from bp2sw.config import AppConfig, DEFAULT_AGY_MODEL
from bp2sw.gemini_agent import CUSTOM_SCRIPT_SYSTEM_PROMPT
from bp2sw.gui.main_window import MainWindow
from bp2sw.gui.settings_dialog import SettingsDialog
from bp2sw.model_router import (
    AUTO_MODEL_DISPLAY,
    AUTO_MODEL_SENTINEL,
    ModelRoutingDecision,
    assess_analyze_complexity,
    assess_script_complexity,
    is_auto_model,
    normalize_model_setting,
    recommended_timeout_s_for_model,
    resolve_model_for_tier,
    route_model_for_analyze,
    route_model_for_script,
)
from bp2sw.physics_validator import classify_qa_repair_action
from bp2sw.quality_score import compute_task_quality_score
from bp2sw.schemas import (
    BlueprintSpec,
    CustomScriptResponse,
    DrawingDimensionItem,
    DrawingViewPlan,
    QAIssue,
    QAReport,
    TaskRecord,
)
from bp2sw.sw_engine import BuildOutput, SolidWorksEngine
from bp2sw.workers import SolidWorksQueueWorker, _emit_build_quality_warnings


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


class _FakeCurveLine:
    def __init__(self, is_line: bool = True, is_circle: bool = False):
        self.IsLine = is_line
        self.IsCircle = is_circle


class _FakeVertex:
    def __init__(self, pt):
        self._pt = pt

    def GetPoint(self):
        return self._pt


class _FakeLineEdge:
    def __init__(self, p1, p2):
        self._p1 = p1
        self._p2 = p2
        self.select4_calls = []

    def GetCurve(self):
        return _FakeCurveLine(is_line=True, is_circle=False)

    def GetStartVertex(self):
        return _FakeVertex(self._p1)

    def GetEndVertex(self):
        return _FakeVertex(self._p2)

    def Select4(self, append, mark):
        self.select4_calls.append((append, mark))
        return True


class _FakeDisplayDimLinear:
    def __init__(self):
        self.Type2 = 2  # swLinearDimension

    def GetDimension2(self, idx):
        m = MagicMock()
        m.GetType = 0
        return m

    def GetText(self, part_id):
        return ""


class _FakeDisplayDimAngular:
    def __init__(self):
        self.Type2 = 3  # swAngularDimension

    def GetDimension2(self, idx):
        m = MagicMock()
        m.GetType = 1
        return m

    def GetText(self, part_id):
        return "90°" if part_id == 0 else ""


class _FakeSketchFeat:
    def __init__(self, name: str, feat_type: str = "ProfileFeature", children=None, owner=None, nxt=None):
        self.Name = name
        self._feat_type = feat_type
        self._children = list(children or [])
        self._owner = owner
        self._nxt = nxt
        self.selected_calls = []

    def GetTypeName2(self):
        return self._feat_type

    def GetChildren(self):
        return list(self._children)

    def GetFirstSubFeature(self):
        return None

    def GetOwnerFeature(self):
        return self._owner

    def GetNextFeature(self):
        return self._nxt

    def Select2(self, append, mark):
        self.selected_calls.append((append, mark))
        return True


class TestModelRouter(unittest.TestCase):
    def test_auto_sentinel_helpers(self):
        for val in ("auto", "AUTO", "  Auto  ", "自动", "自动挡", AUTO_MODEL_DISPLAY, "auto(test)"):
            self.assertTrue(is_auto_model(val), f"expected auto for {val!r}")
            self.assertEqual(normalize_model_setting(val), AUTO_MODEL_SENTINEL)
        for val in ("", None, "gemini-helium-medium", "gpt-5.4", "autonomous-x"):
            self.assertFalse(is_auto_model(val), f"expected non-auto for {val!r}")
        self.assertEqual(normalize_model_setting("  gemini-4-neon-high  "), "gemini-4-neon-high")
        self.assertEqual(normalize_model_setting(None), "")

    def test_recommended_timeout_floors(self):
        self.assertEqual(recommended_timeout_s_for_model("gemini-helium-medium", 240000), 240)
        self.assertEqual(recommended_timeout_s_for_model("gemini-helium-medium", 120000), 240)
        self.assertEqual(recommended_timeout_s_for_model("gemini-4-neon-medium", 240000), 360)
        self.assertEqual(recommended_timeout_s_for_model("gemini-4-carbon", 240000), 360)
        self.assertEqual(recommended_timeout_s_for_model("gpt-5.4", 240000), 360)
        self.assertEqual(recommended_timeout_s_for_model("gpt-5.3-codex", 240000), 360)
        self.assertEqual(recommended_timeout_s_for_model("gemini-4-neon-high", 240000), 480)
        self.assertEqual(recommended_timeout_s_for_model("gemini-4-carbon-high", 240000), 480)
        self.assertEqual(recommended_timeout_s_for_model("custom-model-high", 240000), 480)
        self.assertEqual(recommended_timeout_s_for_model("gemini-4-neon-high", 600000), 600)

    def test_resolve_model_for_all_engines(self):
        self.assertEqual(resolve_model_for_tier("antigravity_cli", "fast"), "gemini-helium-medium")
        self.assertEqual(resolve_model_for_tier("antigravity_cli", "balanced"), "gemini-4-neon-medium")
        self.assertEqual(resolve_model_for_tier("antigravity_cli", "high"), "gemini-4-neon-high")
        self.assertEqual(resolve_model_for_tier("gemini_api", "fast"), "gemini-helium")
        self.assertEqual(resolve_model_for_tier("gemini_api", "balanced"), "gemini-4-carbon")
        self.assertEqual(resolve_model_for_tier("gemini_api", "high"), "gemini-4-neon")
        self.assertEqual(resolve_model_for_tier("openai_api", "fast"), "gpt-4.1-mini")
        self.assertEqual(resolve_model_for_tier("openai_api", "balanced"), "gpt-5.2")
        self.assertEqual(resolve_model_for_tier("openai_api", "high"), "gpt-5.4")
        self.assertEqual(resolve_model_for_tier("codex_cli", "fast"), "gpt-5.2")
        self.assertEqual(resolve_model_for_tier("codex_cli", "balanced"), "gpt-5.3-codex")
        self.assertEqual(resolve_model_for_tier("codex_cli", "high"), "gpt-5.4")

    def test_analyze_complexity_tiers_and_escalation(self):
        s_simple, t_simple, _, esc_simple = assess_analyze_complexity(
            image_path="flat_washer.png",
            bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
        )
        self.assertLess(s_simple, 45)
        self.assertEqual(t_simple, "fast")
        self.assertFalse(esc_simple)

        # Escalate simple -> balanced on feedback
        _, t_simple_esc, _, esc_flag = assess_analyze_complexity(
            image_path="flat_washer.png",
            bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
            repair_feedback="外径偏差，请重读",
        )
        self.assertEqual(t_simple_esc, "balanced")
        self.assertTrue(esc_flag)

        s_med, t_med, _, _ = assess_analyze_complexity(
            image_path="bracket.png",
            bom_hint={"part_name": "支架", "weight_kg": 12.0},
        )
        self.assertGreaterEqual(s_med, 45)
        self.assertLessEqual(s_med, 71)
        self.assertEqual(t_med, "balanced")

        # Escalate medium -> high on feedback
        _, t_med_esc, _, esc_med = assess_analyze_complexity(
            image_path="bracket.png",
            bom_hint={"part_name": "支架", "weight_kg": 12.0},
            repair_feedback="漏孔",
        )
        self.assertEqual(t_med_esc, "high")
        self.assertTrue(esc_med)

        # Heavy bed casting A1 drawing -> high
        dec_heavy = route_model_for_analyze(
            "antigravity_cli",
            240000,
            image_path="BED_A1_钻孔图.png",
            bom_hint={"part_name": "床身木模", "weight_kg": 180.0},
            vector_summary="实体: 520, SPLINE: 4",
        )
        self.assertGreaterEqual(dec_heavy.score, 72)
        self.assertEqual(dec_heavy.tier, "high")
        self.assertEqual(dec_heavy.model, "gemini-4-neon-high")
        self.assertEqual(dec_heavy.timeout_floor_s, 480)
        line = dec_heavy.summary_line()
        self.assertIn("[自动挡]", line)
        self.assertIn("gemini-4-neon-high", line)

    def test_analyze_complexity_image_probe_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "dense_grid.png"
            try:
                from PIL import Image, ImageDraw
            except ImportError:
                self.skipTest("Pillow not installed")
            img = Image.new("L", (400, 400), color=255)
            draw = ImageDraw.Draw(img)
            for k in range(0, 400, 8):
                draw.line([(k, 0), (k, 399)], fill=0, width=1)
                draw.line([(0, k), (399, k)], fill=0, width=1)
            img.save(p)
            score_dense, _, reasons, _ = assess_analyze_complexity(image_path=str(p))
            self.assertGreater(score_dense, 20)
            self.assertTrue(any("图面" in r for r in reasons))

            # Non-existent path must never raise
            score_missing, tier_missing, _, _ = assess_analyze_complexity(image_path=str(Path(tmp) / "missing.png"))
            self.assertEqual(tier_missing, "fast")
            self.assertGreaterEqual(score_missing, 0)

    def test_script_complexity_tiers_and_escalation(self):
        simple_spec = BlueprintSpec(
            drawing_number="S-01",
            part_name="平板固定片",
            category="custom_script",
            recommended_sheet_size="A4",
            drawing_annotations=[DrawingDimensionItem(label="100"), DrawingDimensionItem(label="50")],
            custom_geometry_summary="简单平板",
        )
        dec_fast = route_model_for_script("antigravity_cli", 240000, spec=simple_spec)
        self.assertEqual(dec_fast.tier, "fast")
        self.assertEqual(dec_fast.model, "gemini-helium-medium")

        dec_fast_esc = route_model_for_script(
            "antigravity_cli", 240000, spec=simple_spec, previous_error="拉伸失败"
        )
        self.assertEqual(dec_fast_esc.tier, "balanced")
        self.assertTrue(dec_fast_esc.escalated)
        self.assertIn("[自动挡·返工升档]", dec_fast_esc.summary_line())

        heavy_spec = BlueprintSpec(
            drawing_number="H-01",
            part_name="钣金焊接护盖",
            category="custom_script",
            recommended_sheet_size="A3",
            blueprint_weight_kg=65.0,
            drawing_views=DrawingViewPlan(need_top_view=True, need_side_view=True, need_section_aa=True),
            drawing_annotations=[DrawingDimensionItem(label=f"D{i}") for i in range(60)],
            machining_features={"blank_type": "焊接钣金", "hole_count": 16, "tapped_count": 6},
            custom_geometry_summary="包含多腔结构、斜筋、补强板、折弯护盖与油槽。" * 15,
        )
        dec_high = route_model_for_script("antigravity_cli", 240000, spec=heavy_spec)
        self.assertEqual(dec_high.tier, "high")
        self.assertEqual(dec_high.model, "gemini-4-neon-high")
        self.assertEqual(dec_high.timeout_floor_s, 480)
        self.assertGreaterEqual(dec_high.score, 68)

    def test_config_and_settings_dialog_auto_roundtrip(self):
        cfg_empty = AppConfig(agy_model="", agy_script_model="")
        self.assertEqual(cfg_empty.resolve_agy_model(for_script=False), DEFAULT_AGY_MODEL)
        self.assertEqual(cfg_empty.resolve_agy_model(for_script=True), DEFAULT_AGY_MODEL)

        cfg_auto = AppConfig(
            agy_model=AUTO_MODEL_DISPLAY,
            agy_script_model="自动挡",
            codex_model=AUTO_MODEL_DISPLAY,
            openai_model="auto (custom)",
            gemini_model="auto",
        )
        self.assertEqual(cfg_auto.agy_model, "auto")
        self.assertEqual(cfg_auto.agy_script_model, "auto")
        self.assertEqual(cfg_auto.codex_model, "auto")
        self.assertEqual(cfg_auto.openai_model, "auto")
        self.assertEqual(cfg_auto.gemini_model, "auto")
        self.assertEqual(cfg_auto.resolve_agy_model(for_script=False), "auto")
        self.assertEqual(cfg_auto.resolve_agy_model(for_script=True), "auto")

        _ensure_qapp()
        dlg = SettingsDialog(cfg_auto)
        try:
            self.assertEqual(dlg.cb_agy_model.currentText(), AUTO_MODEL_DISPLAY)
            self.assertEqual(dlg.cb_agy_script_model.currentText(), AUTO_MODEL_DISPLAY)
            self.assertEqual(dlg.cb_codex_model.currentText(), AUTO_MODEL_DISPLAY)
            self.assertEqual(dlg.cb_openai_model.currentText(), AUTO_MODEL_DISPLAY)
            self.assertEqual(dlg.cb_model.currentText(), AUTO_MODEL_DISPLAY)
            with patch.object(cfg_auto, "save_preserving_shell_session"), patch.object(dlg, "accept"):
                dlg._on_accept()
            self.assertEqual(cfg_auto.agy_model, "auto")
            self.assertEqual(cfg_auto.agy_script_model, "auto")
            self.assertEqual(cfg_auto.codex_model, "auto")
            self.assertEqual(cfg_auto.openai_model, "auto")
            self.assertEqual(cfg_auto.gemini_model, "auto")
        finally:
            dlg.deleteLater()

    def test_qa_models_never_leak_literal_auto_and_qa_combos_exclude_auto(self):
        from bp2sw.gemini_agent import GeminiBlueprintAgent
        from bp2sw.openai_agent import CodexCLIAgent, OpenAICompatibleAgent

        cfg_oai = AppConfig(openai_model="auto", openai_qa_model="")
        self.assertEqual(OpenAICompatibleAgent(cfg_oai)._model_for_qa(), "gpt-4.1-mini")
        cfg_oai_explicit = AppConfig(openai_model="auto", openai_qa_model="auto")
        self.assertEqual(OpenAICompatibleAgent(cfg_oai_explicit)._model_for_qa(), "gpt-4.1-mini")

        cfg_cdx = AppConfig(codex_model="auto", codex_qa_model="")
        self.assertEqual(CodexCLIAgent(cfg_cdx)._model_for_qa(), "")
        cfg_cdx_explicit = AppConfig(codex_model="auto", codex_qa_model="auto")
        self.assertEqual(CodexCLIAgent(cfg_cdx_explicit)._model_for_qa(), "")

        # _run_codex must strip literal "auto" so "-m auto" is never passed
        with tempfile.TemporaryDirectory() as tmp:
            recorded_cmd = {}
            fake_proc = MagicMock()
            fake_proc.returncode = 0
            fake_proc.communicate.return_value = ('{"ok":true}', "")
            cdx_agent = CodexCLIAgent(cfg_cdx, ignore_global_cancel=True)
            with patch.object(CodexCLIAgent, "resolve_codex_binary", return_value="codex"), \
                 patch("bp2sw.openai_agent.subprocess.Popen", side_effect=lambda cmd, **kw: (recorded_cmd.setdefault("cmd", cmd) and fake_proc)):
                cdx_agent._run_codex(prompt="hi", image_paths=[], model_name="auto", work_dir=Path(tmp))
            self.assertNotIn("-m", recorded_cmd["cmd"])
            self.assertNotIn("auto", recorded_cmd["cmd"])

        # Gemini QA must fall back from literal "auto" to gemini-helium
        with tempfile.TemporaryDirectory() as tmp:
            from PIL import Image
            img_p = Path(tmp) / "orig.png"
            drw_p = Path(tmp) / "drw.png"
            Image.new("RGB", (32, 32), color=(255, 255, 255)).save(img_p)
            Image.new("RGB", (32, 32), color=(255, 255, 255)).save(drw_p)
            cfg_gem = AppConfig(gemini_model="auto", qa_model="auto", gemini_api_key="test-key")
            gem_agent = GeminiBlueprintAgent(cfg_gem)
            fake_client = MagicMock()
            fake_interaction = MagicMock()
            fake_interaction.output_text = QAReport(passed=True, score=90, summary="ok").model_dump_json()
            fake_interaction.usage = None
            fake_client.interactions.create.return_value = fake_interaction
            with patch.object(gem_agent, "_build_client", return_value=fake_client):
                gem_agent.qa_compare_drawing(str(img_p), 0, str(drw_p))
            self.assertEqual(fake_client.interactions.create.call_args.kwargs["model"], "gemini-helium")

        # SettingsDialog QA dropdowns must exclude auto sentinel and display label
        _ensure_qapp()
        dlg = SettingsDialog(AppConfig(openai_model="auto", codex_model="auto", gemini_model="auto"))
        try:
            for cb in (dlg.cb_openai_qa_model, dlg.cb_codex_qa_model, dlg.cb_qa_model):
                items = [cb.itemText(i) for i in range(cb.count())]
                self.assertNotIn(AUTO_MODEL_SENTINEL, items)
                self.assertNotIn(AUTO_MODEL_DISPLAY, items)
        finally:
            dlg.deleteLater()

    def test_agent_auto_routing_prompt_rules_and_timeout_floor(self):
        self.assertIn("SelectByRay", CUSTOM_SCRIPT_SYSTEM_PROMPT)
        self.assertIn("u = +X, v = -Z", CUSTOM_SCRIPT_SYSTEM_PROMPT)
        self.assertIn("u = -Z, v = +Y", CUSTOM_SCRIPT_SYSTEM_PROMPT)
        self.assertIn("0.1~0.5mm", CUSTOM_SCRIPT_SYSTEM_PROMPT)

        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "BED_A1_钻孔图.png"
            from PIL import Image
            Image.new("RGB", (64, 64), color=(255, 255, 255)).save(img)
            cfg = AppConfig(
                output_dir=tmp,
                agy_model="auto",
                agy_script_model="auto",
                timeout_ms=240000,
            )
            agent = AntigravityCLIAgent(cfg, ignore_global_cancel=True)
            logs = []
            captured = {}

            def _fake_run_agy(prompt, schema_path, add_dirs, progress_cb=None, agent_name=None, cancel_event=None, model_override=None, timeout_floor_s=0):
                captured["prompt"] = prompt
                captured["model_override"] = model_override
                captured["timeout_floor_s"] = timeout_floor_s
                return {
                    "drawing_number": "B-01",
                    "part_name": "床身",
                    "category": "custom_script",
                }

            with patch.object(agent, "_run_agy", side_effect=_fake_run_agy):
                spec, _ = agent.analyze_blueprint(
                    str(img),
                    bom_hint={"part_name": "床身木模", "weight_kg": 120.0},
                    progress_cb=logs.append,
                )
            self.assertEqual(captured["model_override"], "gemini-4-neon-high")
            self.assertEqual(captured["timeout_floor_s"], 480)
            self.assertTrue(any("[自动挡]" in ln for ln in logs))

            logs.clear()

            def _fake_run_agy_script(prompt, schema_path, add_dirs, progress_cb=None, agent_name=None, cancel_event=None, model_override=None, timeout_floor_s=0):
                captured["prompt"] = prompt
                captured["model_override"] = model_override
                captured["timeout_floor_s"] = timeout_floor_s
                return {"explanation": "ok", "python_code": "pass"}

            with patch.object(agent, "_run_agy", side_effect=_fake_run_agy_script):
                resp = agent.generate_custom_sw_script(
                    spec,
                    previous_error="boss failed",
                    progress_cb=logs.append,
                )
            self.assertIsInstance(resp, CustomScriptResponse)
            self.assertTrue(any("[自动挡·返工升档]" in ln for ln in logs))
            self.assertIn("SelectByRay", captured["prompt"])
            self.assertIn("u = +X, v = -Z", captured["prompt"])
            self.assertIn("u = -Z, v = +Y", captured["prompt"])

            # Ensure _run_agy falls back from literal "auto" to DEFAULT_AGY_MODEL and enforces timeout floor
            recorded_cmd = {}
            fake_proc = MagicMock()
            fake_proc.returncode = 0
            fake_proc.communicate.return_value = ('{"status":"SUCCESS","response":"{\\"ok\\":true}"}', "")
            with patch.object(agent, "resolve_cli", return_value="agy"), \
                 patch.object(agent, "_resolve_agent_name", return_value=None), \
                 patch.object(agent, "_wait_for_spawn_slot"), \
                 patch("bp2sw.antigravity_agent.subprocess.Popen", side_effect=lambda cmd, **kw: (recorded_cmd.setdefault("cmd", cmd) and fake_proc)):
                agent._run_agy("hi", Path(tmp) / "s.json", [tmp], model_override="auto", timeout_floor_s=480)
            idx = recorded_cmd["cmd"].index("--model")
            self.assertEqual(recorded_cmd["cmd"][idx + 1], DEFAULT_AGY_MODEL)
            self.assertEqual(fake_proc.communicate.call_args.kwargs.get("timeout"), 480)

    def test_sheet_size_regex_matches_filename_only(self):
        # Parent directory containing A0/A1/A2/A3 must NOT trigger sheet-size complexity bonus
        base_score, base_tier, base_reasons, _ = assess_analyze_complexity(
            image_path="flat_washer.png",
            bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
        )
        posix_dir_score, posix_dir_tier, posix_dir_reasons, _ = assess_analyze_complexity(
            image_path="/path/A0_project/A1_batch/flat_washer.png",
            bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
        )
        win_dir_score, win_dir_tier, win_dir_reasons, _ = assess_analyze_complexity(
            image_path=r"C:\A2_drawings\A3+_folder\flat_washer.png",
            bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
        )
        self.assertEqual(posix_dir_score, base_score)
        self.assertEqual(posix_dir_tier, base_tier)
        self.assertFalse(any("图幅" in r for r in posix_dir_reasons))
        self.assertEqual(win_dir_score, base_score)
        self.assertEqual(win_dir_tier, base_tier)
        self.assertFalse(any("图幅" in r for r in win_dir_reasons))

        # Filename containing sheet size token MUST trigger +15 score and reason
        fn_a1_score, _, fn_a1_reasons, _ = assess_analyze_complexity(
            image_path="/path/project/flat_washer_A1.png",
            bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
        )
        self.assertEqual(fn_a1_score, base_score + 15)
        self.assertIn("图幅A1", fn_a1_reasons)

        fn_a3p_score, _, fn_a3p_reasons, _ = assess_analyze_complexity(
            image_path=r"C:\project\frame_A3+_rev2.png",
            bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
        )
        self.assertEqual(fn_a3p_score, base_score + 15)
        self.assertIn("图幅A3+", fn_a3p_reasons)

    def test_openai_codex_gemini_auto_routing_integration(self):
        import json
        from PIL import Image
        import bp2sw.gemini_agent as gem_mod
        import bp2sw.openai_agent as oai_mod
        from bp2sw.gemini_agent import GeminiBlueprintAgent
        from bp2sw.openai_agent import CodexCLIAgent, OpenAICompatibleAgent

        simple_spec = BlueprintSpec(
            drawing_number="S-01",
            part_name="平板固定片",
            category="custom_script",
            recommended_sheet_size="A4",
            drawing_annotations=[DrawingDimensionItem(label="100"), DrawingDimensionItem(label="50")],
            custom_geometry_summary="简单平板",
        )
        heavy_spec = BlueprintSpec(
            drawing_number="H-01",
            part_name="钣金焊接护盖",
            category="custom_script",
            recommended_sheet_size="A3",
            blueprint_weight_kg=65.0,
            drawing_views=DrawingViewPlan(need_top_view=True, need_side_view=True, need_section_aa=True),
            drawing_annotations=[DrawingDimensionItem(label=f"D{i}") for i in range(60)],
            machining_features={"blank_type": "焊接钣金", "hole_count": 16, "tapped_count": 6},
            custom_geometry_summary="包含多腔结构、斜筋、补强板、折弯护盖与油槽。" * 15,
        )

        with tempfile.TemporaryDirectory() as tmp:
            simple_img = Path(tmp) / "flat_washer.png"
            medium_img = Path(tmp) / "bracket.png"
            heavy_img = Path(tmp) / "BED_A1_钻孔图.png"
            Image.new("RGB", (64, 64), color=(255, 255, 255)).save(simple_img)
            Image.new("RGB", (64, 64), color=(255, 255, 255)).save(medium_img)
            Image.new("RGB", (64, 64), color=(255, 255, 255)).save(heavy_img)

            # 1) OpenAICompatibleAgent "auto" routing (analyze + script + escalation + timeout floor + guard)
            oai_calls: list[dict] = []

            class _FakeHTTPXClient:
                def __init__(self, *, timeout=None, proxy=None, trust_env=False):
                    self._timeout = timeout

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def post(self, url, headers=None, json=None):
                    oai_calls.append({"timeout": self._timeout, "payload": json})
                    sys_prompt = json["messages"][0]["content"]
                    if "python_code" in sys_prompt or "SelectByRay" in sys_prompt:
                        body = {"explanation": "ok", "python_code": "pass"}
                    else:
                        body = {
                            "drawing_number": "O-01",
                            "part_name": "件",
                            "category": "custom_script",
                        }
                    resp = MagicMock()
                    resp.status_code = 200
                    resp.text = ""
                    resp.json.return_value = {
                        "choices": [{"message": {"content": __import__("json").dumps(body, ensure_ascii=False)}}],
                        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                    }
                    return resp

            cfg_oai = AppConfig(
                ai_engine="openai_api",
                openai_api_key="sk-test-auto",
                openai_model="auto",
                openai_script_model="auto",
                timeout_ms=240000,
                output_dir=tmp,
            )
            oai_agent = OpenAICompatibleAgent(cfg_oai)
            oai_logs: list[str] = []
            with patch.object(oai_mod.httpx, "Client", _FakeHTTPXClient):
                # fast tier
                oai_agent.analyze_blueprint(
                    str(simple_img),
                    bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
                    auto_retry_upright=False,
                    progress_cb=oai_logs.append,
                )
                self.assertEqual(oai_calls[-1]["payload"]["model"], "gpt-4.1-mini")
                self.assertEqual(oai_calls[-1]["timeout"], 240.0)
                self.assertTrue(any("[自动挡]" in ln for ln in oai_logs))

                # fast -> balanced escalation on repair_feedback
                oai_logs.clear()
                oai_agent.analyze_blueprint(
                    str(simple_img),
                    bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
                    repair_feedback="外径偏差",
                    auto_retry_upright=False,
                    progress_cb=oai_logs.append,
                )
                self.assertEqual(oai_calls[-1]["payload"]["model"], "gpt-5.2")
                self.assertTrue(any("[自动挡·返工升档]" in ln for ln in oai_logs))

                # balanced tier (direct, non-escalated)
                oai_agent.analyze_blueprint(
                    str(medium_img),
                    bom_hint={"part_name": "支架", "weight_kg": 12.0},
                    auto_retry_upright=False,
                )
                self.assertEqual(oai_calls[-1]["payload"]["model"], "gpt-5.2")

                # high tier -> gpt-5.4 + 360s timeout floor
                oai_agent.analyze_blueprint(
                    str(heavy_img),
                    bom_hint={"part_name": "床身木模", "weight_kg": 180.0, "vector_summary": "实体: 520, SPLINE: 4"},
                    auto_retry_upright=False,
                )
                self.assertEqual(oai_calls[-1]["payload"]["model"], "gpt-5.4")
                self.assertEqual(oai_calls[-1]["timeout"], 360.0)

                # script fast -> balanced escalation -> high + prompt rules
                oai_agent.generate_custom_sw_script(simple_spec)
                self.assertEqual(oai_calls[-1]["payload"]["model"], "gpt-4.1-mini")
                sys_p = oai_calls[-1]["payload"]["messages"][0]["content"]
                self.assertIn("SelectByRay", sys_p)
                self.assertIn("u = +X, v = -Z", sys_p)
                self.assertIn("u = -Z, v = +Y", sys_p)
                self.assertIn("0.1~0.5mm", sys_p)

                oai_logs.clear()
                oai_agent.generate_custom_sw_script(
                    simple_spec, previous_error="拉伸失败", progress_cb=oai_logs.append
                )
                self.assertEqual(oai_calls[-1]["payload"]["model"], "gpt-5.2")
                self.assertTrue(any("[自动挡·返工升档]" in ln for ln in oai_logs))

                oai_agent.generate_custom_sw_script(heavy_spec)
                self.assertEqual(oai_calls[-1]["payload"]["model"], "gpt-5.4")
                self.assertEqual(oai_calls[-1]["timeout"], 360.0)

                # Direct _post_chat_json call must never send literal "auto"
                oai_agent._post_chat_json(
                    model="auto",
                    system_prompt="sys",
                    user_prompt="usr",
                    image_pairs=[],
                )
                self.assertNotEqual(oai_calls[-1]["payload"]["model"], "auto")
                self.assertEqual(oai_calls[-1]["payload"]["model"], "gpt-5.2")

            for c in oai_calls:
                self.assertNotEqual(c["payload"]["model"], "auto")

            # 2) CodexCLIAgent "auto" routing (analyze + script + escalation + prompt rules + timeout floor)
            cdx_calls: list[dict] = []

            def _fake_codex_popen(cmd, **kw):
                proc = MagicMock()
                proc.returncode = 0

                def _fake_comm(input=None, timeout=None):
                    cdx_calls.append({"cmd": list(cmd), "stdin": input or "", "timeout": timeout})
                    if "python_code" in (input or "") or "SelectByRay" in (input or ""):
                        payload = json.dumps({"explanation": "ok", "python_code": "pass"}, ensure_ascii=False)
                    else:
                        payload = json.dumps(
                            {"drawing_number": "C-01", "part_name": "件", "category": "custom_script"},
                            ensure_ascii=False,
                        )
                    return payload, ""

                proc.communicate.side_effect = _fake_comm
                return proc

            cfg_cdx = AppConfig(
                ai_engine="codex_cli",
                codex_model="auto",
                codex_script_model="auto",
                timeout_ms=240000,
                output_dir=tmp,
            )
            cdx_agent = CodexCLIAgent(cfg_cdx, ignore_global_cancel=True)
            cdx_logs: list[str] = []
            with patch.object(CodexCLIAgent, "resolve_codex_binary", return_value="codex"), \
                 patch("bp2sw.openai_agent.subprocess.Popen", side_effect=_fake_codex_popen):
                cdx_agent.analyze_blueprint(
                    str(simple_img),
                    bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
                    auto_retry_upright=False,
                    progress_cb=cdx_logs.append,
                )
                self.assertEqual(cdx_calls[-1]["cmd"][cdx_calls[-1]["cmd"].index("-m") + 1], "gpt-5.2")
                self.assertEqual(cdx_calls[-1]["timeout"], 240.0)
                self.assertTrue(any("[自动挡]" in ln for ln in cdx_logs))

                cdx_logs.clear()
                cdx_agent.analyze_blueprint(
                    str(simple_img),
                    bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
                    repair_feedback="漏孔",
                    auto_retry_upright=False,
                    progress_cb=cdx_logs.append,
                )
                self.assertEqual(cdx_calls[-1]["cmd"][cdx_calls[-1]["cmd"].index("-m") + 1], "gpt-5.3-codex")
                self.assertEqual(cdx_calls[-1]["timeout"], 360.0)
                self.assertTrue(any("[自动挡·返工升档]" in ln for ln in cdx_logs))

                cdx_agent.analyze_blueprint(
                    str(medium_img),
                    bom_hint={"part_name": "支架", "weight_kg": 12.0},
                    auto_retry_upright=False,
                )
                self.assertEqual(cdx_calls[-1]["cmd"][cdx_calls[-1]["cmd"].index("-m") + 1], "gpt-5.3-codex")
                self.assertEqual(cdx_calls[-1]["timeout"], 360.0)

                cdx_agent.analyze_blueprint(
                    str(heavy_img),
                    bom_hint={"part_name": "床身木模", "weight_kg": 180.0, "vector_summary": "实体: 520, SPLINE: 4"},
                    auto_retry_upright=False,
                )
                self.assertEqual(cdx_calls[-1]["cmd"][cdx_calls[-1]["cmd"].index("-m") + 1], "gpt-5.4")
                self.assertEqual(cdx_calls[-1]["timeout"], 360.0)

                cdx_agent.generate_custom_sw_script(simple_spec)
                self.assertEqual(cdx_calls[-1]["cmd"][cdx_calls[-1]["cmd"].index("-m") + 1], "gpt-5.2")
                self.assertIn("SelectByRay", cdx_calls[-1]["stdin"])
                self.assertIn("u = +X, v = -Z", cdx_calls[-1]["stdin"])
                self.assertIn("u = -Z, v = +Y", cdx_calls[-1]["stdin"])
                self.assertIn("0.1~0.5mm", cdx_calls[-1]["stdin"])

                cdx_logs.clear()
                cdx_agent.generate_custom_sw_script(
                    simple_spec, previous_error="切除失败", progress_cb=cdx_logs.append
                )
                self.assertEqual(cdx_calls[-1]["cmd"][cdx_calls[-1]["cmd"].index("-m") + 1], "gpt-5.3-codex")
                self.assertEqual(cdx_calls[-1]["timeout"], 360.0)
                self.assertTrue(any("[自动挡·返工升档]" in ln for ln in cdx_logs))

                cdx_agent.generate_custom_sw_script(heavy_spec)
                self.assertEqual(cdx_calls[-1]["cmd"][cdx_calls[-1]["cmd"].index("-m") + 1], "gpt-5.4")
                self.assertEqual(cdx_calls[-1]["timeout"], 360.0)

            for c in cdx_calls:
                self.assertNotIn("auto", c["cmd"])

            # 3) GeminiBlueprintAgent "auto" routing (analyze + script + escalation + prompt rules + timeout floor)
            gem_calls: list[dict] = []

            class _FakeGenAIClient:
                def __init__(self, *, api_key=None, http_options=None):
                    self._http_options = dict(http_options or {})
                    self.interactions = self

                def create(self, **kwargs):
                    gem_calls.append({"http_options": self._http_options, "kwargs": kwargs})
                    sys_instr = kwargs.get("system_instruction", "")
                    if "SelectByRay" in sys_instr:
                        out = CustomScriptResponse(explanation="ok", python_code="pass").model_dump_json()
                    else:
                        out = BlueprintSpec(
                            drawing_number="G-01",
                            part_name="件",
                            category="custom_script",
                        ).model_dump_json()
                    inter = MagicMock()
                    inter.output_text = out
                    inter.usage = None
                    return inter

            cfg_gem = AppConfig(
                ai_engine="gemini_api",
                gemini_api_key="gem-test-auto",
                gemini_model="auto",
                timeout_ms=240000,
                output_dir=tmp,
            )
            gem_agent = GeminiBlueprintAgent(cfg_gem)
            gem_logs: list[str] = []
            with patch.object(gem_mod.genai, "Client", _FakeGenAIClient):
                gem_agent.analyze_blueprint(
                    str(simple_img),
                    bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
                    auto_retry_upright=False,
                    progress_cb=gem_logs.append,
                )
                self.assertEqual(gem_calls[-1]["kwargs"]["model"], "gemini-helium")
                self.assertEqual(gem_calls[-1]["http_options"]["timeout"], 240000)
                self.assertTrue(any("[自动挡]" in ln for ln in gem_logs))

                gem_logs.clear()
                gem_agent.analyze_blueprint(
                    str(simple_img),
                    bom_hint={"part_name": "平垫圈", "weight_kg": 0.05},
                    repair_feedback="尺寸偏差",
                    auto_retry_upright=False,
                    progress_cb=gem_logs.append,
                )
                self.assertEqual(gem_calls[-1]["kwargs"]["model"], "gemini-4-carbon")
                self.assertEqual(gem_calls[-1]["http_options"]["timeout"], 360000)
                self.assertTrue(any("[自动挡·返工升档]" in ln for ln in gem_logs))

                gem_agent.analyze_blueprint(
                    str(medium_img),
                    bom_hint={"part_name": "支架", "weight_kg": 12.0},
                    auto_retry_upright=False,
                )
                self.assertEqual(gem_calls[-1]["kwargs"]["model"], "gemini-4-carbon")
                self.assertEqual(gem_calls[-1]["http_options"]["timeout"], 360000)

                gem_agent.analyze_blueprint(
                    str(heavy_img),
                    bom_hint={"part_name": "床身木模", "weight_kg": 180.0, "vector_summary": "实体: 520, SPLINE: 4"},
                    auto_retry_upright=False,
                )
                self.assertEqual(gem_calls[-1]["kwargs"]["model"], "gemini-4-neon")
                self.assertEqual(gem_calls[-1]["http_options"]["timeout"], 360000)

                gem_agent.generate_custom_sw_script(simple_spec)
                self.assertEqual(gem_calls[-1]["kwargs"]["model"], "gemini-helium")
                self.assertIn("SelectByRay", gem_calls[-1]["kwargs"]["system_instruction"])
                self.assertIn("u = +X, v = -Z", gem_calls[-1]["kwargs"]["system_instruction"])
                self.assertIn("u = -Z, v = +Y", gem_calls[-1]["kwargs"]["system_instruction"])
                self.assertIn("0.1~0.5mm", gem_calls[-1]["kwargs"]["system_instruction"])

                gem_logs.clear()
                gem_agent.generate_custom_sw_script(
                    simple_spec, previous_error="凸台失败", progress_cb=gem_logs.append
                )
                self.assertEqual(gem_calls[-1]["kwargs"]["model"], "gemini-4-carbon")
                self.assertEqual(gem_calls[-1]["http_options"]["timeout"], 360000)
                self.assertTrue(any("[自动挡·返工升档]" in ln for ln in gem_logs))

                gem_agent.generate_custom_sw_script(heavy_spec)
                self.assertEqual(gem_calls[-1]["kwargs"]["model"], "gemini-4-neon")
                self.assertEqual(gem_calls[-1]["http_options"]["timeout"], 360000)

            for c in gem_calls:
                self.assertNotEqual(c["kwargs"]["model"], "auto")


class TestSolidWorksEngineQualityAndSelfRepair(unittest.TestCase):
    def test_extrude_boss_merge_false_fallback_and_double_failure(self):
        eng = SolidWorksEngine(AppConfig())
        eng._active_logs = []
        eng._failed_boss_count = 0
        eng._failed_feature_details = []

        doc = MagicMock()
        sentinel_feat = object()
        # First call (merge=True) returns None, second call (merge=False) succeeds
        doc.FeatureManager.FeatureExtrusion2.side_effect = [None, sentinel_feat]
        res = eng._extrude_boss(doc, "Sketch1", 10.0)
        self.assertIs(res, sentinel_feat)
        self.assertEqual(eng._failed_boss_count, 0)
        self.assertEqual(len(doc.FeatureManager.FeatureExtrusion2.call_args_list), 2)
        self.assertTrue(doc.FeatureManager.FeatureExtrusion2.call_args_list[0].args[17])
        self.assertFalse(doc.FeatureManager.FeatureExtrusion2.call_args_list[1].args[17])
        self.assertTrue(any("merge=False" in ln for ln in eng._active_logs))

        # Both calls return None -> increments failed_boss_count and logs detail
        doc.FeatureManager.FeatureExtrusion2.side_effect = [None, None]
        res2 = eng._extrude_boss(doc, "SketchBad", 15.0, mid_plane=True)
        self.assertIsNone(res2)
        self.assertEqual(eng._failed_boss_count, 1)
        self.assertTrue(any("SketchBad" in d for d in eng._failed_feature_details))

    def test_extrude_cut_failures_recorded(self):
        eng = SolidWorksEngine(AppConfig())
        eng._active_logs = []
        eng._failed_cut_count = 0
        eng._failed_feature_details = []
        doc = MagicMock()
        doc.FeatureManager.FeatureCut3.return_value = None

        self.assertIsNone(eng._extrude_cut_through_all(doc, "CutThrough1"))
        self.assertEqual(eng._failed_cut_count, 1)
        self.assertTrue(any("贯穿切除失败: CutThrough1" in d for d in eng._failed_feature_details))

        self.assertIsNone(eng._extrude_cut_blind(doc, "CutBlind1", 8.0))
        self.assertEqual(eng._failed_cut_count, 2)
        self.assertTrue(any("盲孔切除失败: CutBlind1" in d for d in eng._failed_feature_details))

    def test_hide_unconsumed_sketches(self):
        eng = SolidWorksEngine(AppConfig())
        sk_used = _FakeSketchFeat("SketchUsed")
        sk_orphan = _FakeSketchFeat("SketchOrphan")
        boss = _FakeSketchFeat("Boss1", feat_type="Extrusion", children=[sk_used], nxt=sk_orphan)
        sk_used._nxt = boss
        doc = MagicMock()
        doc.FirstFeature = sk_used

        hidden = eng._hide_unconsumed_sketches(doc)
        self.assertEqual(hidden, 1)
        self.assertEqual(len(sk_used.selected_calls), 0)
        self.assertEqual(len(sk_orphan.selected_calls), 1)
        doc.BlankSketch.assert_called_once()

    def test_select_view_entity_priority(self):
        eng = SolidWorksEngine(AppConfig())
        drw = MagicMock()
        ent = MagicMock()
        ent.Select4.return_value = True

        # 1. view.SelectEntity returns True -> wins without calling ent.Select4
        view_ok = MagicMock()
        view_ok.SelectEntity.return_value = True
        self.assertTrue(eng._select_view_entity(drw, view_ok, ent, append=False, fallback_pt_mm=(10.0, 20.0)))
        view_ok.SelectEntity.assert_called_once_with(ent, False)
        ent.Select4.assert_not_called()

        # 2. view.SelectEntity returns False -> falls back to ent.Select4
        view_fail = MagicMock()
        view_fail.SelectEntity.return_value = False
        self.assertTrue(eng._select_view_entity(drw, view_fail, ent, append=True, fallback_pt_mm=(10.0, 20.0)))
        ent.Select4.assert_called_once_with(True, None)

        # 3. Both return False -> falls back to SelectByID2
        ent.Select4.return_value = False
        drw.Extension.SelectByID2.return_value = True
        self.assertTrue(eng._select_view_entity(drw, view_fail, ent, append=False, fallback_pt_mm=(50.0, 60.0)))
        drw.Extension.SelectByID2.assert_called_once()

    def test_dimension_visible_view_entities_selectbyid2_fallback_preserves_cz(self):
        from bp2sw.sw_engine import _DimensionSlotAllocator

        eng = SolidWorksEngine(AppConfig())
        eng._active_assoc_dim_count = 0

        # Top view (XZ plane): model X -> sheet X, model Z -> sheet -Y, model Y -> view Z
        # Circle centered at (cx=0.02m, cy=0.0m, cz=0.05m), axis=(0, 1, 0), radius=0.01m (D=20mm)
        fake_curve = MagicMock()
        fake_curve.IsCircle = True
        fake_curve.CircleParams = (0.02, 0.0, 0.05, 0.0, 1.0, 0.0, 0.01)
        fake_ent = MagicMock()
        fake_ent.GetCurve.return_value = fake_curve
        fake_ent.Select4.return_value = False

        fake_view = MagicMock()
        fake_view.Name = "TopView"
        fake_view.SelectEntity.return_value = False
        fake_view.GetVisibleComponents = lambda: ["comp1"]
        fake_view.GetVisibleEntities2 = lambda comp, etype: [fake_ent] if etype == 1 else []
        # 3x3 rotation rows stored column-wise per SW ModelToViewTransform:
        # sx = s*(x*m[0] + y*m[3] + z*m[6]) + m[9]
        # sy = s*(x*m[1] + y*m[4] + z*m[7]) + m[10]
        # sz = s*(x*m[2] + y*m[5] + z*m[8]) + m[11]
        mt = MagicMock()
        scale = 0.5
        mt.ArrayData = [
            1.0, 0.0, 0.0,   # X axis -> sheet +X
            0.0, 0.0, 1.0,   # Y axis -> view +Z
            0.0, -1.0, 0.0,  # Z axis -> sheet -Y
            0.10, 0.20, 0.0, # translation (m)
            scale,
        ]
        fake_view.ModelToViewTransform = mt

        fake_drw = MagicMock()
        fake_drw.Extension.SelectByID2.return_value = True
        fake_drw.AddDimension2.return_value = _FakeDisplayDimLinear()
        spec = BlueprintSpec(drawing_number="CZ-01", part_name="箱体", category="custom_script")
        allocator = _DimensionSlotAllocator(420.0, 297.0)

        cnt, dimmed = eng._dimension_visible_view_entities(
            fake_drw, fake_view, (80.0, 120.0, 180.0, 220.0), allocator, spec
        )
        self.assertEqual(cnt, 1)
        self.assertIn(20.0, dimmed)
        # Expected projected center in meters:
        # sx = 0.5*(0.02*1) + 0.10 = 0.11m, rim +r*scale = 0.11 + 0.01*0.5 = 0.115m
        # sy = 0.5*(0.05*(-1)) + 0.20 = 0.175m (omitting cz_m would wrongly give 0.20m)
        sel_args = fake_drw.Extension.SelectByID2.call_args_list[0].args
        self.assertAlmostEqual(sel_args[2], 0.115, places=6)
        self.assertAlmostEqual(sel_args[3], 0.175, places=6)

    def test_dimension_visible_view_linear_edges(self):
        from bp2sw.sw_engine import _DimensionSlotAllocator

        eng = SolidWorksEngine(AppConfig())
        eng._active_assoc_dim_count = 0

        # 100mm x 40mm rectangle edges in meters
        e_left = _FakeLineEdge((0.0, 0.0, 0.0), (0.0, 0.04, 0.0))
        e_right = _FakeLineEdge((0.1, 0.0, 0.0), (0.1, 0.04, 0.0))
        e_bot = _FakeLineEdge((0.0, 0.0, 0.0), (0.1, 0.0, 0.0))
        e_top = _FakeLineEdge((0.0, 0.04, 0.0), (0.1, 0.04, 0.0))

        fake_view = MagicMock()
        fake_view.Name = "FrontView"
        fake_view.SelectEntity.side_effect = lambda ent, append: True
        fake_view.GetVisibleComponents = lambda: ["comp1"]
        fake_view.GetVisibleEntities2 = lambda comp, etype: [e_left, e_right, e_bot, e_top] if etype == 1 else []
        mt = MagicMock()
        mt.ArrayData = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.05, 0.05, 0.0, 1.0]
        fake_view.ModelToViewTransform = mt

        fake_drw = MagicMock()
        fake_drw.AddDimension2.return_value = _FakeDisplayDimLinear()
        allocator = _DimensionSlotAllocator(420.0, 297.0)
        spec = BlueprintSpec(drawing_number="L-01", part_name="壳体", category="custom_script")
        seen_spans = []
        created = eng._dimension_visible_view_linear_edges(
            fake_drw, fake_view, (50.0, 50.0, 150.0, 90.0), allocator, spec, seen_spans_mm=seen_spans
        )
        self.assertEqual(created, 2)
        self.assertEqual(eng._active_assoc_dim_count, 2)
        self.assertEqual(len(seen_spans), 2)

        # Duplicate spans skipped on subsequent view
        created_dup = eng._dimension_visible_view_linear_edges(
            fake_drw, fake_view, (200.0, 50.0, 300.0, 90.0), allocator, spec, seen_spans_mm=seen_spans
        )
        self.assertEqual(created_dup, 0)

        # Bogus angular dimension rejected
        fake_drw.AddDimension2.return_value = _FakeDisplayDimAngular()
        created_ang = eng._dimension_visible_view_linear_edges(
            fake_drw, fake_view, (50.0, 50.0, 150.0, 90.0), allocator, spec, seen_spans_mm=[]
        )
        self.assertEqual(created_ang, 0)

    def test_classify_qa_and_quality_score_failed_boss(self):
        rep_pass = QAReport(passed=True, score=95, geometry_3d_score=95, drawing_2d_score=95, summary="ok")
        self.assertEqual(
            classify_qa_repair_action(rep_pass, mass_diff_pct=0.0, failed_boss_count=1),
            "rebuild_3d",
        )
        self.assertEqual(
            classify_qa_repair_action(rep_pass, mass_diff_pct=0.0, failed_boss_count=0),
            "none",
        )

        with tempfile.TemporaryDirectory() as tmp:
            p_prt = Path(tmp) / "a.SLDPRT"
            p_drw = Path(tmp) / "a.SLDDRW"
            p_prt.write_bytes(b"1")
            p_drw.write_bytes(b"1")
            spec_json = BlueprintSpec(drawing_number="Q-01", part_name="护盖", category="custom_script").model_dump_json()
            t_ok = TaskRecord(
                task_id="t1", image_path=str(p_prt), sw_status="完成",
                part_path=str(p_prt), drawing_path=str(p_drw), spec_json=spec_json,
                mass_diff_pct=1.0, failed_boss_count=0,
            )
            t_bad = t_ok.model_copy(update={"failed_boss_count": 2})
            s_ok = compute_task_quality_score(t_ok).score
            s_bad = compute_task_quality_score(t_bad).score
            assert s_ok is not None and s_bad is not None
            self.assertLess(s_bad, s_ok)

    def test_worker_silent_failure_auto_repair_loop(self):
        cfg = AppConfig(ai_engine="antigravity_cli", auto_repair_script_retries=1)
        worker = SolidWorksQueueWorker(cfg)
        logs = []
        finished = []
        worker._emit_task_log = lambda tid, msg, project_id="": logs.append(msg)
        worker._emit_task_finished = lambda tid, out, script, project_id="": finished.append((out, script))
        worker._emit_task_failed = lambda tid, err, project_id="": self.fail(f"unexpected fail: {err}")

        spec = BlueprintSpec(drawing_number="R-01", part_name="护盖", category="custom_script")
        task = TaskRecord(
            task_id="t1",
            drawing_number="R-01",
            image_path="",
            spec_json=spec.model_dump_json(),
            custom_script="# v1",
        )
        out_bad = BuildOutput(
            part_path="a.SLDPRT", drawing_path="", pdf_path="", preview_3d_path="", preview_drw_path="",
            calculated_mass_kg=1.0, features=[], log_lines=[],
            failed_boss_count=1, failed_feature_details=["凸台拉伸失败: BossSk"],
        )
        out_good = BuildOutput(
            part_path="a.SLDPRT", drawing_path="", pdf_path="", preview_3d_path="", preview_drw_path="",
            calculated_mass_kg=1.0, features=[], log_lines=[],
            failed_boss_count=0, failed_cut_count=0,
        )
        fake_agent = MagicMock()
        fake_agent.generate_custom_sw_script.return_value = CustomScriptResponse(
            explanation="fixed", python_code="# v2"
        )
        fake_agent.consume_usage.return_value = None

        with patch("bp2sw.workers._can_use_ai_script", return_value=True), \
             patch("bp2sw.workers._make_agent", return_value=fake_agent), \
             patch("bp2sw.workers._call_build_part_and_drawing", side_effect=[out_bad, out_good]):
            worker._execute_build_task(
                MagicMock(),
                task,
                cfg,
                0,
                threading.Event(),
                worker_idx=0,
                project_id="",
                use_remote=False,
            )
        self.assertEqual(fake_agent.generate_custom_sw_script.call_count, 1)
        prev_err = fake_agent.generate_custom_sw_script.call_args.kwargs["previous_error"]
        self.assertIn("BossSk", prev_err)
        self.assertTrue(any("[自动修复]" in ln for ln in logs))
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0][1], "# v2")

        # _emit_build_quality_warnings logs failed_boss_count and details
        warn_logs = []
        worker._emit_task_log = lambda tid, msg, project_id="": warn_logs.append(msg)
        _emit_build_quality_warnings(worker, "t1", "", out_bad)
        self.assertTrue(any("1 处凸台拉伸特征失败" in ln for ln in warn_logs))
        self.assertTrue(any("BossSk" in ln for ln in warn_logs))

    def test_worker_silent_failure_repair_error_preserves_completed_build(self):
        cfg = AppConfig(ai_engine="antigravity_cli", auto_repair_script_retries=1)
        worker = SolidWorksQueueWorker(cfg)
        logs = []
        finished = []
        failed = []
        worker._emit_task_log = lambda tid, msg, project_id="": logs.append(msg)
        worker._emit_task_finished = lambda tid, out, script, project_id="": finished.append((out, script))
        worker._emit_task_failed = lambda tid, err, project_id="": failed.append(err)

        spec = BlueprintSpec(drawing_number="R-02", part_name="护盖", category="custom_script")
        task = TaskRecord(
            task_id="t2",
            drawing_number="R-02",
            image_path="",
            spec_json=spec.model_dump_json(),
            custom_script="# v1",
        )
        out_bad = BuildOutput(
            part_path="b.SLDPRT", drawing_path="b.SLDDRW", pdf_path="", preview_3d_path="", preview_drw_path="",
            calculated_mass_kg=1.2, features=["Boss0"], log_lines=[],
            failed_boss_count=1, failed_feature_details=["凸台拉伸失败: BossSk2"],
        )
        fake_agent = MagicMock()
        fake_agent.generate_custom_sw_script.side_effect = RuntimeError("HTTP 503 service unavailable")
        fake_agent.consume_usage.return_value = None

        with patch("bp2sw.workers._can_use_ai_script", return_value=True), \
             patch("bp2sw.workers._make_agent", return_value=fake_agent), \
             patch("bp2sw.workers._call_build_part_and_drawing", return_value=out_bad):
            worker._execute_build_task(
                MagicMock(),
                task,
                cfg,
                0,
                threading.Event(),
                worker_idx=0,
                project_id="",
                use_remote=False,
            )
        self.assertEqual(failed, [])
        self.assertEqual(len(finished), 1)
        self.assertIs(finished[0][0], out_bad)
        self.assertEqual(finished[0][1], "# v1")
        self.assertTrue(any("已保留当前已完成建模结果" in ln and "HTTP 503" in ln for ln in logs))

    def test_main_window_reannotate_2d_capped_at_one_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "bp.png"
            img.write_bytes(b"png")

            # Backward compatibility: legacy serialized JSON without qa_reannotate_round loads cleanly as 0
            legacy_json = '{"task_id": "leg", "image_path": "", "qa_repair_round": 2}'
            leg_task = TaskRecord.model_validate_json(legacy_json)
            self.assertEqual(leg_task.qa_repair_round, 2)
            self.assertEqual(leg_task.qa_reannotate_round, 0)
            self.assertEqual(TaskRecord(task_id="neg", image_path="", qa_reannotate_round=-3).qa_reannotate_round, 0)
            rt_task = TaskRecord.model_validate_json(
                TaskRecord(task_id="rt", image_path="", qa_reannotate_round=1).model_dump_json()
            )
            self.assertEqual(rt_task.qa_reannotate_round, 1)

            # 1) Prior rebuild_3d rounds (even at auto_qa_repair_rounds limit) must NOT block the 1 independent reannotate_2d round
            task = TaskRecord(
                task_id="t1",
                drawing_number="D-01",
                image_path=str(img),
                mass_diff_pct=1.0,
                qa_repair_round=2,
                qa_reannotate_round=0,
            )
            fake_win = MagicMock()
            fake_win._closing = False
            fake_win.task_map = {"t1": task}
            fake_win.cfg = AppConfig(
                ai_engine="antigravity_cli",
                auto_qa_after_sw=True,
                auto_qa_repair_rounds=2,
                qa_pass_score_threshold=85,
            )
            fake_win._queues_cancelled = False
            fake_win._is_cli_engine_cancelled.return_value = False
            fake_win._quota_breaker_tripped = False
            fake_win._check_engine_ready.return_value = True
            fake_win._qa_repair_pending_build = set()
            logged = []
            fake_win.log.side_effect = logged.append

            report_2d = QAReport(
                passed=False,
                score=72,
                geometry_3d_score=92,
                drawing_2d_score=50,
                summary="2D漏标",
                issues=[QAIssue(severity="warning", description="2D视图漏标尺寸", category="drawing_2d")],
            )
            MainWindow._on_qa_finished(fake_win, "t1", report_2d)
            fake_win._dispatch_sw.assert_called_once_with([task], high_priority=True, repair_mode="reannotate_2d")
            self.assertEqual(task.qa_reannotate_round, 1)
            self.assertEqual(task.qa_repair_round, 2)  # rebuild_3d counter untouched

            # 2) Second reannotate_2d attempt is capped at 1 round
            fake_win._dispatch_sw.reset_mock()
            logged.clear()
            MainWindow._on_qa_finished(fake_win, "t1", report_2d)
            fake_win._dispatch_sw.assert_not_called()
            self.assertEqual(task.qa_reannotate_round, 1)
            self.assertEqual(task.qa_repair_round, 2)
            self.assertTrue(any("2D 工程图已重出 1 轮，停止重复重出图" in ln for ln in logged))

            # 3) Running reannotate_2d must NOT consume rebuild_3d rounds
            task2 = TaskRecord(
                task_id="t2",
                drawing_number="D-02",
                image_path=str(img),
                mass_diff_pct=1.0,
                qa_repair_round=0,
                qa_reannotate_round=1,
            )
            fake_win.task_map["t2"] = task2
            report_3d = QAReport(
                passed=False,
                score=55,
                geometry_3d_score=50,
                drawing_2d_score=85,
                summary="3D缺失凸台",
                issues=[QAIssue(severity="critical", description="缺少侧凸台", category="geometry_3d")],
            )
            MainWindow._on_qa_finished(fake_win, "t2", report_3d)
            fake_win._dispatch_qa_repair_analyze.assert_called_once()
            self.assertEqual(task2.qa_repair_round, 1)
            self.assertEqual(task2.qa_reannotate_round, 1)

    def test_sw_remote_carries_failed_boss_fields(self):
        from bp2sw.sw_remote import RemoteSWModelingServer, RemoteSWClient
        spec = BlueprintSpec(drawing_number="SR-01", part_name="壳体", category="custom_script")
        out_stub = BuildOutput(
            part_path="", drawing_path="", pdf_path="", preview_3d_path="", preview_drw_path="",
            calculated_mass_kg=2.5, features=["Boss1"], log_lines=["log1"],
            failed_boss_count=2, failed_cut_count=1,
            failed_feature_details=["凸台拉伸失败: B1", "贯穿切除失败: C1"],
        )
        fake_engine = MagicMock()
        fake_engine.connect.return_value = (True, "ok")
        fake_engine.build_part_and_drawing.return_value = out_stub
        srv = RemoteSWModelingServer(
            host="127.0.0.1",
            port=0,
            token="tok",
            allow_unauthenticated=False,
            engine_factory=lambda _c: fake_engine,
        )
        host, port, tok = srv.start_in_background()
        try:
            cfg = AppConfig(sw_execution_mode="remote", sw_remote_url=f"http://{host}:{port}", sw_remote_token=tok)
            client = RemoteSWClient(cfg, poll_interval=0.05)
            got = client.build_part_and_drawing(cfg, spec)
            self.assertEqual(got.failed_boss_count, 2)
            self.assertEqual(got.failed_cut_count, 1)
            self.assertEqual(got.failed_feature_details, ["凸台拉伸失败: B1", "贯穿切除失败: C1"])
        finally:
            srv.stop()

    def test_sheet_size_regex_matches_basename_only(self):
        score_dir, _tier_dir, reasons_dir, _esc_dir = assess_analyze_complexity(
            image_path=r"C:\A3_archive\A1_folder\bolt.png",
        )
        self.assertFalse(any("图幅" in r for r in reasons_dir))

        score_file, _tier_file, reasons_file, _esc_file = assess_analyze_complexity(
            image_path=r"C:\archive\A3_housing.png",
        )
        self.assertTrue(any("图幅A3" in r for r in reasons_file))
        self.assertEqual(score_file, score_dir + 15)

    def test_auto_model_routing_openai_codex_gemini_and_qa_sanitization(self):
        from bp2sw.gemini_agent import GeminiBlueprintAgent
        from bp2sw.openai_agent import CodexCLIAgent, OpenAICompatibleAgent

        simple_spec = BlueprintSpec(
            drawing_number="S-01",
            part_name="平板",
            category="custom_script",
            custom_geometry_summary="平板 40x20x5",
        )
        heavy_spec = BlueprintSpec(
            drawing_number="H-01",
            part_name="本台床身木模",
            category="custom_script",
            custom_geometry_summary="铸件多腔斜筋阶梯轴承孔" * 30,
            recommended_sheet_size="A3",
            drawing_views=DrawingViewPlan(need_top_view=True, need_side_view=True, need_section_aa=True),
            machining_features={"hole_count": 16, "tapped_count": 6, "blank_type": "铸件"},
            blueprint_weight_kg=80.0,
        )

        # Tier mapping & escalation across openai_api, codex_cli, gemini_api
        for engine, expected_fast, expected_balanced, expected_high in (
            ("openai_api", "gpt-4.1-mini", "gpt-5.2", "gpt-5.4"),
            ("codex_cli", "gpt-5.2", "gpt-5.3-codex", "gpt-5.4"),
            ("gemini_api", "gemini-helium", "gemini-4-carbon", "gemini-4-neon"),
        ):
            d_fast = route_model_for_analyze(engine, image_path="bolt.png", bom_hint={"part_name": "垫片"})
            self.assertEqual(d_fast.tier, "fast")
            self.assertEqual(d_fast.model, expected_fast)
            self.assertFalse(d_fast.escalated)

            d_esc = route_model_for_analyze(
                engine,
                image_path="bolt.png",
                bom_hint={"part_name": "垫片"},
                repair_feedback="漏标孔径",
            )
            self.assertEqual(d_esc.tier, "balanced")
            self.assertEqual(d_esc.model, expected_balanced)
            self.assertTrue(d_esc.escalated)

            d_high = route_model_for_script(engine, spec=heavy_spec)
            self.assertEqual(d_high.tier, "high")
            self.assertEqual(d_high.model, expected_high)

            d_s_esc = route_model_for_script(engine, spec=simple_spec, previous_error="rebuild failed")
            self.assertEqual(d_s_esc.tier, "balanced")
            self.assertEqual(d_s_esc.model, expected_balanced)
            self.assertTrue(d_s_esc.escalated)

        # QA "auto" sanitization
        oai_agent = OpenAICompatibleAgent(AppConfig(ai_engine="openai_api", openai_model="auto", openai_qa_model="auto"))
        self.assertEqual(oai_agent._model_for_qa(), "gpt-4.1-mini")

        codex_agent = CodexCLIAgent(AppConfig(ai_engine="codex_cli", codex_model="auto", codex_qa_model="auto"))
        self.assertEqual(codex_agent._model_for_qa(), "")

        # GeminiBlueprintAgent.qa_compare_drawing sanitizes qa_model="auto" -> "gemini-helium"
        with tempfile.TemporaryDirectory() as tmp:
            from PIL import Image

            p_img = Path(tmp) / "orig.png"
            p_drw = Path(tmp) / "drw.png"
            Image.new("RGB", (8, 8), "white").save(p_img)
            Image.new("RGB", (8, 8), "white").save(p_drw)
            fake_interaction = MagicMock()
            fake_interaction.output_text = QAReport(passed=True, score=95, summary="ok").model_dump_json()
            fake_interaction.usage = None
            fake_client = MagicMock()
            fake_client.interactions.create.return_value = fake_interaction
            gem_agent = GeminiBlueprintAgent(
                AppConfig(ai_engine="gemini_api", gemini_api_key="test-key", gemini_model="auto", qa_model="auto")
            )
            with patch.object(gem_agent, "_build_client", return_value=fake_client):
                rep = gem_agent.qa_compare_drawing(str(p_img), 0, str(p_drw), spec=simple_spec)
            self.assertTrue(rep.passed)
            self.assertEqual(fake_client.interactions.create.call_args.kwargs["model"], "gemini-helium")


if __name__ == "__main__":
    unittest.main()
