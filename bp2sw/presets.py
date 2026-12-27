"""Verified built-in mechanical demo presets for offline SolidWorks testing without API key."""

from __future__ import annotations

from typing import Dict, Tuple

from .schemas import (
    BlueprintSpec,
    HoleSpec,
    PlateSpec,
    ShaftOrBoltSpec,
    ShaftStepSpec,
    VPulleySpec,
)


def get_demo_presets() -> Dict[str, Tuple[BlueprintSpec, int, str]]:
    """
    Returns {drawing_number: (BlueprintSpec, rotation_cw_deg, default_image_path)}.
    """
    spec_pulley = BlueprintSpec(
        rotation_needed_deg=0,
        drawing_number="DEMO-01",
        part_name="双槽V带轮",
        machine_model="DEMO-100",
        material="HT250",
        blueprint_weight_kg=3.7,
        default_roughness="Ra12.5",
        heat_treatment="",
        technical_notes=[
            "材料：HT250 灰铸铁，铸件不得有气孔、砂眼、裂纹等缺陷；",
            "双槽B型V带轮（GB/T 13575.1）：基准直径 Ø120，基准宽度 bd=14，槽角 34°±30'，槽距 19±0.40；",
            "轮槽工作面粗糙度 Ra1.6，内孔 Ø28H7 及键槽 8js9 为 Ra3.2，其余 Ra12.5；",
            "锐边倒钝；未注线性公差按 GB/T 1804-m 级。",
        ],
        recommended_sheet_size="A3",
        recommended_scale="1:1",
        category="v_pulley",
        confidence=0.99,
        v_pulley=VPulleySpec(
            total_width_mm=60.0,
            rim_width_mm=50.0,
            hub_side="left",
            outer_diameter_mm=130.0,
            pitch_diameter_mm=120.0,
            root_diameter_mm=98.0,
            hub_diameter_mm=60.0,
            bore_diameter_mm=28.0,
            bore_tolerance="H7",
            groove_count=2,
            groove_angle_deg=34.0,
            groove_angle_tol="±30'",
            datum_width_mm=14.0,
            groove_pitch_mm=19.0,
            groove_pitch_tol="±0.40",
            right_groove_offset_mm=16.0,
            keyway_width_mm=8.0,
            keyway_width_tol="js9",
            keyway_total_height_mm=31.3,
            keyway_height_tol="+0.2/0",
        ),
    )

    spec_plate = BlueprintSpec(
        rotation_needed_deg=0,
        drawing_number="DEMO-02",
        part_name="多孔连接板",
        machine_model="DEMO-100",
        material="Q235-A",
        blueprint_weight_kg=2.6,
        default_roughness="Ra12.5",
        heat_treatment="",
        technical_notes=[
            "材料：Q235-A 钢板，板厚 t=10 mm（两面平整）；",
            "6×Ø12 通孔，其余表面粗糙度 Ra12.5，清除切割毛刺，锐边倒钝；",
            "未注公差按 GB/T 1804-m 级。",
        ],
        recommended_sheet_size="A3",
        recommended_scale="1:2",
        category="plate_with_holes",
        confidence=0.99,
        plate=PlateSpec(
            length_mm=260.0,
            width_mm=140.0,
            thickness_mm=10.0,
            origin_mode="center_x_bottom_y",
            corner_chamfer_mm=5.0,
            holes=[
                HoleSpec(x_mm=-90.0, y_mm=35.0, diameter_mm=12.0, label="6×Ø12"),
                HoleSpec(x_mm=0.0, y_mm=35.0, diameter_mm=12.0),
                HoleSpec(x_mm=90.0, y_mm=35.0, diameter_mm=12.0),
                HoleSpec(x_mm=-90.0, y_mm=105.0, diameter_mm=12.0),
                HoleSpec(x_mm=0.0, y_mm=105.0, diameter_mm=12.0),
                HoleSpec(x_mm=90.0, y_mm=105.0, diameter_mm=12.0),
            ],
        ),
    )

    spec_shaft = BlueprintSpec(
        rotation_needed_deg=0,
        drawing_number="DEMO-03",
        part_name="阶梯传动轴",
        machine_model="DEMO-100",
        material="45",
        blueprint_weight_kg=0.71,
        default_roughness="Ra6.3",
        heat_treatment="调质处理 HB220-250",
        technical_notes=[
            "材料：45 钢，调质处理 HB220-250；",
            "螺纹 M20 按 GB/T 196、GB/T 197-6g 级；两端倒角 C2；",
            "其余表面粗糙度 Ra6.3，锐边倒钝。",
        ],
        recommended_sheet_size="A4",
        recommended_scale="1:2",
        category="shaft_or_bolt",
        confidence=0.99,
        shaft_or_bolt=ShaftOrBoltSpec(
            total_length_mm=125.0,
            steps=[
                ShaftStepSpec(length_mm=30.0, diameter_mm=40.0, left_chamfer_mm=2.0),
                ShaftStepSpec(length_mm=60.0, diameter_mm=30.0, tolerance="k6"),
                ShaftStepSpec(
                    length_mm=35.0,
                    diameter_mm=20.0,
                    right_chamfer_mm=2.0,
                    is_threaded=True,
                    thread_spec="M20",
                    thread_minor_dia_mm=17.294,
                ),
            ],
        ),
    )

    return {
        "DEMO-01": (spec_pulley, 0, ""),
        "DEMO-02": (spec_plate, 0, ""),
        "DEMO-03": (spec_shaft, 0, ""),
    }
