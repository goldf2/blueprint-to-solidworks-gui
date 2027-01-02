"""Unit tests for per-task stubborn rework model escalation and SolidWorks drawing fixes."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtWidgets import QApplication

from bp2sw.config import AppConfig
from bp2sw.gui.settings_dialog import SettingsDialog
from bp2sw.model_router import (
    _is_already_high_tier_model,
    assess_analyze_complexity,
    assess_script_complexity,
    resolve_stubborn_escalation_model,
    route_model_for_analyze,
    route_model_for_script,
)
from bp2sw.schemas import (
    BlueprintSpec,
    CustomScriptResponse,
    PlateSpec,
    ScriptPatchResponse,
    TaskRecord,
    TokenUsageStats,
)
from bp2sw.sw_engine import (
    BuildOutput,
    SolidWorksEngine,
    _TRACKED_SOLID_FEATURE_TYPES,
    format_drawing_tech_notes_lines,
)
from bp2sw.workers import (
    GeminiAnalyzeRunnable,
    SolidWorksQueueWorker,
    _resolve_stubborn_task_ai_cfg,
)


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


def _make_dummy_png(path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (128, 96), (245, 245, 245))
    img.save(path, format="PNG")
    img.close()
    return str(path)


def _make_simple_spec(
    dno: str = "DEMO-101",
    *,
    category: str = "custom_script",
    technical_notes: list[str] | None = None,
    heat_treatment: str = "",
) -> BlueprintSpec:
    return BlueprintSpec(
        drawing_number=dno,
        part_name="示例垫片",
        material="Q235-A",
        category=category,
        plate=(
            PlateSpec(length_mm=60.0, width_mm=40.0, thickness_mm=6.0)
            if category == "plate_with_holes"
            else None
        ),
        custom_geometry_summary="简单矩形平板，含两处安装通孔" if category == "custom_script" else None,
        technical_notes=list(technical_notes or []),
        heat_treatment=heat_treatment,
    )


def _make_stub_build_output(part_path: str = "", drw_path: str = "") -> BuildOutput:
    return BuildOutput(
        part_path=part_path,
        drawing_path=drw_path,
        pdf_path="",
        preview_3d_path="",
        preview_drw_path="",
        calculated_mass_kg=0.42,
        features=["Boss-Extrude1(Extrusion)"],
        log_lines=["ok"],
    )


class _FakeFeature:
    def __init__(self, name: str, feat_type: str, nxt: "_FakeFeature | None" = None):
        self.Name = name
        self._feat_type = feat_type
        self._nxt = nxt

    def GetTypeName2(self) -> str:
        return self._feat_type

    def GetNextFeature(self) -> "_FakeFeature | None":
        return self._nxt


class _FakeDoc:
    def __init__(self, first_feature: _FakeFeature | None, title: str = "demo.SLDPRT"):
        self.FirstFeature = first_feature
        self._title = title

    def GetTitle(self) -> str:
        return self._title

    def GetPartBox(self, _use_solid: bool):
        return (0.0, 0.0, 0.0, 0.1, 0.06, 0.02)

    def CloseDoc(self) -> None:
        return None


class TestStubbornEscalationRouter(unittest.TestCase):
    def test_already_high_tier_helper(self) -> None:
        self.assertFalse(_is_already_high_tier_model("antigravity_cli", ""))
        self.assertFalse(_is_already_high_tier_model("antigravity_cli", "gemini-helium-medium"))
        self.assertTrue(_is_already_high_tier_model("antigravity_cli", "gemini-4-neon-high"))
        self.assertTrue(_is_already_high_tier_model("antigravity_cli", "gemini-4-carbon-high"))
        self.assertTrue(_is_already_high_tier_model("gemini_api", "gemini-4-neon"))
        self.assertTrue(_is_already_high_tier_model("openai_api", "gpt-5.4"))
        self.assertTrue(_is_already_high_tier_model("openai_api", "o3"))
        self.assertTrue(_is_already_high_tier_model("openai_api", "o3-mini"))
        self.assertTrue(_is_already_high_tier_model("openai_api", "o3-pro"))
        self.assertTrue(_is_already_high_tier_model("openai_api", "openai/o3-mini"))
        self.assertFalse(_is_already_high_tier_model("openai_api", "pro3"))
        self.assertFalse(_is_already_high_tier_model("openai_api", "turbo3"))
        self.assertFalse(_is_already_high_tier_model("openai_api", "model-v03"))
        self.assertFalse(_is_already_high_tier_model("openai_api", "gpt-4o3-mini"))
        self.assertTrue(_is_already_high_tier_model("codex_cli", "claude-opus-4"))
        self.assertFalse(_is_already_high_tier_model("codex_cli", "gpt-5.2"))

    def test_resolve_stubborn_escalation_matrix(self) -> None:
        # Normal tasks never escalate.
        self.assertIsNone(
            resolve_stubborn_escalation_model(
                "antigravity_cli", "gemini-helium-medium", 240000, rework_fail_count=0, qa_repair_round=0
            )
        )
        self.assertIsNone(
            resolve_stubborn_escalation_model(
                "antigravity_cli", "gemini-helium-medium", 240000, rework_fail_count=0, qa_repair_round=1
            )
        )

        # Supported engines escalate when rework_fail_count >= 1 or qa_repair_round >= 2.
        cases = [
            ("antigravity_cli", "gemini-helium-medium", 240000, "gemini-4-neon-high", 480000),
            ("gemini_api", "gemini-helium", 240000, "gemini-4-neon", 360000),
            ("openai_api", "gpt-4.1-mini", 240000, "gpt-5.4", 360000),
            ("codex_cli", "gpt-5.2", 240000, "gpt-5.4", 360000),
        ]
        for eng, cur_model, base_ms, expected_model, expected_ms in cases:
            res_rw = resolve_stubborn_escalation_model(
                eng, cur_model, base_ms, rework_fail_count=1, qa_repair_round=0
            )
            self.assertIsNotNone(res_rw, msg=f"{eng} should escalate on rework_fail_count=1")
            assert res_rw is not None
            self.assertEqual(res_rw[0], expected_model)
            self.assertEqual(res_rw[1], expected_ms)
            self.assertIn("返工后仍未通过×1", res_rw[2])

            res_qa = resolve_stubborn_escalation_model(
                eng, cur_model, base_ms, rework_fail_count=0, qa_repair_round=2
            )
            self.assertIsNotNone(res_qa, msg=f"{eng} should escalate on qa_repair_round=2")
            assert res_qa is not None
            self.assertEqual(res_qa[0], expected_model)
            self.assertEqual(res_qa[1], expected_ms)
            self.assertIn("质检返工第2轮", res_qa[2])

        # Timeout preserves higher user base_timeout_ms.
        res_hi_timeout = resolve_stubborn_escalation_model(
            "openai_api", "gpt-4.1-mini", 600000, rework_fail_count=2
        )
        assert res_hi_timeout is not None
        self.assertEqual(res_hi_timeout[1], 600000)

        # Already high-tier models return None.
        for eng, hi_model in (
            ("antigravity_cli", "gemini-4-neon-high"),
            ("antigravity_cli", "gemini-4-carbon-high"),
            ("openai_api", "gpt-5.4"),
            ("codex_cli", "gpt-5.4"),
        ):
            self.assertIsNone(
                resolve_stubborn_escalation_model(
                    eng, hi_model, 240000, rework_fail_count=3, qa_repair_round=3
                )
            )

        # Local OpenAI and unsupported engines return None.
        self.assertIsNone(
            resolve_stubborn_escalation_model(
                "openai_api", "qwen2.5", 240000, rework_fail_count=2, is_local_openai=True
            )
        )
        self.assertIsNone(
            resolve_stubborn_escalation_model(
                "antigravity_bridge", "", 240000, rework_fail_count=2
            )
        )

    def test_route_and_assess_force_high_on_rework_fail(self) -> None:
        spec = _make_simple_spec()

        _s0, t0, _r0, e0 = assess_analyze_complexity(
            image_path="示例垫片.png", probe_image=False, rework_fail_count=0
        )
        self.assertEqual(t0, "fast")
        self.assertFalse(e0)

        dec_a = route_model_for_analyze(
            "antigravity_cli",
            240000,
            image_path="示例垫片.png",
            probe_image=False,
            rework_fail_count=1,
        )
        self.assertEqual(dec_a.tier, "high")
        self.assertTrue(dec_a.escalated)
        self.assertEqual(dec_a.model, "gemini-4-neon-high")
        self.assertTrue(any("顽固件返工失败×1直升高配" in r for r in dec_a.reasons))

        _ss0, ts0, _rs0, es0 = assess_script_complexity(spec=spec, rework_fail_count=0)
        self.assertEqual(ts0, "fast")
        self.assertFalse(es0)

        dec_s = route_model_for_script(
            "antigravity_cli",
            240000,
            spec=spec,
            rework_fail_count=1,
        )
        self.assertEqual(dec_s.tier, "high")
        self.assertTrue(dec_s.escalated)
        self.assertEqual(dec_s.model, "gemini-4-neon-high")
        self.assertTrue(any("顽固件返工失败×1直升高配" in r for r in dec_s.reasons))

    def test_defensive_parsing_for_edge_inputs(self) -> None:
        spec = _make_simple_spec()
        non_triggering = (-1, None, "abc", True, float("nan"), float("inf"))
        for bad in non_triggering:
            self.assertIsNone(
                resolve_stubborn_escalation_model(
                    "antigravity_cli",
                    "gemini-helium-medium",
                    240000,
                    rework_fail_count=bad,  # type: ignore[arg-type]
                    qa_repair_round=bad,  # type: ignore[arg-type]
                ),
                msg=f"Expected None for rework/qa={bad!r}",
            )
            _sa, ta, _ra, ea = assess_analyze_complexity(
                image_path="示例垫片.png",
                probe_image=False,
                rework_fail_count=bad,  # type: ignore[arg-type]
            )
            self.assertEqual(ta, "fast")
            self.assertFalse(ea)
            _ss, ts, _rs, es = assess_script_complexity(
                spec=spec,
                rework_fail_count=bad,  # type: ignore[arg-type]
            )
            self.assertEqual(ts, "fast")
            self.assertFalse(es)

        # Numeric string "2" triggers escalation cleanly.
        res_str = resolve_stubborn_escalation_model(
            "antigravity_cli",
            "gemini-helium-medium",
            240000,
            rework_fail_count="2",  # type: ignore[arg-type]
        )
        self.assertIsNotNone(res_str)
        assert res_str is not None
        self.assertEqual(res_str[0], "gemini-4-neon-high")
        self.assertIn("返工后仍未通过×2", res_str[2])

        dec_a_str = route_model_for_analyze(
            "antigravity_cli",
            240000,
            image_path="示例垫片.png",
            probe_image=False,
            rework_fail_count="2",  # type: ignore[arg-type]
        )
        self.assertEqual(dec_a_str.tier, "high")
        self.assertTrue(dec_a_str.escalated)
        self.assertTrue(any("顽固件返工失败×2直升高配" in r for r in dec_a_str.reasons))

        dec_s_str = route_model_for_script(
            "antigravity_cli",
            240000,
            spec=spec,
            rework_fail_count="2",  # type: ignore[arg-type]
        )
        self.assertEqual(dec_s_str.tier, "high")
        self.assertTrue(dec_s_str.escalated)

        # Invalid base_timeout_ms falls back to 240000 -> high-tier floor 480000.
        for bad_t in (-5000, 0, None, "abc", True, float("nan"), float("inf")):
            res_t = resolve_stubborn_escalation_model(
                "antigravity_cli",
                "gemini-helium-medium",
                bad_t,  # type: ignore[arg-type]
                rework_fail_count=1,
            )
            self.assertIsNotNone(res_t)
            assert res_t is not None
            self.assertEqual(res_t[1], 480000, msg=f"bad base_timeout_ms={bad_t!r}")

        # Valid string base_timeout_ms larger than floor is preserved.
        res_t_str = resolve_stubborn_escalation_model(
            "openai_api",
            "gpt-4.1-mini",
            "600000",  # type: ignore[arg-type]
            rework_fail_count=1,
        )
        assert res_t_str is not None
        self.assertEqual(res_t_str[1], 600000)


class TestPerTaskEscalationIsolation(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_qapp()
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_test_esc_"))
        self.img_path = _make_dummy_png(self.tmp_dir / "DEMO-101.png")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_helper_does_not_mutate_base_cfg_and_respects_toggle(self) -> None:
        base_cfg = AppConfig(
            ai_engine="antigravity_cli",
            agy_model="gemini-helium-medium",
            agy_script_model="gemini-helium-low",
            timeout_ms=240000,
            auto_escalate_stubborn_rework=True,
        )
        stubborn = TaskRecord(task_id="A", image_path=self.img_path, rework_fail_count=1)
        esc_cfg, esc_msg = _resolve_stubborn_task_ai_cfg(base_cfg, stubborn, stage="script")
        self.assertIsNot(esc_cfg, base_cfg)
        self.assertEqual(esc_cfg.agy_model, "gemini-4-neon-high")
        self.assertEqual(esc_cfg.agy_script_model, "gemini-4-neon-high")
        self.assertEqual(esc_cfg.timeout_ms, 480000)
        self.assertIn("[顽固件单件升档]", esc_msg)
        self.assertEqual(base_cfg.agy_model, "gemini-helium-medium")
        self.assertEqual(base_cfg.agy_script_model, "gemini-helium-low")
        self.assertEqual(base_cfg.timeout_ms, 240000)

        disabled_cfg = AppConfig(
            ai_engine="antigravity_cli",
            agy_model="gemini-helium-medium",
            agy_script_model="gemini-helium-low",
            auto_escalate_stubborn_rework=False,
        )
        same_cfg, no_msg = _resolve_stubborn_task_ai_cfg(disabled_cfg, stubborn, stage="script")
        self.assertIs(same_cfg, disabled_cfg)
        self.assertEqual(no_msg, "")

    def test_analyze_runnable_isolates_stubborn_task_a_from_normal_task_b(self) -> None:
        shared_cfg = AppConfig(
            ai_engine="antigravity_cli",
            agy_model="gemini-helium-medium",
            agy_script_model="gemini-helium-medium",
            timeout_ms=240000,
            auto_spec_self_check_retries=0,
            auto_escalate_stubborn_rework=True,
        )
        task_a = TaskRecord(task_id="stubborn-a", image_path=self.img_path, rework_fail_count=1)
        task_b = TaskRecord(task_id="normal-b", image_path=self.img_path, rework_fail_count=0)
        captured_models: list[str] = []
        progress_by_tid: dict[str, list[str]] = {"stubborn-a": [], "normal-b": []}

        def fake_make_agent(cfg: AppConfig, *, ignore_global_cancel: bool = False):
            captured_models.append(cfg.agy_model)
            agent = MagicMock()
            agent.analyze_blueprint.return_value = (_make_simple_spec(), 0)
            agent.consume_usage.return_value = None
            return agent

        with patch("bp2sw.workers._make_agent", side_effect=fake_make_agent):
            for t in (task_a, task_b):
                runnable = GeminiAnalyzeRunnable(shared_cfg, t)
                runnable.signals.progress.connect(
                    lambda tid, msg: progress_by_tid.setdefault(tid, []).append(msg)
                )
                runnable.run()

        self.assertEqual(captured_models, ["gemini-4-neon-high", "gemini-helium-medium"])
        self.assertEqual(shared_cfg.agy_model, "gemini-helium-medium")
        self.assertTrue(any("[顽固件单件升档]" in m for m in progress_by_tid["stubborn-a"]))
        self.assertFalse(any("[顽固件单件升档]" in m for m in progress_by_tid["normal-b"]))

    def test_analyze_runnable_split_high_analyze_low_script_escalates_stage2(self) -> None:
        shared_cfg = AppConfig(
            ai_engine="antigravity_cli",
            agy_model="gemini-4-neon-high",
            agy_script_model="gemini-helium-low",
            timeout_ms=240000,
            auto_spec_self_check_retries=0,
            pregenerate_custom_script_on_analyze=True,
            auto_escalate_stubborn_rework=True,
        )
        task = TaskRecord(task_id="split-a", image_path=self.img_path, rework_fail_count=1)
        captured_calls: list[tuple[str, str]] = []
        progress_msgs: list[str] = []
        finished_codes: list[str] = []

        def fake_make_agent(cfg: AppConfig, *, ignore_global_cancel: bool = False):
            captured_calls.append((cfg.agy_model, cfg.agy_script_model))
            agent = MagicMock()
            if len(captured_calls) == 1:
                agent.analyze_blueprint.return_value = (_make_simple_spec(), 0)
                agent.consume_usage.return_value = TokenUsageStats(input_tokens=10, output_tokens=5)
            else:
                agent.generate_custom_sw_script.return_value = CustomScriptResponse(
                    python_code="def build(sw, doc, s): pass",
                    explanation="escalated stage2",
                )
                agent.consume_usage.return_value = TokenUsageStats(input_tokens=20, output_tokens=15)
            return agent

        with patch("bp2sw.workers._make_agent", side_effect=fake_make_agent):
            runnable = GeminiAnalyzeRunnable(shared_cfg, task)
            runnable.signals.progress.connect(lambda _tid, msg: progress_msgs.append(msg))
            runnable.signals.finished.connect(
                lambda _tid, _spec, _rot, _val, code: finished_codes.append(code)
            )
            runnable.run()

        self.assertEqual(
            captured_calls,
            [
                ("gemini-4-neon-high", "gemini-helium-low"),
                ("gemini-4-neon-high", "gemini-4-neon-high"),
            ],
        )
        self.assertEqual(shared_cfg.agy_model, "gemini-4-neon-high")
        self.assertEqual(shared_cfg.agy_script_model, "gemini-helium-low")
        self.assertEqual(finished_codes, ["def build(sw, doc, s): pass"])
        self.assertEqual(runnable.last_usage.input_tokens, 30)
        self.assertEqual(runnable.last_usage.output_tokens, 20)
        self.assertTrue(any("[顽固件单件升档]" in m for m in progress_msgs))

    def test_build_task_isolates_rework_regeneration_and_toggle(self) -> None:
        base_cfg = AppConfig(
            ai_engine="antigravity_cli",
            agy_model="gemini-helium-medium",
            agy_script_model="gemini-helium-low",
            timeout_ms=240000,
            auto_repair_script_retries=0,
            auto_escalate_stubborn_rework=True,
        )
        worker = SolidWorksQueueWorker(base_cfg)
        spec_json = _make_simple_spec().model_dump_json()

        task_a = TaskRecord(
            task_id="A",
            image_path=self.img_path,
            spec_json=spec_json,
            custom_script="def build(sw, doc, s): pass",
            rework_pending=True,
            qa_last_issues="请补强左侧凸台",
            rework_fail_count=1,
        )
        task_b = TaskRecord(
            task_id="B",
            image_path=self.img_path,
            spec_json=spec_json,
            custom_script="def build(sw, doc, s): pass",
            rework_pending=True,
            qa_last_issues="微调孔距",
            rework_fail_count=0,
        )
        captured: list[tuple[str, str]] = []
        logs: list[tuple[str, str]] = []
        worker.task_log.connect(lambda tid, msg: logs.append((tid, msg)))

        def fake_make_agent(cfg: AppConfig, *, ignore_global_cancel: bool = False):
            captured.append((cfg.agy_model, cfg.agy_script_model))
            agent = MagicMock()
            agent.generate_custom_sw_script.return_value = CustomScriptResponse(
                python_code="def build(sw, doc, s): pass",
                explanation="stub script",
            )
            agent.consume_usage.return_value = None
            return agent

        fake_engine = MagicMock()
        fake_engine.connected_pid = None
        fake_engine._owns_sw_process = False
        fake_engine.build_part_and_drawing.return_value = _make_stub_build_output()

        with (
            patch("bp2sw.workers._can_use_ai_script", return_value=True),
            patch("bp2sw.workers._make_agent", side_effect=fake_make_agent),
        ):
            err_a = worker._execute_build_task(
                fake_engine, task_a, base_cfg, worker._build_generation, threading.Event(), worker_idx=0
            )
            err_b = worker._execute_build_task(
                fake_engine, task_b, base_cfg, worker._build_generation, threading.Event(), worker_idx=0
            )

        self.assertIsNone(err_a)
        self.assertIsNone(err_b)
        self.assertEqual(
            captured,
            [
                ("gemini-4-neon-high", "gemini-4-neon-high"),
                ("gemini-helium-medium", "gemini-helium-low"),
            ],
        )
        self.assertEqual(base_cfg.agy_model, "gemini-helium-medium")
        self.assertEqual(base_cfg.agy_script_model, "gemini-helium-low")
        self.assertEqual(worker.cfg.agy_model, "gemini-helium-medium")
        self.assertTrue(any(tid == "A" and "[顽固件单件升档]" in m for tid, m in logs))
        self.assertFalse(any(tid == "B" and "[顽固件单件升档]" in m for tid, m in logs))

        # With toggle disabled, stubborn Task A stays on original low-cost model.
        captured.clear()
        logs.clear()
        off_cfg = AppConfig(
            ai_engine="antigravity_cli",
            agy_model="gemini-helium-medium",
            agy_script_model="gemini-helium-low",
            timeout_ms=240000,
            auto_repair_script_retries=0,
            auto_escalate_stubborn_rework=False,
        )
        with (
            patch("bp2sw.workers._can_use_ai_script", return_value=True),
            patch("bp2sw.workers._make_agent", side_effect=fake_make_agent),
        ):
            err_off = worker._execute_build_task(
                fake_engine, task_a, off_cfg, worker._build_generation, threading.Event(), worker_idx=0
            )
        self.assertIsNone(err_off)
        self.assertEqual(captured, [("gemini-helium-medium", "gemini-helium-low")])
        self.assertFalse(any("[顽固件单件升档]" in m for _tid, m in logs))

    def test_build_task_patch_3d_isolates_stubborn_from_normal(self) -> None:
        base_cfg = AppConfig(
            ai_engine="antigravity_cli",
            agy_model="gemini-helium-medium",
            agy_script_model="gemini-helium-low",
            timeout_ms=240000,
            auto_repair_script_retries=0,
            auto_escalate_stubborn_rework=True,
        )
        worker = SolidWorksQueueWorker(base_cfg)
        spec_json = _make_simple_spec().model_dump_json()

        base_script = "def build(sw, doc, s):\n    # STEP_1\n    x = 1\n"
        task_a = TaskRecord(
            task_id="PA",
            image_path=self.img_path,
            spec_json=spec_json,
            custom_script=base_script,
            rework_fail_count=1,
        )
        task_b = TaskRecord(
            task_id="PB",
            image_path=self.img_path,
            spec_json=spec_json,
            custom_script=base_script,
            rework_fail_count=0,
        )
        captured: list[str] = []

        def fake_make_agent(cfg: AppConfig, *, ignore_global_cancel: bool = False):
            captured.append(cfg.agy_script_model)
            agent = MagicMock()
            agent.patch_custom_sw_script.return_value = ScriptPatchResponse(
                explanation="调整参数",
                search_replace_blocks=[],
                append_code="",
                add_drawing_annotations=[],
            )
            agent.consume_usage.return_value = None
            return agent

        fake_engine = MagicMock()
        fake_engine.connected_pid = None
        fake_engine._owns_sw_process = False
        fake_engine.build_part_and_drawing.return_value = _make_stub_build_output()

        with (
            patch("bp2sw.workers._can_use_ai_script", return_value=True),
            patch("bp2sw.workers._make_agent", side_effect=fake_make_agent),
            patch("bp2sw.workers.apply_script_patch", return_value=(base_script, "replace")),
        ):
            worker._task_repair_modes["PA"] = "patch_3d"
            err_a = worker._execute_build_task(
                fake_engine, task_a, base_cfg, worker._build_generation, threading.Event(), worker_idx=0
            )
            worker._task_repair_modes["PB"] = "patch_3d"
            err_b = worker._execute_build_task(
                fake_engine, task_b, base_cfg, worker._build_generation, threading.Event(), worker_idx=0
            )

        self.assertIsNone(err_a)
        self.assertIsNone(err_b)
        self.assertEqual(captured, ["gemini-4-neon-high", "gemini-helium-low"])
        self.assertEqual(base_cfg.agy_script_model, "gemini-helium-low")

    def test_clean_already_scripted_build_emits_no_escalation_log(self) -> None:
        base_cfg = AppConfig(
            ai_engine="antigravity_cli",
            agy_model="gemini-helium-medium",
            agy_script_model="gemini-helium-low",
            auto_escalate_stubborn_rework=True,
        )
        worker = SolidWorksQueueWorker(base_cfg)
        task = TaskRecord(
            task_id="clean-stubborn",
            image_path=self.img_path,
            spec_json=_make_simple_spec().model_dump_json(),
            custom_script="def build(sw, doc, s): pass",
            rework_fail_count=2,
            rework_pending=False,
        )
        logs: list[str] = []
        worker.task_log.connect(lambda _tid, msg: logs.append(msg))
        fake_engine = MagicMock()
        fake_engine.connected_pid = None
        fake_engine._owns_sw_process = False
        fake_engine.build_part_and_drawing.return_value = _make_stub_build_output()

        with patch("bp2sw.workers._make_agent") as mk_agent:
            err = worker._execute_build_task(
                fake_engine, task, base_cfg, worker._build_generation, threading.Event(), worker_idx=0
            )

        self.assertIsNone(err)
        mk_agent.assert_not_called()
        self.assertFalse(any("[顽固件单件升档]" in m for m in logs))

    def test_prefetch_uses_ephemeral_high_tier_clone(self) -> None:
        cfg_snap = AppConfig(
            ai_engine="antigravity_cli",
            agy_model="gemini-helium-medium",
            agy_script_model="gemini-helium-low",
            timeout_ms=240000,
            auto_escalate_stubborn_rework=True,
        )
        worker = SolidWorksQueueWorker(cfg_snap)
        spec = _make_simple_spec()
        task = TaskRecord(
            task_id="PF-A",
            image_path=self.img_path,
            spec_json=spec.model_dump_json(),
            rework_fail_count=1,
        )
        captured: list[str] = []

        def fake_make_agent(cfg: AppConfig, *, ignore_global_cancel: bool = False):
            captured.append(cfg.agy_script_model)
            agent = MagicMock()
            agent.generate_custom_sw_script.return_value = CustomScriptResponse(
                python_code="def build(sw, doc, s): pass",
                explanation="stub script",
            )
            agent.consume_usage.return_value = None
            return agent

        with patch("bp2sw.workers._make_agent", side_effect=fake_make_agent):
            code = worker._run_prefetch(
                "PF-A", worker._build_generation, task, spec, cfg_snap, threading.Event()
            )

        self.assertIn("def build", code)
        self.assertEqual(captured, ["gemini-4-neon-high"])
        self.assertEqual(cfg_snap.agy_script_model, "gemini-helium-low")


class TestSwEngineFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="bp2sw_test_swfix_"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_tracked_solid_feature_types_and_has_revolve_flag(self) -> None:
        for ft in ("CutRevolution", "RevCut", "Sweep", "SweptCut", "Loft", "LoftCut", "HoleWzd"):
            self.assertIn(ft, _TRACKED_SOLID_FEATURE_TYPES)

        part_file = self.tmp_dir / "part.SLDPRT"
        part_file.write_bytes(b"stub")
        feat_chain = _FakeFeature(
            "Base",
            "Extrusion",
            _FakeFeature("CutRev1", "CutRevolution", None),
        )
        fake_doc = _FakeDoc(feat_chain)
        fake_sw = MagicMock()
        fake_sw.OpenDoc6.return_value = fake_doc
        fake_sw.GetDocuments.return_value = []
        fake_sw.GetOpenDocumentByName.return_value = None

        engine = SolidWorksEngine(AppConfig())
        engine.sw = fake_sw
        captured_view_names: dict = {}

        def fake_create_drw(_p, view_names, _spec, _drw, _pdf, _dwg, prev_drw, _logs):
            captured_view_names.update(view_names)
            return str(prev_drw)

        with (
            patch("bp2sw.sw_engine.pythoncom") as fake_com,
            patch("bp2sw.sw_engine.win32com") as fake_w32,
            patch.object(engine, "ensure_connected"),
            patch.object(engine, "_headless_build_guard") as fake_guard,
            patch.object(engine, "_hide_reference_planes"),
            patch.object(engine, "_hide_sketches"),
            patch.object(engine, "_count_unconsumed_sketches", return_value=0),
            patch.object(engine, "_compute_doc_mass_kg", return_value=1.25),
            patch.object(engine, "_resolve_model_view_names", return_value={"front": "*Front"}),
            patch.object(engine, "_select_preferred_front_view_key", return_value="front"),
            patch.object(engine, "_inspect_brep_circle_axes", return_value=[]),
            patch.object(engine, "_create_gb_drawing", side_effect=fake_create_drw),
            patch.object(engine, "_safe_close_doc"),
        ):
            fake_com.VT_BYREF = 1
            fake_com.VT_I4 = 2
            fake_w32.client.VARIANT.return_value = MagicMock(value=0)
            fake_guard.return_value.__enter__.return_value = None
            fake_guard.return_value.__exit__.return_value = False
            out = engine.rebuild_drawing_only(
                part_file,
                _make_simple_spec(),
                self.tmp_dir / "out.SLDDRW",
                self.tmp_dir / "out.pdf",
                "",
                self.tmp_dir / "out.png",
            )

        self.assertIn("CutRev1(CutRevolution)", out.features)
        self.assertFalse(any("(Revolution)" in x for x in out.features))
        self.assertFalse(captured_view_names.get("_has_revolve", True))

    def test_format_drawing_tech_notes_dedup_and_fallback(self) -> None:
        verbose_tol_a = (
            "1. 未注公差尺寸按下列范围执行：0~6 允许偏差±0.1，6~30 允许偏差±0.2，"
            "30~120 允许偏差±0.3，120~400 允许偏差±0.5，其余未注表面按一般机加工要求执行并检验合格入库。"
        )
        verbose_tol_b = (
            "3. 一般公差表说明：0-6mm 允许偏差±0.10，6-30mm 允许偏差±0.20，30-100mm 允许偏差±0.30，"
            "100-300mm 允许偏差±0.50，所有未标注线性尺寸与外径尺寸及孔加工尺寸均按此公差表规定逐项检验合格。"
        )
        spec = _make_simple_spec(
            technical_notes=[
                verbose_tol_a,
                "2. 调质处理 HRC28~32",
                verbose_tol_b,
                "4. 锐边倒钝",
            ]
        )
        tech_lines, sanitized_user = format_drawing_tech_notes_lines(spec)
        expected_condensed = "未注线性/外径/孔加工一般公差按原图公差表(GB/T 1804-m)"
        self.assertEqual(
            sanitized_user,
            [expected_condensed, "调质处理 HRC28~32", "锐边倒钝"],
        )
        self.assertEqual(
            tech_lines,
            [
                "技术要求：",
                f"1. {expected_condensed}",
                "2. 调质处理 HRC28~32",
                "3. 锐边倒钝",
            ],
        )

        # Fallback when notes are empty or all blank after cleaning.
        blank_spec = _make_simple_spec(
            technical_notes=["1.   ", "   \n\t "],
            heat_treatment="正火处理",
        )
        fb_lines, fb_user = format_drawing_tech_notes_lines(blank_spec)
        self.assertEqual(fb_user, [])
        self.assertEqual(fb_lines[0], "技术要求：")
        self.assertIn("材料：Q235-A", fb_lines[1])
        self.assertIn("正火处理", fb_lines[2])
        self.assertIn("GB/T 1804-m", fb_lines[3])


class TestSettingsDialogStubbornToggle(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_qapp()

    def test_checkbox_loads_and_saves_auto_escalate_stubborn_rework(self) -> None:
        cfg = AppConfig(auto_escalate_stubborn_rework=True)
        with patch.object(AppConfig, "save_preserving_shell_session") as mock_save:
            dlg = SettingsDialog(cfg)
            self.assertTrue(dlg.chk_escalate_stubborn.isChecked())
            dlg.chk_escalate_stubborn.setChecked(False)
            dlg._on_accept()
            self.assertFalse(cfg.auto_escalate_stubborn_rework)
            mock_save.assert_called_once()
            dlg.deleteLater()

        with patch.object(AppConfig, "save_preserving_shell_session") as mock_save2:
            dlg2 = SettingsDialog(cfg)
            self.assertFalse(dlg2.chk_escalate_stubborn.isChecked())
            dlg2.chk_escalate_stubborn.setChecked(True)
            dlg2._on_accept()
            self.assertTrue(cfg.auto_escalate_stubborn_rework)
            mock_save2.assert_called_once()
            dlg2.deleteLater()


if __name__ == "__main__":
    unittest.main()
