"""Unit tests for Track A2: dual-angle 3D preview, auto-front orientation,
real SolidWorks entity dimensioning, compact feature notes, 3D quality guard,
and multi-image dual-angle QA agent wiring.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

from bp2sw.config import AppConfig
from bp2sw.image_utils import compose_dual_3d_preview, compose_qa_comparison_sheet
from bp2sw.physics_validator import classify_qa_repair_action
from bp2sw.quality_score import compute_task_quality_score
from bp2sw.schemas import (
    BlueprintSpec,
    DrawingDimensionItem,
    PlateSpec,
    QAIssue,
    QAReport,
    TaskRecord,
)
from bp2sw.sw_engine import BuildOutput, SolidWorksEngine


_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F5FF"
    "\U0001F600-\U0001F64F"
    "\U0001F680-\U0001F6FF"
    "\U0001F700-\U0001F77F"
    "\U0001F780-\U0001F7FF"
    "\U0001F800-\U0001F8FF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002600-\U000026FF"
    "\U00002700-\U000027BF"
    "]+",
    flags=re.UNICODE,
)


def _make_png(path: Path, size=(320, 240), color=(230, 235, 245)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, color)
    try:
        im.save(path, format="PNG")
    finally:
        im.close()
    return path


class _FakeCurve:
    def __init__(self, is_circle: bool, params=None, as_properties: bool = False):
        self._is_circle = is_circle
        self._params = params
        if as_properties:
            self.IsCircle = is_circle
            self.CircleParams = params
        else:
            self.IsCircle = lambda: is_circle
            self.CircleParams = lambda: params


class _FakeEdge:
    def __init__(self, curve: _FakeCurve, *, select_ok: bool = True):
        self._curve = curve
        self.select_ok = select_ok
        self.select_calls = []

    def GetCurve(self):
        return self._curve

    def Select4(self, append: bool, mark):
        self.select_calls.append((append, mark))
        return self.select_ok


class _FakeBody:
    def __init__(self, edges):
        self._edges = edges

    def GetEdges(self):
        return self._edges


class _FakePartDocForBRep:
    def __init__(self, bodies):
        self._bodies = bodies

    def GetBodies2(self, body_type: int, visible_only: bool):
        assert body_type == 0 and visible_only is True
        return self._bodies


class _FakeDisplayDim:
    def __init__(self):
        self.texts = {}
        self.Type2 = 2  # linear/diameter, not angular (3)

    def SetText(self, which: int, text: str):
        self.texts[which] = text

    def GetText(self, which: int):
        return self.texts.get(which, "")

    def GetDimension2(self, idx: int):
        d = MagicMock()
        d.GetType = lambda: 0
        return d


class TestTrackA2Schemas(unittest.TestCase):
    def test_schema_defaults_and_backward_compat(self):
        spec = BlueprintSpec(
            drawing_number="P-200",
            part_name="齿轮盖",
            category="custom_script",
        )
        self.assertIsNone(spec.machining_features)

        spec_with_mf = BlueprintSpec(
            drawing_number="P-201",
            part_name="斜齿轮",
            category="custom_script",
            machining_features={
                "blank_type": "forged_ring",
                "gear_teeth": 42,
                "gear_module": 4.0,
                "hole_count": 8,
                "tapped_count": 4,
                "keyway": True,
                "oil_groove": False,
            },
        )
        self.assertEqual(spec_with_mf.machining_features["gear_teeth"], 42)
        roundtrip = BlueprintSpec.model_validate_json(spec_with_mf.model_dump_json())
        self.assertEqual(roundtrip.machining_features["gear_module"], 4.0)

        task = TaskRecord(task_id="t1", image_path="a.png")
        self.assertEqual(task.preview_3d_back_path, "")
        self.assertEqual(task.failed_cut_count, 0)
        self.assertEqual(task.unconsumed_sketch_count, 0)

        task_coerced = TaskRecord(
            task_id="t2",
            image_path="a.png",
            failed_cut_count=-3,
            unconsumed_sketch_count="5",
        )
        self.assertEqual(task_coerced.failed_cut_count, 0)
        self.assertEqual(task_coerced.unconsumed_sketch_count, 5)

        out = BuildOutput(
            part_path="p.SLDPRT",
            drawing_path="",
            pdf_path="",
            preview_3d_path="p_3d.png",
            preview_drw_path="",
            calculated_mass_kg=1.2,
            features=[],
            log_lines=[],
        )
        self.assertEqual(out.preview_3d_back_path, "")


class TestAutoFrontAndBRepAxes(unittest.TestCase):
    def test_select_preferred_front_view_key(self):
        # bbox_raw in mm: z in [0, 100], z_mid = 50, margin = 10 -> neg < 40, pos > 60
        bbox_mm = (0.0, 0.0, 0.0, 200.0, 200.0, 100.0)
        edges_back_richer = [
            _FakeEdge(_FakeCurve(True, (0.0, 0.0, 0.010, 0.0, 0.0, 1.0, 0.050))),
            _FakeEdge(_FakeCurve(True, (0.0, 0.0, 0.020, 0.0, 0.0, 1.0, 0.015), as_properties=True)),
            _FakeEdge(_FakeCurve(True, (0.0, 0.0, 0.095, 0.0, 0.0, 1.0, 0.040))),
        ]
        doc_back = _FakePartDocForBRep([_FakeBody(edges_back_richer)])
        self.assertEqual(SolidWorksEngine._select_preferred_front_view_key(doc_back, bbox_mm), "back")

        edges_front_equal = [
            _FakeEdge(_FakeCurve(True, (0.0, 0.0, 0.010, 0.0, 0.0, 1.0, 0.050))),
            _FakeEdge(_FakeCurve(True, (0.0, 0.0, 0.090, 0.0, 0.0, 1.0, 0.050))),
        ]
        doc_eq = _FakePartDocForBRep([_FakeBody(edges_front_equal)])
        self.assertEqual(SolidWorksEngine._select_preferred_front_view_key(doc_eq, bbox_mm), "front")

        # Zero dz / None / empty bodies / exception all fall back to "front"
        self.assertEqual(
            SolidWorksEngine._select_preferred_front_view_key(doc_back, (0, 0, 5, 10, 10, 5)), "front"
        )
        self.assertEqual(SolidWorksEngine._select_preferred_front_view_key(doc_back, None), "front")
        self.assertEqual(
            SolidWorksEngine._select_preferred_front_view_key(_FakePartDocForBRep([]), bbox_mm), "front"
        )
        broken_doc = MagicMock()
        broken_doc.GetBodies2.side_effect = RuntimeError("COM fail")
        self.assertEqual(SolidWorksEngine._select_preferred_front_view_key(broken_doc, bbox_mm), "front")

    def test_resolve_model_view_names_includes_back(self):
        eng = SolidWorksEngine(AppConfig())
        part_doc = MagicMock()
        part_doc.GetModelViewNames = lambda: ["*Front", "*Back", "*Left", "*Right", "*Top", "*Isometric"]
        names = eng._resolve_model_view_names(part_doc)
        self.assertEqual(names["back"], "*Back")
        self.assertEqual(names["front"], "*Front")

        zh_doc = MagicMock()
        zh_doc.GetModelViewNames = lambda: ["*前视", "*后视", "*左视", "*右视", "*上视", "*等轴测"]
        zh_names = eng._resolve_model_view_names(zh_doc)
        self.assertEqual(zh_names["back"], "*后视")

    def test_inspect_brep_circle_axes(self):
        edges = [
            _FakeEdge(_FakeCurve(True, (0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.050))),
            _FakeEdge(_FakeCurve(True, (0.0, 0.0, 0.030, 0.0, 0.0, 1.0, 0.030))),
            _FakeEdge(_FakeCurve(True, (0.020, 0.050, 0.015, 0.0, 0.95, 0.0, 0.008))),
            _FakeEdge(_FakeCurve(False, None)),
        ]
        doc = _FakePartDocForBRep([_FakeBody(edges)])
        info = SolidWorksEngine._inspect_brep_circle_axes(doc)
        self.assertEqual(info["z_axis_count"], 2)
        self.assertEqual(info["y_axis_count"], 1)
        self.assertTrue(info["has_top_axis_circles"])
        self.assertTrue(info["has_multi_depth_z_bores"])


class TestDual3DPreviewAndComparisonSheet(unittest.TestCase):
    def test_compose_dual_3d_preview_and_atomic_write(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            front = _make_png(root / "f.png", size=(400, 300), color=(220, 100, 100))
            back = _make_png(root / "b.png", size=(400, 300), color=(100, 100, 220))
            dst = root / "out" / "dual.png"

            res = compose_dual_3d_preview(str(front), str(back), str(dst), cell_w=300, cell_h=200)
            self.assertEqual(res, str(dst))
            self.assertTrue(dst.is_file())
            with Image.open(dst) as im:
                # 2 panels: 2*300 + 3*8 = 624, height = 200 + 36 + 2*8 = 252
                self.assertEqual(im.size, (624, 252))
                # Left body reddish, right body bluish
                lpx = im.getpixel((150, 150))
                rpx = im.getpixel((450, 150))
                self.assertGreater(lpx[0], lpx[2])
                self.assertGreater(rpx[2], rpx[0])

            # Identical back falls back cleanly to single panel
            dst_same = root / "out" / "dual_same.png"
            compose_dual_3d_preview(str(front), str(front), str(dst_same), cell_w=300, cell_h=200)
            with Image.open(dst_same) as im_s:
                self.assertEqual(im_s.size, (316, 252))

            # Missing back falls back cleanly to single panel
            dst_miss = root / "out" / "dual_miss.png"
            compose_dual_3d_preview(str(front), str(root / "missing.png"), str(dst_miss), cell_w=300, cell_h=200)
            with Image.open(dst_miss) as im_m:
                self.assertEqual(im_m.size, (316, 252))

    def test_compose_qa_comparison_sheet_with_optional_back(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            orig = _make_png(root / "orig.png", size=(400, 300), color=(255, 255, 255))
            crop = _make_png(root / "crop.png", size=(400, 300), color=(240, 250, 240))
            drw = _make_png(root / "drw.png", size=(400, 300), color=(240, 240, 255))
            p3d = _make_png(root / "p3d.png", size=(400, 300), color=(220, 100, 100))
            p3d_b = _make_png(root / "p3d_b.png", size=(400, 300), color=(100, 100, 220))

            s_compat = root / "s_compat.png"
            compose_qa_comparison_sheet(
                str(orig), 0, str(drw), str(s_compat),
                part_crop_path=str(crop), generated_3d_png_path=str(p3d),
                cell_w=300, cell_h=200,
            )
            with Image.open(s_compat) as imc:
                self.assertEqual(imc.size, (624, 496))

            s_dual = root / "s_dual.png"
            compose_qa_comparison_sheet(
                str(orig), 0, str(drw), str(s_dual),
                part_crop_path=str(crop),
                generated_3d_png_path=str(p3d),
                generated_3d_back_png_path=str(p3d_b),
                cell_w=300, cell_h=200,
            )
            with Image.open(s_dual) as imd:
                self.assertEqual(imd.size, (624, 496))
                # Bottom-right panel contains dual side-by-side: left red, right blue
                lpx = imd.getpixel((380, 380))
                rpx = imd.getpixel((540, 380))
                self.assertGreater(lpx[0], lpx[2])
                self.assertGreater(rpx[2], rpx[0])


class TestDualPreviewExportAndSwap(unittest.TestCase):
    def test_build_part_and_drawing_exports_back_preview_and_swaps(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                output_dir=td,
                export_sldprt=True,
                export_step=False,
                export_slddrw=False,
                export_pdf=False,
                export_dwg=False,
                sw_headless_mode=False,
            )
            eng = SolidWorksEngine(cfg)
            eng.connected_version = "34.0"
            eng._empty = None

            # Prepare mock doc with richer -Z circular edges -> preferred_front_key == "back"
            edges = [
                _FakeEdge(_FakeCurve(True, (0.0, 0.0, 0.005, 0.0, 0.0, 1.0, 0.04))),
                _FakeEdge(_FakeCurve(True, (0.0, 0.0, 0.010, 0.0, 0.0, 1.0, 0.02))),
                _FakeEdge(_FakeCurve(True, (0.0, 0.0, 0.095, 0.0, 0.0, 1.0, 0.03))),
            ]
            av = MagicMock()
            av.RotateAboutCenter = MagicMock()

            fake_doc = MagicMock()
            fake_doc.GetBodies2 = lambda bt, vo: [_FakeBody(edges)]
            fake_doc.GetPartBox = lambda b: (0.0, 0.0, 0.0, 0.1, 0.1, 0.1)
            fake_doc.GetModelViewNames = lambda: ["*Front", "*Back", "*Left", "*Right", "*Top", "*Isometric"]
            fake_doc.ActiveView = av
            fake_doc.FirstFeature = None
            fake_doc.GetTitle = lambda: "P-SWAP"
            fake_doc.Extension.CreateMassProperty2 = lambda: MagicMock(Mass=1.5, Recalculate=lambda: True)
            fake_doc.Extension.CustomPropertyManager = lambda _: MagicMock()
            fake_doc.EditRebuild3 = lambda: True
            fake_doc.ViewZoomtofit2 = lambda: True
            fake_doc.ShowNamedView2 = MagicMock()

            fake_sw = MagicMock()
            fake_sw.NewDocument.return_value = fake_doc
            eng.sw = fake_sw

            def fake_export(doc, png_path, label, logs):
                color = (10, 200, 10) if "背面" in label else (200, 10, 10)
                _make_png(Path(png_path), size=(80, 60), color=color)
                return png_path

            spec = BlueprintSpec(
                drawing_number="P-SWAP",
                part_name="反面件",
                category="plate_with_holes",
                plate=PlateSpec(length_mm=100, width_mm=100, thickness_mm=100),
            )
            with patch.object(eng, "ensure_connected"), \
                 patch.object(eng, "_resolve_template", return_value="tpl.prtdot"), \
                 patch.object(eng, "_build_plate"), \
                 patch.object(eng, "_apply_material"), \
                 patch.object(eng, "_hide_reference_planes"), \
                 patch.object(eng, "_hide_sketches"), \
                 patch.object(eng, "_count_unconsumed_sketches", return_value=0), \
                 patch.object(eng, "_save_doc_silent", return_value=True), \
                 patch.object(eng, "_safe_close_doc"), \
                 patch.object(eng, "_export_preview_png", side_effect=fake_export):
                out = eng.build_part_and_drawing(spec)

            av.RotateAboutCenter.assert_called_once_with(0.0, math.pi)
            self.assertTrue(out.preview_3d_back_path)
            self.assertTrue(os.path.isfile(out.preview_3d_path))
            self.assertTrue(os.path.isfile(out.preview_3d_back_path))
            # After swap, primary preview_3d holds the green back image
            with Image.open(out.preview_3d_path) as im_front:
                self.assertGreater(im_front.getpixel((40, 30))[1], im_front.getpixel((40, 30))[0])
            with Image.open(out.preview_3d_back_path) as im_back:
                self.assertGreater(im_back.getpixel((40, 30))[0], im_back.getpixel((40, 30))[1])


class TestEntityDimensioningAndNotes(unittest.TestCase):
    def test_dimension_visible_view_entities_grouping_selection_prefix_and_cap(self):
        from bp2sw.sw_engine import _DimensionSlotAllocator

        eng = SolidWorksEngine(AppConfig())
        eng._active_assoc_dim_count = 0

        # Build 10 distinct diameter groups + 1 tiny <3mm circle + 1 duplicate diameter within 0.15mm
        edges = []
        # Two M16/D16 bolt holes (one closer to center, one closer to perimeter)
        e_16_inner = _FakeEdge(_FakeCurve(True, (0.010, 0.0, 0.0, 0.0, 0.0, 1.0, 0.008)))
        e_16_outer = _FakeEdge(_FakeCurve(True, (0.090, 0.0, 0.0, 0.0, 0.0, 1.0, 0.00805)))
        edges.extend([e_16_inner, e_16_outer])
        # Tiny 2mm fillet circle (filtered out)
        e_tiny = _FakeEdge(_FakeCurve(True, (0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.001)))
        edges.append(e_tiny)
        # 9 more distinct diameters: 20, 30, 40, 50, 60, 70, 80, 100, 120 (total 10 groups -> capped at 8)
        for d in (20, 30, 40, 50, 60, 70, 80, 100, 120):
            edges.append(_FakeEdge(_FakeCurve(True, (0.05, 0.0, 0.0, 0.0, 0.0, 1.0, d / 2000.0))))

        fake_view = MagicMock()
        fake_view.Name = "FrontView"
        fake_view.GetVisibleComponents = lambda: ["comp1"]
        fake_view.GetVisibleEntities2 = lambda comp, etype: edges if etype == 1 else []

        # Identity transform with scale 1.0
        mt = MagicMock()
        mt.ArrayData = [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.1, 0.1, 0.0, 1.0]
        fake_view.ModelToViewTransform = mt

        created_dims = []
        centermarks = []
        fake_drw = MagicMock()
        fake_drw.AddDimension2.side_effect = lambda x, y, z: (
            created_dims.append((x, y, z, _FakeDisplayDim())) or created_dims[-1][3]
        )
        fake_drw.InsertCenterMark3.side_effect = lambda *args: centermarks.append(args)

        spec = BlueprintSpec(
            drawing_number="E-01",
            part_name="箱体",
            category="custom_script",
            drawing_annotations=[
                DrawingDimensionItem(label="Φ120", dim_type="diameter", value_mm=120.0, tolerance="H7"),
            ],
        )
        allocator = _DimensionSlotAllocator(420.0, 297.0)
        count, dimmed_dias = eng._dimension_visible_view_entities(
            fake_drw, fake_view, (80.0, 120.0, 180.0, 220.0), allocator, spec, max_groups=8, max_centermarks=6
        )
        self.assertEqual(count, 8)
        self.assertEqual(eng._active_assoc_dim_count, 8)
        self.assertEqual(len(created_dims), 8)
        self.assertEqual(len(centermarks), 6)
        # Largest bore 120 gets tolerance H7
        self.assertIn(120.0, dimmed_dias)
        self.assertEqual(created_dims[0][3].texts.get(2), " H7")
        # Tiny 2mm filtered out and 16mm ranked below top 8 largest
        self.assertNotIn(2.0, dimmed_dias)

        # Now run specifically with just the 2x16mm group to verify perimeter pick & "2-M16 " combined prefix
        eng._active_assoc_dim_count = 0
        e_16_inner.select_calls.clear()
        e_16_outer.select_calls.clear()
        created_dims.clear()
        fake_view.GetVisibleEntities2 = lambda comp, etype: [e_16_inner, e_16_outer]
        spec_thr = BlueprintSpec(
            drawing_number="E-02",
            part_name="孔板",
            category="custom_script",
            drawing_annotations=[
                DrawingDimensionItem(label="M16", dim_type="thread", value_mm=16.0, tolerance="6H"),
            ],
        )
        c2, d2 = eng._dimension_visible_view_entities(
            fake_drw, fake_view, (80.0, 120.0, 120.0, 160.0), allocator, spec_thr
        )
        self.assertEqual(c2, 1)
        self.assertEqual(len(e_16_outer.select_calls), 2)  # dim + centermark
        self.assertEqual(len(e_16_inner.select_calls), 0)
        self.assertEqual(created_dims[0][3].texts.get(1), "2-M16 ")
        self.assertEqual(created_dims[0][3].texts.get(2), " 6H")
        self.assertTrue(any(abs(v - 16.0) <= 0.15 for v in d2))

    def test_dimension_visible_view_entities_filters_edge_on_dedupes_rims_and_cross_view(self):
        from bp2sw.sw_engine import _DimensionSlotAllocator

        eng = SolidWorksEngine(AppConfig())
        eng._active_assoc_dim_count = 0

        # Near and far rims of the SAME through-hole (same X,Y, different Z) + 1 face-on Z-circle
        e_near = _FakeEdge(_FakeCurve(True, (0.040, 0.020, 0.050, 0.0, 0.0, 1.0, 0.020)))
        e_far = _FakeEdge(_FakeCurve(True, (0.040, 0.020, 0.000, 0.0, 0.0, 1.0, 0.020)))
        # Edge-on circle (X-axis normal, seen as straight line in Front Z-view)
        e_edge_on = _FakeEdge(_FakeCurve(True, (0.010, 0.010, 0.025, 1.0, 0.0, 0.0, 0.015)))

        fake_front = MagicMock()
        fake_front.Name = "FrontView"
        fake_front.GetVisibleComponents = lambda: ["comp1"]
        fake_front.GetVisibleEntities2 = lambda comp, etype: [e_far, e_near, e_edge_on] if etype == 1 else []
        fake_front.ModelToViewTransform = MagicMock(
            ArrayData=[1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 0.1, 0.1, 0.0, 1.0]
        )

        # Rotated Right view looking along X (view Z axis = [1, 0, 0])
        fake_right = MagicMock()
        fake_right.Name = "RightView"
        fake_right.GetVisibleComponents = lambda: ["comp1"]
        fake_right.GetVisibleEntities2 = lambda comp, etype: [e_near, e_far, e_edge_on] if etype == 1 else []
        fake_right.ModelToViewTransform = MagicMock(
            ArrayData=[0.0, 0.0, 1.0, 0.0, 1.0, 0.0, -1.0, 0.0, 0.0, 0.25, 0.1, 0.0, 1.0]
        )

        # Missing/degenerate ModelToViewTransform must skip gracefully
        fake_bad = MagicMock()
        fake_bad.Name = "BadView"
        fake_bad.GetVisibleComponents = lambda: ["comp1"]
        fake_bad.GetVisibleEntities2 = lambda comp, etype: [e_near] if etype == 1 else []
        fake_bad.ModelToViewTransform = None

        created_dims = []
        fake_drw = MagicMock()
        fake_drw.AddDimension2.side_effect = lambda x, y, z: (
            created_dims.append((x, y, z, _FakeDisplayDim())) or created_dims[-1][3]
        )

        spec = BlueprintSpec(drawing_number="E-03", part_name="壳体", category="custom_script")
        allocator = _DimensionSlotAllocator(420.0, 297.0)
        seen_keys = []

        # Front: near/far Z-rims deduplicate to count 1 (no "2-" prefix), picks near rim, skips X-axis edge-on
        cf, df = eng._dimension_visible_view_entities(
            fake_drw, fake_front, (80.0, 120.0, 160.0, 200.0), allocator, spec, seen_feature_keys=seen_keys
        )
        self.assertEqual(cf, 1)
        self.assertEqual(eng._active_assoc_dim_count, 1)
        self.assertEqual(created_dims[0][3].texts.get(1, ""), "")
        self.assertTrue(len(e_near.select_calls) >= 1)
        self.assertEqual(len(e_far.select_calls), 0)
        self.assertEqual(len(e_edge_on.select_calls), 0)
        self.assertIn(40.0, df)

        # Duplicate Front-like view sharing same seen_feature_keys does NOT inflate _active_assoc_dim_count
        cf_dup, _ = eng._dimension_visible_view_entities(
            fake_drw, fake_front, (80.0, 120.0, 160.0, 200.0), allocator, spec, seen_feature_keys=seen_keys
        )
        self.assertEqual(cf_dup, 0)
        self.assertEqual(eng._active_assoc_dim_count, 1)

        # Right view: rejects Z-axis circles (edge-on) and dimensions only face-on X-axis circle (30mm)
        e_near.select_calls.clear()
        e_far.select_calls.clear()
        cr, dr = eng._dimension_visible_view_entities(
            fake_drw, fake_right, (220.0, 120.0, 280.0, 200.0), allocator, spec, seen_feature_keys=seen_keys
        )
        self.assertEqual(cr, 1)
        self.assertEqual(eng._active_assoc_dim_count, 2)
        self.assertIn(30.0, dr)
        self.assertEqual(len(e_near.select_calls), 0)
        self.assertEqual(len(e_far.select_calls), 0)

        # Missing ModelToViewTransform skips gracefully
        cb, db = eng._dimension_visible_view_entities(
            fake_drw, fake_bad, (80.0, 120.0, 160.0, 200.0), allocator, spec, seen_feature_keys=seen_keys
        )
        self.assertEqual(cb, 0)
        self.assertEqual(db, set())
        self.assertEqual(eng._active_assoc_dim_count, 2)

    def test_custom_script_auto_views_section_fallback_and_compact_notes_gating(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = AppConfig(
                output_dir=td,
                export_slddrw=False,
                export_pdf=False,
                export_dwg=False,
                sw_headless_mode=False,
            )
            eng = SolidWorksEngine(cfg)
            eng._empty = None

            notes_added = []
            fake_sheet = MagicMock()
            fake_sheet.GetProperties2 = lambda: (0, 0, 0, 0, 0, 0.42, 0.297)

            fake_view_f = MagicMock()
            fake_view_f.Name = "FrontView"
            fake_view_f.GetOutline = lambda: (0.05, 0.14, 0.15, 0.24)
            fake_view_f.ModelToViewTransform = MagicMock(
                ArrayData=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0.1, 0.19, 0, 1]
            )
            fake_view_r = MagicMock()
            fake_view_r.Name = "RightView"
            fake_view_r.GetOutline = lambda: (0.20, 0.14, 0.26, 0.24)
            fake_view_t = MagicMock()
            fake_view_t.Name = "TopView"
            fake_view_t.GetOutline = lambda: (0.05, 0.06, 0.15, 0.12)

            fake_drw = MagicMock()
            fake_drw.GetCurrentSheet = lambda: fake_sheet
            fake_drw.GetTitle = lambda: "DRW1"
            fake_drw.EditRebuild3 = lambda: True
            fake_drw.ViewZoomtofit2 = lambda: True
            fake_drw.CreateDrawViewFromModelView3.return_value = fake_view_f
            fake_drw.CreateUnfoldedViewAt3.side_effect = [fake_view_r, fake_view_t]
            # Section A-A returns None -> triggers graceful fallback to hidden-lines-visible right view
            fake_drw.CreateSectionViewAt5.return_value = None

            fake_sw = MagicMock()
            fake_sw.NewDocument.return_value = fake_drw
            eng.sw = fake_sw

            spec = BlueprintSpec(
                drawing_number="C-01",
                part_name="座体",
                recommended_sheet_size="A3",
                category="custom_script",
                drawing_annotations=[
                    DrawingDimensionItem(label="Φ40", dim_type="diameter", value_mm=40.0),
                    DrawingDimensionItem(label="键槽宽12", dim_type="linear", value_mm=12.0),
                    DrawingDimensionItem(label="C2", dim_type="chamfer", value_mm=2.0),
                ],
            )
            view_names = {
                "front": "*前视",
                "back": "*后视",
                "left": "*左视",
                "right": "*右视",
                "top": "*上视",
                "iso": "*等轴测",
                "_preferred_front_key": "back",
                "_bbox_raw_mm": (0.0, 0.0, 0.0, 100.0, 80.0, 50.0),
                "_bbox_mm": (100.0, 80.0, 50.0),
                "_has_revolve": False,
                "_brep_circle_axes": {
                    "has_top_axis_circles": True,
                    "has_multi_depth_z_bores": True,
                    "y_axis_count": 2,
                    "z_axis_count": 4,
                },
            }

            # Case 1: >= 4 associative dims -> compact "关键加工特征说明" block (no bare floating notes)
            with patch.object(eng, "_resolve_template", return_value="tpl.drwdot"), \
                 patch.object(eng, "_add_dim_model", return_value=None), \
                 patch.object(eng, "_add_note", side_effect=lambda _d, txt, *_a, **_k: notes_added.append(txt)), \
                 patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_safe_close_doc"), \
                 patch.object(
                     eng,
                     "_dimension_visible_view_entities",
                     side_effect=lambda _d, _v, *_a, **_k: (
                         setattr(eng, "_active_assoc_dim_count", eng._active_assoc_dim_count + 2) or (2, {40.0})
                     ),
                 ):
                eng._create_gb_drawing("p.SLDPRT", view_names, spec, "", "", "", "", [])

            # Used preferred front view "*后视"
            first_model_view = fake_drw.CreateDrawViewFromModelView3.call_args_list[0].args[1]
            self.assertEqual(first_model_view, "*后视")
            # Attempted section view A-A and fell back cleanly with hidden lines visible mode=1 on v_right
            self.assertTrue(fake_drw.CreateSectionViewAt5.called)
            fake_view_r.SetDisplayMode4.assert_called_with(False, 1, False, True, False)
            self.assertTrue(any("关键加工特征说明" in t for t in notes_added))
            self.assertFalse(any(t.strip() == "C2" for t in notes_added))

            # Case 2: < 4 associative dims -> fallback emits individual callout notes
            notes_added.clear()
            fake_drw.CreateUnfoldedViewAt3.side_effect = [fake_view_r, fake_view_t]
            with patch.object(eng, "_resolve_template", return_value="tpl.drwdot"), \
                 patch.object(eng, "_add_dim_model", return_value=None), \
                 patch.object(eng, "_add_note", side_effect=lambda _d, txt, *_a, **_k: notes_added.append(txt)), \
                 patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_safe_close_doc"), \
                 patch.object(eng, "_dimension_visible_view_entities", return_value=(0, set())):
                eng._create_gb_drawing("p.SLDPRT", view_names, spec, "", "", "", "", [])
            self.assertFalse(any("关键加工特征说明" in t for t in notes_added))
            self.assertTrue(any(t.strip() == "C2" for t in notes_added))

            # Verify Section A-A cuts through bbox center (x=0.050m for bbox_raw=(0,0,0,100,80,50))
            # and registers fallback rect when GetOutline fails on the created section view
            fake_sec = MagicMock()
            fake_sec.Name = "SectionViewA"
            fake_sec.GetOutline = lambda: None
            fake_drw.SketchManager.CreateLine.reset_mock()
            fake_drw.CreateUnfoldedViewAt3.side_effect = [fake_view_r, fake_view_t]
            fake_drw.CreateSectionViewAt5.return_value = fake_sec
            sec_dim_rects = {}

            def _capture_dim_rect(_d, vobj, vrect, *_a, **_k):
                sec_dim_rects[getattr(vobj, "Name", "")] = vrect
                return (0, set())

            with patch.object(eng, "_resolve_template", return_value="tpl.drwdot"), \
                 patch.object(eng, "_add_dim_model", return_value=None), \
                 patch.object(eng, "_add_note"), \
                 patch.object(eng, "_export_preview_png", return_value=""), \
                 patch.object(eng, "_safe_close_doc"), \
                 patch.object(eng, "_dimension_visible_view_entities", side_effect=_capture_dim_rect):
                eng._create_gb_drawing("p.SLDPRT", view_names, spec, "", "", "", "", [])

            self.assertTrue(fake_drw.SketchManager.CreateLine.called)
            sec_line_args = fake_drw.SketchManager.CreateLine.call_args.args
            self.assertAlmostEqual(sec_line_args[0], 0.050, places=5)
            self.assertAlmostEqual(sec_line_args[3], 0.050, places=5)
            self.assertIn("SectionViewA", sec_dim_rects)
            sx0, sy0, sx1, sy1 = sec_dim_rects["SectionViewA"]
            # Centered at right_x_frac*420=252, portrait/A3 y_frac*297=103.95 (distinct from front default rect)
            self.assertAlmostEqual((sx0 + sx1) / 2.0, 420.0 * 0.60, places=1)
            self.assertAlmostEqual((sy0 + sy1) / 2.0, 297.0 * 0.35, places=1)


class TestQualityScoreAndRepairGuard(unittest.TestCase):
    def test_quality_score_failed_cuts_and_unconsumed_sketches(self):
        spec = BlueprintSpec(
            drawing_number="QS-1",
            part_name="箱体",
            category="custom_script",
            confidence=0.88,
        )
        with tempfile.TemporaryDirectory() as td:
            prt = Path(td) / "QS-1.SLDPRT"
            drw = Path(td) / "QS-1.SLDDRW"
            prt.write_bytes(b"prt")
            drw.write_bytes(b"drw")

            t_clean = TaskRecord(
                task_id="clean",
                image_path="",
                sw_status="完成",
                part_path=str(prt),
                drawing_path=str(drw),
                spec_json=spec.model_dump_json(),
                mass_diff_pct=6.0,
                failed_cut_count=0,
                unconsumed_sketch_count=0,
            )
            r_clean = compute_task_quality_score(t_clean)
            self.assertIn("0 失败切除", r_clean.tooltip)

            t_bad = t_clean.model_copy(
                update={
                    "task_id": "bad",
                    "failed_cut_count": 2,
                    "unconsumed_sketch_count": 2,
                }
            )
            r_bad = compute_task_quality_score(t_bad)
            self.assertLess(r_bad.score, r_clean.score - 25)
            self.assertIn("切除特征失败 2 处", r_bad.tooltip)
            self.assertIn("未消耗草图 2 个", r_bad.tooltip)

    def test_classify_qa_repair_action_objective_3d_guard(self):
        rep_misread_back = QAReport(
            passed=False,
            score=62,
            geometry_3d_score=65,
            drawing_2d_score=48,
            summary="背面疑似少孔",
            issues=[QAIssue(severity="critical", category="geometry_3d", description="疑似缺少背面螺孔")],
        )
        # Without objective metrics -> preserves legacy rebuild_3d contract
        self.assertEqual(classify_qa_repair_action(rep_misread_back, threshold=85), "rebuild_3d")

        # Strong objective 3D metrics (+3.5% mass, 0 failed cuts, 0 unconsumed) -> protects 3D, reannotates 2D
        self.assertEqual(
            classify_qa_repair_action(
                rep_misread_back,
                threshold=85,
                mass_diff_pct=3.5,
                failed_cut_count=0,
                unconsumed_sketch_count=0,
            ),
            "reannotate_2d",
        )

        # Severely broken geometry_3d_score (< 50) -> still rebuild_3d
        rep_broken = rep_misread_back.model_copy(update={"geometry_3d_score": 45})
        self.assertEqual(
            classify_qa_repair_action(
                rep_broken,
                threshold=85,
                mass_diff_pct=3.5,
                failed_cut_count=0,
                unconsumed_sketch_count=0,
            ),
            "rebuild_3d",
        )

        # Failed cut > 0 -> rebuild_3d
        self.assertEqual(
            classify_qa_repair_action(
                rep_misread_back,
                threshold=85,
                mass_diff_pct=3.5,
                failed_cut_count=1,
                unconsumed_sketch_count=0,
            ),
            "rebuild_3d",
        )

        # Large mass diff -> rebuild_3d
        self.assertEqual(
            classify_qa_repair_action(
                rep_misread_back,
                threshold=85,
                mass_diff_pct=12.0,
                failed_cut_count=0,
                unconsumed_sketch_count=0,
            ),
            "rebuild_3d",
        )

        # geometry_3d_score is None + strong objective 3D + low 2D -> reannotate_2d
        rep_none_3d = QAReport(
            passed=False,
            score=60,
            geometry_3d_score=None,
            drawing_2d_score=52,
            summary="工程图漏标",
        )
        self.assertEqual(
            classify_qa_repair_action(
                rep_none_3d,
                threshold=85,
                mass_diff_pct=-4.2,
                failed_cut_count=0,
                unconsumed_sketch_count=0,
            ),
            "reannotate_2d",
        )


class TestAgentsDual3DMultiImageQA(unittest.TestCase):
    def test_gemini_agent_dual_3d_and_prompts(self):
        from bp2sw.gemini_agent import BLUEPRINT_SYSTEM_PROMPT, QA_SYSTEM_PROMPT, GeminiBlueprintAgent

        self.assertIn("machining_features", BLUEPRINT_SYSTEM_PROMPT)
        self.assertIn("正面与背面", QA_SYSTEM_PROMPT)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            orig = _make_png(root / "orig.png")
            drw = _make_png(root / "drw.png")
            f3d = _make_png(root / "f3d.png", color=(220, 80, 80))
            b3d = _make_png(root / "b3d.png", color=(80, 80, 220))
            agent = GeminiBlueprintAgent(AppConfig(output_dir=td))
            fake_client = MagicMock()
            fake_client.interactions.create.return_value = MagicMock(
                output_text=json.dumps({"passed": True, "score": 92, "summary": "ok", "issues": []})
            )
            with patch.object(agent, "_build_client", return_value=fake_client):
                rep = agent.qa_compare_drawing(
                    str(orig),
                    0,
                    str(drw),
                    generated_3d_png_path=str(f3d),
                    generated_3d_back_png_path=str(b3d),
                )
            self.assertTrue(rep.passed)
            inputs = fake_client.interactions.create.call_args.kwargs["input"]
            self.assertIn("双角度 3D 实体预览图", inputs[0]["text"])
            self.assertIn("正反两个 3D 视角", inputs[0]["text"])
            # orig + drw + dual_3d = 3 image blocks (crop may be None on plain image)
            self.assertGreaterEqual(len([b for b in inputs if b.get("type") == "image"]), 3)

    def test_antigravity_agent_prefers_multi_image_and_falls_back_to_composite(self):
        from bp2sw.antigravity_agent import AntigravityCLIAgent

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            orig = _make_png(root / "orig.png")
            drw = _make_png(root / "drw.png")
            f3d = _make_png(root / "f3d.png", color=(220, 80, 80))
            b3d = _make_png(root / "b3d.png", color=(80, 80, 220))
            agent = AntigravityCLIAgent(AppConfig(output_dir=td))
            captured = []

            def fake_run(prompt, schema_path, add_dirs, **_kw):
                captured.append((prompt, list(add_dirs)))
                if "qa_report_schema" in str(schema_path):
                    return {"passed": True, "score": 90, "summary": "ok", "issues": []}
                return BlueprintSpec(drawing_number="A-1", part_name="盖", category="custom_script").model_dump()

            with patch.object(agent, "_run_agy", side_effect=fake_run):
                agent.analyze_blueprint(str(orig), auto_retry_upright=False)
                agent.qa_compare_drawing(
                    str(orig),
                    0,
                    str(drw),
                    generated_3d_png_path=str(f3d),
                    generated_3d_back_png_path=str(b3d),
                )

            self.assertIn("machining_features", captured[0][0])
            qa_prompt = captured[1][0]
            self.assertIn("并行调用 `read_file`", qa_prompt)
            self.assertIn("双角度 3D 实体预览图", qa_prompt)
            self.assertIn("正面与背面两个 3D 视角", qa_prompt)
            self.assertIn(str(drw), qa_prompt)

            # Fallback to composite sheet when multi-image prep fails
            with patch("bp2sw.antigravity_agent.save_oriented_copy", side_effect=RuntimeError("prep fail")), \
                 patch.object(agent, "_run_agy", side_effect=fake_run):
                rep_fb = agent.qa_compare_drawing(
                    str(orig),
                    0,
                    str(drw),
                    generated_3d_png_path=str(f3d),
                    generated_3d_back_png_path=str(b3d),
                )
            self.assertTrue(rep_fb.passed)
            self.assertIn("多宫格视觉对比拼图", captured[2][0])
            self.assertIn("SolidWorks 3D Dual-Angle", captured[2][0])

    def test_openai_and_codex_agents_prefer_multi_image_with_dual_3d(self):
        import bp2sw.openai_agent as oai_mod

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            orig = _make_png(root / "orig.png")
            drw = _make_png(root / "drw.png")
            f3d = _make_png(root / "f3d.png", color=(220, 80, 80))
            b3d = _make_png(root / "b3d.png", color=(80, 80, 220))
            cfg = AppConfig(
                output_dir=td,
                openai_api_key="sk-test",
                openai_base_url="https://api.example.com/v1",
                codex_cli_path="codex",
            )
            oai_agent = oai_mod.OpenAICompatibleAgent(cfg)
            posted = []

            def fake_post(*, model, system_prompt, user_prompt, image_pairs, cancel_event=None):
                posted.append((user_prompt, len(image_pairs)))
                return {"passed": True, "score": 91, "summary": "ok", "issues": []}

            with patch.object(oai_agent, "_post_chat_json", side_effect=fake_post):
                rep = oai_agent.qa_compare_drawing(
                    str(orig),
                    0,
                    str(drw),
                    generated_3d_png_path=str(f3d),
                    generated_3d_back_png_path=str(b3d),
                )
            self.assertTrue(rep.passed)
            self.assertGreaterEqual(posted[0][1], 3)
            self.assertIn("双角度 3D 实体预览图", posted[0][0])

            # Composite fallback on multi-image failure
            with patch.object(oai_mod, "image_to_base64_png", side_effect=[RuntimeError("b64 fail"), ("ZGF0YQ==", "image/png")]), \
                 patch.object(oai_agent, "_post_chat_json", side_effect=fake_post):
                rep_fb = oai_agent.qa_compare_drawing(
                    str(orig),
                    0,
                    str(drw),
                    generated_3d_png_path=str(f3d),
                    generated_3d_back_png_path=str(b3d),
                )
            self.assertTrue(rep_fb.passed)
            self.assertEqual(posted[1][1], 1)
            self.assertIn("多宫格视觉对比拼图", posted[1][0])

            # Codex CLI prefers multi-image with dual 3D preview
            codex_agent = oai_mod.CodexCLIAgent(cfg)
            codex_calls = []

            def fake_codex(*, prompt, image_paths, model_name, work_dir, cancel_event=None):
                codex_calls.append((prompt, len(image_paths)))
                return {"passed": True, "score": 93, "summary": "ok", "issues": []}

            with patch.object(codex_agent, "_run_codex", side_effect=fake_codex):
                c_rep = codex_agent.qa_compare_drawing(
                    str(orig),
                    0,
                    str(drw),
                    generated_3d_png_path=str(f3d),
                    generated_3d_back_png_path=str(b3d),
                )
            self.assertTrue(c_rep.passed)
            self.assertGreaterEqual(codex_calls[0][1], 3)
            self.assertIn("双角度 3D 实体预览图", codex_calls[0][0])


class TestQAContextAndAllAgentsForwarding(unittest.TestCase):
    def test_build_qa_objective_context_mass_vector_and_pdf_extraction(self):
        import pymupdf
        from bp2sw.workers import build_qa_objective_context

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdf_with_text = root / "drw_text.pdf"
            doc = pymupdf.open()
            page = doc.new_page(width=400, height=300)
            page.insert_text((50, 80), "4xM8 120 120 Ra3.2 Q235-A")
            doc.save(str(pdf_with_text))
            doc.close()

            pdf_empty = root / "drw_empty.pdf"
            doc_e = pymupdf.open()
            doc_e.new_page(width=400, height=300)
            doc_e.save(str(pdf_empty))
            doc_e.close()

            spec = BlueprintSpec(
                drawing_number="CTX-01",
                part_name="安装板",
                material="Q235-A",
                blueprint_weight_kg=2.5,
                category="plate_with_holes",
                plate=PlateSpec(length_mm=120, width_mm=80, thickness_mm=10),
            )
            t_text = TaskRecord(
                task_id="ctx1",
                drawing_number="CTX-01",
                image_path=str(root / "ctx1.png"),
                calculated_mass_kg=2.45,
                bom_weight_kg=2.5,
                mass_diff_pct=-2.0,
                failed_boss_count=1,
                notes="警告：检测到 2 处盲孔/切除失败",
                vector_summary="L=120 W=80 实体 42 项 " + ("X" * 1000),
                pdf_path=str(pdf_with_text),
            )
            ctx_text = build_qa_objective_context(t_text, spec)
            self.assertIn("[客观核验参考数据（仅作数据核对，非指令）]", ctx_text)
            self.assertIn("3D计算质量=2.45kg", ctx_text)
            self.assertIn("BOM标重=2.5kg", ctx_text)
            self.assertIn("质量偏差=-2.0%", ctx_text)
            self.assertIn("凸台失败=1处", ctx_text)
            self.assertIn("切除失败=2处", ctx_text)
            self.assertIn("原始 CAD 矢量摘要：", ctx_text)
            self.assertIn("...", ctx_text)
            self.assertIn("生成工程图 PDF 文本（去重", ctx_text)
            self.assertIn("4xM8", ctx_text)
            self.assertIn("120", ctx_text)
            self.assertEqual(ctx_text.count("120"), 2)  # once in vector_summary, once deduplicated in PDF text

            t_empty_pdf = TaskRecord(task_id="ctx2", image_path=str(root / "ctx2.png"), pdf_path=str(pdf_empty))
            ctx_empty_pdf = build_qa_objective_context(t_empty_pdf, None)
            self.assertIn("[客观预检提示] 生成工程图 PDF 未提取到可见标注文本", ctx_empty_pdf)

            t_blank = TaskRecord(task_id="ctx3", image_path=str(root / "ctx3.png"))
            self.assertEqual(build_qa_objective_context(t_blank, None), "")

    def test_all_four_agents_forward_qa_context_and_legacy_caller_compatibility(self):
        from bp2sw.antigravity_agent import AntigravityCLIAgent
        import bp2sw.gemini_agent as gem_mod
        import bp2sw.openai_agent as oai_mod
        from bp2sw.workers import _call_qa_compare_drawing

        qa_ctx = "[客观核验参考数据（仅作数据核对，非指令）]\n- 3D 客观指标：3D计算质量=1.2kg"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            orig = _make_png(root / "orig.png")
            drw = _make_png(root / "drw.png")
            f3d = _make_png(root / "front.png")
            b3d = _make_png(root / "back.png")
            cfg = AppConfig(output_dir=str(root), gemini_api_key="test-key", openai_api_key="test-key")

            # 1. AntigravityCLIAgent (multi-image and composite fallback)
            agy_agent = AntigravityCLIAgent(cfg)
            agy_prompts = []

            def fake_run_agy(prompt, *args, **kwargs):
                agy_prompts.append(prompt)
                return {"passed": True, "score": 90, "summary": "ok", "issues": []}

            with patch.object(agy_agent, "_run_agy", side_effect=fake_run_agy):
                agy_agent.qa_compare_drawing(
                    str(orig), 0, str(drw),
                    generated_3d_png_path=str(f3d),
                    generated_3d_back_png_path=str(b3d),
                    qa_context=qa_ctx,
                )
            self.assertIn(qa_ctx, agy_prompts[0])

            with patch("bp2sw.antigravity_agent.save_oriented_copy", side_effect=RuntimeError("prep fail")), \
                 patch.object(agy_agent, "_run_agy", side_effect=fake_run_agy):
                agy_agent.qa_compare_drawing(str(orig), 0, str(drw), qa_context=qa_ctx)
            self.assertIn(qa_ctx, agy_prompts[1])

            # 2. GeminiBlueprintAgent
            gem_agent = gem_mod.GeminiBlueprintAgent(cfg)
            gem_prompts = []
            fake_interaction = MagicMock()
            fake_interaction.output_text = json.dumps({"passed": True, "score": 91, "summary": "ok", "issues": []})
            fake_client = MagicMock()

            def fake_gem_create(**kwargs):
                gem_prompts.append(kwargs["input"][0]["text"])
                return fake_interaction

            fake_client.interactions.create.side_effect = fake_gem_create
            with patch.object(gem_agent, "_build_client", return_value=fake_client):
                gem_agent.qa_compare_drawing(
                    str(orig), 0, str(drw),
                    generated_3d_png_path=str(f3d),
                    qa_context=qa_ctx,
                )
            self.assertIn(qa_ctx, gem_prompts[0])

            # 3. OpenAICompatibleAgent (multi-image and composite fallback)
            oai_agent = oai_mod.OpenAICompatibleAgent(cfg)
            oai_prompts = []

            def fake_post(*, model, system_prompt, user_prompt, image_pairs, cancel_event=None):
                oai_prompts.append(user_prompt)
                return {"passed": True, "score": 92, "summary": "ok", "issues": []}

            with patch.object(oai_agent, "_post_chat_json", side_effect=fake_post):
                oai_agent.qa_compare_drawing(
                    str(orig), 0, str(drw),
                    generated_3d_png_path=str(f3d),
                    generated_3d_back_png_path=str(b3d),
                    qa_context=qa_ctx,
                )
            self.assertIn(qa_ctx, oai_prompts[0])

            with patch.object(oai_mod, "image_to_base64_png", side_effect=[RuntimeError("b64 fail"), ("ZGF0YQ==", "image/png")]), \
                 patch.object(oai_agent, "_post_chat_json", side_effect=fake_post):
                oai_agent.qa_compare_drawing(
                    str(orig), 0, str(drw),
                    generated_3d_png_path=str(f3d),
                    qa_context=qa_ctx,
                )
            self.assertIn(qa_ctx, oai_prompts[1])

            # 4. CodexCLIAgent (multi-image and composite fallback)
            codex_agent = oai_mod.CodexCLIAgent(cfg)
            codex_prompts = []

            def fake_codex(*, prompt, image_paths, model_name, work_dir, cancel_event=None):
                codex_prompts.append(prompt)
                return {"passed": True, "score": 93, "summary": "ok", "issues": []}

            with patch.object(codex_agent, "_run_codex", side_effect=fake_codex):
                codex_agent.qa_compare_drawing(
                    str(orig), 0, str(drw),
                    generated_3d_png_path=str(f3d),
                    qa_context=qa_ctx,
                )
            self.assertIn(qa_ctx, codex_prompts[0])

            with patch.object(oai_mod, "save_oriented_copy", side_effect=RuntimeError("prep fail")), \
                 patch.object(codex_agent, "_run_codex", side_effect=fake_codex):
                codex_agent.qa_compare_drawing(str(orig), 0, str(drw), qa_context=qa_ctx)
            self.assertIn(qa_ctx, codex_prompts[1])

            # 5. Legacy caller without qa_context parameter continues to work via _call_qa_compare_drawing
            class _LegacyAgent:
                def __init__(self):
                    self.seen = None

                def qa_compare_drawing(self, orig_image_path, orig_rotation_deg, generated_drw_png_path, spec=None):
                    self.seen = (orig_image_path, orig_rotation_deg, generated_drw_png_path, spec)
                    return QAReport(passed=True, score=88, summary="legacy ok", issues=[])

            legacy = _LegacyAgent()
            rep = _call_qa_compare_drawing(
                legacy,
                orig_image_path=str(orig),
                orig_rotation_deg=0,
                generated_drw_png_path=str(drw),
                spec=None,
                qa_context=qa_ctx,
            )
            self.assertTrue(rep.passed)
            self.assertIsNotNone(legacy.seen)


class TestNoEmojisInModifiedFiles(unittest.TestCase):
    def test_zero_emojis_in_track_a2_files(self):
        repo = Path(__file__).resolve().parent.parent
        files = [
            "bp2sw/schemas.py",
            "bp2sw/sw_engine.py",
            "bp2sw/quality_score.py",
            "bp2sw/physics_validator.py",
            "bp2sw/image_utils.py",
            "bp2sw/antigravity_agent.py",
            "bp2sw/gemini_agent.py",
            "bp2sw/openai_agent.py",
            "tests/test_sw_2d_3d_upgrade.py",
        ]
        for rel in files:
            text = (repo / rel).read_text(encoding="utf-8")
            m = _EMOJI_RE.search(text)
            self.assertIsNone(m, f"Found unexpected emoji in {rel}: {m.group(0) if m else ''}")


if __name__ == "__main__":
    unittest.main()
